"""
================================================================================
🎫 模組 2：台灣彩券刮刮樂銷售資訊 + 獎金結構爬蟲 (scrapers/scratchcards.py)
================================================================================
【寫入目標】
  - Google Sheet 名稱：刮刮樂銷售資訊_自動抓取
  - 分頁名稱：刮刮樂銷售資訊
  - 欄位結構（與原版 scraper.py 完全相容）：
      固定欄位：編號 | 名稱 | 售價 | 最高獎金 | 發行日 | 下市日 | 兌獎截止日 | 銷售率 | 頭獎張數 | 頭獎未兌領
      統計欄位：發行張數 | 本期整體中獎率
      獎金欄位：各面額獎項（由大到小自動排序）
      連結欄位：獎金結構連結

【資料來源 API】（已由舊版 Playwright 瀏覽器爬取升級為直接呼叫官網官方 API）
  1. 刮刮樂清單 API：
     https://api.taiwanlottery.com/TLCAPIWeB/Instant/Result
     參數：ScratchName=&Start_ListingDate=&End_ListingDate=&PageNum=1&PageSize=200&Type=1
     回傳：content.totalSize, content.resultList[]
       - gameVol (期別編號)、scratchName (名稱)、money (售價)、firstPrize (最高獎金)
       - listingDate / downDate / exchangeLastDate (西元 ISO 日期，轉換為民國 YYY/MM/DD)
       - issuedCount (發行張數)、sales_percent (銷售率)、total_prize (頭獎張數)、remain_prize (未兌領張數)
       - newsId (對應新聞公告 ID，用以組合獎金結構連結與抓取獎金明細 HTML)
  2. 新聞公告 / 獎金結構 HTML API：
     https://api.taiwanlottery.com/TLCAPIWeB/News/Detail/{newsId}
     回傳：content.content (含多款同日發行刮刮樂的獎金表與 summy 統計表)
     ※ 本模組以 newsId 快取結果，避免同篇公告重複抓取（約 70 篇即可涵蓋 170+ 款刮刮樂）。

【維護備註 — 若日後失效怎麼查？】
  1. 單獨本地測試：執行 `python main.py --task scratch --dry-run`
  2. 若清單 API 回傳異常：
     前往 https://www.taiwanlottery.com/instant/sale 打開 F12 → Network，
     檢查 `/Instant/Result` 的 Query 參數（特別是 `Type=1`）與回傳欄位名稱。
  3. 若某款新刮刮樂的獎金明細抓不到（空白）：
     打開該款的「獎金結構連結」，檢視公告 HTML 是否改了錨點格式（原為 `<a id="期數">`
     或包含「期數」與期別數字的 `<h1>`~`<h4>` 標題），調整 `parse_prize_html()` 即可。
================================================================================
"""

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from bs4 import BeautifulSoup
import pandas as pd

from scrapers.common import (
    create_http_session,
    fetch_json_with_retry,
    get_gspread_client,
    get_or_create_worksheet,
    has_credentials,
    open_or_create_spreadsheet,
    update_worksheet_safe,
)

# ==============================================================================
# ⚙️ 設定區
# ==============================================================================
SPREADSHEET_NAME = "刮刮樂銷售資訊_自動抓取"
SHEET_TAB_NAME = "刮刮樂銷售資訊"

INSTANT_RESULT_API = "https://api.taiwanlottery.com/TLCAPIWeB/Instant/Result"
NEWS_DETAIL_API = "https://api.taiwanlottery.com/TLCAPIWeB/News/Detail"
NEWS_WEB_BASE = "https://www.taiwanlottery.com/news/news"

FIXED_COLS = [
    "編號",
    "名稱",
    "售價",
    "最高獎金",
    "發行日",
    "下市日",
    "兌獎截止日",
    "銷售率",
    "頭獎張數",
    "頭獎未兌領",
]
LINK_COL = ["獎金結構連結"]


