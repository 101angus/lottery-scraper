import os
import sys
import io
import json
import time
import requests
import urllib3
import pandas as pd
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
import pytz
import gspread
from google.oauth2 import service_account

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ==============================================================================
# ⚙️ 設定區
# ==============================================================================
tz = pytz.timezone("Asia/Taipei")

SPREADSHEET_NAME = "台灣彩券歷史數據_爬蟲結果"
API_BASE = "https://api.taiwanlottery.com/TLCAPIWeB/Lottery"

GAME_CONFIG = {
    "威力彩": {"endpoint": "SuperLotto638Result", "key": "superLotto638Res", "type": "lotto"},
    "大樂透": {"endpoint": "Lotto649Result", "key": "lotto649Res", "type": "lotto"},
    "今彩539": {"endpoint": "Daily539Result", "key": "daily539Res", "type": "539"},
    "3星彩": {"endpoint": "3DResult", "key": "lotto3DRes", "type": "digit"},
    "4星彩": {"endpoint": "4DResult", "key": "lotto4DRes", "type": "digit"},
}

MONTHS_TO_FETCH = 24
REQUEST_TIMEOUT = 15
MAX_RETRIES = 3

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Referer": "https://www.taiwanlottery.com/",
    "Accept": "application/json, text/plain, */*",
}


# ==============================================================================
# 🌐 HTTP 請求工具 (含重試與 SSL 憑證相容處理)
# ==============================================================================
def create_http_session():
    session = requests.Session()
    session.headers.update(DEFAULT_HEADERS)
    return session


def fetch_json_with_retry(session, url, timeout=REQUEST_TIMEOUT):
    """發送 GET 請求並解析 JSON，包含指數退避重試與 TWCA SSL 憑證備援。"""
    last_err = None
    verify_ssl = True

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.get(url, timeout=timeout, verify=verify_ssl)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code in (429, 500, 502, 503, 504):
                last_err = f"HTTP {resp.status_code}"
                time.sleep(attempt * 1.5)
                continue
            print(f"⚠️ API 回傳異常 HTTP {resp.status_code}: {url}")
            return None
        except requests.exceptions.SSLError as e:
            last_err = e
            if verify_ssl:
                print(f"⚠️ SSL 憑證驗證失敗，改用相容模式重試: {url}")
                verify_ssl = False
                continue
            time.sleep(attempt * 1.5)
        except Exception as e:
            last_err = e
            time.sleep(attempt * 1.5)

    print(f"⚠️ API 請求失敗 (已重試 {MAX_RETRIES} 次): {url} | 錯誤: {last_err}")
    return None


# ==============================================================================
# 🔑 憑證讀取 (優先讀 GitHub Secrets 環境變數，次讀同目錄 key.json)
# ==============================================================================
def get_credentials():
    scopes = [
        'https://www.googleapis.com/auth/spreadsheets',
        'https://www.googleapis.com/auth/drive',
    ]

    json_str = os.environ.get('GCP_SA_KEY')
    if json_str:
        key_dict = json.loads(json_str)
        return service_account.Credentials.from_service_account_info(key_dict, scopes=scopes)

    local_key = os.path.join(os.path.dirname(os.path.abspath(__file__)), "key.json")
    if os.path.exists(local_key):
        return service_account.Credentials.from_service_account_file(local_key, scopes=scopes)

    raise ValueError("⚠️ 找不到環境變數 GCP_SA_KEY 或本機 key.json，請檢查設定")


def has_credentials():
    if os.environ.get('GCP_SA_KEY'):
        return True
    local_key = os.path.join(os.path.dirname(os.path.abspath(__file__)), "key.json")
    return os.path.exists(local_key)


# ==============================================================================
# 🛠️ 核心邏輯
# ==============================================================================
def get_latest_periods_fast():
    creds = get_credentials()
    gc = gspread.authorize(creds)

    latest_db = {}
    try:
        try:
            sh = gc.open(SPREADSHEET_NAME)
        except gspread.SpreadsheetNotFound:
            return {}

        for game_name in GAME_CONFIG.keys():
            try:
                ws = sh.worksheet(game_name)
                val = ws.acell('A2').value
                latest_db[game_name] = int(val.strip()) if val and val.strip().isdigit() else 0
            except Exception:
                latest_db[game_name] = 0
    except Exception as e:
        print(f"⚠️ 讀取舊資料時發生錯誤 (可能為首次執行): {e}")
        return {}
    return latest_db


def get_month_list(num_months):
    months = []
    current = datetime.now(tz)
    for _ in range(num_months):
        months.append(current.strftime("%Y-%m"))
        first = current.replace(day=1)
        current = first - timedelta(days=1)
    return months


