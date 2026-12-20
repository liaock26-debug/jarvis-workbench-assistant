1. USB 上的 arm_lab_bundle 資料夾複製到實驗室電腦家目錄（只有 zip 時：python3 -m zipfile -e arm_lab_bundle.zip ~），執行 bash ~/arm_lab_bundle/install.sh
2. bash ~/project_a_arm/start.sh discover（只讀、不會動）→ 照最後的「下一步」做，通常是另開視窗：start.sh driver
3. 你站在教導器旁、鍵盤放手邊：start.sh check → teach floor home A1 A4 B1 B4 Workbrench#1 Workbrench#2 Place_L Place_R
4. start.sh goto A1 逐點檢查 → guided → verify → node → arm（之後 Jarvis 就能動手臂）
5. 筆電控制室把手臂切到「實體手臂（arm_lan）」，網址 http://<這台電腦IP>:8769、token arm-jarvis-demo；細節見 docs/ARM_BRINGUP.md
（選用）相機：1–5 都穩了才做 start.sh gripper-test、vision-reference、vision-calib … 再 perception verify；出事就 perception off
