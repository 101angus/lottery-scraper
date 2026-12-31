"""
================================================================================
🎰 模組 1：台灣彩券開獎號碼 + 頭獎上看爬蟲 (scrapers/lottery_history.py)
================================================================================
【寫入目標】
  - Google Sheet 名稱：台灣彩券歷史數據_爬蟲結果
  - 分頁名稱：威力彩、大樂透、今彩539、3星彩、4星彩
  - 欄位順序：
      期別 | 開獎日期 | 號碼1..號碼6 | (特別號/第二區) | 銷售金額 | 本期總獎金 (含累積) | 頭獎上看
  - 下游相依：sportslive 看板網站 (bingo / getmoney / goodluck) 的 app.js
    會讀取第 1 列資料 (row[0]) 顯示最新開獎號碼，並讀取第 12 欄 (index 11)
    的「頭獎上看」顯示於上方 Navbar，**請勿隨意更動欄位順序或分頁名稱**。

【資料來源 API】
  - 歷史開獎：https://api.taiwanlottery.com/TLCAPIWeB/Lottery/{endpoint}?month=YYYY-MM&pageNum=1&pageSize=60
      * 威力彩 : SuperLotto638Result  (content.superLotto638Res)
      * 大樂透 : Lotto649Result       (content.lotto649Res)
      * 今彩539: Daily539Result       (content.daily539Res)
      * 3星彩  : 3DResult             (content.lotto3DRes)
      * 4星彩  : 4DResult             (content.lotto4DRes)
  - 頭獎上看：https://api.taiwanlottery.com/TLCAPIWeB/Lottery/uptoPrize
      * content.uptoPrizeList -> gameCode 5118=大樂透, 5134=威力彩, prize 單位為「億」
  - 頭獎備援：https://api.taiwanlottery.com/TLCAPIWeB/Lottery/Jackpot
      * content.jackpotList -> jackpot 為整數元

【維護備註 — 若日後失效怎麼查？】
  1. 單獨本地測試：執行 `python main.py --task lottery --dry-run`
  2. 若 API 回傳 404 或欄位變動：
     打開瀏覽器 F12 → Network → 前往 https://www.taiwanlottery.com/lotto/lotto_lastest_result
     檢查 `TLCAPIWeB/Lottery/` 請求的新端點名稱與回傳 JSON key，更新下方 GAME_CONFIG 即可。
  3. 若頭獎上看沒更新：檢查 `uptoPrize` 與 `Jackpot` 的 `gameCode` (5118/5134) 或欄位名稱。
================================================================================
"""

import json
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
import pandas as pd

from scrapers.common import (
    create_http_session,
    fetch_json_with_retry,
    get_gspread_client,
    get_or_create_worksheet,
    get_tw_now,
    has_credentials,
    open_or_create_spreadsheet,
    read_worksheet_as_df,
    update_worksheet_safe,
)

# ==============================================================================
# ⚙️ 設定區
# ==============================================================================
SPREADSHEET_NAME = "台灣彩券歷史數據_爬蟲結果"
API_BASE = "https://api.taiwanlottery.com/TLCAPIWeB/Lottery"

GAME_CONFIG = {
    "威力彩": {"endpoint": "SuperLotto638Result", "key": "superLotto638Res", "type": "lotto"},
    "大樂透": {"endpoint": "Lotto649Result", "key": "lotto649Res", "type": "lotto"},
    "今彩539": {"endpoint": "Daily539Result", "key": "daily539Res", "type": "539"},
    "3星彩": {"endpoint": "3DResult", "key": "lotto3DRes", "type": "digit"},
    "4星彩": {"endpoint": "4DResult", "key": "lotto4DRes", "type": "digit"},
}

MONTHS_TO_FETCH = 24  # 首次建表時回溯月數；已有舊資料時會自動增量抓取提前停止

