@echo off
chcp 65001 >nul
rem 智慧工作台示範（Windows 雙擊即可）：在 WSL Ubuntu-22.04 啟動控制室、資料庫、3D 手臂模擬與 Jarvis。
rem   run_demo.cmd            前景啟動並開啟瀏覽器；按 Ctrl+C 或關閉此視窗即停止
rem   run_demo.cmd start      背景啟動後返回（需另外執行 run_demo.cmd stop 停止）
rem   run_demo.cmd stop       停止示範
rem   run_demo.cmd status     顯示狀態與網址
rem   run_demo.cmd reset      資料庫、3D 世界、協調紀錄重設為初始值
rem   run_demo.cmd test       執行情境回歸測試（scenarios\*.json）
rem   run_demo.cmd check      場地檢查（約 1 分鐘，只讀不改狀態）：每項 PASS/WARN/FAIL 與修正方法
rem   run_demo.cmd voiceprint 前景啟動「真實聲紋模式」（雙麥克風聲紋節點 + Jarvis 依聲紋決定使用者）並開啟瀏覽器
rem   run_demo.cmd start --voiceprint   背景啟動真實聲紋模式；stop / status 同上
rem   run_demo.cmd camera 照片.png      前景啟動並讓 3D 手臂「拍照」時使用這張照片（可再加 --voiceprint）
rem   run_demo.cmd voiceprint --camera 照片.png   真實聲紋模式 + 模擬相機照片；start / restart 也可加 --camera 照片
setlocal
set "REPO=%~dp0.."
set "ACTION=%~1"
if "%ACTION%"=="" (
  wsl.exe -d Ubuntu-22.04 --cd "%REPO%" --exec bash scripts/run_demo.sh fg --open
) else if /i "%ACTION%"=="voiceprint" (
  wsl.exe -d Ubuntu-22.04 --cd "%REPO%" --exec bash scripts/run_demo.sh fg --open --voiceprint %2 %3 %4 %5
) else if /i "%ACTION%"=="camera" (
  wsl.exe -d Ubuntu-22.04 --cd "%REPO%" --exec bash scripts/run_demo.sh fg --open --camera %2 %3 %4 %5
) else if /i "%ACTION%"=="test" (
  wsl.exe -d Ubuntu-22.04 --cd "%REPO%" --exec python3 scripts/scenario_test.py --start
) else (
  wsl.exe -d Ubuntu-22.04 --cd "%REPO%" --exec bash scripts/run_demo.sh %*
)
set "CODE=%ERRORLEVEL%"
if "%ACTION%"=="" pause
if /i "%ACTION%"=="voiceprint" pause
if /i "%ACTION%"=="camera" pause
exit /b %CODE%
