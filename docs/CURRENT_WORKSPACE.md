# Project A 現行配置、修正紀錄與程式索引

更新於 2026-12-01。本頁依 `D:\Robotics\project_a_ws` 的原始碼、ROS 入口和控制室狀態整理。Ubuntu-D 中的專案根目錄是 `/mnt/d/Robotics/project_a_ws`。

## 現行配置與已完成修正

| 項目 | 現行行為 |
| --- | --- |
| 工作台與使用者 | 員工 A 預設有筆 `P01` 在 A1、橡皮擦 `E01` 在 A4。員工 B 預設有立可帶 `CT01` 在 B1、筆芯盒 `LEAD01` 在 B2。見 [預設物品規格](WORKBENCH_DEFAULT_INVENTORY.md)。 |
| 位置與舊庫遷移 | 八格 A1–A4、B1–B4，桌面 Workbrench，左右 Place_L／Place_R。舊前交付現址待確認，見 [工作台位置規格](WORKBENCH_LOCATION_SPEC.md)。 |
| 助理名稱與使用者身分 | 預設助理名稱為 Jarvis。會話啟用自訂喚醒詞後，助理名稱、待機提示與打斷提示都跟著更新。員工A、員工B是使用者；未指定手動身分支援「我是員工A，幫我拿筆」同句綁定執行及補報身分後自動續做前輪待辦任務。HTTP 快照分別以 `assistant_name`、`actor` 表示。 |
| 打斷播報與串流語音 | 在可打斷的最終播報期間再次叫目前的喚醒詞。助理停止原播報，說「怎麼了？」再收下一句。LLM 串流產出首個完整句即送 TTS 播放，並自動剝除「模擬執行結果…」前綴與內部物品／使用者 ID；`voice_capture.py` 管理[收音與斷句設定](LIVE_CHAT.md#收音與斷句設定)，音訊 worker 依連續音框與動態底噪門檻判定起音及句尾，送 ASR 前自動調整音量。 |
| 搬運與資料庫 | Jarvis 支援單句多物品（「把筆和橡皮擦拿到桌面／放到右邊」）、口語方向與跨輪補答方向（「左邊／右邊」），明確句型直接透過 Fast-Path 規劃，再經 v1 逐件派送。state 依模擬事件更新 SQLite，提交後發布 `/project_a/workbench/arm_result`。兩個交付目的地須明確指定方向。 |
| Ubuntu-D 啟動 | 從 Project A 根目錄建置，使用 `--base-paths src` 限定套件掃描範圍。建置後載入 `install/setup.bash`，再執行 `scripts/chat_demo.py`。 |

詳細操作見[主控台操作指南](CONSOLE_USER_GUIDE.md)。[通訊規格](NODE_API_CONTRACTS.md#交付傳輸範例)包含完整 JSON 與回執欄位。

## ROS 套件與所在目錄

| ROS 套件 | 原始碼目錄 | 用途 |
| --- | --- | --- |
| `project_a_llm` | [src/project_a_llm/](../src/project_a_llm/) | `ament_python` 套件。執行入口在 [setup.py](../src/project_a_llm/setup.py)，Python 原始碼及 HTML 位於 [project_a_llm/](../src/project_a_llm/project_a_llm/)。 |
| `project_a_arm_node` | [src/project_a_arm_node/](../src/project_a_arm_node/) | 獨立跨裝置手臂 `ament_python` 套件（僅依賴 `rclpy`、`std_msgs`），可部署於區網 TM5 電腦或本機橋接。見 [TM5 電腦部署與驗收](../src/project_a_arm_node/TM5_DEPLOYMENT.md)及 [跨裝置機器手臂 API](CROSS_DEVICE_ARM_API.md)。 |
| `workbench_interfaces` | [src/workbench_interfaces/](../src/workbench_interfaces/) | `ament_cmake` 介面套件。由 [CMakeLists.txt](../src/workbench_interfaces/CMakeLists.txt) 建置 [Inventory.srv](../src/workbench_interfaces/srv/Inventory.srv)，提供 `workbench_interfaces/srv/Inventory`。 |
| `voice_detect_node` | 兄弟儲存庫 `../voice-detect/ros2/voice_detect_node/` | 選用的真實聲紋套件。ROS 入口是 `ros2 run voice_detect_node speaker_identity`，原始碼為該套件內的 `voice_detect_node/node.py`，Windows worker 為兄弟儲存庫根目錄的 `voice_app.py`。建置與本機設定見 [真實聲紋整合](VOICE_DETECT_INTEGRATION.md)。 |

`build/`、`install/`、`log/` 分別是 colcon 建置、安裝與日誌目錄。維護時修改 `src/`。以 `--symlink-install` 安裝後，修改中的程式仍須重新啟動節點才會載入。

## 節點、入口與檔案

前兩欄分別是 `ros2 run` 的執行入口與 ROS graph 顯示的節點名稱。未註明套件的入口均屬於 `project_a_llm`。

| 執行入口 | ROS 節點名稱 | 對應檔案 | 用途與啟動方式 |
| --- | --- | --- | --- |
| `admin` | `/workbench_admin` | [admin_node.py](../src/project_a_llm/project_a_llm/admin_node.py)、[console.html](../src/project_a_llm/project_a_llm/console.html) | 示範預設。控制室 HTTP 8765，管理節點、快照、結果及日誌。 |
| `state` | `/workbench_state` | [state_node.py](../src/project_a_llm/project_a_llm/state_node.py) | 示範預設使用 `arm_simulation`。提供 Inventory、發布工作台快照及提交模擬搬運回執。 |
| `arm_sim` | `/workbench_arm_sim` | [arm_sim_node.py](../src/project_a_llm/project_a_llm/arm_sim_node.py)、[arm_sim_core.py](../src/project_a_llm/project_a_llm/arm_sim_core.py)、[arm_sim.html](../src/project_a_llm/project_a_llm/arm_sim.html) | 示範預設。3D 頁與 HTTP 8768，接收手臂 v1 命令及控制，發布狀態和事件。 |
| `chat` | `/workbench_chat` | [chat_node.py](../src/project_a_llm/project_a_llm/chat_node.py)、[chat.html](../src/project_a_llm/project_a_llm/chat.html) | 示範預設，HTTP 8767。處理連續對話、每輪身分、語音流程及工具執行。 |
| `agent` | `/workbench_agent` | [agent_node.py](../src/project_a_llm/project_a_llm/agent_node.py) | 舊單次相容入口，與 `chat` 互斥。接收 `agent/input`，呼叫 Inventory 並發布結果。 |
| `microphone` | `/workbench_microphone` | [microphone_node.py](../src/project_a_llm/project_a_llm/microphone_node.py) | 選用的舊版單次錄音／ASR，將辨識文字送至 `agent/input`。 |
| `speaker` | `/workbench_speaker` | [speaker_node.py](../src/project_a_llm/project_a_llm/speaker_node.py) | 選用的 ROS 語音輸出，接收 `speech/command`。Jarvis 連續對話由其內部 VoiceLoop 播報。 |
| `monitor` | `/workbench_monitor` | [monitor_node.py](../src/project_a_llm/project_a_llm/monitor_node.py) | 選用的 WSLg 監看視窗，訂閱工作台快照。 |
| `mock_speech` | `/workbench_mock_speech` | [mock_speech.py](../src/project_a_llm/project_a_llm/mock_speech.py) | 測試文字轉送。主控台從 `test/utterance` 發布，此節點轉為 `agent/input`。 |
| `mock_speaker` | `/mock_speaker_identity` | [mock_speaker_node.py](../src/project_a_llm/project_a_llm/mock_speaker_node.py) | 測試聲紋與方位。依 ROS 參數發布模擬 `speaker/identity`。 |
| `voice_detect_node speaker_identity` | `/speaker_identity` | `../voice-detect/ros2/voice_detect_node/voice_detect_node/node.py`、[voice_detect_launch.py](../src/project_a_llm/project_a_llm/voice_detect_launch.py) | 選用的真實聲紋。主控台的 `voice_detect` 是管理鍵，啟動的是兄弟套件入口。發布 identity、recognition 和 direction。 |
| `project_a_arm_node robot_node` | `/workbench_arm_robot` | [robot_node.py](../src/project_a_arm_node/project_a_arm_node/robot_node.py)、[robot_executor.py](../src/project_a_arm_node/project_a_arm_node/robot_executor.py)、[driver_base.py](../src/project_a_arm_node/project_a_arm_node/driver_base.py) | 選用的獨立機器人節點。預設開啟區網 HTTP/SSE 8769 與 [remote_panel.html](../src/project_a_arm_node/project_a_arm_node/remote_panel.html)，支援 Dry-Run 或掛載 TM5 驅動。 |
| `project_a_arm_node lan_gateway` | `/workbench_arm_lan_gateway` | [lan_gateway.py](../src/project_a_arm_node/project_a_arm_node/lan_gateway.py)、[lan_http.py](../src/project_a_arm_node/project_a_arm_node/lan_http.py) | 機器人電腦區網閘道（HTTP/SSE 8769 ↔ 同機 `/project_a/arm/v1/*`），供組員自訂 TM5 ROS 2 節點跨區網對接。 |
| `project_a_arm_node lan_client` | `/workbench_arm_lan_client` | [lan_client.py](../src/project_a_arm_node/project_a_arm_node/lan_client.py)、[remote_cli.py](../src/project_a_arm_node/project_a_arm_node/remote_cli.py) | 主控端 ROS 2 跨區網橋接節點（另附純 CLI `remote_cli` 獨立測試工具），預備後續取代 `arm_sim`。 |
| `project_a_arm_node local_panel`／`team_mock` | Windows 本機 Web／`/project_a_arm` | [local_panel.py](../src/project_a_arm_node/project_a_arm_node/local_panel.py)、[team_mock.py](../src/project_a_arm_node/project_a_arm_node/team_mock.py) | 獨立測試 UI 發送 Arm API 與八格 SQLite 快照。TM5 閘道發布狀態並提供庫存與授權服務。假手臂支援 A1–A4、B1–B4。見 [雙機聯調部署](TEAM_TM5_LAN_DEPLOYMENT.md)。 |

## 內部模組、腳本與資料

| 功能 | 主要檔案 |
| --- | --- |
| 對話提示與工具循環 | [chat_core.py](../src/project_a_llm/project_a_llm/chat_core.py) 維護模型提示、工具白名單、明確交付語句與工具結果。 [chat_identity.py](../src/project_a_llm/project_a_llm/chat_identity.py) 處理口述使用者身分及助理自稱。 |
| Jarvis 語音 | [chat_voice.py](../src/project_a_llm/project_a_llm/chat_voice.py) 負責語音狀態、打斷與播放。[chat_audio_worker.py](../src/project_a_llm/project_a_llm/chat_audio_worker.py) 是喚醒與 ASR 子程序，[chat_kws.py](../src/project_a_llm/project_a_llm/chat_kws.py) 負責關鍵詞辨識。[jarvis_tts.py](../src/project_a_llm/project_a_llm/jarvis_tts.py) 管理 TTS 參數（預設常駐極速 Windows `Zhiwei` 男聲、`1.25x`、`-13.5 LUFS` 正規化）與 LRU 快取，[jarvis_tts_worker.py](../src/project_a_llm/project_a_llm/jarvis_tts_worker.py) 提供選用的 `sherpa-onnx` Kokoro v1.1 合成。 |
| 麥克風與聲紋橋接 | [jarvis_microphones.py](../src/project_a_llm/project_a_llm/jarvis_microphones.py) 解析裝置，[jarvis_wasapi.py](../src/project_a_llm/project_a_llm/jarvis_wasapi.py) 以 Windows WASAPI 提供 PCM，[speaker_identity.py](../src/project_a_llm/project_a_llm/speaker_identity.py) 結合聲紋觀測、時間與來源。 |
| 搬運、回執、資料庫 | [chat_actions.py](../src/project_a_llm/project_a_llm/chat_actions.py) 選擇動作後端，[chat_arm.py](../src/project_a_llm/project_a_llm/chat_arm.py) 逐件派送 v1 並等待回執，[arm_tracking.py](../src/project_a_llm/project_a_llm/arm_tracking.py) 提交模擬里程碑。[inventory.py](../src/project_a_llm/project_a_llm/inventory.py) 負責 SQLite 與搬運規則，[workbench_layout.py](../src/project_a_llm/project_a_llm/workbench_layout.py) 定義位置和預設物品。 |
| CLI 與啟動腳本 | `ros2 run project_a_llm inventory` 執行查詢／示範資料初始化，`ros2 run project_a_llm plan` 由 [plan.py](../src/project_a_llm/project_a_llm/plan.py) 執行獨立查物規劃。兩者是 CLI。[chat_demo.py](../scripts/chat_demo.py) 啟動副本示範，[setup_jarvis_voice.py](../scripts/setup_jarvis_voice.py) 安裝喚醒與 Kokoro v1.1 TTS 模型。 |
| 本機資料與測試 | `data/workbench.sqlite3` 是本機 SQLite，`data/workbench.before-ab.sqlite3` 是切換前備份。[config/voice_detect.live.json](../config/voice_detect.live.json) 是聲紋設定範本，實際 profile 留在兄弟儲存庫的 `data/`。[test/](../src/project_a_llm/test/) 包含單元及整合測試。 |

Ollama 是本機推論服務。Jarvis 預設使用 `qwen3.5:4b`，舊 Agent 預設 `qwen3:4b`。語音流程以 sherpa-onnx 偵測喚醒詞、Qwen3-ASR 轉寫，並用 `paplay` 播放合成的 WAV。查 ROS graph 時，以節點表中的 ROS 名稱為準。

主控台（8765）與 `chat`（8767）、`speaker` 預設採用常駐極速 Windows 語音（`Microsoft Zhiwei`、`1.25x`、`-13.5 LUFS` 正規化），亦可在主控台「語音輸出設定」切換選用 Kokoro v1.1；已線上驗證 `GET/POST /api/tts`（儲存、重設、WAV 瀏覽器試聽與本機喇叭試播）回傳 HTTP 200。

## 啟動與檢查

```bash
cd /mnt/d/Robotics/project_a_ws
source /opt/ros/humble/setup.bash
colcon build --base-paths src --symlink-install --packages-select workbench_interfaces project_a_arm_node project_a_llm
source install/setup.bash
python3 scripts/chat_demo.py
```

首次 clone 可依 [README](../README.md#快速開始)先初始化示範 SQLite。控制室在 8765，Jarvis 在 8767，3D 模擬器在 8768。啟動器預設使用 ROS domain 88 和 SQLite 臨時副本。運行中的控制室可直接開啟，停止原啟動程序後可載入新版。

```bash
# 從另一個 Ubuntu-D 終端查詢預設示範。
cd /mnt/d/Robotics/project_a_ws
source /opt/ros/humble/setup.bash
source install/setup.bash
export ROS_DOMAIN_ID=88
ros2 node list
ros2 pkg executables project_a_llm
ros2 service call /project_a/workbench/inventory workbench_interfaces/srv/Inventory '{action: status}'
```

## 驗證紀錄

- 本次以控制室 `GET /api/state` 與 ROS node list 核對實際配置。讀取時 `admin`、`state`、`arm_sim`、`chat`、`speaker` 在線。啟動器預設啟動前四個節點，`speaker` 可另由主控台啟動。
- 現行 Inventory `status` 的示範資料為兩位使用者、四件預設物品與十一個位置。欄位與初始值見[工作台位置規格](WORKBENCH_LOCATION_SPEC.md)和[預設物品規格](WORKBENCH_DEFAULT_INVENTORY.md)。
- 對照主控及聯調 SQLite、新建示範庫與 Windows 聯調 ZIP，初始格位一致。以本機 Qwen 和 ROS 測試，清桌將筆及橡皮擦分別送回 A1、A4；改登記立可帶歸位格後，查詢回傳當時現址，歸位使用新的格號。
- 舊制 SQLite 寫回驗收保留於[兩區兩位使用者驗收](ARM_CHAT_INTEGRATION.md#兩區兩位使用者驗收)。
- 最近一次語音變更有 91 項功能測試通過。Computer 已用虛擬麥克風驗證待機喚醒、打斷、播報「怎麼了？」、續聽及下一輪對話。現場收音、真人聲紋與實體手臂仍待驗收。
