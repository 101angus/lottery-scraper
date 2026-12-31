"""
================================================================================
🏪 模組 3：全台投注站異動監控爬蟲 (scrapers/store_monitor.py)
================================================================================
【寫入目標】
  - Google Sheet 名稱：全台投注站監控報告_自動抓取
  - 分頁名稱（完全沿用原版 monitor.py 結構）：
      1. 前次運彩         ：最新一次完整運彩投注站清單（僅在有異動時覆寫，節省算力）
      2. 前次台彩         ：最新一次完整台彩投注站清單（僅在有異動時覆寫，節省算力）
      3. 統計             ：每次執行的總計／沒變／新設／搬家／消失／恢復營業統計（每日必記）
      4. 異動明細         ：新設／搬家／消失／恢復營業明細（含 Google 地圖連結公式）
      5. Disappeared_Log  ：歷史消失店家累計紀錄

【關鍵讀取節點（Cloud Logging 搜尋 `[NODE][STORES]` 即可追蹤）】
  - M1_SPORTS_FETCH   : 抓取台灣運彩 22 縣市靜態頁面
  - M2_LOTTERY_FETCH  : 抓取台灣彩券 368 鄉鎮市區 API
  - M3_INTEGRITY_CHECK: 驗證失敗區塊數與筆數驟降防呆（防止網路異常洗出假消失）
  - M4_DIFF_COMPARE   : 與前次清單比對出 沒變／新設／搬家／消失 筆數
  - M5_SHEET_WRITE    : 差異寫入前次基準表（無異動則略過）、每日追加統計與異動明細

【資料來源】
  1. 台灣運彩：https://blob.sportslottery.com.tw/static/map2/iframe/{city_code}.html
  2. 台灣彩券：https://api.taiwanlottery.com/TLCAPIWeB/Location/AgencyLocation?County={縣市}&City={行政區}&Addr=
     ※ 縣市名必須使用「臺」（臺北市、臺中市、臺南市、臺東縣）。

【維護備註 — 若日後失效怎麼查？】
  1. 在 GCP Cloud Logging 搜尋 `[NODE][STORES]`，看停在哪個節點 (M1~M5)：
     - 停在 M1：檢查 https://blob.sportslottery.com.tw/static/map2/iframe/TaipeiCity.html
     - 停在 M2：到 https://www.taiwanlottery.com/salelocation 開 F12 Network 查 `/Location/AgencyLocation`
     - 停在 M3：代表官網暫時異常觸發防呆保護，未覆蓋舊表，稍後重跑即可
  2. 本地單獨測試：`python main.py --task stores --dry-run`
================================================================================
"""

import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote_plus
from bs4 import BeautifulSoup
import pandas as pd

from scrapers.common import (
    create_http_session,
    ensure_grid_size,
    fetch_json_with_retry,
    fetch_text_with_retry,
    get_gspread_client,
    get_or_create_worksheet,
    get_report_time,
    has_credentials,
    log_checkpoint,
    open_or_create_spreadsheet,
    read_worksheet_as_df,
    update_worksheet_safe,
    ws_update_compat,
)

# ==============================================================================
# ⚙️ 設定區
# ==============================================================================
MODULE_TAG = "STORES"
SPREADSHEET_NAME = "全台投注站監控報告_自動抓取"
PREV_SPORTS_SHEET_NAME = "前次運彩"
PREV_LOTTERY_SHEET_NAME = "前次台彩"
STATS_SHEET_NAME = "統計"
CHANGES_SHEET_NAME = "異動明細"
DISAPPEARED_LOG_SHEET_NAME = "Disappeared_Log"

MAPS_SEARCH_URL = "https://www.google.com/maps/search/"
SPORTS_BASE_URL = "https://blob.sportslottery.com.tw/static/map2/iframe/"
LOTTERY_API_URL = "https://api.taiwanlottery.com/TLCAPIWeB/Location/AgencyLocation"

