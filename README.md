# 九機器人模擬競賽 — GitHub Actions runner

九台機器人的多資產純模擬競賽 runner（paper trading only，絕不真實下單）。

## 為什麼搬到這裡

Muse 平台會整台暫停（hook、watchdog、備援迴圈同時斷 23–55 分鐘），
正式切換後 19 小時內空窗 19 次、合計 587 分鐘，約 52% 時間沒跑。
改由 GitHub Actions 每 5 分鐘跑一輪，跑完把狀態寫回本 repo。

## 檔案

- `multi_asset_robot.py` — runner 本體（Python 標準庫＋curl，無其他依賴）
- `multi_asset_state.json` — 狀態檔（最新淨值、持倉、價格）
- `multi_asset_ledger.csv` — 帳本（全部進出場紀錄）
- `daily_bars_cache.json` — 日 K 快取（6 小時效期，過期自動重抓）
- `.github/workflows/runner.yml` — 每 5 分鐘排程

## 運作方式

- GitHub Actions 每 5 分鐘跑 `python3 multi_asset_robot.py`，逾時 240 秒。
- 跑完若狀態、帳本或日 K 快取有變更，自動 commit 回 repo（`runner: update state [skip ci]`）。
- 同一時間只跑一輪（concurrency group `micro-tmf-runner`，不取消進行中的輪次）。
- 手動觸發：Actions → Runner → Run workflow。

## 同步回 Muse（看板／彙總／結算）

Muse 每小時從本 repo 拉回 `multi_asset_state.json` 與 `multi_asset_ledger.csv`，
看板與結算改讀拉回的檔案；遷移完成前，Muse 本地的 hook／watchdog／備援迴圈先留著當備援。

## 鐵律

- 純模擬、不真下單、不改策略參數；TMF 為合成代理行情，損益分開標。
- 成本模型 2026-12-18 15:32 已分段，歷史帳本不回寫。
- F 參數鎖定至 2026-12-31 結案檢討，G 不微調。