# ==============================================================================
# 🛠️ 格式轉換與 HTML 解析工具
# ==============================================================================
def iso_to_roc_date(iso_str):
    """將 '2026-12-01T00:00:00' 轉換為官網顯示格式 '115/12/01'。"""
    if not iso_str:
        return "-"
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", str(iso_str))
    if not m:
        return str(iso_str)
    roc_year = int(m.group(1)) - 1911
    return f"{roc_year}/{m.group(2)}/{m.group(3)}"


def format_currency(amount):
    """將數值格式化為 '$300,000'，若缺失回傳 '-'。"""
    if amount is None or amount == "":
        return "-"
    try:
        return f"${int(amount):,}"
    except Exception:
        return str(amount)


def money_sorter(money_str):
    """
    獎金欄位排序鍵值：僅擷取第一段金額數字，避免複合獎項如
    'NT$50,000+12個必勝客大比薩' 被誤算成 5000012。
    """
    m = re.search(r"[\d,]+", str(money_str))
    if not m:
        return -1
    try:
        return int(m.group(0).replace(",", ""))
    except Exception:
        return -1


def parse_prize_html(raw_html, target_game_id):
    """
    從台灣彩券新聞公告 HTML 中定位 target_game_id，擷取該款刮刮樂的
    所有獎金結構（含 2 欄 / 4 欄 / ul-li 表格）與 summy 統計資訊。
    回傳: dict[欄位名 -> 數值字串]
    """
    if not raw_html:
        return {}

    cleaned_html = raw_html.replace("<br>", "||BR||").replace("<br/>", "||BR||")
    soup = BeautifulSoup(cleaned_html, "html.parser")
    result = {}

    gid_str = str(target_game_id).strip()

    # 1. 定位起點：優先尋找 <a id="期數"> 或 <a name="期數">
    anchor = soup.find("a", attrs={"id": gid_str}) or soup.find("a", attrs={"name": gid_str})

    # 備案：新版公告若無錨點，尋找包含「期數」與目標期別的標題標籤
    if not anchor:
        for tag in soup.find_all(["h1", "h2", "h3", "h4", "div", "p", "span"]):
            txt = tag.get_text(strip=True)
            if "期數" in txt and gid_str in txt and len(txt) < 50:
                anchor = tag
                break

    target_tables = []
    if anchor:
        curr = anchor
        while True:
            curr = curr.find_next()
            if not curr:
                break

            if curr.name == "table":
                target_tables.append(curr)

            # 停止條件：遇到下一款遊戲的錨點或期數標題
            stop_parsing = False
            if curr.name == "a" and (curr.get("id") or curr.get("name")):
                aid = str(curr.get("id") or curr.get("name")).strip()
                if aid != gid_str and re.match(r"^\d{3,4}$", aid):
                    stop_parsing = True
            elif curr.name in ["h1", "h2", "h3", "h4"]:
                txt = curr.get_text(strip=True)
                if "期數" in txt and len(txt) < 50:
                    m = re.search(r"\d{3,4}", txt)
                    if m and m.group() != gid_str:
                        stop_parsing = True

            if stop_parsing:
                break
    else:
        # 單一遊戲公告備案：抓取全部表格
        target_tables = soup.find_all("table")

    if not target_tables:
        return {}

    def extract_items(cell):
        ul = cell.find("ul")
        if ul:
            return [li.get_text(strip=True) for li in ul.find_all("li")]
        txt = cell.get_text("|", strip=True)
        return [t.strip() for t in txt.split("|") if t.strip()]

    # 2. 解析表格
    for table in target_tables:
        is_summary_table = "summy" in str(table.get("class", []))
        for row in table.find_all("tr"):
            cols = row.find_all(["td", "th"])
            if len(cols) < 2:
                continue

            if not is_summary_table:
                pairs = [(cols[0], cols[1]), (cols[2], cols[3])] if len(cols) >= 4 else [(cols[0], cols[1])]
                for col_prize, col_count in pairs:
                    prizes = extract_items(col_prize)
                    counts = extract_items(col_count)
                    for p, c in zip(prizes, counts):
                        p_clean = p.replace(":", "").strip()
                        c_clean = c.replace(",", "").strip()
                        if not p_clean or not c_clean:
                            continue
                        if any(skip in p_clean for skip in ("獎項", "金額")) or any(
                            skip in c_clean for skip in ("張數", "中獎")
                        ):
                            continue

                        is_valid = (
                            "NT" in p_clean
                            or "$" in p_clean
                            or "元" in p_clean
                            or re.search(r"[頭壹貳參肆伍陸柒捌玖\d]+獎", p_clean)
                        )
                        if is_valid:
                            result[p_clean] = c_clean
            else:
                key = cols[0].get_text(strip=True)
                val = cols[1].get_text(strip=True).replace(",", "")
                if "發行" in key or "中獎" in key:
                    result[key] = val

    return result


