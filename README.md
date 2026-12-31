# 台灣彩券整合爬蟲系統 (lottery_scraper)

本專案整合三項台灣彩券／台灣運彩自動化資料收集任務，統一由單一入口 `main.py` 與共用模組 `scrapers/common.py` 管理，全部改用官方公開 API（**無需 Playwright / Chromium**），執行快速且易於日後維護。

---

## 專案結構

```text
lottery_scraper/
├── main.py                                  # 統一執行入口（支援全部或單獨執行某模組）
├── requirements.txt                         # 精簡純 Python 套件清單
├── .gitignore                               # 排除 key.json 與暫存檔
├── .github/
│   └── workflows/
│       └── taiwan_lottery.yml               # GitHub Actions 每日自動排程 + 手動觸發
├── scrapers/
│   ├── common.py                            # 共用：GCP 憑證、HTTP 重試/SSL、Google Sheet 安全讀寫
│   ├── lottery_history.py                   # 模組 1：開獎號碼 + 頭獎上看
│   ├── scratchcards.py                      # 模組 2：刮刮樂銷售資訊 + 獎金結構
│   └── store_monitor.py                     # 模組 3：全台運彩 + 台彩投注站異動監控
└── 原始備份/                                 # 原始三份舊程式備份
```

---

## 三大模組與對應資料表總覽

| 指令參數 (`--task`) | 模組檔案 | 目標 Google Sheet | 分頁名稱 | 資料來源 API |
| :--- | :--- | :--- | :--- | :--- |
| `lottery` | `scrapers/lottery_history.py` | `台灣彩券歷史數據_爬蟲結果` | `威力彩`、`大樂透`、`今彩539`、`3星彩`、`4星彩` | `TLCAPIWeB/Lottery/*Result`、`uptoPrize`、`Jackpot` |
| `scratch` | `scrapers/scratchcards.py` | `刮刮樂銷售資訊_自動抓取` | `刮刮樂銷售資訊` | `TLCAPIWeB/Instant/Result`、`TLCAPIWeB/News/Detail/{id}` |
| `stores` | `scrapers/store_monitor.py` | `全台投注站監控報告_自動抓取` | `前次運彩`、`前次台彩`、`統計`、`異動明細`、`Disappeared_Log` | `blob.sportslottery.com.tw/static/map2/iframe/*.html`、`TLCAPIWeB/Location/AgencyLocation` |

---

## 本地執行與測試指令

```powershell
# 安裝套件
pip install -r requirements.txt

# 測試全部模組（僅測 API 與解析，不寫入 Google Sheets）
python main.py --dry-run

# 單獨測試某個模組
python main.py --task lottery --dry-run
python main.py --task scratch --dry-run
python main.py --task stores --dry-run

# 正式寫入 Google Sheets（需先設定環境變數 GCP_SA_KEY 或在根目錄放 key.json）
python main.py
python main.py --task lottery
```

---

## GCP Cloud Run Jobs 台灣機房自動排程（目前正式運作中）

因 `api.taiwanlottery.com` 會封鎖 GitHub Actions 美國機房 IP（HTTP 403），本專案已部署至 **GCP 台灣彰化機房（`asia-east1`）**：
- **GCP 專案**：`taiwanlotteryuploader`
- **Cloud Run Job**：`taiwan-lottery-scraper`（掛載服務帳戶 `colab-scheduler@taiwanlotteryuploader.iam.gserviceaccount.com`，透過 ADC 免金鑰檔驗證）
- **Cloud Scheduler 排程**：`taiwan-lottery-daily-0900`（每天台灣時間 **09:00**，`0 9 * * *` `Asia/Taipei`）
- **費用防護**：`cloud-run-source-deploy` 已設定自動清理規則（僅保留最新 1 份映像檔，壓在 0.5 GB 免費額度內）；建議在 GCP Console → 計費 →「預算與快訊」新增每月 \$1 美元警示通知。

### 日後修改程式碼後重新部署到 GCP
```powershell
cd "g:\我的雲端硬碟\lottery_scraper"
gcloud.cmd run jobs deploy taiwan-lottery-scraper `
  --project=taiwanlotteryuploader `
  --region=asia-east1 `
  --source=. `
  --service-account=colab-scheduler@taiwanlotteryuploader.iam.gserviceaccount.com `
  --cpu=1 --memory=512Mi --max-retries=1 --task-timeout=300s

# 手動立即測試執行一次
gcloud.cmd run jobs execute taiwan-lottery-scraper --project=taiwanlotteryuploader --region=asia-east1 --wait
```

---

## 日後維護與關鍵讀取節點 (`[NODE]`) 排查表

在 GCP Cloud Logging 搜尋 **`[NODE]`**，即可一眼看到程式停在哪個關鍵節點並對症修復：

| 模組 | 節點代號 | 說明 | 停在該節點時的排查方向 |
| :--- | :--- | :--- | :--- |
| 開獎號碼 | `L1_ESTIMATES` | 抓取頭獎上看 (`uptoPrize` / `Jackpot`) | 檢查 `gameCode` (5118/5134) 或端點是否改版 |
| 開獎號碼 | `L2_SHEET_READ` | 單次批次讀取 5 分頁最新期別與頭獎 | 檢查 Google Sheet 權限或分頁名稱是否被改 |
| 開獎號碼 | `L3_API_FETCH` | 增量抓取 5 遊戲新期別 | 到 `taiwanlottery.com/lotto/lotto_lastest_result` 查 F12 Network |
| 開獎號碼 | `L4_SHEET_WRITE` | 差異寫入有異動的分頁（無異動略過） | 檢查 Google Sheets API 配額或欄位結構 |
| 刮刮樂 | `S1_LIST_API` | 抓取 `/Instant/Result` 清單 | 到 `taiwanlottery.com/instant/sale` 查 F12 Network |
| 刮刮樂 | `S2_SHEET_CACHE` | 讀取試算表既有獎金結構快取 | 檢查「刮刮樂銷售資訊」分頁是否完整 |
| 刮刮樂 | `S3_NEWS_API` | 僅針對新遊戲抓 `/News/Detail` 解析獎金 | 打開「獎金結構連結」檢查公告 HTML 錨點或表格格式 |
| 刮刮樂 | `S4_SHEET_WRITE` | 內容有異動才寫入（完全相同略過） | 檢查 Google Sheet 寫入權限 |
| 投注站 | `M1_SPORTS_FETCH` | 抓取台灣運彩 22 縣市靜態頁 | 檢查 `blob.sportslottery.com.tw/static/map2/iframe/TaipeiCity.html` |
| 投注站 | `M2_LOTTERY_FETCH` | 抓取台灣彩券 368 行政區 API | 到 `taiwanlottery.com/salelocation` 查 `/Location/AgencyLocation` |
| 投注站 | `M3_INTEGRITY_CHECK` | 失敗區塊與筆數驟降防呆檢核 | 若觸發防呆表示官網暫時不穩，舊表已被保護，稍後重跑即可 |
| 投注站 | `M4_DIFF_COMPARE` | 比對沒變／新設／搬家／消失 | 檢查地址或店名標準化規則 `normalize()` |
| 投注站 | `M5_SHEET_WRITE` | 差異寫入前次基準表 + 每日統計與異動 | 檢查各分頁表頭是否被手動修改 |

> 單獨本機除錯指令：`python main.py --task <lottery|scratch|stores> --dry-run`