DESIRED_COLUMN_ORDER = [
    "期別",
    "開獎日期",
    "號碼1",
    "號碼2",
    "號碼3",
    "號碼4",
    "號碼5",
    "號碼6",
    "特別號/第二區",
    "銷售金額",
    "本期總獎金 (含累積)",
    "頭獎上看",
]


# ==============================================================================
# 🛠️ 資料抓取與解析
# ==============================================================================
def get_month_list(num_months):
    """產生由當月往回推算 num_months 個月的 YYYY-MM 清單。"""
    months = []
    current = get_tw_now()
    for _ in range(num_months):
        months.append(current.strftime("%Y-%m"))
        first = current.replace(day=1)
        current = first - timedelta(days=1)
    return months


def parse_game_data(item, game_type):
    """將單期開獎 JSON 物件整理成統一欄位字典，回傳 (row_dict, period_int)。"""
    try:
        period = int(item.get("period") or 0)
        if period <= 0:
            return None, 0

        date_str = (item.get("lotteryDate") or "").split("T")[0]
        sell_amt = f"{int(item.get('sellAmount') or 0):,}"

        jackpot_amt = "0"
        raw_total = item.get("totalAmount") or 0
        if raw_total > 0:
            jackpot_amt = f"{int(raw_total):,}"
        else:
            if isinstance(item.get("jackpotAssign"), dict):
                jackpot_amt = f"{int(item['jackpotAssign'].get('prize') or 0):,}"
            elif isinstance(item.get("super638JackpotAssign"), dict):
                jackpot_amt = f"{int(item['super638JackpotAssign'].get('prize') or 0):,}"

        row = {
            "期別": str(period),
            "開獎日期": date_str,
            "銷售金額": sell_amt,
            "本期總獎金 (含累積)": jackpot_amt,
        }

        main_nums_list = []
        special_num_val = ""

        if game_type == "lotto":
            # drawNumberSize 為由小到大排序：前 6 碼為主號，最後 1 碼為特別號/第二區
            raw_nums = item.get("drawNumberSize") or []
            if len(raw_nums) >= 2:
                main_nums_list = raw_nums[:-1]
                special_num_val = str(raw_nums[-1]).zfill(2)

        elif game_type == "539":
            raw_nums = item.get("drawNumberSize") or []
            if raw_nums:
                main_nums_list = raw_nums

        elif game_type == "digit":
            # 3星彩/4星彩以開出順序為準 (drawNumberAppear)
            raw_nums = item.get("drawNumberAppear") or item.get("drawNums") or []
            if raw_nums:
                main_nums_list = raw_nums

        if not main_nums_list:
            return None, 0

        for i, num in enumerate(main_nums_list):
            val = str(num).zfill(2) if game_type in ["lotto", "539"] else str(num)
            row[f"號碼{i + 1}"] = val

        if special_num_val:
            row["特別號/第二區"] = special_num_val

        return row, period
    except Exception as e:
        print(f"⚠️ 解析開獎資料失敗: {e}")
        return None, 0


def _fetch_game_incremental(session, game_name, config, latest_period, months):
    """
    由最新月份往回抓取單一遊戲。
    若 latest_period > 0，當連續兩個月（含 1 個月緩衝）都無新期別時提前停止。
    回傳: (game_name, new_items, success_count, failed_count)
    """
    new_items = []
    reached_existing = False
    success_count = 0
    failed_count = 0

    for month in months:
        url = f"{API_BASE}/{config['endpoint']}"
        params = {"month": month, "pageNum": 1, "pageSize": 60}
        data = fetch_json_with_retry(session, url, params=params)
        if not data:
            failed_count += 1
            continue

        success_count += 1
        content = (data.get("content") or {}).get(config["key"]) or []
        if not content:
            continue

        month_max_period = 0
        for item in content:
            parsed_row, pid = parse_game_data(item, config["type"])
            if pid > month_max_period:
                month_max_period = pid
            if parsed_row and pid > latest_period:
                new_items.append(parsed_row)

        if latest_period > 0 and month_max_period > 0 and month_max_period <= latest_period:
            if reached_existing:
                break
            reached_existing = True

    return game_name, new_items, success_count, failed_count