# ==============================================================================
# 🚀 資料抓取主邏輯
# ==============================================================================
def fetch_all_scratchcards_list(session):
    """分頁抓取台灣彩券 /Instant/Result 全部刮刮樂清單。"""
    all_items = []
    seen_vols = set()
    page_num = 1
    page_size = 200

    while True:
        params = {
            "ScratchName": "",
            "Start_ListingDate": "",
            "End_ListingDate": "",
            "PageNum": page_num,
            "PageSize": page_size,
            "Type": 1,
        }
        data = fetch_json_with_retry(session, INSTANT_RESULT_API, params=params)
        if not data:
            break

        content = data.get("content") or {}
        total_size = int(content.get("totalSize") or 0)
        batch = content.get("resultList") or []
        if not batch:
            break

        for item in batch:
            gvol = str(item.get("gameVol") or "").strip()
            if gvol and gvol not in seen_vols:
                seen_vols.add(gvol)
                all_items.append(item)

        if len(all_items) >= total_size or len(batch) < page_size:
            break
        page_num += 1

    # 依照官網預設排序：發行日新到舊，同日則期別大到小
    all_items.sort(
        key=lambda x: (str(x.get("listingDate") or ""), int(x.get("gameVol") or 0)),
        reverse=True,
    )
    return all_items


def fetch_news_html_map(session, news_ids):
    """並行抓取去重後的全部公告 HTML（快取以 newsId 為鍵）。"""
    unique_ids = sorted({nid for nid in news_ids if nid})
    html_map = {}

    def _fetch_one(nid):
        data = fetch_json_with_retry(session, f"{NEWS_DETAIL_API}/{nid}")
        if not data:
            return nid, ""
        content = data.get("content")
        if isinstance(content, str):
            return nid, content
        if isinstance(content, dict):
            return nid, content.get("content") or ""
        return nid, ""

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(_fetch_one, nid) for nid in unique_ids]
        for fut in as_completed(futures):
            nid, raw_html = fut.result()
            html_map[nid] = raw_html

    return html_map


def scrape_all_scratchcards():
    """抓取所有刮刮樂銷售資訊並合併獎金結構，回傳 DataFrame。"""
    session = create_http_session()
    print("🌐 連線台灣彩券官方 API 取得刮刮樂清單...")
    items = fetch_all_scratchcards_list(session)
    print(f"   - 共取得 {len(items)} 款刮刮樂")

    if not items:
        return pd.DataFrame()

    unique_news = {it.get("newsId") for it in items if it.get("newsId")}
    print(f"📰 並行抓取 {len(unique_news)} 篇獎金結構公告...")
    news_html_map = fetch_news_html_map(session, unique_news)

    rows = []
    parsed_prize_ok = 0

    for it in items:
        game_vol = str(it.get("gameVol") or "").strip()
        news_id = str(it.get("newsId") or "").strip()
        link = f"{NEWS_WEB_BASE}/{news_id}#{game_vol}" if news_id else ""

        total_prize = it.get("total_prize")
        remain_prize = it.get("remain_prize")
        sales_percent = it.get("sales_percent")

        row = {
            "編號": game_vol,
            "名稱": str(it.get("scratchName") or "未命名").strip(),
            "售價": str(it.get("money")) if it.get("money") is not None else "-",
            "最高獎金": format_currency(it.get("firstPrize")),
            "發行日": iso_to_roc_date(it.get("listingDate")),
            "下市日": iso_to_roc_date(it.get("downDate")),
            "兌獎截止日": iso_to_roc_date(it.get("exchangeLastDate")),
            "銷售率": str(sales_percent) if sales_percent else "-",
            "頭獎張數": str(total_prize) if total_prize is not None else "-",
            "頭獎未兌領": str(remain_prize) if remain_prize is not None else "-",
            "獎金結構連結": link,
        }

        prize_dict = parse_prize_html(news_html_map.get(news_id, ""), game_vol)
        if prize_dict:
            parsed_prize_ok += 1
            row.update(prize_dict)

        # 若公告中缺少發行張數，以 API 的 issuedCount 補齊
        if "發行張數" not in row and it.get("issuedCount") is not None:
            row["發行張數"] = str(it.get("issuedCount"))

        rows.append(row)

    print(f"   - 獎金結構解析完成：{parsed_prize_ok}/{len(items)} 款")
    return pd.DataFrame(rows)


