"""
================================================================================
🔧 共用核心模組 (scrapers/common.py)
================================================================================
【用途】
  統一管理三個台灣彩券爬蟲共用的基礎設施，避免重複撰寫與維護不一致：
  1. HTTP Session、瀏覽器標頭、指數退避重試、TWCA SSL 憑證相容回退
  2. Google Service Account 憑證讀取（支援 GitHub Secrets 與本機 key.json）
  3. Google Sheets 安全開檔、自動建立、讀取、自動擴充列數/欄數、安全覆寫

【維護備註 — 日後排查重點】
  1. 憑證問題：
     - GitHub Actions：請到 Repo → Settings → Secrets and variables → Actions
       確認 `GCP_SA_KEY` 為完整 JSON 字串（開頭 `{` 結尾 `}`）。
     - 本機測試：可將服務帳戶金鑰檔命名為 `key.json` 放在專案根目錄，
       或直接不放金鑰執行 `python main.py --dry-run` 只測爬蟲不寫試算表。
     - 試算表權限：若報 `SpreadsheetNotFound` 或 `403`，請確認該 Google Sheet
       已「共用」給服務帳戶的 `client_email`（權限需為「編輯者」）。
  2. 台彩 SSL 憑證問題：
     - 台灣彩券 API (`api.taiwanlottery.com`) 使用 TWCA 憑證，偶爾在 Linux
       Runner 上會因中繼憑證鏈不完整導致 `SSLError`。
     - `fetch_json_with_retry()` 與 `fetch_text_with_retry()` 已內建自動回退
       `verify=False` 的保護機制。
  3. Google Sheets 格數上限：
     - 預設新工作表僅 1000 列 × 26 欄；刮刮樂表超過 65 欄、投注站與 539 超過
       1000 列。`update_worksheet_safe()` 會在寫入前自動 `resize()`，並相容
       `gspread` 5.x 與 6.x 的 `ws.update()` 參數順序。
================================================================================
"""

import os
import json
import time
from datetime import datetime
import pytz
import requests
import urllib3
import pandas as pd
import gspread
import google.auth
from google.oauth2 import service_account

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ==============================================================================
# ⚙️ 共用常數
# ==============================================================================
TW_TZ = pytz.timezone("Asia/Taipei")
SHARING_EMAIL = "101angus@gmail.com"  # 自動新建試算表時預設分享對象

DEFAULT_TIMEOUT = 15
DEFAULT_MAX_RETRIES = 3

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/130.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.taiwanlottery.com/",
    "Accept": "application/json, text/plain, */*",
}

# 專案根目錄（供尋找本機 key.json）
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_tw_now():
    """取得台灣時區 (Asia/Taipei) 當前時間。"""
    return datetime.now(TW_TZ)


def get_report_time():
    """取得報表時間字串 (YYYY/MM/DD HH:MM)。"""
    return get_tw_now().strftime("%Y/%m/%d %H:%M")


def log_checkpoint(module, node_code, message, detail=None):
    """
    輸出標準化「關鍵讀取節點」日誌，方便在 GCP Cloud Logging 透過 `[NODE]` 快速搜尋定位：
      格式: [NODE][模組][節點代號] 訊息 | 詳細數據
    """
    ts = get_tw_now().strftime("%H:%M:%S")
    line = f"[{ts}][NODE][{module}][{node_code}] {message}"
    if detail is not None:
        line += f" | {detail}"
    print(line, flush=True)


# ==============================================================================
# 🌐 HTTP 請求工具 (共用 Session + 重試 + SSL 相容)
# ==============================================================================
def create_http_session(extra_headers=None):
    """建立含標準瀏覽器標頭的 requests.Session。"""
    session = requests.Session()
    session.headers.update(DEFAULT_HEADERS)
    if extra_headers:
        session.headers.update(extra_headers)
    return session


def fetch_json_with_retry(session, url, params=None, timeout=DEFAULT_TIMEOUT, max_retries=DEFAULT_MAX_RETRIES):
    """
    發送 GET 請求並解析 JSON。
    - 遇到 429 / 5xx / 網路逾時會自動退避重試
    - 遇到 TWCA SSL 憑證錯誤會自動切換 verify=False 重試
    """
    last_err = None
    verify_ssl = True

    for attempt in range(1, max_retries + 1):
        try:
            resp = session.get(url, params=params, timeout=timeout, verify=verify_ssl)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code in (429, 500, 502, 503, 504):
                last_err = f"HTTP {resp.status_code}"
                time.sleep(attempt * 1.5)
                continue
            print(f"⚠️ API 回傳異常 HTTP {resp.status_code}: {resp.url}")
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

    print(f"⚠️ JSON 請求失敗 (已重試 {max_retries} 次): {url} | 錯誤: {last_err}")
    return None


def fetch_text_with_retry(session, url, encoding="utf-8", timeout=DEFAULT_TIMEOUT, max_retries=DEFAULT_MAX_RETRIES):
    """
    發送 GET 請求並回傳文字（供 HTML 頁面抓取，如台灣運彩投注站清單）。
    """
    last_err = None
    verify_ssl = True

    for attempt in range(1, max_retries + 1):
        try:
            resp = session.get(url, timeout=timeout, verify=verify_ssl)
            if resp.status_code == 200:
                if encoding:
                    resp.encoding = encoding
                return resp.text
            if resp.status_code in (429, 500, 502, 503, 504):
                last_err = f"HTTP {resp.status_code}"
                time.sleep(attempt * 1.5)
                continue
            print(f"⚠️ 網頁回傳異常 HTTP {resp.status_code}: {url}")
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

    print(f"⚠️ 網頁請求失敗 (已重試 {max_retries} 次): {url} | 錯誤: {last_err}")
    return None


