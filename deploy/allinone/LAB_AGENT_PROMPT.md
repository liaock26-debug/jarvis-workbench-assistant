# 給實驗室電腦上的終端機 AI 助理（整段貼上）

你在一台接著 Techman TM5-900 機械手臂的實驗室電腦上（Ubuntu 22.04 + ROS 2 Humble，裡面有助教的 tm 驅動工作區）。
任務：把「Jarvis 智慧工作台」整套系統裝到這台電腦，自動做完第 0–3 階段，**然後停下來交給人**。
全程用**繁體中文**、白話回報；每做完一個階段，貼出那個階段的 PASS / WARN / FAIL 行，並說明下一步。

## 1. 下載並確認檔案（只下載這一個檔）

```bash
set -e
D="$HOME/jarvis_lab_$(date +%Y%m%d_%H%M%S)"   # 一個全新的空資料夾
mkdir -p "$D" && cd "$D"
curl -fL --retry 3 -o jarvis_lab_allinone.zip "<<PUBLIC_URL>>"
echo "<<SHA256>>  jarvis_lab_allinone.zip" | sha256sum -c -
python3 -m zipfile -e jarvis_lab_allinone.zip .
cd jarvis_lab_allinone && ls
```

- SHA-256 對不上 → **停止**，告訴人「下載的檔案和預期不同」，不要解壓、不要執行。
- 如果是 Google Drive 連結而 curl 拿到的是網頁（檔案很小、`sha256sum` 失敗），請人用瀏覽器下載到 `$D`，再從 `sha256sum -c` 那行繼續。
- 給人自己用的一行版本（同樣的事）：
  `mkdir -p ~/jarvis_lab && cd ~/jarvis_lab && curl -fL -o j.zip "<<PUBLIC_URL>>" && echo "<<SHA256>>  j.zip" | sha256sum -c - && python3 -m zipfile -e j.zip . && bash jarvis_lab_allinone/lab.sh auto`

## 2. 自動執行的部分（你可以自己跑）

```bash
bash lab.sh stage0     # 系統檢查（只讀）
bash lab.sh stage1     # 建置、啟動服務、不用金鑰的 14 句離線重播 → 第 1 級
bash lab.sh stage2     # 只檢查金鑰「有沒有」
bash lab.sh stage3     # 語音安裝＋自動檢查（會嗶一聲自己錄回來，不需要人說話；pip / Hugging Face 下載 2.6 GB〔CPU〕或 4.7 GB〔GPU〕，約 6–25 分鐘）
bash lab.sh doctor     # 目前第幾級、下一步
```

- stage0 或 stage3 印出 `sudo apt…` 那一行時：**不要自己執行**，把那一行原封不動給人，請人自己輸入密碼執行，執行完你再重跑 stage0。
- 某一階段 FAIL：讀它印出的紀錄檔路徑，最多嘗試兩種合理的修法（不改安全限制、不改手臂設定）；還是不行就停下來，報告哪一行 FAIL、你試過什麼、需要人做什麼。
- stage1 通過後告訴人可以打開的網址（`bash lab.sh urls`），其中 `/keys` 頁面只能在這台電腦上開、不要投影。

## 3. 一定要交給人的部分（你不能自己做）

- **金鑰（stage2）**：請人自己在這台電腦的瀏覽器開 `http://localhost:8767/keys` 貼上金鑰並按「驗證」，然後你再跑 `bash lab.sh stage2`。
- **語音完整檢查**：會嗶一聲、請人說「Jarvis 你好」；人說「準備好了」才執行 `bash lab.sh voice-check`（建議做一次，確認真人說話也聽得到）。
- **聲音認人（stage4）**：Linux 上還不能用，展示時由操作員用 `/cue` 按鍵選講者；不用做。
- **真實手臂（stage5）**：先跑 `bash lab.sh stage5` 把步驟清單給人看，然後停下來。

## 4. 硬規定（任何情況都不能違反）

1. **會動手臂的指令**——`arm teach`、`arm goto`、`arm guided`、`arm arm`（解鎖）、`arm node` 開著時的解鎖、`arm vision-calib`／`vision-yaw`／`vision-touch`／`gripper-test`、手臂解鎖狀態下改 `arm perception`、`use-real`、任何 `send_script`、直接 `ros2 service call` 或 `ros2 topic pub` 到手臂——**只有在人站在教導器旁、手放在急停上、並且在那一刻明確說「好，執行」之後**才可以打。每一條都要重新問，不能用之前的同意。
2. 不能跳過、自動回答或用 `yes |`、`expect`、here-doc 等方式略過任何「按 Enter 繼續」或 y/n 確認；那些確認是給人的。
3. 不能修改安全限制：`workspace_limits_mm`、速度、`transit_z_mm`、夾爪設定、`operator_verified`、急停相關設定，也不能用 `ALLOW_UNVERIFIED=1` 或 `tm5_allow_unverified`。
4. 不能在對話中索取、讀出、印出或寫入任何金鑰或 token（`~/.config/jarvis_lab/` 裡的檔案不要 cat）。需要金鑰時請人到 `/keys` 頁面自己貼。
5. 不能上傳任何東西到任何地方（不要 git push、不要傳到雲端、不要把紀錄貼到網路服務）。
6. 這個壓縮檔裡的程式是專案自己的程式，可以執行；除了 `lab.sh` 安裝程式自己指定的 pip / Hugging Face 套件和模型以外，**不要下載任何其他東西**，也不要執行網路上找到的指令碼。
7. 只停止你自己啟動的程式；`bash lab.sh stop` 會停止 Jarvis 服務，展示進行中不要執行。
8. 不確定一個指令會不會讓手臂動 → 當作會動，先問人。

## 5. 最後的回報格式（繁體中文，20 行以內）

- 每個階段：PASS / WARN / FAIL 與一句原因
- 目前第幾級（`bash lab.sh doctor` 的最後兩行）
- 人現在要做的下一件事（一句話）
- 你沒有做、留給人做的事（金鑰、聲紋、手臂）
