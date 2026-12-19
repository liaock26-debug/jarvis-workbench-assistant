# 手臂搬運通訊契約 v1 與 3D 模擬驗收

通訊版本 1.0。文件更新於 2026-12-04。這份文件供主控、手臂與視覺組獨立對接。本機模擬器實作可測試命令、回報與錯誤流程；**跨區網連接實體 TM5 電腦與獨立機器人節點／組員自訂 ROS 2 節點的操作與 HTTP/SSE 橋接規格請見 [CROSS_DEVICE_ARM_API.md](CROSS_DEVICE_ARM_API.md)**。3D 模型使用示意連桿與逆運動學，不是 TM5 官方 CAD、控制器軌跡或碰撞驗證。

主要使用入口是 **Jarvis 連續語音對話**，不是舊版單次 Agent。連續對話經 LLM／Inventory 規劃後，使用本文件的 handover API 逐件搬運，等待模擬手臂與 DB 回執再回覆。總圖見 [現行架構](NODE_ARCHITECTURE.md)，完整連動規則見 [ARM_CHAT_INTEGRATION.md](ARM_CHAT_INTEGRATION.md)。

舊配置的寫回驗收紀錄見 [兩區兩位使用者驗收](ARM_CHAT_INTEGRATION.md#兩區兩位使用者驗收)。

### 控制指令速查

以下指令皆有共同必填欄位 `schema_version`、`request_id`、`command`、`sent_at`；各指令完整 JSON 見第 3、4 節。組員實機對接範本見 [TEAMMATE_HANDOFF.md](../src/project_a_arm_node/TEAMMATE_HANDOFF.md)。

| 指令 | 發送 Topic 尾碼 | 額外必填／選填欄位 | 用法與區域限制 |
| --- | --- | --- | --- |
| handover | /command | object_id、source_location、target_location | pick + place 組合；來源限 `A1–A4, B1–B4`，目標限 `Workbrench, Place_L, Place_R` |
| pick | /command | object_id、source_location | 限定來源 `A1–A4, B1–B4`；相機先確認（找到發 `object_found` 並夾取；無此物回 `OBJECT_NOT_FOUND` 且 DB 改 `UNKNOWN`） |
| place | /command | object_id、target_location | 限定目標 `Workbrench, Place_L, Place_R`；放下並確認後更新 DB |
| store | /command | 選填 `object_ids`（預設空=全部） | 相機先掃描 `Workbrench`（發 `workspace_scanned` 回報空桌面／未知異物），查 SQLite 最新 `home_location` 逐件歸位 `A1–B4` 並更新 DB |
| home | /command | 無 | 空夾爪回待命姿態，不是重新校正 |
| photo（2026-12-19 新增） | /command | location（固定 `Workbrench`） | 空夾爪移到教好的「桌面拍照姿態」、觸發手眼相機、回待命姿態；**照片本身不走 ROS，另外以 HTTP 送到主控 `/api/camera`**。見 3.4 節 |
| （選填欄位）hints | /command | pick／place／handover：單一物件；store：`{object_id: hint}` | 從照片登記的新物品附上的夾取提示（`name_en`、`xy_mm`、`yaw_deg`、`width_mm`），手臂從沒教過這件物品時用；模擬器忽略。見 3.5 節 |
| stop | /control | 無 | 緊急暫停目前運動（進入 `PAUSED`，夾爪維持原狀不鬆開） |
| resume | /control | 無 | 從 `PAUSED` 繼續執行當前任務 |
| abort | /control | 無 | 放棄暫停／進行中任務；若夾爪持物則自動安全放回原位／工作區並更新 DB，再回 `HOME`（`outcome="ABORTED"`） |
| emergency_stop | /control | 無 | 硬體級軟體急停鎖定 `ESTOP`；持物不釋放 |
| cancel | /control | target_request_id | 取消指定活動任務；持物不釋放 |
| reset_stop | /control | 無 | 解除 `ESTOP`/`PAUSED` 鎖定，不自動移動 |
| reset_fault | /control | 無 | 解除 `FAULT` 鎖定，不續跑 |

Topic 前綴固定為 `/project_a/arm/v1`。模型目前以工作台工具間接呼叫 handover；表中其他低階指令由 3D 頁／ROS API 操作，不代表全部都已開放成 LLM 工具。

## 1. 分工與架構

```mermaid
flowchart LR
  C[主控／任務規劃] -->|arm/v1/command| A[手臂任務狀態機]
  O[操作員／停止控制] -->|arm/v1/control| A
  A -->|arm/v1/event| C
  A -->|arm/v1/state 心跳| C
  A <-->|辨識請求／物品與姿態證據| V[手臂端視覺模組]
  A <-->|規劃／執行／夾爪感測| D[手臂與夾爪控制器]
  A -->|取物／放置確認／任務終態| R[State 資料登記與回執]
  R -->|workbench/arm_result| C
  subgraph SIM[目前可執行的替身]
    S[workbench_arm_sim] --> W[離線 WebGL 3D 視窗]
    S --> T[時間驅動狀態機＋虛擬物品世界]
  end
```

實機整合時，手臂組在 A 中實作真實辨識、座標轉換、可達性／路徑檢查、動作、感測驗證與停止機制；主控只描述「哪個物品、從哪裡、到哪裡」。視覺組與控制器內部的二進位影像／關節資料不經此 JSON 業務 Topic。模擬器以虛擬世界查詢代替鏡頭，以延遲與插值代替控制器，使用相同外部契約。

必須先共同確認：標籤與座標表、相機／手臂座標轉換、辨識門檻、物件抓取姿態、夾爪感測標準、實機安全狀態、硬體停止鏈與上電恢復程序。這些不能以模擬成功取代驗收。

## 2. 四個固定 Topic

| Topic | 方向 | 型別／QoS | 用途 |
| --- | --- | --- | --- |
| `/project_a/arm/v1/command` | 主控 → 手臂 | std_msgs/msg/String，reliable、volatile、depth 10 | pick、place、handover、home |
| `/project_a/arm/v1/control` | 操作員／主控 → 手臂 | String，reliable、volatile、depth 10 | emergency_stop、reset_stop、cancel、reset_fault |
| `/project_a/arm/v1/event` | 手臂 → 主控 | String，reliable、volatile、depth 100 | 接受、拒絕、階段、找到物品、取物／放物完成、任務終態 |
| `/project_a/arm/v1/state` | 手臂 → 監控／主控 | String，reliable、transient_local、depth 1 | 目前狀態；模擬器 10 Hz 心跳 |

JSON 放在 String.data，不是自訂 ROS message。所有端點使用同一 ROS_DOMAIN_ID；每個 domain 僅一個手臂 v1 提供者。**模擬器與實體控制器不能同時接收同一組命令 Topic。** 建議實機與模擬分開 domain，不靠 simulated 欄位阻止誤送。

停止控制採不同 Topic，模擬狀態機不做阻塞 sleep，每 20 ms tick，因此可在辨識或運動期間處理停止。這仍是 ROS／網路／程序層的軟體停止，沒有硬即時保證；實機緊急停止必須由獨立硬體與控制器安全機制實作，此 Topic 不能取代它。

## 3. 動作定義

| command | 必填動作欄位 | 動作邊界／成功判準 |
| --- | --- | --- |
| pick | object_id、source_location | 鏡頭確認來源物品 → 接近 → 下降 → 夾持 → 驗證夾持 → 抬起；物品留在夾爪 |
| place | object_id、target_location | 必須已持有該物品 → 移到目的地 → 下降 → 釋放 → 驗證放置 → 退開；夾爪空 |
| handover | object_id、source_location、target_location | 完整 pick + place 的單一任務；表示從來源搬到目的地，**不是與人接觸交接** |
| home | 無物品／位置欄位 | 回到預先定義的待命姿態；夾爪須空；不等於重做編碼器原點、手眼校正或控制器 homing |

同一時間只允許一個動作。忙碌時回 BUSY，不排隊。多物品必須逐件等待 task_completed 再送下一個。handover 的來源與目的地不可相同。A1–A4、B1–B4 每格一件。Workbrench 和兩個交付區可放多件。模擬畫面會錯開同一區的物品模型，沒有堆疊或碰撞物理。

### 3.1 完整搬移請求

```json
{
  "schema_version":"1.0",
  "request_id":"move-20261123-001",
  "command":"handover",
  "sent_at":1795392000.0,
  "timeout_sec":120,
  "user_id":"U_A",
  "object_id":"P01",
  "source_location":"A1",
  "target_location":"Workbrench"
}
```

| 共同欄位 | 規則 |
| --- | --- |
| schema_version | 必填字串，僅接受 1.0 |
| request_id | 必填非空字串，≤128 字元；每個新意圖用新 ID，重送同意圖使用完全相同 JSON |
| command | 必填精確枚舉 |
| sent_at | 必填有限 Unix 秒數；執行端收到時允許最多舊 10 秒、未來 2 秒，主機需同步時間 |
| timeout_sec | 動作可選數字 1–300，預設 120 秒；自 accepted 起算整個動作，包含影像與夾爪延遲 |
| user_id | 動作可選字串，≤64 字元；只追蹤來源，不是授權驗證 |
| object_id／位置欄位 | 動作需要時必填非空字串，≤128 字元；不需要的欄位不可出現 |

不接受未定義欄位、NaN／Infinity 或 bool 假裝數值。精確位置見 [工作台位置規格](WORKBENCH_LOCATION_SPEC.md)。v1 及舊指令轉接都要求精確位置，舊收納代碼（含 `C`）或單寫 `交付區` 會回 `UNKNOWN_LOCATION`。上方時間是範例，測試時換成當前 time.time()。

### 3.2 拆開取物與放物

```json
{"schema_version":"1.0","request_id":"pick-001","command":"pick","sent_at":1795392000.0,"timeout_sec":30,"object_id":"P01","source_location":"A1"}
```

```json
{"schema_version":"1.0","request_id":"place-001","command":"place","sent_at":1795392010.0,"timeout_sec":30,"object_id":"P01","target_location":"Place_R"}
```

等待 pick 的 task_completed.outcome=SUCCEEDED 後再送 place；pick_completed 只是中間里程碑，不要用它提前併發另一個命令。持物狀態下再 pick／handover／home 會拒絕；先 place 才能做下一次取物或回原點。

### 3.3 回原點

```json
{"schema_version":"1.0","request_id":"home-001","command":"home","sent_at":1795392020.0,"timeout_sec":30}
```

模擬待命 TCP 為 [0,0.28,0.42] m。真實控制器的「校正／歸零」必須由手臂組定義獨立的上電校正程序，不能透過此 home 偷換成高風險的重新校正。

### 3.4 拍桌面照片 photo（2026-12-19 新增，可選擴充）

使用者說「Jarvis，看一下桌上有什麼」時，主控送出：

```json
{"schema_version":"1.0","request_id":"photo-001","command":"photo","sent_at":1795392030.0,"timeout_sec":120,"user_id":"U_A","location":"Workbrench"}
```

| 項目 | 規則 |
| --- | --- |
| 必填 | 共同欄位＋ `location`，目前只接受 `Workbrench`（其他值回 `UNKNOWN_LOCATION`）；不可帶 object_id／source_location／target_location |
| 前提 | IDLE 且夾爪空（持物回 `GRIPPER_OCCUPIED`），與 home 相同 |
| 動作 | 移到**事先教好、固定不變的拍照姿態**（桌面正上方）→ 觸發手眼相機 → 回待命姿態。拍照姿態必須和平面校正時完全相同，否則像素換算的座標失準 |
| 照片怎麼送 | **不經 ROS topic**。相機收圖程式（在 Windows、WSL 外執行）把原始影像 `POST http://127.0.0.1:<chat port>/api/camera`，body 是影像位元組，`Content-Type: image/jpeg`（或 png／webp），可加 `X-Camera-Source: 名稱`。主控只接受本機請求，上限 8 MB（`PROJECT_A_CAMERA_MAX_BYTES`） |
| 事件 | accepted → phase_changed（模擬器：`MOVING_TO_PHOTO_POSE`、`CAPTURING`、`RETURNING_HOME`）→ **選填** `photo_captured` → `task_completed`（`object_id=null`）。主控以 task_completed 判斷動作完成，再等一張「比這次請求新」的照片（最多 15 秒，`PROJECT_A_CAMERA_WAIT`） |
| photo_captured（選填） | `location`、`delivered`（照片是否已送達主控）、`image_bytes`、`reason`、`evidence`。真實手臂可以不發；若發 `delivered=false`，主控不再等 15 秒，直接回報看不到桌面 |
| 失敗 | 相機逾時回 `CAMERA_TIMEOUT`（FAILED）。手臂不支援 photo（回 `INVALID_COMMAND`）或手臂串聯關閉時，主控改用收件匣裡 30 秒內的最新照片（`PROJECT_A_CAMERA_MAX_AGE`），沒有就說「我現在看不到桌面」且不登記任何東西 |

`project_a_arm_node.protocol.validate_message(..., allow_photo=True)` 才接受 photo；預設（含 `lan_gateway`、`robot_executor`）仍拒絕，實體手臂端要自己實作後再開啟。模擬器拍照姿態 TCP 為 [0,-0.21,0.48] m，並把 `PROJECT_A_SIM_CAMERA_IMAGE` 指定的圖檔（每次重讀）用同樣的 `/api/camera` 送給主控。

模擬器找主控埠的順序：`PROJECT_A_CHAT_PORT` → `CHAT_PORT` → `PROJECT_A_STACK_INFO` 指向的 stack.json 裡的 `chat_port` → 8767。示範時最簡單的用法是 `scripts/run_demo.sh start --camera <照片>`（Windows：`scripts\run_demo.cmd camera <照片>`），它會設定 `PROJECT_A_SIM_CAMERA_IMAGE`、`PROJECT_A_STACK_INFO`，若 `config/vision_calibration.json` 存在（且沒另設 `PROJECT_A_VISION_CALIBRATION`）也一併載入平面校正，並在啟動與 `status` 時印出「模擬相機」一行。`GET /api/camera` 只回狀態不回影像：`available`、`vision{module, fake, fake_path, calibration_path, calibrated, calibration_error, sim_camera_image}`，有照片時另有 `age_sec`、`source`、`mime`、`size`、`received_at`。

### 3.5 新物品的夾取提示 hints（2026-12-19 新增，選填）

從照片登記的物品（id 形如 `N01`）在 pick／place／handover／store 命令裡多帶 `hints`，讓從沒教過這件物品的手臂找得到、夾得起來：

```json
{"schema_version":"1.0","request_id":"move-002","command":"handover","sent_at":1795392040.0,"object_id":"N01","source_location":"A2","target_location":"Workbrench",
 "hints":{"name_en":"scissors","xy_mm":[0.0,460.0],"yaw_deg":90.0,"width_mm":15.0}}
```

```json
{"schema_version":"1.0","request_id":"store-002","command":"store","sent_at":1795392050.0,"object_ids":["P01","N01"],
 "hints":{"N01":{"name_en":"scissors","xy_mm":[0.0,460.0],"yaw_deg":90.0,"width_mm":15.0}}}
```

| 欄位 | 意義 |
| --- | --- |
| name_en | 視覺模型給的英文名，≤64 字（給手臂端的辨識器參考） |
| xy_mm | 拍照當時在**手臂基座座標**桌面平面上的中心 [x, y]（mm），由平面校正換算；物品之後被搬過就只是「最後看到的位置」 |
| yaw_deg | 夾爪閉合方向（基座 XY 平面，自 +X 轉向 +Y，折到 (-90, 90]） |
| width_mm | 夾爪要夾住的短邊寬度（mm，請自行加間隙） |

規則：hints 全部欄位選填；未知欄位、非數字、超出範圍（xy_mm 各 ±5000、yaw_deg ±360、width_mm 0–1000、store 最多 32 個物件）回 `INVALID_REQUEST`；home／photo／retrieve 帶 hints 也回 `INVALID_REQUEST`。示範種子物品（P01 等）不帶 hints。模擬器不使用 hints。若實體手臂端的驗證程式尚未更新，主控可設 `PROJECT_A_ARM_HINTS=0` 暫停送出 hints。

## 4. 控制命令：停止、取消與恢復

control Topic 使用相同 schema_version、request_id、sent_at，**不接受 timeout_sec、user_id 或動作位置欄位**。

```json
{"schema_version":"1.0","request_id":"stop-001","command":"emergency_stop","sent_at":1795392002.0}
```

```json
{"schema_version":"1.0","request_id":"cancel-001","command":"cancel","sent_at":1795392002.0,"target_request_id":"move-20261123-001"}
```

```json
{"schema_version":"1.0","request_id":"reset-stop-001","command":"reset_stop","sent_at":1795392010.0}
```

```json
{"schema_version":"1.0","request_id":"reset-fault-001","command":"reset_fault","sent_at":1795392010.0}
```

| 指令 | 語意 |
| --- | --- |
| emergency_stop | 立即停止後續模擬軌跡更新、鎖定 ESTOP；有效動作收到 STOPPED 終態；保留當下夾持與位置，不自動開爪 |
| cancel | 只取消 target_request_id 所指的目前動作；發 CANCELED，回 IDLE，保留夾持；實機需實作受控停止 |
| reset_stop | 僅 ESTOP 可用；清除軟體鎖定回 IDLE，不續跑舊任務、不自動釋放物品 |
| reset_fault | 僅 FAULT 可用；清除錯誤鎖定，不續跑或搬動物品 |

emergency_stop 不因 sent_at 過期而拒絕，但仍需正確格式。重送同一 stop ID 會重播舊結果，不是新的停止意圖；解除鎖定後要再次停止必須用新 ID。實機 reset_stop/reset_fault 只能在操作員確認安全、控制器允許時接受；模擬器只是驗證軟體流程，不驗證硬體狀態。

## 5. 狀態機與事件順序

```mermaid
stateDiagram-v2
  [*] --> IDLE
  IDLE --> BUSY: 接受動作
  BUSY --> IDLE: SUCCEEDED / CANCELED
  BUSY --> FAULT: FAILED
  IDLE --> ESTOP: emergency_stop
  BUSY --> ESTOP: emergency_stop / STOPPED
  FAULT --> ESTOP: emergency_stop
  ESTOP --> IDLE: reset_stop
  FAULT --> IDLE: reset_fault
```

handover 的 phase 順序：

```text
VERIFYING_SOURCE → APPROACHING_SOURCE → DESCENDING_PICK → GRASPING
→ VERIFYING_GRASP → LIFTING → MOVING_TO_TARGET → DESCENDING_PLACE
→ RELEASING → VERIFYING_PLACE → RETREATING → IDLE
```

pick 走前六段；place 走後五段；home 走 HOMING。事件順序為 accepted → 多個 phase_changed，來源確認後 object_found，抬起後 pick_completed，放下且確認後 place_completed，最後 task_completed。每個 accepted 動作只產生一次新的 task_completed；重送可重播同一終態。

### 5.1 共同事件外層

```json
{"schema_version":"1.0","boot_id":"boot-uuid","seq":3,"timestamp":1795392001.5,"simulated":true,"request_id":"move-20261123-001","event":"object_found","state":"BUSY","phase":"VERIFYING_SOURCE","object_id":"P01","location":"A1","evidence":{"method":"simulated_camera","confidence":1.0,"frame_id":"workbench","position_m":[-0.22,0.38,0.04]},"terminal":false}
```

boot_id 在每次程序啟動改變；seq 在該 boot 遞增；timestamp 為發布時間；simulated 區分模擬。confidence=1 是模擬真值，不是實際模型準確率。實機可保留 evidence 的位置／信心欄位，method 應標明真實感測來源；不得用模擬證據當實機驗證。

| event | 額外欄位／判斷方式 |
| --- | --- |
| accepted | command、request（完整原始命令）、terminal=false；只代表接受，不代表找到物品；state 使用 request 建立任務帳本 |
| rejected | error={code,message}、terminal=true；這次提交被拒絕，不表示同 ID 原有效任務已被終止 |
| phase_changed | progress（0–1 的階段比例，非精確時間百分比）、terminal=false |
| object_found | object_id、location、evidence；通過來源影像檢查 |
| pick_completed | object_id、source_location、held_object；取物並抬起完成 |
| place_completed | object_id、target_location、verified=true；釋放且放置檢查通過 |
| photo_captured（選填，photo 專用） | location、delivered、image_bytes、reason、evidence；相機已拍照，`delivered` 表示照片是否已送達主控 `/api/camera` |
| task_completed | outcome、command、object_id（home 為 null）、object_location、held_object、error、physical_completion、terminal=true |
| control_completed | command、held_object、terminal=true；只完成控制請求，原動作終態是另一事件 |

成功例：

```json
{"schema_version":"1.0","boot_id":"boot-uuid","seq":17,"timestamp":1795392017.0,"simulated":true,"request_id":"move-20261123-001","event":"task_completed","state":"IDLE","phase":"RETREATING","outcome":"SUCCEEDED","command":"handover","object_id":"P01","object_location":"Workbrench","held_object":null,"error":null,"physical_completion":false,"terminal":true}
```

task_completed 的 phase 保留最後執行階段，下一個 state 心跳會顯示 IDLE／FAULT／ESTOP。模擬器的 physical_completion 永遠 false；主控不得將模擬成功當作實機完成。實機完成須由真實控制器＋感測驗證後定義 physical_completion=true。

### 5.2 錯誤分流

```json
{"schema_version":"1.0","boot_id":"boot-uuid","seq":5,"timestamp":1795392002.0,"simulated":true,"request_id":"move-20261123-001","event":"task_completed","state":"FAULT","phase":"VERIFYING_SOURCE","outcome":"FAILED","command":"handover","object_id":"P01","object_location":"A1","held_object":null,"error":{"code":"OBJECT_NOT_FOUND","message":"Object not observed at requested source"},"physical_completion":false,"terminal":true}
```

| code | 意義／建議處理 |
| --- | --- |
| OBJECT_NOT_FOUND | 鏡頭未在要求來源找到指定物品，可能移位；不做取物、不更新目的地 |
| CAMERA_TIMEOUT | 辨識來源失聯／逾時；檢查相機後再建立新任務 |
| GRASP_FAILED | 夾取驗證失敗；不要宣稱已拿到；模擬物品保留來源 |
| PLACE_VERIFICATION_FAILED | 已釋放但鏡頭無法確認；模擬世界物品已在目的地，但任務 FAILED，不能回滾宣稱仍在手上 |
| SINGULARITY | 偵測／注入奇點風險，停止軌跡進入 FAULT |
| CONTROL_DEVIATION | 非預期控制偏差，停止軌跡進入 FAULT |
| TIMEOUT | 整筆動作超過 timeout_sec，保留實際停下時的持物／位置 |
| EMERGENCY_STOP／CANCELED | 分別是 STOPPED／CANCELED 終態原因 |

拒絕而未接受的錯誤：INVALID_JSON、INVALID_REQUEST、UNSUPPORTED_VERSION、INVALID_COMMAND、STALE_REQUEST、ID_CONFLICT、BUSY、STOP_LATCHED、FAULT_LATCHED、UNKNOWN_LOCATION、GRIPPER_OCCUPIED、NOT_HOLDING_OBJECT、INVALID_STATE、NOT_ACTIVE。舊協定轉接格式錯誤另有 INVALID_LEGACY_COMMAND。

只看 outcome 不足以決定恢復方式；必須同時看 held_object、object_location、phase 與 error。停止／失敗後沒有自動重試；先確認狀態、解除鎖定，持物時以新 place 處理。真實位姿或持物不確定時應進人工復原，不把模擬器已知的真值當作實機必然已知。

## 6. state 心跳

```json
{
  "schema_version":"1.0","boot_id":"boot-uuid","timestamp":1795392006.0,
  "simulated":true,"state":"BUSY","phase":"LIFTING","seq":9,
  "active_request_id":"move-20261123-001","command":"handover",
  "held_object":"P01","gripper":"CLOSED","tcp_position_m":[-0.22,0.38,0.20],
  "frame_id":"workbench","error":null,"last_request":null,"progress":0.455,
  "objects":{"P01":"GRIPPER","E01":"A4","CT01":"B1","LEAD01":"B2"},
  "locations":{
    "A1":[-0.28,0.44,0.04],"A2":[-0.16,0.44,0.04],"A3":[-0.28,0.32,0.04],"A4":[-0.16,0.32,0.04],
    "B1":[0.16,0.44,0.04],"B2":[0.28,0.44,0.04],"B3":[0.16,0.32,0.04],"B4":[0.28,0.32,0.04],
    "Workbrench":[0,-0.21,0.04],"Place_L":[-0.55,-0.12,0.04],
    "Place_R":[0.55,-0.12,0.04]
  },
  "config":{"vision_sec":1.5,"motion_sec":1.8,"gripper_sec":0.7,"fault":"none"},
  "world_source":"demo"
}
```

tcp_position_m 為 [x,y,z] 米，workbench 的原點在機座桌面，+X 向右、+Y 向後、+Z 向上。從工作檯正前方看，A／B 依序在手臂後方，中央工作檯在手臂前方，兩個交付區分別在左、右側；不包含可拿去實機用的工具姿態或關節角。模擬快照另含 active_request（完整原始動作 JSON，閒置時 null），供視窗顯示與辨識掃描定位。IDLE 時 active_request_id/command/progress=null，last_request 為最近終態摘要 {request_id,outcome,error}。objects、locations、config、world_source 是模擬器診斷欄位；真實端可以不提供，主控核心不能依賴它們當影像資料庫。

目前 Chat 與 state 以 **3 秒**未收到心跳判斷離線；Chat 停止派新任務，state 將活動任務標記 uncertain。不能因此推論手臂已停。boot_id 改變時視為執行器重啟，重新確認物品與夾爪；不要直接重送未確認完成的舊搬運。

## 7. 去重、事件遺失與失敗恢復

- 同 request_id、完全相同 JSON（包含 sent_at）會重播該請求最後事件，附 replayed=true，不重新執行。seq 不改變，接收端用 boot_id+seq 去重。
- 同 ID 不同內容回 ID_CONFLICT，不改原任務。重新下達新的意圖需新 ID。
- 模擬器只保存本次啟動最近 1024 個請求（不淘汰活動請求）；沒有持久化 exactly-once 保證，過期 cache 或重啟後不可假設仍記得舊 ID。
- BUSY 拒絕會被記住；等空閒後以新 request_id 提交。HTTP 202／accepted 不代表成功。
- event 非持久化歷史。晚加入先讀 state 的 active_request_id/last_request；不確定時重送相同請求取得最後回報。Web 模擬頁額外提供最近 300 筆事件，不是正式持久任務帳本。
- 實機正式上線前，主控／執行器應另做持久 task ledger 與重啟復原。本原型沒有解決跨重啟去重與網路分割下的物理完成判斷。

## 8. 主控與 Inventory 的邊界

1. Inventory 規劃來源／目的地，不代表真實物品在該處。
2. 手臂先 vision verify；object_found 後才可移動夾爪取物。
3. pick_completed 表示物品已在夾爪，不能把它登記成已在目的地。
4. 模擬連動模式由 state 接收 verified=true 的 place_completed，交易更新目的地；Chat 還須等 task_completed=SUCCEEDED 與資料庫回執才宣告模擬完成。
5. FAILED／STOPPED／CANCELED 保留已確認里程碑；已釋放但未確認放置則記 UNKNOWN，不能宣稱物品仍在原處。

**現行 3D 連動已接回 Chat 與 SQLite。** state 設定 arm_tracking=true、simulate_motion=false；Inventory 回傳 arm_backend=v1_sim，Chat 使用 v1 handover 逐件執行。模擬器本身仍不直接寫 DB。細節、回執 JSON 與恢復方式見 [連動規格](ARM_CHAT_INTEGRATION.md)。舊一般派送仍只回「已派送」；實機回報尚未部署。

### 8.1 資料庫完成回執（連續對話使用）

`/project_a/workbench/arm_result` 由 **state** 發布、Chat 訂閱，型別 std_msgs/msg/String，reliable／volatile／depth 100。它與手臂的 event 不同：此回執代表對應的資料庫交易已完成。必須以 boot_id＋request_id 關聯，不能只看最近一筆訊息。

`store` 的回執以 `database_locations` 記錄 SQLite 已確認的 `object_id → 格位`，例如 `{"P01":"A1","LEAD01":"B2"}`。單件歸位時也填 `database_location`，多件或無歸位時該欄為 `null`。若逐件 `place_completed` 漏收，state 可依成功、已確認執行的 `task_completed.store_result.stored_objects` 補寫個別物品，並核對工作區來源、物品範圍、預設格和格位占用。缺少可信放置證據時會回報資料庫未能確認，不直接用預設格推定現址。

發送端從 Inventory 取得 `source_location` 與 `target_location` 後，可依 [交付傳輸範例](NODE_API_CONTRACTS.md#交付傳輸範例) 串接 v1。驗收交付成功須收到 `terminal=true`、`execution="completed"`，且 `database_location` 等於請求的 `target_location`。`accepted` 事件只代表手臂接件；`running` 回執表示資料庫已處理到中間階段。早期 `running` 回執可能省略 `outcome`、`milestone` 及 `physical_completion`。

```json
{"schema_version":"1.0","boot_id":"boot-uuid","request_id":"move-20261123-001","simulated":true,"execution":"completed","outcome":"SUCCEEDED","error":null,"database_location":"Workbrench","terminal":true,"milestone":"task_completed","physical_completion":false}
```

| execution | 意義 |
| --- | --- |
| running | 已接受或中間里程碑，尚未完成 |
| completed | 任務成功且資料庫已確認，Chat 可宣告模擬完成 |
| failed | 手臂任務失敗、取消或停止；看 outcome 與 error |
| tracking_error | 來源／資料庫位置衝突、或缺少確認里程碑；不能宣告完成 |
| uncertain | 手臂離線或節點重啟，結果不確定；不自動重試 |

取物後登記 GRIPPER；放置驗證通過後登記目的地；已釋放但放置不確定時登記 UNKNOWN。手臂組只發布 v1 event／state，不應冒充 state 發布此回執。連續對話每件預設最多 120 秒、整批最多 300 秒，遇錯停止後續項目；API 本身 timeout_sec 仍允許 1–300 秒。

## 9. 從主控台啟動 3D 模擬器

在 Ubuntu-D 更新建置後，重啟主控台：

```bash
cd /mnt/d/Robotics/project_a_ws
source /opt/ros/humble/setup.bash
colcon build --base-paths src --symlink-install --packages-select workbench_interfaces project_a_arm_node project_a_llm
source install/setup.bash
python3 scripts/chat_demo.py
```

Windows 開啟 [主控台](http://localhost:8765)，在節點管理啟動 **3D 手臂模擬**。上方顯示 3D 視窗，也可 [另開 3D 頁](http://localhost:8768)。若剛啟動時內嵌頁拒絕連線，等節點就緒後按重新載入模擬視窗。WebGL 需可用；資源全部內嵌，不依賴 CDN／網路下載。

獨立啟動：

```bash
ros2 run project_a_llm arm_sim --ros-args -p port:=8768
```

參數：port 預設 8768；accept_legacy 預設 false。admin 的 arm_port 預設 8768；chat_demo 可用 PROJECT_A_ARM_PORT 改埠。只需測模擬器時不必啟動 Ollama、ASR 或實體鏡頭。

操作順序：

1. 按「重設示範物品」回到 P01=A1、E01=A4、CT01=B1、LEAD01=B2；或「載入工作台快照」複製目前登記位置到虛擬世界。
2. 選物品 P01、來源 A1、目的地 Place_L，按「搬移 HANDOVER」。
3. 觀察辨識等待、手臂接近、夾爪閉合、物品隨夾爪移動、釋放／影像確認與退開；事件區依序顯示里程碑。
4. 拆開測試：pick 後等待成功，再 place；空夾爪時測 home。
5. 調辨識／移動／夾爪延遲（0.1–10 秒）並套用，再測下一筆動作。
6. 選擇「沒有找到物品」「鏡頭辨識逾時」「夾取失敗」「放置後無法確認」「接近奇點」「控制偏差」並套用。故障在下一個 accepted 動作消耗一次，只在相關階段觸發；例如 home 沒有影像辨識階段。
7. 動作中按緊急停止：軌跡凍結、ESTOP 鎖定、任務 STOPPED；解除後不續跑。若夾住物品，以 place 放下。
8. 事件記錄與狀態可核對 request_id、phase、error、夾爪與物品位置。關閉瀏覽器不會取消後端任務；使用控制按鈕或停止節點。

世界第一次收到 workbench/state 時可初始化；開始使用後不隨後續資料庫快照自動跳動，避免物品瞬移。重設世界只允許閒置、未鎖定且空夾爪。節點停止／重啟會丟失模擬任務、世界與去重紀錄；不模擬掉電後物理恢復。

### 9.1 舊 Agent 命令轉接

主控台在模擬節點停止時勾「接收舊版 Agent 的搬運命令」，下次啟動帶 accept_legacy=true。它額外訂閱 `/project_a/arm/command`，把 place_object/return_object 轉為 v1 handover，task_id 當 request_id。這僅是相容測試轉接；請只在隔離 domain 使用。

要讓舊 Chat／Agent 發出搬運命令，state 必須是**一般派送**；模擬搬運模式只改 DB，不發手臂命令。chat_demo 已使用 DB 副本；先停止 state、選一般派送、再啟動。只有啟用轉接才讓舊命令進入模擬器。

舊 Chat／Agent 不會等待新的 v1 終態，因此清理桌面一次派多物件時，第二件可能被 BUSY 拒絕。此相容路徑目前限**逐筆單件測試**；完整多件任務調度需主控依 v1 終態排序，不能把此限制當作實機可忽略的行為。

## 10. 模擬 Web API（localhost:8768）

僅接受本機 Host／Origin。POST JSON 需 `Content-Type: application/json`、`X-Arm-Sim: 1`，最大 16384 bytes。

| 方法／路徑 | JSON／回覆 |
| --- | --- |
| GET / | 單檔 WebGL 3D 頁 |
| GET /api/state | 第 6 節快照 + events（最近 300 筆）、accept_legacy、snapshot_available |
| POST /api/command | 與 v1 command 完全相同 JSON；202 回 accepted／重播事件，拒絕 409 回 rejected |
| POST /api/control | 與 v1 control 相同；202 回 control_completed／重播事件，拒絕 409 |
| POST /api/config | {"vision_sec":1.5,"motion_sec":1.8,"gripper_sec":0.7,"fault":"none"}，欄位可部分提供；200 {"config":完整設定} |
| POST /api/world | {"source":"demo"} 或 {"source":"snapshot"}；200 {"ok":true}，不寫 DB |

錯誤大小／格式 400、來源不符 403、不存在端點 404。HTTP 直接呼叫與 ROS 共享同一個狀態機、ID cache 與事件發布，不另外建立模擬任務。故障選項為 none/object_not_found/camera_timeout/grasp_failed/place_verification_failed/singularity/control_deviation。

admin 的 POST /api/control 新增 node=arm_sim 與選填 bool accept_legacy；GET /api/state 新增 arm_port，nodes.arm_sim.mode=isolated 或 legacy。停止 arm_sim 終止整個模擬程序，並非協定內有回執的急停；要測 STOPPED 請用 v1 control。

## 11. ROS 使用範例

先啟動模擬器與監聽端，再發送。以下 Python 使用新的時間與 ID，直接測 v1，不經自然語言模型：

```python
import json, time, uuid
import rclpy
from std_msgs.msg import String

rclpy.init()
node = rclpy.create_node("arm_api_client")
pub = node.create_publisher(String, "/project_a/arm/v1/command", 10)
deadline = time.monotonic() + 10
while not pub.get_subscription_count():
    if time.monotonic() > deadline:
        raise RuntimeError("模擬／手臂節點未就緒")
    rclpy.spin_once(node, timeout_sec=0.1)
request = dict(schema_version="1.0", request_id=str(uuid.uuid4()),
    sent_at=time.time(), command="handover", timeout_sec=120,
    object_id="P01", source_location="A1", target_location="Workbrench")
pub.publish(String(data=json.dumps(request, ensure_ascii=False)))
# 保持節點運行並從另一終端觀察 event，實際應用應以 request_id 訂閱關聯回覆。
try:
    rclpy.spin(node)
except KeyboardInterrupt:
    pass
finally:
    node.destroy_node()
    rclpy.shutdown()
```

```bash
ros2 topic echo /project_a/arm/v1/event
ros2 topic echo /project_a/arm/v1/state --qos-durability transient_local
```

要停止，發布第 4 節 JSON 至 control Topic，務必使用新的 request_id；不以關閉監控視窗當作停止。

## 12. 驗收與實作定位

- [arm_sim_core.py](../src/project_a_llm/project_a_llm/arm_sim_core.py)：契約驗證、去重、狀態機、虛擬世界。
- [arm_sim_node.py](../src/project_a_llm/project_a_llm/arm_sim_node.py)：ROS／HTTP、舊命令轉接、快照初始化。
- [arm_sim.html](../src/project_a_llm/project_a_llm/arm_sim.html)：離線 3D 與操作面板。
- [test_arm_sim.py](../src/project_a_llm/test/test_arm_sim.py)：正常順序、各故障、超時、停止持物、拒絕／去重。
- [arm_sim_live_smoke.py](../src/project_a_llm/test/arm_sim_live_smoke.py)：主控台啟停、真實 ROS command/control/event/state、重播、停止凍結、恢復放物、舊命令轉接及 DB 未改動。

```bash
source install/setup.bash
PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -p no:cacheprovider src/project_a_llm/test/test_arm_sim.py -q
PYTHONDONTWRITEBYTECODE=1 python3 src/project_a_llm/test/arm_sim_live_smoke.py
```

Live smoke 使用 domain 94、埠 18965/18967/18968、SQLite 臨時副本與臨時日誌；先確認未占用。實機上線另外驗收視覺誤判、路徑／碰撞、夾持滑落、實際停止延遲、控制器故障、硬體急停、網路失聯與重新上電恢復。本模擬器不含重力、碰撞、真實關節限制或物理引擎。

### 本次實際驗證（2026-11-23）

Ubuntu-D colcon 建置成功；14 項手臂單元測試通過，另完成既有對話／動作／身分測試。真實 ROS/HTTP smoke 通過：主控台啟停、命令與事件、里程碑、重播及 ID 衝突後恢復重播、急停凍結、解除後放物、舊命令轉接、資料庫內容未改動。聲紋主控台整合測試也通過。

瀏覽器實測主控台啟動、WebGL 模型、正常搬移、OBJECT_NOT_FOUND 鎖定、緊急停止與解除後重新取物。測試程序已關閉，臨時資料庫副本已清理。JSON 範例、文件連結與 JavaScript 語法檢查通過。現行兩區配置另見 [3D 模擬畫面](WORKBENCH_LAYOUT.png)。實體控制器仍待驗收。
