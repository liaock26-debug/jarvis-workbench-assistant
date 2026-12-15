# 跨裝置機器手臂 API 與獨立節點測試指南（Arm API v1 over LAN）

本文件定義**主控電腦（Windows + WSL2 Ubuntu-D）**與**同區網機器人電腦（Ubuntu + ROS 2 + Techman TM5）**之間的跨裝置控制架構、HTTP/SSE API 規格、獨立機器人節點測試流程，以及組員自訂 TM5 ROS 2 節點的對接方式。業務訊息內容沿用 [ARM_API_V1.md](ARM_API_V1.md) 的最新契約：`pick`（限定 `A1–A4, B1–B4` 相機確認）、`place`（限定 `Workbrench, Place_L, Place_R`）、`handover`、`store`（相機掃描 `Workbrench` 並查詢 SQLite 最新 `home_location` 逐件歸位）、`home` 與 `stop`（暫停）／`resume`（續跑）／`abort`（放棄並安全放回）。

**組員實機對接交接步驟、Python 驅動骨架與驗收清單請見 [TEAMMATE_HANDOFF.md](../src/project_a_arm_node/TEAMMATE_HANDOFF.md)**。位置 ID 以 [工作台位置規格](WORKBENCH_LOCATION_SPEC.md) 為準。到現場安裝請照 [TM5 電腦部署與驗收](../src/project_a_arm_node/TM5_DEPLOYMENT.md)。`lan_client` 會自動將主機 SQLite `/project_a/workbench/state`（含動態變更之預設位置）即時同步至機器人端 `/api/arm/v1/inventory`，並將實機與 DryRun 里程碑寫回主機 SQLite。

[組員雙機聯調部署](TEAM_TM5_LAN_DEPLOYMENT.md) 提供主控本機 UI、SQLite 物品快照、組員 `retrieve` 和實機授權的獨立測試流程。TM5 閘道的 `enable_workbench` 啟用 `GET/POST /api/arm/v1/inventory`，以及同機的 `/project_a/workbench/state`、`/inventory`、`/arm_authorize`。此配置需建置 `workbench_interfaces`，收納位置使用單件格位 `A1–A4`、`B1–B4`。

---

## 1. 架構設計：為何採用「區網 HTTP/SSE 閘道 ＋ 標準 ROS 2 v1 Topic」

主控台運行於 Windows + WSL2（預設為 Hyper-V NAT 網路），跨電腦直接使用 ROS 2 DDS 多播／UDP 容易受 NAT 轉址、Windows 防火牆動態埠阻擋或雙機系統時鐘微小誤差影響。因此 `project_a_arm_node` 套件將**跨網段傳輸**與**機器人端 ROS 2 控制**解耦：

```mermaid
flowchart LR
  subgraph PC1["主控端電腦 (Windows / WSL2)"]
    CLI["瀏覽器測試頁 / remote_cli\n(階段一：免 ROS 直接跨機測試)"]
    LC["lan_client (ROS 2 節點)\n訂閱/發布本機 /project_a/arm/v1/*"]
    MAIN["主控台 Chat + State\n(階段二：直接取代 arm_sim)"]
    MAIN -.->|本機 ROS 2 Topic| LC
  end

  subgraph PC2["同區網機器人電腦 (Ubuntu + ROS 2)"]
    GW["lan_gateway 或 robot_node 內建閘道\nHTTP REST + SSE (0.0.0.0:8769)"]
    EXEC["手臂執行 ROS 2 節點 (二選一)\n1. 獨立測試節點 robot_node\n2. 組員自訂 TM5 ROS 2 節點"]
    TM["TM5 ROS Driver\n(/send_script, /set_io, /feedback_states)"]
    GW <-->|同機標準 ROS 2 Topic\n/project_a/arm/v1/*| EXEC
    EXEC <--> TM
  end

  CLI <-->|同區網 TCP 8769\nPOST command/control + SSE event/state| GW
  LC <-->|同區網 TCP 8769\n自動重連與訊息補齊| GW
```