MAX_FAILED_SPORTS_CITIES = 2
MAX_FAILED_LOTTERY_DISTRICTS = 10
MIN_RATIO_VS_PREV = 0.50

SPORTS_CITY_MAP = {
    "TaipeiCity": "台北市", "NewTaipeiCity": "新北市", "KeelungCity": "基隆市",
    "TaoyuanCounty": "桃園市", "HsinchuCity": "新竹市", "HsinchuCounty": "新竹縣",
    "MiaoliCounty": "苗栗縣", "TaichungCity": "台中市", "ChanghuaCounty": "彰化縣",
    "NantouCounty": "南投縣", "YunlinCounty": "雲林縣", "ChiayiCity": "嘉義市",
    "ChiayiCounty": "嘉義縣", "TainanCity": "台南市", "KaohsiungCity": "高雄市",
    "PingtungCounty": "屏東縣", "YilanCounty": "宜蘭縣", "HualienCounty": "花蓮縣",
    "TaitungCounty": "台東縣", "PenghuCounty": "澎湖縣", "KinmenCounty": "金門縣",
    "LienchiangCounty": "連江縣",
}

COUNTY_CITY_MAP = {
    "臺北市": ["中正區", "大同區", "中山區", "松山區", "大安區", "萬華區", "信義區", "士林區", "北投區", "內湖區", "南港區", "文山區"],
    "新北市": ["板橋區", "新莊區", "中和區", "永和區", "土城區", "樹林區", "三峽區", "鶯歌區", "三重區", "蘆洲區", "五股區", "泰山區", "林口區", "八里區", "淡水區", "三芝區", "石門區", "金山區", "萬里區", "汐止區", "瑞芳區", "貢寮區", "雙溪區", "平溪區", "新店區", "深坑區", "石碇區", "坪林區", "烏來區"],
    "桃園市": ["桃園區", "中壢區", "平鎮區", "八德區", "楊梅區", "蘆竹區", "大溪區", "龍潭區", "龜山區", "大園區", "觀音區", "新屋區", "復興區"],
    "臺中市": ["中區", "東區", "南區", "西區", "北區", "北屯區", "西屯區", "南屯區", "太平區", "大里區", "霧峰區", "烏日區", "豐原區", "后里區", "石岡區", "東勢區", "和平區", "新社區", "潭子區", "大雅區", "神岡區", "大肚區", "沙鹿區", "龍井區", "梧棲區", "清水區", "大甲區", "外埔區", "大安區"],
    "臺南市": ["中西區", "東區", "南區", "北區", "安平區", "安南區", "永康區", "歸仁區", "新化區", "左鎮區", "玉井區", "楠西區", "南化區", "仁德區", "關廟區", "龍崎區", "官田區", "麻豆區", "佳里區", "西港區", "七股區", "將軍區", "學甲區", "北門區", "新營區", "後壁區", "白河區", "東山區", "六甲區", "下營區", "柳營區", "鹽水區", "善化區", "大內區", "山上區", "新市區", "安定區"],
    "高雄市": ["新興區", "前金區", "苓雅區", "鹽埕區", "鼓山區", "旗津區", "前鎮區", "三民區", "楠梓區", "小港區", "左營區", "仁武區", "大社區", "岡山區", "路竹區", "阿蓮區", "田寮區", "燕巢區", "橋頭區", "梓官區", "彌陀區", "永安區", "湖內區", "鳳山區", "大寮區", "林園區", "鳥松區", "大樹區", "旗山區", "美濃區", "六龜區", "甲仙區", "杉林區", "內門區", "茂林區", "桃源區", "那瑪夏區", "茄萣區"],
    "基隆市": ["仁愛區", "信義區", "中正區", "中山區", "安樂區", "暖暖區", "七堵區"],
    "新竹市": ["東區", "北區", "香山區"],
    "新竹縣": ["竹北市", "竹東鎮", "新埔鎮", "關西鎮", "湖口鄉", "新豐鄉", "芎林鄉", "橫山鄉", "北埔鄉", "寶山鄉", "峨眉鄉", "尖石鄉", "五峰鄉"],
    "苗栗縣": ["苗栗市", "頭份市", "苑裡鎮", "通霄鎮", "竹南鎮", "後龍鎮", "卓蘭鎮", "西湖鄉", "頭屋鄉", "公館鄉", "銅鑼鄉", "三義鄉", "造橋鄉", "三灣鄉", "南庄鄉", "大湖鄉", "獅潭鄉", "泰安鄉"],
    "彰化縣": ["彰化市", "員林市", "和美鎮", "鹿港鎮", "溪湖鎮", "二林鎮", "田中鎮", "北斗鎮", "花壇鄉", "芬園鄉", "大村鄉", "永靖鄉", "伸港鄉", "線西鄉", "福興鄉", "秀水鄉", "埔心鄉", "埔鹽鄉", "大城鄉", "芳苑鄉", "竹塘鄉", "社頭鄉", "二水鄉", "田尾鄉", "埤頭鄉", "溪州鄉"],
    "南投縣": ["南投市", "草屯鎮", "竹山鎮", "集集鎮", "名間鄉", "鹿谷鄉", "中寮鄉", "魚池鄉", "國姓鄉", "水里鄉", "信義鄉", "仁愛鄉", "埔里鎮"],
    "雲林縣": ["斗六市", "斗南鎮", "虎尾鎮", "西螺鎮", "土庫鎮", "北港鎮", "古坑鄉", "大埤鄉", "莿桐鄉", "林內鄉", "二崙鄉", "崙背鄉", "麥寮鄉", "東勢鄉", "褒忠鄉", "臺西鄉", "元長鄉", "四湖鄉", "口湖鄉", "水林鄉"],
    "嘉義市": ["東區", "西區"],
    "嘉義縣": ["太保市", "朴子市", "布袋鎮", "大林鎮", "民雄鄉", "溪口鄉", "新港鄉", "六腳鄉", "東石鄉", "義竹鄉", "鹿草鄉", "水上鄉", "中埔鄉", "竹崎鄉", "梅山鄉", "番路鄉", "大埔鄉", "阿里山鄉"],
    "宜蘭縣": ["宜蘭市", "羅東鎮", "蘇澳鎮", "頭城鎮", "礁溪鄉", "壯圍鄉", "員山鄉", "冬山鄉", "五結鄉", "三星鄉", "大同鄉", "南澳鄉"],
    "花蓮縣": ["花蓮市", "鳳林鎮", "玉里鎮", "新城鄉", "吉安鄉", "壽豐鄉", "光復鄉", "豐濱鄉", "瑞穗鄉", "富里鄉", "秀林鄉", "萬榮鄉", "卓溪鄉"],
    "臺東縣": ["臺東市", "成功鎮", "關山鎮", "卑南鄉", "鹿野鄉", "池上鄉", "東河鄉", "長濱鄉", "太麻里鄉", "大武鄉", "綠島鄉", "延平鄉", "海端鄉", "達仁鄉", "金峰鄉", "蘭嶼鄉"],
    "澎湖縣": ["馬公市", "湖西鄉", "白沙鄉", "西嶼鄉", "望安鄉", "七美鄉"],
    "金門縣": ["金城鎮", "金湖鎮", "金沙鎮", "金寧鄉", "烈嶼鄉", "烏坵鄉"],
    "連江縣": ["南竿鄉", "北竿鄉", "莒光鄉", "東引鄉"],
    "屏東縣": ["屏東市", "潮州鎮", "東港鎮", "恆春鎮", "萬丹鄉", "長治鄉", "麟洛鄉", "九如鄉", "里港鄉", "鹽埔鄉", "高樹鄉", "萬巒鄉", "內埔鄉", "竹田鄉", "新埤鄉", "枋寮鄉", "新園鄉", "崁頂鄉", "林邊鄉", "南州鄉", "佳冬鄉", "琉球鄉", "車城鄉", "滿州鄉", "枋山鄉", "三地門鄉", "霧臺鄉", "瑪家鄉", "泰武鄉", "來義鄉", "春日鄉", "獅子鄉", "牡丹鄉"],
}

