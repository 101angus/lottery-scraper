"""
================================================================================
🚀 台灣彩券整合爬蟲 — 統一執行入口 (main.py)
================================================================================
【整合範圍】
  1. lottery  -> scrapers/lottery_history.py  (開獎號碼 + 頭獎上看 → 台灣彩券歷史數據_爬蟲結果)
  2. scratch  -> scrapers/scratchcards.py     (刮刮樂銷售資訊 + 獎金結構 → 刮刮樂銷售資訊_自動抓取)
  3. stores   -> scrapers/store_monitor.py    (全台運彩 + 台彩投注站異動 → 全台投注站監控報告_自動抓取)

【使用方式】
  # 執行全部三個爬蟲（GitHub Actions 排程預設）
  python main.py

  # 只執行單一爬蟲（方便單獨重跑或排查）
  python main.py --task lottery
  python main.py --task scratch
  python main.py --task stores

  # 本地測試模式（只驗證 API 抓取與解析，不寫入 Google Sheets）
  python main.py --dry-run
  python main.py --task stores --dry-run

【容錯設計】
  - 執行 `--task all` 時，三個模組各自獨立容錯：單一模組發生例外不會中斷其餘模組，
    最後會印出完整執行摘要表；若有任一模組失敗，程式會以 exit code 1 結束，
    讓 GitHub Actions 發出失敗通知。
================================================================================
"""

import sys
import io
import time
import argparse
import traceback

from scrapers import lottery_history, scratchcards, store_monitor
from scrapers.common import get_report_time

TASKS = {
    "lottery": ("開獎號碼與頭獎預估", lottery_history.run),
    "scratch": ("刮刮樂銷售資訊", scratchcards.run),
    "stores": ("全台投注站異動監控", store_monitor.run),
}


def main():
    parser = argparse.ArgumentParser(description="台灣彩券整合爬蟲系統")
    parser.add_argument(
        "--task",
        choices=["all", "lottery", "scratch", "stores"],
        default="all",
        help="指定要執行的模組（預設 all）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="測試模式：僅抓取與驗證資料，不寫入 Google Sheets",
    )
    args = parser.parse_args()

    target_keys = list(TASKS.keys()) if args.task == "all" else [args.task]

    print("=" * 60)
    print(f"🚀 台灣彩券整合爬蟲啟動 | 時間: {get_report_time()} (Asia/Taipei)")
    print(f"📋 預計執行任務: {', '.join(target_keys)} | dry_run={args.dry_run}")
    print("=" * 60)

    results = []
    has_failure = False

    for key in target_keys:
        label, runner = TASKS[key]
        t0 = time.time()
        try:
            runner(dry_run=args.dry_run)
            results.append((key, label, "SUCCESS", time.time() - t0, ""))
        except Exception as e:
            has_failure = True
            print(f"\n❌ [{label}] 執行失敗: {e}")
            traceback.print_exc()
            results.append((key, label, "FAILED", time.time() - t0, str(e)))

    print("\n" + "=" * 60)
    print("📊 執行結果摘要")
    print("=" * 60)
    for key, label, status, sec, err in results:
        icon = "✅" if status == "SUCCESS" else "❌"
        msg = f"{icon} [{key:7s}] {label} — {status} ({sec:.1f}s)"
        if err:
            msg += f" | {err}"
        print(msg)
    print("=" * 60)

    if has_failure:
        sys.exit(1)


if __name__ == "__main__":
    if sys.platform.startswith("win"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")
    main()
