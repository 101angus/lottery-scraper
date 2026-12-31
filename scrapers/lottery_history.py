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

【關鍵讀取節點（Cloud Logging 搜尋 `[NODE][LOTTERY]` 即可追蹤）】
  - L1_ESTIMATES   : 抓取官網頭獎上看 (uptoPrize / Jackpot)
  - L2_SHEET_READ  : 單次批次讀取 5 個分頁最新期別與既有頭獎上看 (values_batch_get)
  - L3_API_FETCH   : 增量抓取 5 種遊戲新開獎期別（達既有期別即提前停止）
  - L4_SHEET_WRITE : 僅針對「有新期別或頭獎異動」的分頁執行寫入，其餘直接略過省算力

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
  1. 在 GCP Cloud Logging 搜尋 `[NODE][LOTTERY]`，看停在哪個節點 (L1~L4)：
     - 停在 L1：檢查 `uptoPrize` / `Jackpot` 的 `gameCode` (5118/5134)
     - 停在 L2：檢查服務帳戶對 Google Sheet 權限或分頁名稱是否被改動
     - 停在 L3：到 https://www.taiwanlottery.com/lotto/lotto_lastest_result 開 F12 Network 查端點
     - 停在 L4：檢查 Google Sheet 寫入配額或欄位格式
  2. 本地單獨測試：`python main.py --task lottery --dry-run`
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
    log_checkpoint,
    open_or_create_spreadsheet,
    read_worksheet_as_df,
    update_worksheet_safe,
)