# 預先依長度排序行政區，避免每次呼叫 extract_district 重複排序
_SORTED_DISTRICTS = {
    county: sorted(districts, key=len, reverse=True) for county, districts in COUNTY_CITY_MAP.items()
}
_WS_RE = re.compile(r"\s+")


# ==============================================================================
# 🛠️ 文字標準化、行政區解析與高效比對
# ==============================================================================
def extract_district(county_name, address):
    county_norm = str(county_name).replace("台", "臺")
    addr_norm = str(address).replace("台", "臺")
    districts = _SORTED_DISTRICTS.get(county_norm)
    if not addr_norm or not districts:
        return ""
    for district in districts:
        if district in addr_norm:
            return district
    return ""


def normalize(text):
    if text is None or (isinstance(text, float) and pd.isna(text)):
        return ""
    s = _WS_RE.sub("", str(text).strip())
    return s.replace("台", "臺").replace("（", "(").replace("）", ")").replace("Ａ", "A").replace("Ｂ", "B").replace("Ｃ", "C").lower()


def build_maps_formula(store_name, address, label="地圖"):
    addr = str(address).strip() if address is not None else ""
    if not addr or addr.startswith("=HYPERLINK"):
        return ""
    query = f"{store_name} {addr}"
    return f'=HYPERLINK("{MAPS_SEARCH_URL}{quote_plus(query)}", "{label}")'