def fetch_all_games(existing_db, num_months=MONTHS_TO_FETCH):
    """並行抓取 5 種遊戲的新開獎資料，回傳 {game_name: DataFrame}。若 API 全部失敗則拋出例外。"""
    months = get_month_list(num_months)
    session = create_http_session()
    final_results = {}
    total_success = 0
    total_failed = 0

    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = [
            executor.submit(
                _fetch_game_incremental,
                session,
                name,
                config,
                existing_db.get(name, 0),
                months,
            )
            for name, config in GAME_CONFIG.items()
        ]

        for fut in as_completed(futures):
            game_name, rows, ok_cnt, fail_cnt = fut.result()
            total_success += ok_cnt
            total_failed += fail_cnt
            if rows:
                df = pd.DataFrame(rows)
                df["_period_num"] = pd.to_numeric(df["期別"], errors="coerce")
                df = df.sort_values("_period_num", ascending=False).drop_duplicates(subset=["期別"], keep="first")
                df = df.drop(columns=["_period_num"]).reset_index(drop=True)
                final_results[game_name] = df

    if total_success == 0 and total_failed > 0:
        raise RuntimeError(
            f"開獎號碼 API 全部請求失敗 ({total_failed} 次，可能遭目標伺服器回傳 403 拒絕海外/機房 IP)"
        )

    return final_results


def fetch_homepage_estimates():
    """抓取官網「頭獎上看」行銷預估值，缺失時以「實際累積 Jackpot」備援。"""
    print("🕸️ 正在抓取官網【頭獎上看】行銷數字...")
    estimates = {}
    session = create_http_session()

    # 1. 行銷預估值 (5118=大樂透, 5134=威力彩)
    data = fetch_json_with_retry(session, f"{API_BASE}/uptoPrize")
    if data:
        items = (data.get("content") or {}).get("uptoPrizeList") or []
        for item in items:
            code = str(item.get("gameCode"))
            prize_str = str(item.get("prize", "0"))
            try:
                val_str = str(round(float(prize_str) * 100000000))
            except Exception:
                val_str = "0"

            if code == "5134" and val_str != "0":
                estimates["威力彩"] = val_str
                print(f"   -> [API-上看] 威力彩: {prize_str} 億 ({val_str})")
            elif code == "5118" and val_str != "0":
                estimates["大樂透"] = val_str
                print(f"   -> [API-上看] 大樂透: {prize_str} 億 ({val_str})")

    # 2. 實際累積備援
    if "威力彩" not in estimates or "大樂透" not in estimates:
        print("   -> 部分資料缺失，啟動 [API-實際累積] 備援模式...")
        jdata = fetch_json_with_retry(session, f"{API_BASE}/Jackpot")
        if jdata:
            jlist = (jdata.get("content") or {}).get("jackpotList") or []
            for item in jlist:
                code = str(item.get("gameCode"))
                try:
                    amt = str(int(item.get("jackpot") or 0))
                except Exception:
                    amt = "0"

                if code == "5134" and "威力彩" not in estimates and amt != "0":
                    estimates["威力彩"] = amt
                    print(f"   -> [API-備援] 威力彩: {amt}")
                elif code == "5118" and "大樂透" not in estimates and amt != "0":
                    estimates["大樂透"] = amt
                    print(f"   -> [API-備援] 大樂透: {amt}")

    return estimates


# ==============================================================================
# 💾 Google Sheets 讀取與寫入
# ==============================================================================
def get_latest_periods(sh):
    """快速讀取各遊戲工作表 A2 儲存格作為目前最新期別。"""
    latest_db = {}
    for game_name in GAME_CONFIG.keys():
        try:
            ws = sh.worksheet(game_name)
            val = ws.acell("A2").value
            latest_db[game_name] = int(val.strip()) if val and val.strip().isdigit() else 0
        except Exception:
            latest_db[game_name] = 0
    return latest_db