### 這套架構的三個關鍵好處

1. **組員的 TM5 ROS 2 節點零網路負擔**：組員在機器人電腦上只需收發標準 ROS 2 `std_msgs/msg/String`（`/project_a/arm/v1/command`、`control`、`event`、`state`），不需自己寫 HTTP、WebSocket 或處理防火牆。
2. **無實機也能立即跨裝置聯調**：在組員完成 TM5 軌跡前，機器人電腦（或任一台同區網筆電）可直接執行 `ros2 run project_a_arm_node robot_node`，用內建 `DryRunDriver` 完整測試跨裝置 `pick`、`place`、`handover`、`home`、急停與故障回報。
3. **無縫銜接階段二（取代主控台 `arm_sim`）**：主控端啟動 `lan_client` 後，遠端機器人在 WSL2 本機看起來就跟原本的 `/project_a/arm/v1/*` 完全一樣，後續串接主控台只需將模擬器切換為 `lan_client` 並啟用實機回執追蹤。

> 若兩台電腦皆為原生 Ubuntu 有線區網且想走純 ROS 2 DDS，由於 `robot_node` 與組員節點本身就是標準 `/project_a/arm/v1/*` 節點，只需設為相同 `ROS_DOMAIN_ID`（並把 `enable_lan_api:=false`）即可直接互通。

---

## 2. 套件安裝與建置（主控端與機器人電腦通用）

`src/project_a_arm_node` **只依賴 `rclpy` 與 `std_msgs`**，不依賴 Ollama、SQLite、ASR 或 `workbench_interfaces`，可直接單獨複製此資料夾到組員的 TM5 電腦建置：

```bash
cd /mnt/d/Robotics/project_a_ws   # 機器人電腦則進入組員自己的 workspace
source /opt/ros/humble/setup.bash
colcon build --base-paths src --symlink-install --packages-select project_a_arm_node
source install/setup.bash
```

包含四個執行入口：

| 執行入口 | ROS 節點名稱 | 執行電腦 | 用途 |
| --- | --- | --- | --- |
| `robot_node` | `/workbench_arm_robot` | 機器人電腦 | 獨立機器人節點（預設 `DryRunDriver`，可掛載 TM5 Driver），預設同時開啟 `0.0.0.0:8769` 區網 API |
| `lan_gateway` | `/workbench_arm_lan_gateway` | 機器人電腦 | 當**組員使用自己獨立寫的 ROS 2 節點**時啟動，負責將 `0.0.0.0:8769` 轉接至機器人電腦本機 `/project_a/arm/v1/*` |
| `lan_client` | `/workbench_arm_lan_client` | 主控電腦 (WSL2) | 將遠端 `http://<機器人IP>:8769` 映射回主控端本機 `/project_a/arm/v1/*` ROS 2 Topic |
| `remote_cli` | （非 ROS 程序，純 CLI） | 任一電腦 (Windows/WSL) | 免啟動 ROS 即可跨區網測試 `health`、`handover`、`pick`、`place`、`home`、`estop` |

---

## 3. 階段一：跨裝置機器手臂獨立測試步驟

假設機器人電腦在區網的 IP 為 `192.168.1.50`。以 `ip -4 -brief address` 查詢實際 IP，並確認主控電腦可連入 TCP `8769`。共用區網請使用部署指南的 Token 和來源 IP 設定。

### 3.1 在機器人電腦啟動節點（二選一）

**情境 A：先用我們提供的獨立機器人節點測試跨裝置控制（免接實機）**

```bash
source /opt/ros/humble/setup.bash
source install/setup.bash
ros2 run project_a_arm_node robot_node --ros-args -p lan_host:=0.0.0.0 -p lan_port:=8769
```

**情境 B：搭配組員自訂的 TM5 ROS 2 節點**

