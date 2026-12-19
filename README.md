# TM-LLM-Robot

以 ROS 2 Humble、Qwen 與 SQLite 實作的智慧工作台助理。Jarvis 可透過文字或連續語音查詢物品、安排搬運，並等待 3D 手臂與 SQLite 回執。

## 快速開始

**期末示範（WSL Ubuntu-22.04，一鍵）**：在 Windows 雙擊 `scripts\run_demo.cmd`，會啟動控制室（8765）、Jarvis（8767）、3D 手臂模擬（8768）與資料庫副本並開啟瀏覽器；關閉視窗即停止。WSL 內可用 `bash scripts/run_demo.sh start|stop|status|reset`。情境回歸測試：`python3 scripts/scenario_test.py --start`（情境在 `scenarios/*.json`）。

在已安裝 ROS 2 Humble 與 colcon 的 Ubuntu-D 中，先進入儲存庫根目錄。本工作區的路徑如下；若 clone 到別處，請改用自己的路徑。

```bash
cd /mnt/d/Robotics/project_a_ws
pwd
```

確認 `pwd` 顯示 Project A 路徑，再執行以下指令。Colcon 只掃描本專案的 `src`。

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

啟動器會建立 SQLite 臨時副本，並啟動控制室、Jarvis、資料庫狀態和 3D 手臂。開啟 [控制室](http://localhost:8765)，選擇 `U_A` 並開始新對話，再輸入「把我的筆放到右交付區」。按 Ctrl+C 結束示範，臨時副本會一併清除。

Jarvis 文字對話需要執行中的 Ollama 與 `qwen3.5:4b`，可用 `ollama list` 確認，或用 `ollama pull qwen3.5:4b` 下載。語音模式另需喚醒模型、Qwen3-ASR 和輸入裝置設定。手冊中的 Ubuntu-D 絕對路徑可換成你的 clone 路徑。

## 工作台共同定義

- [工作台位置規格](docs/WORKBENCH_LOCATION_SPEC.md)定義八格收納 A1–A4、B1–B4、桌面 `Workbrench` 和左右交付 `Place_L`、`Place_R`。
- [預設物品規格](docs/WORKBENCH_DEFAULT_INVENTORY.md)定義筆 A1、橡皮擦 A4、立可帶 B1、筆芯盒 B2。

SQLite 示範初始化、Mock 與 Jarvis 共用這兩份定義。對話中的物品現址與歸位規則會逐輪查詢 Inventory。

## 文件

- [現行配置、修正紀錄與節點檔案索引](docs/CURRENT_WORKSPACE.md)

- [主控台操作指南](docs/CONSOLE_USER_GUIDE.md)與 [3D 模擬畫面](docs/WORKBENCH_LAYOUT.png)
- [工作台操作與交接 PDF](docs/WORKBENCH_HANDOFF.pdf)
- [ROS／HTTP 傳輸規格與交付範例](docs/NODE_API_CONTRACTS.md#交付傳輸範例)
- [手臂 v1 與 3D 模擬器操作](docs/ARM_API_V1.md)
- [TM5 電腦部署與驗收](src/project_a_arm_node/TM5_DEPLOYMENT.md)與[跨裝置 Arm API](docs/CROSS_DEVICE_ARM_API.md)
- [與組員 TM5 控制程式的雙機聯調](docs/TEAM_TM5_LAN_DEPLOYMENT.md)

- [架構圖、語音測試與 ROS 介面](src/project_a_llm/ROS_AGENT.md)
- [Qwen 與 Jarvis 工作台指令格式](src/project_a_llm/QWEN_OUTPUT_FORMAT.md)
- [控制室 Jarvis：語音喚醒、對話打斷、LLM 監控與運行方法](docs/LIVE_CHAT.md)
- [組員聲紋節點：安裝、註冊與主控台操作](docs/VOICE_DETECT_INTEGRATION.md)
- [Jarvis 現行架構圖：語音、查詢、搬運與清理桌面](docs/JARVIS_ARCHITECTURE.svg)