def save_to_gsheet(sh, new_data_map, estimates):
    """將新開獎資料與頭獎上看合併寫入 Google Sheet。"""
    summary_report = []

    for game_name in GAME_CONFIG.keys():
        new_df = new_data_map.get(game_name)
        ws = get_or_create_worksheet(sh, game_name, rows=1000, cols=20)
        old_df, prev_row_count = read_worksheet_as_df(ws)
        if not old_df.empty and "期別" in old_df.columns:
            old_df = old_df[old_df["期別"].astype(str).str.strip() != ""].copy()

        if new_df is not None and not new_df.empty:
            final_df = pd.concat([new_df, old_df], ignore_index=True)
        else:
            final_df = old_df.copy()

        if not final_df.empty:
            if "期別" in final_df.columns:
                final_df["期別"] = final_df["期別"].astype(str).str.strip()
                final_df["_period_num"] = pd.to_numeric(final_df["期別"], errors="coerce")
                final_df = final_df.sort_values("_period_num", ascending=False)
                final_df = final_df.drop_duplicates(subset=["期別"], keep="first")
                final_df = final_df.drop(columns=["_period_num"]).reset_index(drop=True)

            if "頭獎上看" not in final_df.columns:
                final_df["頭獎上看"] = ""
            final_df["頭獎上看"] = final_df["頭獎上看"].fillna("")

            # 僅將頭獎上看寫入最新一期 (row[0])，符合看板前端 app.js 讀取邏輯
            if game_name in estimates:
                final_df.loc[0, "頭獎上看"] = estimates[game_name]
                summary_report.append(f"[{game_name}] 更新頭獎預估: {estimates[game_name]}")

        final_cols = [c for c in DESIRED_COLUMN_ORDER if c in final_df.columns]
        final_cols += [c for c in final_df.columns if c not in final_cols]
        final_df = final_df.reindex(columns=final_cols).fillna("").astype(str)

        if not final_df.empty:
            values = [final_df.columns.values.tolist()] + final_df.values.tolist()
            update_worksheet_safe(ws, values, prev_row_count=prev_row_count)

        if new_df is not None and not new_df.empty:
            summary_report.append(f"[{game_name}] 新增 {len(new_df)} 筆 (累計 {len(final_df)} 筆)")

    print("-" * 40)
    for line in summary_report:
        print(f"   {line}")
    print("-" * 40)
    print(f"📎 試算表連結: {sh.url}")


# ==============================================================================
# 🚀 模組執行入口
# ==============================================================================
def run(dry_run=False):
    print("\n" + "=" * 60)
    print("🎰 [任務 1/3] 台灣彩券開獎號碼與頭獎預估")
    print("=" * 60)

    estimates = fetch_homepage_estimates()

    if dry_run or not has_credentials():
        reason = "指定 --dry-run" if dry_run else "未偵測到 GCP_SA_KEY 或 key.json"
        print(f"\n🧪 [測試模式] {reason}，僅驗證近 2 個月 API 抓取不寫入 Google Sheets")
        test_res = fetch_all_games({}, num_months=2)
        for name in GAME_CONFIG.keys():
            df = test_res.get(name)
            if df is not None and not df.empty:
                latest = df.iloc[0].to_dict()
                print(f"   ✅ {name}: 近 2 月共 {len(df)} 期 | 最新 {latest['期別']} ({latest['開獎日期']})")
            else:
                raise RuntimeError(f"開獎 API 回傳空資料: {name}")
        print(f"   💰 頭獎預估值: {json.dumps(estimates, ensure_ascii=False)}")
        return

    gc = get_gspread_client()
    sh = open_or_create_spreadsheet(gc, SPREADSHEET_NAME)
    latest_status = get_latest_periods(sh)
    print(f"📊 目前試算表最新期別: {latest_status}")

    new_res = fetch_all_games(latest_status)
    save_to_gsheet(sh, new_res, estimates)
    print("✅ [開獎號碼] 任務完成！")