```bash
# 終端 1：啟動組員的 TM5 ROS 2 節點（訂閱 /project_a/arm/v1/command 與 control，發布 event 與 state）
ros2 run <teammate_pkg> <teammate_tm5_node>

# 終端 2：啟動跨裝置區網閘道（同一個 ROS_DOMAIN_ID）
ros2 run project_a_arm_node lan_gateway --ros-args -p lan_host:=0.0.0.0 -p lan_port:=8769
```

> **注意**：同一個 `ROS_DOMAIN_ID` 下不可同時啟動 `robot_node` 與組員的執行節點，避免兩個節點同時消費同一筆搬運命令。

### 3.2 從你的主控電腦跨區網發送指令（三種方式）

#### 方法 1：直接用瀏覽器開啟跨裝置測試台（最直覺）

在你的 Windows 瀏覽器開啟 `http://192.168.1.50:8769/`：
- 若啟動有設 `auth_token`，輸入相同 Token 後按「連線／套用 Token」。
- 即時查看機器人 ROS 2 節點是否 `ONLINE`、目前 `state` / `phase`、持物狀態與**雙機時鐘偏差**。
- 選擇物品（如 `P01`）、來源（如 `A1`）、目的地（如 `Workbrench` 或 `Place_R`），直接點擊 **HANDOVER**、**PICK**、**PLACE**、**HOME** 或 **緊急停止 ESTOP**，右側會透過 SSE 即時串流每一筆 `/project_a/arm/v1/event`。

#### 方法 2：使用 `remote_cli` 命令列測試（支援 Windows / WSL）

```bash
# 1. 檢查區網延遲、雙機時鐘差與機器人 ROS 2 節點在線狀態
ros2 run project_a_arm_node remote_cli --url http://192.168.1.50:8769 health

# 2. 測試完整搬移 handover（把 P01 從 A1 搬到 Workbrench，並即時串流階段直到完成）
ros2 run project_a_arm_node remote_cli --url http://192.168.1.50:8769 handover \
  --object P01 --source A1 --target Workbrench

# 3. 拆開測試 pick 與 place
ros2 run project_a_arm_node remote_cli --url http://192.168.1.50:8769 pick --object CT01 --source B1
ros2 run project_a_arm_node remote_cli --url http://192.168.1.50:8769 place --object CT01 --target Place_R

# 4. 空夾爪回待命姿態 home
ros2 run project_a_arm_node remote_cli --url http://192.168.1.50:8769 home

# 5. 緊急停止與解除鎖定
ros2 run project_a_arm_node remote_cli --url http://192.168.1.50:8769 estop
ros2 run project_a_arm_node remote_cli --url http://192.168.1.50:8769 reset-stop
```

在 Windows PowerShell 將 `PYTHONPATH` 指向 `D:\Robotics\project_a_ws\src\project_a_arm_node`，即可執行 `python -m project_a_arm_node.remote_cli ...`。有 Token 時用 `--token` 或環境變數 `PROJECT_A_ARM_TOKEN`。

#### 方法 3：在 WSL2 啟動 `lan_client`，用本機 ROS 2 Topic 控制遠端機器人

```bash
# Ubuntu-D 終端 1：將遠端機器人橋接回本機 ROS 2
ros2 run project_a_arm_node lan_client --ros-args -p remote_url:=http://192.168.1.50:8769

# Ubuntu-D 終端 2：直接監聽本機 ROS 2 事件與心跳
ros2 topic echo /project_a/arm/v1/event
```

---

## 4. 跨裝置區網 HTTP + SSE API 規格（埠號預設 `8769`）

### 4.1 安全性與標頭規則

- **區網來源限制**：預設僅接受本機、RFC1918 私有區網（`192.168.0.0/16`、`10.0.0.0/8`、`172.16.0.0/12`）、Link-Local 與 Tailscale/ZeroTier CGNAT（`100.64.0.0/10`）之連線，公開網際網路 IP 回傳 `403`。
- **防跨站偽造標頭**：所有 `POST` 請求必須攜帶 `Content-Type: application/json` 與 `X-Project-A-Arm: 1`（最大 16384 bytes）。
- **選用 Token 驗證**：若啟動時設定 `auth_token`，`/api/arm/v1/*` 的讀取、SSE 與發送請求皆須帶 `X-Arm-Token`，否則回 `401`。靜態測試頁 `GET /` 可由區網先開啟並輸入 Token。

