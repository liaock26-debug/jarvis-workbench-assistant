# 實驗室電腦現場設定（2026-12-21 備份）

這些檔案是實驗室電腦上實際在用的設定，換電腦或重灌時照下表放回去。

| 這裡的檔案 | 實驗室電腦上的位置 |
|---|---|
| `tm5_site.taught_20261220.json` | `~/project_a_arm/tm5_site.json` |
| `item_looks.json`、`main_calibration.json` | `~/project_a_arm/vision/` |
| `vision/*_reference.png`、`vision/autocal_shots.json` | `~/project_a_arm/vision/` |
| `../start_demo.sh` | `~/team16/start_demo.sh` |
| `../jarvis-demo.desktop` | `~/Desktop/jarvis-demo.desktop` |
| `../jarvis-demo-align.desktop`（啟動＋紙張定位） | `~/Desktop/jarvis-demo-align.desktop` |
| `../sync.py` | `~/jarvis_lab_v3/sync.py` |
| `../tools/auto_*.py`、`auto_*.sh` | `~/project_a_arm/` |
| `../tools/paper_align.py`、`paper_align.sh`（紙張定位） | `~/project_a_arm/` |
| `../../voiceprint/*` | `~/jarvis_voiceprint/` |

沒有放上來的東西：

- API 金鑰與 Discord token（`~/team16/jarvis_keys.txt`）：不可上傳，要另外交接。
- 聲紋資料（`~/jarvis_voiceprint/profile.json`、`models/`）：是個人聲音資料，要在現場重新錄。
- 自動校正的原始照片（`~/project_a_arm/vision/shots`，約 520 MB）。
- Python 虛擬環境（`~/project_a_asr`）、資料庫、log 與各次修改前的備份。

## 紙張定位（選用）

手臂的格子（A1–B4、桌面、左右交付區）是用手臂座標教的，不會跟著紙走。紙被推動過（例如重開機、搬桌子之後），手臂就會在錯的地方找東西。

- 啟動時順便對紙：`bash ~/team16/start_demo.sh --align`，或桌面圖示「Jarvis 啟動＋紙張定位」。在手臂回待命點之後、手臂節點啟動之前執行；手臂節點已經在跑時會先問要不要關掉。
- 網頁：手臂停在每張紙上方 400 mm 一直拍照，紫紅色線是紙應該在的位置（空桌參考照 `vision/view_*_reference.png`），黃色箭頭是紙要推的方向；偏差 3 mm 以內變綠色。
- 只試用畫面、不動手臂：`bash ~/project_a_arm/paper_align.sh --replay`。
- 紀錄：`~/project_a_arm/logs/paper_align.log`；每張紙最後一張照片存在 `vision/shots/align_*.png`，結果寫在 `vision/status.json` 的 `paper_align`。
