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

【關鍵讀取節點（Cloud Logging 搜尋 `[NODE][SCRATCH]` 即可追蹤）】
  - S1_LIST_API    : 抓取 /Instant/Result 全部刮刮樂清單（最新銷售率、未兌領張數、新發行遊戲）
  - S2_SHEET_CACHE : 讀取既有試算表快取已解析過的歷史獎金結構（已發行遊戲獎金結構固定不變）
  - S3_NEWS_API    : 僅針對「新上市或缺少獎金結構」的公告呼叫 /News/Detail（平時可省去 ~71 次請求）
  - S4_SHEET_WRITE : 比對內容有異動才寫入 Google Sheet；完全相同則略過

【資料來源 API】
  1. 刮刮樂清單：https://api.taiwanlottery.com/TLCAPIWeB/Instant/Result
     參數：ScratchName=&Start_ListingDate=&End_ListingDate=&PageNum=1&PageSize=200&Type=1
  2. 新聞公告 HTML：https://api.taiwanlottery.com/TLCAPIWeB/News/Detail/{newsId}

【維護備註 — 若日後失效怎麼查？】
  1. 在 GCP Cloud Logging 搜尋 `[NODE][SCRATCH]`，看停在哪個節點 (S1~S4)：
     - 停在 S1：到 https://www.taiwanlottery.com/instant/sale 開 F12 Network 查 `/Instant/Result`
     - 停在 S3：打開該款刮刮樂的「獎金結構連結」，檢查公告 HTML 錨點或表格結構，調整 `parse_prize_html()`
  2. 本地單獨測試：`python main.py --task scratch --dry-run`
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
    log_checkpoint,
    open_or_create_spreadsheet,
    read_worksheet_as_df,
    update_worksheet_safe,
)

# ==============================================================================
# ⚙️ 設定區
# ==============================================================================
MODULE_TAG = "SCRATCH"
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
    """僅擷取第一段金額數字排序，避免複合獎項如 'NT$50,000+12個必勝客大比薩' 被誤算成 5000012。"""
    m = re.search(r"[\d,]+", str(money_str))
    if not m:
        return -1
    try:
        return int(m.group(0).replace(",", ""))
    except Exception:
        return -1


def parse_prize_html(raw_html, target_game_id):
    """從新聞公告 HTML 定位 target_game_id，解析該款刮刮樂的獎金結構與統計資訊。"""
    if not raw_html:
        return {}

    cleaned_html = raw_html.replace("<br>", "||BR||").replace("<br/>", "||BR||")
    soup = BeautifulSoup(cleaned_html, "html.parser")
    result = {}

    gid_str = str(target_game_id).strip()

    anchor = soup.find("a", attrs={"id": gid_str}) or soup.find("a", attrs={"name": gid_str})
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
        target_tables = soup.find_all("table")

    if not target_tables:
        return {}

    def extract_items(cell):
        ul = cell.find("ul")
        if ul:
            return [li.get_text(strip=True) for li in ul.find_all("li")]
        txt = cell.get_text("|", strip=True)
        return [t.strip() for t in txt.split("|") if t.strip()]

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
# 🚀 資料抓取主邏輯（支援沿用試算表既有獎金快取省算力）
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

    all_items.sort(
        key=lambda x: (str(x.get("listingDate") or ""), int(x.get("gameVol") or 0)),
        reverse=True,
    )
    log_checkpoint(MODULE_TAG, "S1_LIST_API", "刮刮樂清單 API 讀取完成", f"共 {len(all_items)} 款")
    return all_items


def extract_cached_prizes(existing_df):
    """從既有的 Google Sheet DataFrame 中提取各期別已解析好的獎金與統計欄位快取。"""
    cache = {}
    if existing_df is None or existing_df.empty or "編號" not in existing_df.columns:
        return cache

    skip_cols = set(FIXED_COLS) | set(LINK_COL)
    dyn_cols = [c for c in existing_df.columns if c not in skip_cols]

    for row in existing_df.to_dict(orient="records"):
        gid = str(row.get("編號") or "").strip()
        if not gid:
            continue
        prizes = {c: str(row[c]).strip() for c in dyn_cols if str(row.get(c, "")).strip() != ""}
        # 至少要有 3 個獎金／統計欄位才視為有效快取
        if len(prizes) >= 3:
            cache[gid] = prizes
    return cache


def fetch_news_html_map(session, news_ids):
    """並行抓取去重後的公告 HTML。"""
    unique_ids = sorted({nid for nid in news_ids if nid})
    if not unique_ids:
        return {}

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