def build_sorted_dataframe(df):
    """依照 固定欄位 -> 統計欄位 -> 獎金(大到小) -> 連結欄位 排列。"""
    df = df.fillna("")
    all_cols = df.columns.tolist()
    dynamic_cols = [c for c in all_cols if c not in FIXED_COLS and c not in LINK_COL]

    stats_cols = [c for c in dynamic_cols if ("發行" in c or "中獎" in c)]
    money_cols = [c for c in dynamic_cols if c not in stats_cols]

    def sort_stats(col_name):
        if "發行" in col_name:
            return 0
        if "中獎" in col_name:
            return 1
        return 2

    stats_cols.sort(key=sort_stats)
    money_cols.sort(key=money_sorter, reverse=True)

    final_cols = FIXED_COLS + stats_cols + money_cols + LINK_COL
    return df.reindex(columns=final_cols, fill_value="").astype(str), money_cols


# ==============================================================================
# 💾 寫入 Google Sheets & 模組執行入口
# ==============================================================================
def save_to_google_sheet(df):
    if df.empty:
        raise RuntimeError("刮刮樂抓取結果為空，中止寫入以避免清空試算表")

    df_final, money_cols = build_sorted_dataframe(df)

    print("💾 正在寫入 Google Sheet...")
    gc = get_gspread_client()
    sh = open_or_create_spreadsheet(gc, SPREADSHEET_NAME)
    ws = get_or_create_worksheet(sh, SHEET_TAB_NAME, rows=max(len(df_final) + 50, 200), cols=len(df_final.columns))

    values = [df_final.columns.values.tolist()] + df_final.values.tolist()
    update_worksheet_safe(ws, values)

    print(f"🎉 成功寫入 {len(df_final)} 筆刮刮樂資料（含 {len(money_cols)} 個獎金欄位）！")
    print(f"📎 試算表連結: {sh.url}")


def run(dry_run=False):
    print("\n" + "=" * 60)
    print("🎫 [任務 2/3] 台灣彩券刮刮樂銷售資訊與獎金結構")
    print("=" * 60)

    df_result = scrape_all_scratchcards()
    if df_result.empty:
        raise RuntimeError("刮刮樂清單 API 未回傳任何資料")

    df_final, money_cols = build_sorted_dataframe(df_result)

    if dry_run or not has_credentials():
        reason = "指定 --dry-run" if dry_run else "未偵測到 GCP_SA_KEY 或 key.json"
        print(f"\n🧪 [測試模式] {reason}，不寫入 Google Sheets")
        print(f"   ✅ 共 {len(df_final)} 款刮刮樂 | {len(df_final.columns)} 欄 (含 {len(money_cols)} 個獎金欄位)")
        sample = df_final.iloc[0]
        print(
            f"   📌 最新一款：{sample['編號']} {sample['名稱']} | 售價 {sample['售價']} | "
            f"最高獎金 {sample['最高獎金']} | 發行日 {sample['發行日']} | 中獎率 {sample.get('本期整體中獎率', '-')}"
        )
        return

    save_to_google_sheet(df_result)
    print("✅ [刮刮樂銷售資訊] 任務完成！")
