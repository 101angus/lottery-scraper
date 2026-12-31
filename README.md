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

## GitHub Actions 自動排程設定

1. 將本資料夾推送到你的 GitHub Repository。
2. 到 GitHub Repo → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**：
   - Name：`GCP_SA_KEY`
   - Value：貼上 Google Service Account 金鑰 JSON 完整內容。
3. 確認上面三份 Google Sheet 都已共用給服務帳戶的 `client_email`（**編輯者**權限）。
4. 預設排程為**每天台灣時間 09:00** 自動執行全部三個爬蟲；也可到 **Actions** → **台灣彩券整合爬蟲自動排程** → **Run workflow** 手動選擇執行 `all` / `lottery` / `scratch` / `stores`。

---

## 日後維護與快速排查備忘

1. **排程突然完全沒跑**：
   - GitHub 規定若 Repo 連續 **60 天無 commit** 會自動停用 `cron` 排程。請至 GitHub → Actions 頁面點擊 **Enable workflow** 重新啟用。
2. **某個模組失敗但其他正常**：
   - `main.py` 已做模組隔離，單一模組出錯不會影響其餘模組寫入；可查看 Actions log 最後的「📊 執行結果摘要」定位是哪一個模組失敗，並先在本機執行 `python main.py --task <模組名> --dry-run` 複現。
3. **API 改版（404 / 欄位名稱變更）**：
   - 每個模組檔案頂端皆附有【維護備註】，寫明對應的官網頁面與 F12 Network 檢查位置：
     - 開獎號碼：`https://www.taiwanlottery.com/lotto/lotto_lastest_result`
     - 刮刮樂：`https://www.taiwanlottery.com/instant/sale`
     - 投注站：`https://www.taiwanlottery.com/salelocation`
4. **投注站防呆中止寫入**：
   - 若出現 `筆數異常驟降` 或 `抓取失敗區塊過多`，代表官網暫時連線不穩，程式已自動保護「前次運彩／前次台彩」不被覆蓋，避免產生大量假「消失」紀錄；稍後手動重跑即可。