def scrape_all_scratchcards(prize_cache=None):
    """抓取所有刮刮樂銷售資訊，優先沿用 prize_cache，只針對新遊戲呼叫 News/Detail API。"""
    if prize_cache is None:
        prize_cache = {}

    session = create_http_session()
    items = fetch_all_scratchcards_list(session)
    if not items:
        return pd.DataFrame()

    # 只針對不在快取中的新上市（或先前缺少獎金的）遊戲抓公告 HTML
    missing_news_ids = {
        str(it.get("newsId") or "").strip()
        for it in items
        if str(it.get("gameVol") or "").strip() not in prize_cache and it.get("newsId")
    }
    news_html_map = fetch_news_html_map(session, missing_news_ids)

    rows = []
    cache_hits = 0
    freshly_parsed = 0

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

        if game_vol in prize_cache:
            row.update(prize_cache[game_vol])
            cache_hits += 1
        else:
            prize_dict = parse_prize_html(news_html_map.get(news_id, ""), game_vol)
            if prize_dict:
                row.update(prize_dict)
                freshly_parsed += 1

        if "發行張數" not in row and it.get("issuedCount") is not None:
            row["發行張數"] = str(it.get("issuedCount"))

        rows.append(row)

    log_checkpoint(
        MODULE_TAG,
        "S3_NEWS_API",
        "獎金結構合併完成",
        f"沿用快取={cache_hits} 款, 新抓公告={len(missing_news_ids)} 篇 (解析 {freshly_parsed} 款)",
    )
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
def run(dry_run=False):
    print("\n" + "=" * 60)
    print("🎫 [任務 2/3] 台灣彩券刮刮樂銷售資訊與獎金結構")
    print("=" * 60)

    if dry_run or not has_credentials():
        reason = "指定 --dry-run" if dry_run else "未偵測到憑證"
        print(f"🧪 [測試模式] {reason}，全量測試不寫入 Google Sheets")
        df_result = scrape_all_scratchcards(prize_cache={})
        if df_result.empty:
            raise RuntimeError("刮刮樂清單 API 未回傳任何資料")
        df_final, money_cols = build_sorted_dataframe(df_result)
        sample = df_final.iloc[0]
        print(
            f"   ✅ 共 {len(df_final)} 款刮刮樂 | {len(df_final.columns)} 欄 (含 {len(money_cols)} 個獎金欄位) | "
            f"最新：{sample['編號']} {sample['名稱']} ({sample['發行日']})"
        )
        return

    gc = get_gspread_client()
    sh = open_or_create_spreadsheet(gc, SPREADSHEET_NAME)
    ws = get_or_create_worksheet(sh, SHEET_TAB_NAME, rows=250, cols=70)

    existing_df, prev_row_count = read_worksheet_as_df(ws)
    prize_cache = extract_cached_prizes(existing_df)
    log_checkpoint(
        MODULE_TAG,
        "S2_SHEET_CACHE",
        "試算表既有獎金快取讀取完成",
        f"既有列數={len(existing_df)}, 有效獎金快取={len(prize_cache)} 款",
    )

    df_result = scrape_all_scratchcards(prize_cache=prize_cache)
    if df_result.empty:
        raise RuntimeError("刮刮樂清單 API 未回傳任何資料，中止寫入以避免清空試算表")

    df_final, money_cols = build_sorted_dataframe(df_result)

    # 比對是否與試算表既有內容完全一致（欄位 + 數值），無異動時直接略過寫入
    if not existing_df.empty and list(existing_df.columns) == list(df_final.columns):
        old_aligned = existing_df.fillna("").astype(str).reset_index(drop=True)
        new_aligned = df_final.fillna("").astype(str).reset_index(drop=True)
        if old_aligned.equals(new_aligned):
            log_checkpoint(MODULE_TAG, "S4_SHEET_WRITE", "資料與試算表完全一致 → 略過寫入", f"共 {len(df_final)} 款")
            print(f"📎 試算表連結: {sh.url}")
            print("✅ [刮刮樂銷售資訊] 任務完成！")
            return

    values = [df_final.columns.values.tolist()] + df_final.values.tolist()
    update_worksheet_safe(ws, values, prev_row_count=prev_row_count)

    log_checkpoint(
        MODULE_TAG,
        "S4_SHEET_WRITE",
        "試算表更新完成",
        f"寫入 {len(df_final)} 款 (含 {len(money_cols)} 個獎金欄位)",
    )
    print(f"📎 試算表連結: {sh.url}")
    print("✅ [刮刮樂銷售資訊] 任務完成！")