def mark_status(df_now, df_prev, key_col="投注站名稱", addr_col="地址"):
    """高速比對本次與前次清單（使用 zip 取代 iterrows），標記：沒變 / 搬家 / 新設 / 消失。"""
    now = df_now.copy()
    prev = df_prev.copy()

    for col in set(now.columns) - set(prev.columns):
        prev[col] = ""
    if addr_col not in prev.columns:
        prev[addr_col] = ""

    for df in (now, prev):
        for col in (key_col, addr_col, "縣市"):
            if col in df.columns:
                df[col] = df[col].astype(str).str.strip()

    now_nkey = [normalize(v) for v in now[key_col]]
    now_naddr = [normalize(v) for v in now[addr_col]]
    now_ncity = [normalize(v) for v in now["縣市"]]
    now_fkey = [f"{k}_{a}" for k, a in zip(now_nkey, now_naddr)]

    prev_nkey = [normalize(v) for v in prev[key_col]]
    prev_naddr = [normalize(v) for v in prev[addr_col]]
    prev_ncity = [normalize(v) for v in prev["縣市"]]
    prev_fkey = [f"{k}_{a}" for k, a in zip(prev_nkey, prev_naddr)]

    prev_keys = set(prev_fkey)
    prev_name_city_addr = {}
    for nk, nc, addr in zip(prev_nkey, prev_ncity, prev[addr_col]):
        pair = (nk, nc)
        if pair not in prev_name_city_addr:
            prev_name_city_addr[pair] = addr

    status_list = []
    original_addr_list = []
    moved_pairs = set()

    for fk, nk, nc in zip(now_fkey, now_nkey, now_ncity):
        if fk in prev_keys:
            status_list.append("沒變")
            original_addr_list.append("")
        elif (nk, nc) in prev_name_city_addr:
            status_list.append("搬家")
            original_addr_list.append(prev_name_city_addr[(nk, nc)])
            moved_pairs.add((nk, nc))
        else:
            status_list.append("新設")
            original_addr_list.append("")

    now["狀態"] = status_list
    now["原地址"] = original_addr_list

    now_keys = set(now_fkey)
    disappeared_mask = [
        (fk not in now_keys) and ((nk, nc) not in moved_pairs)
        for fk, nk, nc in zip(prev_fkey, prev_nkey, prev_ncity)
    ]

    if any(disappeared_mask):
        disappeared_rows = prev.loc[disappeared_mask].copy()
        disappeared_rows["狀態"] = "消失"
        disappeared_rows["原地址"] = disappeared_rows[addr_col]
        disappeared_rows[addr_col] = ""
        disappeared_rows = disappeared_rows[[c for c in now.columns if c in disappeared_rows.columns]]
        return pd.concat([now, disappeared_rows], ignore_index=True)

    return now