# ==============================================================================
# ⚙️ 設定區
# ==============================================================================
MODULE_TAG = "LOTTERY"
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
            raw_nums = item.get("drawNumberSize") or []
            if len(raw_nums) >= 2:
                main_nums_list = raw_nums[:-1]
                special_num_val = str(raw_nums[-1]).zfill(2)

        elif game_type == "539":
            raw_nums = item.get("drawNumberSize") or []
            if raw_nums:
                main_nums_list = raw_nums

        elif game_type == "digit":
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
    若 latest_period > 0，當該月所有期別都 <= latest_period（且確認非空）時即提前停止，
    將單遊戲月度請求壓縮到 1~2 次，大幅節省算力與 API 流量。
    """
    new_items = []
    success_count = 0
    failed_count = 0

    for idx, month in enumerate(months):
        url = f"{API_BASE}/{config['endpoint']}"
        params = {"month": month, "pageNum": 1, "pageSize": 60}
        data = fetch_json_with_retry(session, url, params=params)
        if not data:
            failed_count += 1
            continue

        success_count += 1
        content = (data.get("content") or {}).get(config["key"]) or []
        if not content:
            # 月初尚未開獎時當月可能為空，繼續檢查上個月
            continue

        month_max_period = 0
        month_min_period = 0
        for item in content:
            parsed_row, pid = parse_game_data(item, config["type"])
            if pid > 0:
                month_max_period = max(month_max_period, pid)
                month_min_period = pid if month_min_period == 0 else min(month_min_period, pid)
            if parsed_row and pid > latest_period:
                new_items.append(parsed_row)

        # 只要該月已涵蓋到 <= latest_period 的期別（代表所有新期別都已抓完），即可立即停止
        if latest_period > 0 and month_min_period > 0 and month_min_period <= latest_period:
            break

    return game_name, new_items, success_count, failed_count


def fetch_all_games(existing_db, num_months=MONTHS_TO_FETCH):
    """並行抓取 5 種遊戲的新開獎資料，回傳 {game_name: DataFrame}。若 API 全部失敗則拋出例外。"""
    months = get_month_list(num_months)
    session = create_http_session()
    final_results = {}
    total_success = 0
    total_failed = 0
    total_new_rows = 0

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
                total_new_rows += len(df)

    log_checkpoint(
        MODULE_TAG,
        "L3_API_FETCH",
        "增量開獎 API 抓取完成",
        f"API成功={total_success}, 失敗={total_failed}, 新開獎筆數={total_new_rows}",
    )

    if total_success == 0 and total_failed > 0:
        raise RuntimeError(
            f"開獎號碼 API 全部請求失敗 ({total_failed} 次，可能遭目標伺服器回傳 403 拒絕海外/機房 IP)"
        )

    return final_results


def fetch_homepage_estimates():
    """抓取官網「頭獎上看」行銷預估值，缺失時以「實際累積 Jackpot」備援。"""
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
            elif code == "5118" and val_str != "0":
                estimates["大樂透"] = val_str

    # 2. 實際累積備援
    if "威力彩" not in estimates or "大樂透" not in estimates:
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
                elif code == "5118" and "大樂透" not in estimates and amt != "0":
                    estimates["大樂透"] = amt

    log_checkpoint(MODULE_TAG, "L1_ESTIMATES", "官網頭獎預估讀取完成", json.dumps(estimates, ensure_ascii=False))
    return estimates


# ==============================================================================
# 💾 Google Sheets 批次讀取與差異寫入（省算力核心）
# ==============================================================================
def get_latest_sheet_snapshot(sh):
    """
    透過單次 values_batch_get 批次讀取 5 個遊戲的 A2:L2（期別與現有頭獎上看），
    將原本 5~10 次 API 呼叫縮減為 1 次。
    回傳: (latest_periods_dict, latest_jackpots_dict)
    """
    latest_periods = {name: 0 for name in GAME_CONFIG.keys()}
    latest_jackpots = {name: "" for name in GAME_CONFIG.keys()}

    existing_titles = {ws.title for ws in sh.worksheets()}
    target_games = [name for name in GAME_CONFIG.keys() if name in existing_titles]

    if target_games:
        ranges = [f"'{name}'!A2:L2" for name in target_games]
        try:
            resp = sh.values_batch_get(ranges)
            for name, vrange in zip(target_games, resp.get("valueRanges", [])):
                vals = vrange.get("values") or []
                if vals and vals[0]:
                    row0 = vals[0]
                    p_str = str(row0[0]).strip()
                    if p_str.isdigit():
                        latest_periods[name] = int(p_str)
                    if len(row0) >= 12:
                        latest_jackpots[name] = str(row0[11]).strip()
        except Exception as e:
            print(f"⚠️ 批次讀取最新期別失敗，改用逐表備援: {e}")
            for name in target_games:
                try:
                    ws = sh.worksheet(name)
                    row0 = ws.row_values(2)
                    if row0 and str(row0[0]).strip().isdigit():
                        latest_periods[name] = int(str(row0[0]).strip())
                    if len(row0) >= 12:
                        latest_jackpots[name] = str(row0[11]).strip()
                except Exception:
                    pass

    log_checkpoint(
        MODULE_TAG,
        "L2_SHEET_READ",
        "試算表最新期別批次讀取完成",
        f"periods={latest_periods}, jackpots={ {k: v for k, v in latest_jackpots.items() if v} }",
    )
    return latest_periods, latest_jackpots


def save_to_gsheet(sh, new_data_map, estimates, existing_jackpots):
    """僅更新有新開獎期別或頭獎金額變動的分頁，其餘分頁直接略過以節省時間與 API 配額。"""
    summary_report = []
    written_tabs = 0
    skipped_tabs = 0

    for game_name in GAME_CONFIG.keys():
        new_df = new_data_map.get(game_name)
        has_new_rows = new_df is not None and not new_df.empty
        new_est = estimates.get(game_name)
        jackpot_changed = bool(new_est and new_est != existing_jackpots.get(game_name, ""))

        if not has_new_rows and not jackpot_changed:
            skipped_tabs += 1
            summary_report.append(f"[{game_name}] 無新開獎且頭獎未變動 → 略過寫入")
            continue

        ws = get_or_create_worksheet(sh, game_name, rows=1000, cols=20)
        old_df, prev_row_count = read_worksheet_as_df(ws)
        if not old_df.empty and "期別" in old_df.columns:
            old_df = old_df[old_df["期別"].astype(str).str.strip() != ""].copy()

        if has_new_rows:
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

            if new_est:
                final_df.loc[0, "頭獎上看"] = new_est
                summary_report.append(f"[{game_name}] 更新頭獎預估: {new_est}")

        final_cols = [c for c in DESIRED_COLUMN_ORDER if c in final_df.columns]
        final_cols += [c for c in final_df.columns if c not in final_cols]
        final_df = final_df.reindex(columns=final_cols).fillna("").astype(str)

        if not final_df.empty:
            values = [final_df.columns.values.tolist()] + final_df.values.tolist()
            update_worksheet_safe(ws, values, prev_row_count=prev_row_count)
            written_tabs += 1

        if has_new_rows:
            summary_report.append(f"[{game_name}] 新增 {len(new_df)} 筆 (累計 {len(final_df)} 筆)")

    log_checkpoint(
        MODULE_TAG,
        "L4_SHEET_WRITE",
        "試算表同步完成",
        f"寫入分頁={written_tabs}, 略過未異動分頁={skipped_tabs}",
    )
    for line in summary_report:
        print(f"   {line}")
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
        reason = "指定 --dry-run" if dry_run else "未偵測到憑證"
        print(f"🧪 [測試模式] {reason}，僅驗證近 2 個月 API 抓取不寫入 Google Sheets")
        test_res = fetch_all_games({}, num_months=2)
        for name in GAME_CONFIG.keys():
            df = test_res.get(name)
            if df is not None and not df.empty:
                latest = df.iloc[0].to_dict()
                print(f"   ✅ {name}: 近 2 月共 {len(df)} 期 | 最新 {latest['期別']} ({latest['開獎日期']})")
            else:
                raise RuntimeError(f"開獎 API 回傳空資料: {name}")
        return

    gc = get_gspread_client()
    sh = open_or_create_spreadsheet(gc, SPREADSHEET_NAME)
    latest_periods, latest_jackpots = get_latest_sheet_snapshot(sh)

    new_res = fetch_all_games(latest_periods)
    save_to_gsheet(sh, new_res, estimates, latest_jackpots)
    print("✅ [開獎號碼] 任務完成！")