# ==============================================================================
# 🔑 Google Sheets 認證與安全操作工具
# ==============================================================================
def _find_local_key_path():
    candidate = os.path.join(PROJECT_ROOT, "key.json")
    return candidate if os.path.exists(candidate) else None


def _is_gcp_runtime():
    """偵測是否執行於 GCP Cloud Run / Cloud Run Jobs 環境。"""
    return bool(os.environ.get("CLOUD_RUN_JOB") or os.environ.get("K_SERVICE"))


def has_credentials():
    """檢查是否具備 GCP_SA_KEY 環境變數、專案根目錄 key.json 或 Cloud Run ADC 身分。"""
    return bool(os.environ.get("GCP_SA_KEY") or _find_local_key_path() or _is_gcp_runtime())


def get_credentials():
    """
    讀取 Google 憑證，優先順序：
    1. 環境變數 GCP_SA_KEY (GitHub Actions / 手動注入)
    2. 專案根目錄 key.json (本機執行)
    3. GCP Cloud Run 內建服務帳戶 ADC (google.auth.default，免金鑰檔)
    """
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]

    json_str = os.environ.get("GCP_SA_KEY")
    if json_str:
        key_dict = json.loads(json_str)
        return service_account.Credentials.from_service_account_info(key_dict, scopes=scopes)

    local_key = _find_local_key_path()
    if local_key:
        return service_account.Credentials.from_service_account_file(local_key, scopes=scopes)

    if _is_gcp_runtime():
        creds, _ = google.auth.default(scopes=scopes)
        return creds

    raise ValueError("⚠️ 找不到環境變數 GCP_SA_KEY、本機 key.json 或 Cloud Run 服務帳戶身分，請檢查設定")


def get_gspread_client():
    """建立已認證的 gspread Client。"""
    return gspread.authorize(get_credentials())


def open_or_create_spreadsheet(gc, spreadsheet_name, share_email=SHARING_EMAIL):
    """開啟指定名稱的 Google 試算表；若不存在則自動建立並分享。"""
    try:
        return gc.open(spreadsheet_name)
    except gspread.SpreadsheetNotFound:
        print(f"⚠️ 找不到試算表「{spreadsheet_name}」，嘗試自動建立...")
        sh = gc.create(spreadsheet_name)
        if share_email:
            try:
                sh.share(share_email, perm_type="user", role="writer")
            except Exception as e:
                print(f"⚠️ 自動分享試算表失敗 (可手動分享): {e}")
        return sh


def get_or_create_worksheet(sh, title, rows=100, cols=20):
    """取得指定工作表；若不存在則自動建立。"""
    try:
        return sh.worksheet(title)
    except gspread.WorksheetNotFound:
        return sh.add_worksheet(title=title, rows=rows, cols=cols)


def read_worksheet_as_df(ws):
    """
    以純字串方式讀取整個工作表成 DataFrame（保留前導零如 '03'，避免 get_all_records 型別遺失）。
    回傳: (df, 原本總列數含表頭)
    """
    all_vals = ws.get_all_values()
    if not all_vals or len(all_vals) < 2:
        return pd.DataFrame(), len(all_vals)

    headers = [h.strip() for h in all_vals[0]]
    num_cols = len(headers)
    rows = []
    for raw_row in all_vals[1:]:
        padded = raw_row + [""] * (num_cols - len(raw_row))
        rows.append(padded[:num_cols])

    return pd.DataFrame(rows, columns=headers), len(all_vals)


def ws_update_compat(ws, values, range_name="A1", value_input_option="USER_ENTERED"):
    """相容 gspread 5.x 與 6.x 的 ws.update() 呼叫。"""
    try:
        ws.update(range_name=range_name, values=values, value_input_option=value_input_option)
    except TypeError:
        ws.update(range_name, values, value_input_option=value_input_option)


def ensure_grid_size(ws, needed_rows, needed_cols):
    """確保工作表列數與欄數足夠，避免寫入時發生 Range exceeds grid limits 錯誤。"""
    target_rows = max(ws.row_count, needed_rows)
    target_cols = max(ws.col_count, needed_cols)
    if target_rows > ws.row_count or target_cols > ws.col_count:
        ws.resize(rows=target_rows, cols=target_cols)


def update_worksheet_safe(ws, values, prev_row_count=None, clear_tail=True, value_input_option="USER_ENTERED"):
    """
    安全寫入整張工作表：
    1. 先自動擴充列數與欄數（避免超出 1000 列 / 26 欄限制）
    2. 直接從 A1 覆寫（不預先 ws.clear()，避免寫入中途失敗導致整表被清空）
    3. 若新資料比舊資料短，才清除多出的尾端列
    """
    if not values:
        return

    num_rows = len(values)
    num_cols = max(len(r) for r in values)
    ensure_grid_size(ws, num_rows, num_cols)

    ws_update_compat(ws, values, range_name="A1", value_input_option=value_input_option)

    if clear_tail:
        if prev_row_count is None:
            prev_row_count = ws.row_count
        if prev_row_count > num_rows:
            end_col = gspread.utils.rowcol_to_a1(1, ws.col_count).rstrip("0123456789")
            ws.batch_clear([f"A{num_rows + 1}:{end_col}{prev_row_count}"])