def generate_changes_report(df, source_name, timestamp):
    changes = df[df["狀態"].isin(["新設", "搬家", "消失", "恢復營業"])].copy()
    if changes.empty:
        return pd.DataFrame()

    for col in ("投注站名稱", "縣市", "地址", "原地址", "行政區"):
        if col not in changes.columns:
            changes[col] = ""

    changes["Google 地圖連結 (現址)"] = [
        build_maps_formula(n, a, "現址地圖") for n, a in zip(changes["投注站名稱"], changes["地址"])
    ]
    changes["Google 地圖連結 (原址)"] = [
        build_maps_formula(n, a, "原址地圖") for n, a in zip(changes["投注站名稱"], changes["原地址"])
    ]

    changes.insert(0, "抓取時間", timestamp)
    changes.insert(1, "來源", source_name)

    final_order = [
        "抓取時間", "來源", "狀態", "投注站名稱",
        "縣市", "行政區", "地址", "Google 地圖連結 (現址)",
        "原地址", "Google 地圖連結 (原址)",
    ]
    return changes[[c for c in final_order if c in changes.columns]]


# ==============================================================================
# 🌐 資料抓取函式
# ==============================================================================
def fetch_sports_stores():
    """並行抓取台灣運彩 22 縣市投注站。"""
    session = create_http_session({"Referer": "https://www.sportslottery.com.tw/"})

    def _fetch_city(city_code, city_name):
        url = f"{SPORTS_BASE_URL}{city_code}.html"
        html = fetch_text_with_retry(session, url, encoding="utf-8")
        if html is None:
            return city_name, [], True

        soup = BeautifulSoup(html, "html.parser")
        rows = []
        for tr in soup.find_all("tr"):
            td = tr.find_all("td")
            if len(td) < 2:
                continue
            store_name = td[0].get_text(strip=True)
            address = td[1].get_text(strip=True)
            if store_name == "經銷商商號" or not address:
                continue
            rows.append(
                {
                    "縣市": city_name,
                    "投注站名稱": store_name,
                    "地址": address,
                    "行政區": extract_district(city_name, address),
                }
            )
        return city_name, rows, False

    sports_data = []
    failed_cities = []
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(_fetch_city, code, name) for code, name in SPORTS_CITY_MAP.items()]
        for fut in as_completed(futures):
            city_name, rows, failed = fut.result()
            if failed:
                failed_cities.append(city_name)
            else:
                sports_data.extend(rows)

    df = pd.DataFrame(sports_data, columns=["縣市", "行政區", "投注站名稱", "地址"])
    if not df.empty:
        df.drop_duplicates(subset=["投注站名稱", "地址"], inplace=True)
        df.reset_index(drop=True, inplace=True)

    log_checkpoint(
        MODULE_TAG,
        "M1_SPORTS_FETCH",
        "台灣運彩投注站抓取完成",
        f"家數={len(df)}, 失敗縣市={len(failed_cities)}",
    )
    return df, failed_cities