### 4.2 端點總表

| 方法與路徑 | 用途 | 成功狀態碼与回覆重點 |
| --- | --- | --- |
| `GET /` | 跨裝置測試與監控網頁 | `200` 單檔 HTML |
| `GET /api/arm/v1/health` | 連線健康度、伺服器時間、執行器狀態 | `200` `{"ok":true,"server_time":...,"executor_online":true,"boot_id":...,"state":"IDLE",...}` |
| `GET /api/arm/v1/state` | 最新 `/project_a/arm/v1/state` 快照與事件 | `200` 含 `state_snapshot`、`events`、`latest_stream_id` |
| `GET /api/arm/v1/events?after_stream_id=N` | 增量查詢 `stream_id > N` 的事件 | `200` `{"events":[{"stream_id":...,"event":{...}}],"latest_stream_id":...}` |
| `GET /api/arm/v1/stream?after_stream_id=N` | **SSE 即時串流**（支援 `Last-Event-ID`） | `200` `text/event-stream`，推送 `event: arm_event` 與 `event: arm_state` |
| `POST /api/arm/v1/command` | 發送 `handover` / `pick` / `place` / `home` | JSON 見 [ARM_API_V1.md](ARM_API_V1.md) 第 3 節。接受回 `202 accepted`，拒絕回 `409 rejected`。閘道缺少訂閱端或新鮮心跳時回 `503`。 |
| `POST /api/arm/v1/control` | 發送 `emergency_stop` / `cancel` / `reset_stop` / `reset_fault` | JSON 見 [ARM_API_V1.md](ARM_API_V1.md) 第 4 節。成功回 `202 control_completed`，拒絕回 `409`。有控制訂閱端時，軟體停止可在心跳過期時轉發。 |
| `POST /api/arm/v1/config` | 調整 `DryRunDriver` 延遲或注入單次故障 | 僅 `DryRunDriver` 啟用時有效；實機驅動或純 `lan_gateway` 回 `400` |

獨立閘道若在 `ack_timeout_sec`（預設 2 秒）內未收到執行端事件，會回 `202 dispatched`。請用相同 `request_id` 追蹤後續回執。

---

## 5. 組員 TM5 ROS 2 節點對接規格（兩種實作法）

對面組員收到我們的命令時，重點欄位如下（位置使用 A1–A4、B1–B4、Workbrench、Place_L、Place_R）：

- **`handover`**：`{"schema_version":"1.0","request_id":"...","command":"handover","sent_at":...,"timeout_sec":120,"user_id":"U_A","object_id":"P01","source_location":"A1","target_location":"Workbrench"}`
- **`pick`**：`{"schema_version":"1.0","request_id":"...","command":"pick","sent_at":...,"timeout_sec":120,"object_id":"P01","source_location":"A1"}`
- **`place`**：`{"schema_version":"1.0","request_id":"...","command":"place","sent_at":...,"timeout_sec":120,"object_id":"P01","target_location":"Place_R"}`
- **`home`**：`{"schema_version":"1.0","request_id":"...","command":"home","sent_at":...,"timeout_sec":30}`

### 方式一（推薦組員採用）：繼承 `ArmHardwareDriver`，免寫狀態機與 JSON 驗證

組員只需寫一個 Python 類別繼承 `project_a_arm_node.driver_base.ArmHardwareDriver`，在各動作階段呼叫 TM5 的 `/send_script`、`/set_io` 與視覺定位；所有 `request_id` 去重、狀態機、`seq`、10 Hz 心跳與區網 API 都由 `robot_node` 自動處理：