def parse_game_data(item, game_type):
    try:
        period = int(item.get('period') or 0)
        if period <= 0:
            return None, 0

        date_str = (item.get('lotteryDate') or '').split('T')[0]
        sell_amt = f"{int(item.get('sellAmount') or 0):,}"

        jackpot_amt = "0"
        raw_total = item.get('totalAmount') or 0
        if raw_total > 0:
            jackpot_amt = f"{int(raw_total):,}"
        else:
            if isinstance(item.get('jackpotAssign'), dict):
                jackpot_amt = f"{int(item['jackpotAssign'].get('prize') or 0):,}"
            elif isinstance(item.get('super638JackpotAssign'), dict):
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
            raw_nums = item.get('drawNumberSize') or []
            if len(raw_nums) >= 2:
                main_nums_list = raw_nums[:-1]
                special_num_val = str(raw_nums[-1]).zfill(2)

        elif game_type == "539":
            raw_nums = item.get('drawNumberSize') or []
            if raw_nums:
                main_nums_list = raw_nums

        elif game_type == "digit":
            raw_nums = item.get('drawNumberAppear') or item.get('drawNums') or []
            if raw_nums:
                main_nums_list = raw_nums

        if not main_nums_list:
            return None, 0

        for i, num in enumerate(main_nums_list):
            val = str(num).zfill(2) if game_type in ["lotto", "539"] else str(num)
            row[f"號碼{i+1}"] = val

        if special_num_val:
            row["特別號/第二區"] = special_num_val

        return row, period
    except Exception as e:
        print(f"⚠️ 解析開獎資料失敗: {e}")
        return None, 0


def fetch_game_incremental(session, game_name, config, latest_period, months):
    """
    依月份由新到舊抓取單一遊戲資料。
    若已有歷史資料 (latest_period > 0)，遇到整個月都 <= latest_period 時即提前停止，
    避免一次打 120 個請求造成逾時或被限流。
    """
    new_items = []
    reached_existing = False

    for month in months:
        url = f"{API_BASE}/{config['endpoint']}?month={month}&pageNum=1&pageSize=60"
        data = fetch_json_with_retry(session, url)
        if not data:
            continue

        content = (data.get('content') or {}).get(config['key']) or []
        if not content:
            continue

        month_max_period = 0
        for item in content:
            parsed_row, pid = parse_game_data(item, config['type'])
            if pid > month_max_period:
                month_max_period = pid
            if parsed_row and pid > latest_period:
                new_items.append(parsed_row)

        if latest_period > 0 and month_max_period > 0 and month_max_period <= latest_period:
            if reached_existing:
                break
            reached_existing = True

    return game_name, new_items


def fetch_all_games(existing_db, num_months=MONTHS_TO_FETCH):
    months = get_month_list(num_months)
    session = create_http_session()
    final_results = {}

    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = [
            executor.submit(
                fetch_game_incremental,
                session,
                name,
                config,
                existing_db.get(name, 0),
                months,
            )
            for name, config in GAME_CONFIG.items()
        ]

        for fut in as_completed(futures):
            game_name, rows = fut.result()
            if rows:
                df = pd.DataFrame(rows)
                df["_period_num"] = pd.to_numeric(df["期別"], errors="coerce")
                df = df.sort_values("_period_num", ascending=False).drop_duplicates(subset=["期別"], keep="first")
                df = df.drop(columns=["_period_num"]).reset_index(drop=True)
                final_results[game_name] = df

    return final_results


# ==============================================================================
# 🕸️ 抓取頭獎預估值 (行銷數字 API + 實際累積備援)
# ==============================================================================
def fetch_homepage_estimates():
    print("🕸️ 正在抓取官網【頭獎上看】行銷數字...")
    estimates = {}
    session = create_http_session()

    # 1. 行銷預估值 API (5118 = 大樂透, 5134 = 威力彩)
    data = fetch_json_with_retry(session, f"{API_BASE}/uptoPrize")
    if data:
        items = (data.get('content') or {}).get('uptoPrizeList') or []
        for item in items:
            code = str(item.get('gameCode'))
            prize_str = str(item.get('prize', '0'))
            try:
                val = round(float(prize_str) * 100000000)
                val_str = str(val)
            except Exception:
                val_str = "0"

            if code == "5134" and val_str != "0":
                estimates["威力彩"] = val_str
                print(f"   -> [API-上看] 威力彩: {prize_str} 億 ({val_str})")
            elif code == "5118" and val_str != "0":
                estimates["大樂透"] = val_str
                print(f"   -> [API-上看] 大樂透: {prize_str} 億 ({val_str})")

    # 2. 備援機制: Jackpot API (實際累積值)
    if "威力彩" not in estimates or "大樂透" not in estimates:
        print("   -> 部分資料缺失，啟動 [API-實際累積] 備援模式...")
        jdata = fetch_json_with_retry(session, f"{API_BASE}/Jackpot")
        if jdata:
            jlist = (jdata.get('content') or {}).get('jackpotList') or []
            for item in jlist:
                code = str(item.get('gameCode'))
                try:
                    amt = str(int(item.get('jackpot') or 0))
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
# 💾 寫入 Google Sheets (自動擴充列數、保留前導零、相容 gspread 5/6)
# ==============================================================================
def read_worksheet_as_df(ws):
    all_vals = ws.get_all_values()
    if not all_vals or len(all_vals) < 2:
        return pd.DataFrame(), len(all_vals)

    headers = [h.strip() for h in all_vals[0]]
    num_cols = len(headers)
    rows = []
    for raw_row in all_vals[1:]:
        padded = raw_row + [""] * (num_cols - len(raw_row))
        rows.append(padded[:num_cols])

    df = pd.DataFrame(rows, columns=headers)
    if "期別" in df.columns:
        df = df[df["期別"].astype(str).str.strip() != ""].copy()
    return df, len(all_vals)