def fetch_lottery_stores():
    """並行抓取台灣彩券 368 鄉鎮市區投注站。"""
    session = create_http_session()

    def _fetch_district(county, district):
        params = {"County": county, "City": district, "Addr": ""}
        data = fetch_json_with_retry(session, LOTTERY_API_URL, params=params)
        if data is None:
            return (county, district), [], True

        agency_list = (data.get("content") or {}).get("locationAgencyLocationList")
        if not isinstance(agency_list, list):
            return (county, district), [], True

        rows = []
        for item in agency_list:
            address = str(item.get("strAdd") or "").strip()
            if not address:
                continue
            rows.append(
                {
                    "縣市": county,
                    "行政區": district,
                    "投注站名稱": str(item.get("strName") or "").strip(),
                    "地址": address,
                }
            )
        return (county, district), rows, False

    tasks = [(c, d) for c, ds in COUNTY_CITY_MAP.items() for d in ds]
    lottery_data = []
    failed_districts = []

    with ThreadPoolExecutor(max_workers=12) as executor:
        futures = [executor.submit(_fetch_district, c, d) for c, d in tasks]
        for fut in as_completed(futures):
            cd, rows, failed = fut.result()
            if failed:
                failed_districts.append(cd)
            else:
                lottery_data.extend(rows)

    df = pd.DataFrame(lottery_data, columns=["縣市", "行政區", "投注站名稱", "地址"])
    if not df.empty:
        df.drop_duplicates(subset=["投注站名稱", "地址"], inplace=True)
        df.reset_index(drop=True, inplace=True)

    log_checkpoint(
        MODULE_TAG,
        "M2_LOTTERY_FETCH",
        "台灣彩券投注站抓取完成",
        f"家數={len(df)}, 失敗行政區={len(failed_districts)}",
    )
    return df, failed_districts


# ==============================================================================
# 💾 Google Sheets 安全差異寫入
# ==============================================================================
def _validate_fetch_integrity(source_label, df_now, prev_df, failed_items, max_failed):
    if len(failed_items) > max_failed:
        raise RuntimeError(
            f"[{source_label}] 抓取失敗區塊過多 ({len(failed_items)} 個)，中止寫入以防止假消失：{failed_items[:5]}"
        )
    if df_now.empty:
        raise RuntimeError(f"[{source_label}] 抓取結果為 0 筆，中止寫入以防止覆蓋原資料")
    if prev_df is not None and not prev_df.empty:
        ratio = len(df_now) / len(prev_df)
        if ratio < MIN_RATIO_VS_PREV:
            raise RuntimeError(
                f"[{source_label}] 筆數異常驟降（前次 {len(prev_df)} → 本次 {len(df_now)}，僅 {ratio:.1%}），"
                f"中止寫入以防 API 局部故障導致大量假消失"
            )


def _update_prev_sheet(sh, sheet_name, df_marked):
    df_write = df_marked[df_marked["狀態"] != "消失"].copy()
    df_write.drop(columns=["狀態", "原地址"], inplace=True, errors="ignore")
    cols = ["縣市", "行政區", "地址", "投注站名稱", "Google 地圖連結"]
    df_write = df_write[[c for c in cols if c in df_write.columns]].fillna("").astype(str)

    ws = get_or_create_worksheet(sh, sheet_name, rows=max(len(df_write) + 100, 1000), cols=len(cols))
    values = [df_write.columns.values.tolist()] + df_write.values.tolist()
    update_worksheet_safe(ws, values)