```python
from project_a_arm_node.driver_base import ArmDriverError, ArmHardwareDriver


class Tm5ArmDriver(ArmHardwareDriver):
    is_physical = True  # 成功完成時自動標記 physical_completion=True

    def verify_source(self, object_id, source_location, ctx):
        ctx.check()
        # 呼叫相機定位確認來源區域有指定物品，若無則拋出：
        # raise ArmDriverError("OBJECT_NOT_FOUND", f"{object_id} not at {source_location}")
        return {"method": "tm_vision", "confidence": 0.96, "frame_id": "tm_base"}

    def approach_source(self, object_id, source_location, evidence, ctx):
        ctx.check()
        # 送 PTP/Line 至來源上方安全高度並等待 feedback_states 到位

    def descend_pick(self, object_id, source_location, evidence, ctx): ...
    def grasp(self, object_id, source_location, ctx): ...
    def verify_grasp(self, object_id, source_location, ctx): ...
    def lift(self, object_id, source_location, ctx): ...
    def move_to_target(self, object_id, target_location, ctx): ...
    def descend_place(self, object_id, target_location, ctx): ...
    def release(self, object_id, target_location, ctx): ...
    def verify_place(self, object_id, target_location, ctx): ...
    def retreat(self, object_id, target_location, ctx): ...
    def home(self, ctx): ...

    def on_emergency_stop(self):
        # 立即對 TM5 送出 StopAndClearBuffer() / 停止腳本
        pass
```

啟動時指定 `driver_class` 即可：

```bash
ros2 run project_a_arm_node robot_node --ros-args \
  -p driver_class:=teammate_tm5_pkg.tm5_driver:Tm5ArmDriver \
  -p lan_port:=8769
```

### 方式二：組員完全自訂獨立 ROS 2 節點（C++ 或 Python 皆可）

若組員已有獨立的 ROS 2 節點，只需遵循 [ARM_API_V1.md](ARM_API_V1.md) 四個 Topic，並在同機啟動 `lan_gateway`：

1. **訂閱**：
   - `/project_a/arm/v1/command`（`std_msgs/msg/String`，Reliable / Volatile / depth 10）
   - `/project_a/arm/v1/control`（同上）
2. **發布**：
   - `/project_a/arm/v1/state`（`std_msgs/msg/String`，Reliable / **Transient Local** / depth 1，**至少每 1 秒一次、建議 10 Hz**；超過 3 秒未更新主控會判定離線）
   - `/project_a/arm/v1/event`（`std_msgs/msg/String`，Reliable / Volatile / depth 100）
3. **里程碑回報順序**（供後續主控台 `state` 節點更新 SQLite 位置）：
   - 收到命令立刻發 `accepted`（含原始 `request` 物件）→ 視覺確認發 `object_found` → 夾起抬高後發 `pick_completed` → 放下並確認後發 `place_completed`（`verified: true`）→ 退回安全高度後發 `task_completed`（`outcome: "SUCCEEDED"`, `simulated: false`, `physical_completion: true`, `terminal: true`）。

---

## 6. 階段二預留：串接主控台取代 `arm_sim` 的步驟

當跨裝置獨立測試驗證完畢後，要將實機串回 `8765` 主控台與 Jarvis 連續對話，只需三處最小變更（通訊契約完全不必重寫）：

1. **`admin_node.py` / `console.html`**：新增遠端手臂連線設定（`remote_url`，啟動 `project_a_arm_node` 的 `lan_client`），並與 `arm_sim` 互斥（確保同一 domain 只有一個 v1 手臂提供者）。
2. **`arm_tracking.py`**：將目前僅接受 `simulated is True` 擴充為支援實機事件（`simulated is False`），並透傳實機的 `physical_completion`。
3. **`state_node.py` / `chat_arm.py` / `chat_actions.py`**：支援 `arm_backend = "v1_real"`，當實機回報 `physical_completion=true` 時回傳真實完成狀態給 Jarvis 語音播報。