def update_worksheet_safe(ws, values, prev_row_count):
    needed_rows = max(len(values), 100)
    needed_cols = max(len(values[0]) if values else 1, 12)
    if ws.row_count < needed_rows or ws.col_count < needed_cols:
        ws.resize(rows=max(ws.row_count, needed_rows), cols=max(ws.col_count, needed_cols))

    try:
        ws.update(range_name='A1', values=values, value_input_option='USER_ENTERED')
    except TypeError:
        ws.update('A1', values, value_input_option='USER_ENTERED')

    # 若新資料列數少於舊資料，只清除多出的尾端列，避免寫入失敗導致整表被清空
    if prev_row_count > len(values):
        end_col = gspread.utils.rowcol_to_a1(1, ws.col_count).rstrip("0123456789")
        ws.batch_clear([f"A{len(values) + 1}:{end_col}{prev_row_count}"])


def save_to_gsheet(new_data_map, estimates=None):
    if estimates is None:
        estimates = {}

    summary_report = []
    creds = get_credentials()
    gc = gspread.authorize(creds)

    try:
        sh = gc.open(SPREADSHEET_NAME)
    except gspread.SpreadsheetNotFound:
        print(f"⚠️ 找不到試算表，正在建立新檔案: {SPREADSHEET_NAME}")
        sh = gc.create(SPREADSHEET_NAME)
        try:
            sh.share("101angus@gmail.com", perm_type='user', role='writer')
        except Exception:
            pass

    for game_name in GAME_CONFIG.keys():
        new_df = new_data_map.get(game_name)

        try:
            try:
                ws = sh.worksheet(game_name)
                old_df, prev_row_count = read_worksheet_as_df(ws)
            except gspread.WorksheetNotFound:
                ws = sh.add_worksheet(game_name, rows=1000, cols=20)
                old_df, prev_row_count = pd.DataFrame(), 0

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

                # 確保「頭獎上看」欄位存在
                if "頭獎上看" not in final_df.columns:
                    final_df["頭獎上看"] = ""
                final_df["頭獎上看"] = final_df["頭獎上看"].fillna("")

                # 注入頭獎上看金額於最新一期 (第 1 列資料)
                if game_name in estimates:
                    final_df.loc[0, "頭獎上看"] = estimates[game_name]
                    summary_report.append(f"[{game_name}] 更新頭獎預估: {estimates[game_name]}")

            desired_order = [
                "期別", "開獎日期",
                "號碼1", "號碼2", "號碼3", "號碼4", "號碼5", "號碼6", "特別號/第二區",
                "銷售金額", "本期總獎金 (含累積)", "頭獎上看",
            ]
            final_cols = [c for c in desired_order if c in final_df.columns]
            final_cols += [c for c in final_df.columns if c not in final_cols]
            final_df = final_df.reindex(columns=final_cols).fillna("").astype(str)

            if not final_df.empty:
                values = [final_df.columns.values.tolist()] + final_df.values.tolist()
                update_worksheet_safe(ws, values, prev_row_count)

            if new_df is not None and not new_df.empty:
                summary_report.append(f"[{game_name}] 寫入 {len(new_df)} 筆新資料 (目前共 {len(final_df)} 筆)")

        except Exception as e:
            summary_report.append(f"[{game_name}] 處理失敗: {e}")

    print("-" * 30)
    for line in summary_report:
        print(line)
    print("-" * 30)
    print(f"📎 連結: {sh.url}")


# ==============================================================================
# 🚀 主程式執行
# ==============================================================================
def main():
    print(">>> 開始執行台灣彩券歷史數據爬蟲...")

    # 1. 抓取首頁頭獎預估值
    estimates = fetch_homepage_estimates()

    if has_credentials():
        # 2. 抓取歷史資料並寫入 Google Sheets
        latest_status = get_latest_periods_fast()
        print(f"📊 目前試算表最新期別: {latest_status}")
        new_res = fetch_all_games(latest_status)
        save_to_gsheet(new_res, estimates)
    else:
        print("\n[注意: 本地測試模式] 未偵測到 GCP_SA_KEY 或 key.json，僅測試 API 抓取不寫入 Google Sheets")
        test_res = fetch_all_games({}, num_months=2)
        print("\n📌 各遊戲最新開獎結果 (近 2 個月測試):")
        for name in GAME_CONFIG.keys():
            df = test_res.get(name)
            if df is not None and not df.empty:
                latest = df.iloc[0].to_dict()
                print(f"   - {name}: 共 {len(df)} 期 | 最新 {latest}")
            else:
                print(f"   - {name}: ⚠️ 無資料")
        print(f"\n💰 頭獎預估值 (將寫入第12欄): {json.dumps(estimates, ensure_ascii=False)}")

    print(">>> 執行完畢")


if __name__ == "__main__":
    if sys.platform.startswith('win'):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
    main()
