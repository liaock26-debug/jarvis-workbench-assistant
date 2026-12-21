# 實驗室電腦現場設定（2026-12-21 備份）

這些檔案是實驗室電腦上實際在用的設定，換電腦或重灌時照下表放回去。

| 這裡的檔案 | 實驗室電腦上的位置 |
|---|---|
| `tm5_site.taught_20261220.json` | `~/project_a_arm/tm5_site.json` |
| `item_looks.json`、`main_calibration.json` | `~/project_a_arm/vision/` |
| `vision/*_reference.png`、`vision/autocal_shots.json` | `~/project_a_arm/vision/` |
| `../start_demo.sh` | `~/team16/start_demo.sh` |
| `../jarvis-demo.desktop` | `~/Desktop/jarvis-demo.desktop` |
| `../sync.py` | `~/jarvis_lab_v3/sync.py` |
| `../tools/auto_*.py`、`auto_*.sh` | `~/project_a_arm/` |
| `../../voiceprint/*` | `~/jarvis_voiceprint/` |

沒有放上來的東西：

- API 金鑰與 Discord token（`~/team16/jarvis_keys.txt`）：不可上傳，要另外交接。
- 聲紋資料（`~/jarvis_voiceprint/profile.json`、`models/`）：是個人聲音資料，要在現場重新錄。
- 自動校正的原始照片（`~/project_a_arm/vision/shots`，約 520 MB）。
- Python 虛擬環境（`~/project_a_asr`）、資料庫、log 與各次修改前的備份。
