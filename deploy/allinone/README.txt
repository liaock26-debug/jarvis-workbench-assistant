Jarvis 智慧工作台：實驗室電腦一台搞定（Ubuntu 22.04 + ROS 2 Humble）

最快的用法（人自己做）：
  bash lab.sh auto        自動做完第 0–3 階段，然後停下來告訴你下一步
  bash lab.sh doctor      現在第幾級、下一步做什麼

交給終端機 AI 助理：把 LAB_AGENT_PROMPT.md 整段貼給它。

等級：
  第 1 級  鍵盤 /cue 展示 + 3D 模擬手臂（不用金鑰、不用網路、不用麥克風）
  第 2 級  加上語音：bash lab.sh stage3（下載 2.6–4.7 GB，自動檢查），建議再 bash lab.sh voice-check（人說「Jarvis 你好」）
  （聲音認人在 Linux 上還不能用：用 /cue 按鍵選講者）
  真實手臂 bash lab.sh stage5 列出步驟；每個會動手臂的步驟都要人在教導器旁、手放急停

金鑰：瀏覽器開 http://localhost:8767/keys 自己貼上（存在 ~/.config/jarvis_lab/keys.env，權限只有自己能讀）。
手臂閘道：只聽本機 127.0.0.1:8769；token 第一次執行時隨機產生並存在 ~/.config/jarvis_lab/arm_token。
  要用自己的 token：export ARM_TOKEN=<自訂值> 之後再執行 lab.sh（兩邊會用同一個）。
  若真的要讓別台電腦連進來：export ARM_HOST=0.0.0.0（同時一定要換掉 token）。

說明文件：TM-LLM-Robot/docs/（ARM_BRINGUP.md 手臂、ONSITE_SETUP.md 現場、DEMO_SCRIPT.md 台詞、ONSITE_KEYS.md /cue 按鍵）。