def _update_stats_sheet(sh, df_sports, df_lottery, report_time):
    ws_sum = get_or_create_worksheet(sh, STATS_SHEET_NAME, rows=200, cols=20)

    def _stats_row(df):
        if df.empty:
            return [0, 0, 0, 0, 0, 0]
        cnt = Counter(df["狀態"])
        return [
            len(df),
            cnt.get("沒變", 0),
            cnt.get("新設", 0),
            cnt.get("搬家", 0),
            cnt.get("消失", 0),
            cnt.get("恢復營業", 0),
        ]

    header_row_2 = [
        "抓取時間",
        "總計", "沒變", "新設", "搬家", "消失", "恢復營業",
        "總計", "沒變", "新設", "搬家", "消失", "恢復營業",
    ]
    current_headers = ws_sum.get("A2:M2")

    if not current_headers or current_headers[0] != header_row_2:
        ensure_grid_size(ws_sum, 100, 15)
        ws_sum.clear()
        ws_update_compat(
            ws_sum,
            [["", "台灣運彩", "", "", "", "", "", "台灣彩券", "", "", "", "", ""]],
            range_name="A1",
        )
        ws_update_compat(ws_sum, [header_row_2], range_name="A2")
        try:
            ws_sum.merge_cells("B1:G1")
            ws_sum.merge_cells("H1:M1")
        except Exception:
            pass

    new_row_data = [report_time] + _stats_row(df_sports) + _stats_row(df_lottery)
    ensure_grid_size(ws_sum, ws_sum.row_count + 1, 15)
    ws_sum.insert_row(new_row_data, index=3, value_input_option="USER_ENTERED")


def _update_disappeared_log(sh, report_changes, timestamp):
    disappeared = report_changes[report_changes["狀態"] == "消失"].copy()
    if disappeared.empty:
        return 0

    disappeared["消失日期"] = timestamp
    disappeared["地址"] = disappeared["原地址"]
    cols = ["來源", "投注站名稱", "地址", "縣市", "行政區", "消失日期"]
    disappeared = disappeared[[c for c in cols if c in disappeared.columns]].fillna("").astype(str)

    ws_log = get_or_create_worksheet(sh, DISAPPEARED_LOG_SHEET_NAME, rows=1000, cols=len(cols))
    existing_header = ws_log.row_values(1)
    if existing_header != cols:
        ensure_grid_size(ws_log, max(len(disappeared) + 50, 100), len(cols))
        ws_log.clear()
        ws_update_compat(ws_log, [cols], range_name="A1")

    ws_log.append_rows(disappeared.values.tolist(), value_input_option="USER_ENTERED")
    return len(disappeared)


