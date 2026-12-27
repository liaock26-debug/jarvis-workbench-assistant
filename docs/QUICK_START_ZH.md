# 中文快速開始

[← 回到專案首頁](../README.md)

Jarvis 是工作台的語音助理：聽懂中文指令、認出說話的人、需要時先問物主，再讓手臂搬東西並用相機檢查結果。
這一頁說明怎麼在自己的電腦上跑起來，並列出所有說明文件。

## 1. 一鍵啟動模擬（不需要手臂、金鑰、麥克風）

需要 Ubuntu 22.04（Windows 可用 WSL）、ROS 2 Humble 和 `colcon`。

```bash
git clone https://github.com/liaock26-debug/jarvis-workbench-assistant.git
cd jarvis-workbench-assistant
bash scripts/run_demo.sh fg
```

第一次會自動建置；按 Ctrl+C 停止。也可以用 `bash scripts/run_demo.sh start|stop|status|reset` 在背景執行。

> 使用 WSL 時，請把專案放在 Linux 的家目錄，不要放在 `/mnt/c`。放在 Windows 磁碟會慢很多，可能超過 150 秒的啟動時限。

Windows 使用者也可以雙擊 `scripts\run_demo.cmd`，它會在 WSL 的 Ubuntu-22.04 裡啟動並開啟瀏覽器；關閉視窗即停止。

| 網址 | 內容 |
|---|---|
| <http://localhost:8767/stage> | 展示畫面，下方選 A 或 B 後打字 |
| <http://localhost:8767> | Jarvis 對話與詳細紀錄 |
| <http://localhost:8768> | 3D 數位分身 |
| <http://localhost:8765> | 控制室 |

在展示畫面依序試這幾句（不需要語言模型）：

1. 員工A：`把立可帶拿到桌面` → 立可帶是員工B的，Jarvis 會先問員工B
2. 員工B：`可以` → 手臂開始搬
3. 員工A：`把我的筆拿到桌面` → 自己的東西，直接搬
4. 員工A：`清理桌面` → 筆放回原位，員工B的立可帶留著

## 2. 加上自由對話與 Discord

對話使用 **Gemini 3.1 Flash-Lite**。打開 <http://localhost:8767/keys>，貼上自己的 Gemini 金鑰和 Discord bot token，頁面上有申請步驟。沒有金鑰或網路中斷時，會改用內建規則理解固定句型。

（早期版本用本機 Ollama 的 `qwen3.5:4b` 對話，現在仍可用環境變數 `PROJECT_A_CHAT_MODEL` 切換。）

## 3. 加上語音

語音辨識是 Qwen3-ASR，安裝方式見 [Jarvis 語音環境安裝](VOICE_ENV_SETUP.md)。

## 4. 自己逐步建置

```bash
sudo apt-get install icu-devtools pulseaudio-utils
source /opt/ros/humble/setup.bash
colcon build --base-paths src --symlink-install --packages-select workbench_interfaces project_a_arm_node project_a_llm
source install/setup.bash
export PROJECT_A_DB="$PWD/data/workbench.sqlite3"
if [ ! -e "$PROJECT_A_DB" ]; then
  ros2 run project_a_llm inventory --init-demo
fi
python3 scripts/chat_demo.py
```

`chat_demo.py` 會用資料庫的臨時副本啟動控制室、Jarvis、資料庫狀態節點和 3D 手臂；按 Ctrl+C 結束後，副本會一併清除。

## 5. 測試

```bash
python3 scripts/scenario_test.py --start --stop
python3 -m pytest src/project_a_arm_node/test src/project_a_llm/test
```

情境檔在 `scenarios/*.json`。沒有金鑰時，需要 Gemini 的情境會自動略過。

> 其他文件裡的 `/mnt/d/Robotics/project_a_ws` 是開發電腦的路徑，請換成你自己的資料夾。

## 工作台共同定義

- [工作台位置規格](WORKBENCH_LOCATION_SPEC.md)定義八格收納 A1–A4、B1–B4、桌面 `Workbrench` 和左右交付 `Place_L`、`Place_R`。
- [預設物品規格](WORKBENCH_DEFAULT_INVENTORY.md)定義筆 A1、橡皮擦 A4、立可帶 B1、筆芯盒 B2。

SQLite 示範初始化、Mock 與 Jarvis 共用這兩份定義。對話中的物品現址與歸位規則會逐輪查詢 Inventory。

## 文件

- [現行配置、修正紀錄與節點檔案索引](CURRENT_WORKSPACE.md)

- [主控台操作指南](CONSOLE_USER_GUIDE.md)與 [3D 模擬畫面](WORKBENCH_LAYOUT.png)
- [工作台操作與交接 PDF](WORKBENCH_HANDOFF.pdf)
- [ROS／HTTP 傳輸規格與交付範例](NODE_API_CONTRACTS.md#交付傳輸範例)
- [手臂 v1 與 3D 模擬器操作](ARM_API_V1.md)
- [TM5 電腦部署與驗收](../src/project_a_arm_node/TM5_DEPLOYMENT.md)與[跨裝置 Arm API](CROSS_DEVICE_ARM_API.md)
- [與組員 TM5 控制程式的雙機聯調](TEAM_TM5_LAN_DEPLOYMENT.md)

- [架構圖、語音測試與 ROS 介面](../src/project_a_llm/ROS_AGENT.md)
- [Qwen 與 Jarvis 工作台指令格式](../src/project_a_llm/QWEN_OUTPUT_FORMAT.md)
- [控制室 Jarvis：語音喚醒、對話打斷、LLM 監控與運行方法](LIVE_CHAT.md)
- [組員聲紋節點：安裝、註冊與主控台操作](VOICE_DETECT_INTEGRATION.md)
- [Jarvis 現行架構圖：語音、查詢、搬運與清理桌面](JARVIS_ARCHITECTURE.svg)