# ==============================================================================
# 🚀 模組執行入口
# ==============================================================================
def run(dry_run=False):
    print("\n" + "=" * 60)
    print("🏪 [任務 3/3] 全台投注站異動監控（台灣運彩 + 台灣彩券）")
    print("=" * 60)

    report_time = get_report_time()
    t0 = time.time()
    df_sports, failed_sports = fetch_sports_stores()
    df_lottery, failed_lottery = fetch_lottery_stores()

    if dry_run or not has_credentials():
        _validate_fetch_integrity("台灣運彩", df_sports, None, failed_sports, MAX_FAILED_SPORTS_CITIES)
        _validate_fetch_integrity("台灣彩券", df_lottery, None, failed_lottery, MAX_FAILED_LOTTERY_DISTRICTS)
        log_checkpoint(MODULE_TAG, "M3_INTEGRITY_CHECK", "資料完整性檢核通過 (dry_run)", f"耗時={time.time() - t0:.2f}s")
        return

    gc = get_gspread_client()
    sh = open_or_create_spreadsheet(gc, SPREADSHEET_NAME)

    prev_sports, prev_lottery = None, None
    try:
        ps_df, _ = read_worksheet_as_df(sh.worksheet(PREV_SPORTS_SHEET_NAME))
        if not ps_df.empty:
            prev_sports = ps_df.fillna("")
    except Exception:
        pass

    try:
        pl_df, _ = read_worksheet_as_df(sh.worksheet(PREV_LOTTERY_SHEET_NAME))
        if not pl_df.empty:
            prev_lottery = pl_df.fillna("")
    except Exception:
        pass

    _validate_fetch_integrity("台灣運彩", df_sports, prev_sports, failed_sports, MAX_FAILED_SPORTS_CITIES)
    _validate_fetch_integrity("台灣彩券", df_lottery, prev_lottery, failed_lottery, MAX_FAILED_LOTTERY_DISTRICTS)
    log_checkpoint(
        MODULE_TAG,
        "M3_INTEGRITY_CHECK",
        "資料完整性檢核通過",
        f"運彩 {len(df_sports)} (前次 {len(prev_sports) if prev_sports is not None else 0}) | "
        f"台彩 {len(df_lottery)} (前次 {len(prev_lottery) if prev_lottery is not None else 0})",
    )

    df_sports["Google 地圖連結"] = [
        build_maps_formula(n, a, "地圖") for n, a in zip(df_sports["投注站名稱"], df_sports["地址"])
    ]
    df_lottery["Google 地圖連結"] = [
        build_maps_formula(n, a, "地圖") for n, a in zip(df_lottery["投注站名稱"], df_lottery["地址"])
    ]

    required_cols = ["投注站名稱", "縣市", "地址", "原地址", "行政區", "Google 地圖連結"]
    if prev_sports is not None:
        for col in required_cols:
            if col not in prev_sports.columns:
                prev_sports[col] = ""
        df_sports = mark_status(df_sports, prev_sports)
    else:
        df_sports["狀態"], df_sports["原地址"] = "新設", ""

    if prev_lottery is not None:
        for col in required_cols:
            if col not in prev_lottery.columns:
                prev_lottery[col] = ""
        df_lottery = mark_status(df_lottery, prev_lottery)
    else:
        df_lottery["狀態"], df_lottery["原地址"] = "新設", ""

    changes_s = generate_changes_report(df_sports, "台灣運彩", report_time)
    changes_l = generate_changes_report(df_lottery, "台灣彩券", report_time)
    sports_changed = not changes_s.empty or prev_sports is None
    lottery_changed = not changes_l.empty or prev_lottery is None

    log_checkpoint(
        MODULE_TAG,
        "M4_DIFF_COMPARE",
        "異動比對完成",
        f"運彩異動={len(changes_s)} 筆, 台彩異動={len(changes_l)} 筆",
    )

    # 僅當該來源有實際異動（或首次建表）時才重寫數千列的「前次」基準表，大幅節省算力與 API 時間
    updated_prev = []
    if sports_changed:
        _update_prev_sheet(sh, PREV_SPORTS_SHEET_NAME, df_sports)
        updated_prev.append(PREV_SPORTS_SHEET_NAME)
    if lottery_changed:
        _update_prev_sheet(sh, PREV_LOTTERY_SHEET_NAME, df_lottery)
        updated_prev.append(PREV_LOTTERY_SHEET_NAME)

    _update_stats_sheet(sh, df_sports, df_lottery, report_time)

    report_changes = pd.concat([changes_s, changes_l], ignore_index=True).fillna("").astype(str)
    disappeared_logged = 0
    if not report_changes.empty:
        ws_ch = get_or_create_worksheet(
            sh, CHANGES_SHEET_NAME, rows=max(len(report_changes) + 100, 1000), cols=len(report_changes.columns)
        )
        if not ws_ch.row_values(1):
            ws_update_compat(ws_ch, [report_changes.columns.values.tolist()], range_name="A1")
        ensure_grid_size(ws_ch, ws_ch.row_count + len(report_changes), len(report_changes.columns))
        ws_ch.insert_rows(report_changes.values.tolist(), row=2, value_input_option="USER_ENTERED")
        disappeared_logged = _update_disappeared_log(sh, report_changes, report_time)

    log_checkpoint(
        MODULE_TAG,
        "M5_SHEET_WRITE",
        "試算表寫入完成",
        f"更新前次表={updated_prev or '無異動略過'}, 異動明細={len(report_changes)} 筆, 消失Log={disappeared_logged} 筆",
    )
    print(f"📎 試算表連結: {sh.url}")
    print("✅ [全台投注站監控] 任務完成！")
