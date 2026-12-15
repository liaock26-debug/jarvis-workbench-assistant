# Project A 節點 API、JSON 與對接流程

搬運對接可直接從 [交付傳輸範例](#交付傳輸範例) 開始。完整欄位、控制命令和事件見 [手臂 API v1](ARM_API_V1.md)，SQLite 回執與故障恢復見 [3D 連動規格](ARM_CHAT_INTEGRATION.md)。

更新於 2026-12-01。契約來源為目前本機原始碼。架構總覽見 [NODE_ARCHITECTURE.md](NODE_ARCHITECTURE.md)。本文涵蓋套件自訂 ROS Topic／Service、控制室、Jarvis 與模擬器 HTTP 介面、模型呼叫與內部音訊 IPC；ROS 自動生成的參數服務另列於末節。新手臂回報已在模擬器提供，詳見獨立文件；尚無實體回報整合、真實視覺定位或 ROS Action API。

## 1. 通訊與識別共同規則

| 類別 | 編碼／連線 | 呼叫端應注意 |
| --- | --- | --- |
| 業務 Topic | `std_msgs/msg/String`，`data` 是 JSON 字串 | 本文 JSON 範例是解碼後的 data；發布前 json.dumps，接收後 json.loads |
| Inventory | `workbench_interfaces/srv/Inventory` | ROS 強型別六個字串，並非 HTTP；回覆的 result_json 再解析一次 |
| admin HTTP | `http://localhost:8765` | POST JSON，需 `X-Workbench: 1`；上限 16384 bytes |
| chat HTTP | `http://localhost:8767` | POST JSON，不需 X-Workbench；上限 16000 bytes |
| 手臂模擬 HTTP | `http://localhost:8768` | POST JSON，需 `X-Arm-Sim: 1`；上限 16384 bytes |
| worker IPC | stdin/stdout UTF-8 JSON Lines | 一行一個 JSON；不是 ROS 或 HTTP |

三個 HTTP 服務皆綁定 loopback，Host 可用 `localhost:port` 或 `127.0.0.1:port`。admin POST 的 Origin 如有提供，須等於 `http://Host`。Chat 與模擬器的 Origin 如有提供，須為該服務的本機來源和埠。正常 JSON 回覆含 `Cache-Control: no-store`。

`utterance_id` 識別 ROS 入站發話，`session_id` 識別 Chat 會話，`turn_id` 識別 Chat 輪次。舊版手臂命令用 `task_id`，v1 動作與控制請求用 `request_id`。將 v1 事件和資料庫回執配對時，以 `boot_id` ＋ `request_id` 關聯。HTTP 202 表示已收件；模擬完成條件見 [交付傳輸範例](#交付傳輸範例)。

## 2. 所有業務 Topic 與 Service 清單

| 完整名稱 | 發布端／Client | 訂閱端／Server | 型別與 QoS |
| --- | --- | --- | --- |
| /project_a/test/utterance | admin、測試端 | mock_speech | String，reliable / volatile / depth 10 |
| /project_a/agent/input | microphone、mock_speech、外部 ASR | chat 或 agent（二擇一） | 同上 |
| /project_a/speaker/identity | mock_speaker、voice_detect | chat、admin | 同上，每 0.5 秒，真實來源可回 null 方位 |
| /project_a/speaker/recognition、/project_a/speaker/direction | voice_detect | chat、admin | 同上，每 0.5 秒發布仍有效的觀測 |
| /project_a/agent/result | chat 或 agent | admin、外部結果接收端 | 同上 |
| /project_a/arm/command | chat 或 agent | 相容模擬轉接（需啟用）；外部執行器待整合 | 同上 |
| /project_a/arm/v1/command | Chat、模擬測試端 | arm_sim | String，reliable / volatile / depth 10 |
| /project_a/arm/v1/control | Chat、state、模擬測試端 | arm_sim | String，reliable / volatile / depth 10 |
| /project_a/arm/v1/event | arm_sim | Chat、3D 連動 state | String，reliable / volatile / depth 100 |
| /project_a/arm/v1/state | arm_sim | Chat、3D 連動 state、監控端 | String，reliable / transient_local / depth 1，10 Hz |
| /project_a/workbench/arm_result | 3D 連動 state | Chat、結果接收端 | String，reliable / volatile / depth 100 |
| /project_a/speech/command | agent、Chat 的 ROS 輸入輪次 | speaker | 同上 |
| /project_a/workbench/state | state | monitor、admin、arm_sim、外部監控 | String，reliable / transient_local / depth 1 |
| /project_a/chat/trace | chat | admin、外部除錯端 | String，reliable / volatile / depth 100 |
| /project_a/workbench/inventory | chat、agent、其他 ROS client | state | Inventory Service，rclpy 預設 service QoS |
| /rosout | ROS logger | admin | rcl_interfaces/msg/Log；admin 訂閱 depth 100，非 JSON 業務協定 |

快照訂閱建議使用 transient_local，才能取得發布端仍存活時保存的最後快照。其餘 Topic 不提供晚加入重播；發送請求前確認訂閱端就緒。Topic 不等於持久佇列。

## 3. 語音／文字輸入：test/utterance 與 agent/input

```json
{"utterance_id":"demo-001","text":"我的筆在哪裡？","user_id":"U_A","target_zone":"UNKNOWN"}
```

| 欄位 | 型別／必要性 | 語意 |
| --- | --- | --- |
| utterance_id | 必填非空 string | 新句子用新 ID；Chat 限 128 字元 |
| text | 必填非空 string | Chat 限 2000 字元，會 strip |
| user_id | 選填 string，預設空 | Chat 限 64 字元；聲紋模式會覆蓋當輪身分 |
| target_zone | 選填 string | 舊輸入保留欄位，未實作依此計算交付位置；不是 azimuth_deg |

mock_speech 只檢查 ID／文字後原樣轉送；無效輸入記 warning，不回結果。microphone 產生 UUID，通常只送前三個欄位。外部 ASR 可直接發布 agent/input，無須透過 mock_speech。

Python 發送方式：

```python
import json
from std_msgs.msg import String
event = {"utterance_id": "demo-001", "text": "我的筆在哪裡？", "user_id": "U_A"}
publisher.publish(String(data=json.dumps(event, ensure_ascii=False)))
```

## 4. 聲紋／方向：speaker/identity

```json
{"user_id":"U_A","location":"front","azimuth_deg":30.0,"timestamp":1795392000.0,"source":"mock"}
```

模擬來源需要五個欄位，`azimuth_deg` 為有限數字 [-180,180]。正式 `voice_detect` 的 `identity` 只需 `user_id`、`location`、`timestamp`、`source`。其中 `location` 為 A、B 或 `"none"`，`user_id` 為 profile ID 或 `"none"`。timestamp 為非負有限 Unix 秒數。

空 ID、strip 後空 ID 或 UNKNOWN 視為未知；位置可空。接收端忽略比已保存資料更舊的 timestamp；格式錯誤只記 warning，不替換最後有效觀測。未收到資料、時間在未來或超過 3 秒，當輪 context 為：

```json
{"user_id":"","status":"unavailable"}
```

模擬 context 在原觀測多一個 `status=recognized` 或 `unknown`。真實來源以以下兩個 Topic 發布，各為 `std_msgs/msg/String`，reliable／volatile／depth 10：

| Topic | JSON 欄位 |
| --- | --- |
| `/project_a/speaker/recognition` | `source=voice_detect`、`timestamp`、`status=recognized/unknown/pending/insufficient_speech/held/unusable_audio/disabled/error`、`user_id`、選填 `reason`、`detected_speech_seconds` 與診斷分數 |
| `/project_a/speaker/direction` | `source=voice_detect`、`timestamp`、`status=ok/ambiguous/no_signal/disabled/error`、`location`；舊版可附 `azimuth_deg` |

正式 `identity` 持續發布確認過的身分與區位，`recognition` 則提供分數、診斷和當輪無法確認的狀態。Chat 將 profile ID 對應到工作台 `user_id` 並向 Inventory 查核，原值存為 `turns[].speaker_context.profile_id`。有效區位 A 映射為 `Place_L`，B 映射為 `Place_R`。採用方向時會發出 `delivery_direction` trace。文字送出以 3 秒內最新觀測配對，連續語音以發話結束時間附近配對。未知或過期時 actor 為空，測試可用會話略過開關。`speaker_source` 可設為 `manual`、`voice_detect`、`mock` 或 `auto`。舊 `use_speaker_identity=true` 在未指定新參數時等同 `auto`。詳見 [真實聲紋整合](VOICE_DETECT_INTEGRATION.md)。

Chat `GET /api/state` 的 `speaker_observation` 為目前有效的聲紋快照，手動模式為 null。每輪實際配對結果以 `turns[].speaker_context` 為準。

`held` 診斷保留上次成功辨識的時間，並提供 `previous_profile_id`。正式四欄發布由 `identity` 提供最近確認的資料。若同輪診斷為未知、錯誤或與確認身分衝突，則不採用前一位講者。

同一回覆的 `speaker_diagnostics` 顯示目前真實聲紋觀測，包含節點提供的 `scores`（profile ID 對餘弦相似度）、`score`、`score_gap`、`threshold`、`status` 與 `timestamp`。音訊不足時 `scores` 可能缺省，三秒過期後回 `status=unavailable`。分數表只供監控，逐輪 `speaker_context` 不含 `scores`。

主控台 `GET /api/state` 的 `speaker.last_scored` 提供最近一筆仍在緩衝區內且距今最多 60 秒的有分數觀測，供停下說話後回看。主控台會標示為「上一筆有效分數」，身分判定仍使用原本的觀測時效。

| 主控台端點 | 功能 |
| --- | --- |
| `GET /api/voice-detect` | 讀取即時參數、`extra_settings`、profile 對應、配對裝置、四麥／三麥座標 `geometry`、`mi305_preset`／`tdoa_preset`、預設及已選校正基準、定位增益微調和可帶入的組員工具配對與座標 |
| `GET /api/voice-detect/devices` | 查詢 Windows WASAPI 輸入編號、名稱、取樣率和 Windows 裝置身分 `endpoint_id` |
| `POST /api/voice-detect/test-ui` | 啟動或重用 Windows 原版 `open_test_ui`，回傳本機網址和主控台聲紋資料庫的 Windows 路徑。送出 `{"action":"stop"}` 停止由此主控台啟動的工具 |
| `POST /api/voice-detect` | 儲存即時參數、`extra_settings`、定位方式 `localization_method`、錄音模式 `capture_mode`、聲紋軌順序 `speaker_input_order`、麥克風與原點座標 `geometry`（寫入 `data/project_a_array.json`），以及 A／B／C／D 順序的 `devices`、`device_endpoints`、`level_reference_dbfs` 和 `level_trim_db`。`restart=true` 會重啟主控台管理中的聲紋節點 |
| `POST /api/voice-detect/profile-map` | 只儲存 `{"profile_map":{"<profile>":"U_A"}}`，不驗證麥克風、不重啟節點。Chat 逐輪讀取，下一輪生效。profile 須存在，使用者須已登記 |
| `POST /api/speaker-source` | 接受 `{"source":"voice_detect"}` 等來源，套用至管理中的 Jarvis；選即時模式時啟動聲紋節點 |

`POST /api/voice-detect` 回傳從磁碟讀回的設定、`saved_at`（Unix 秒）與 `apply_status`（`saved`、`starting`、`error`）。重啟失敗時附 `apply_error`，已寫入的設定可供下次啟動。`GET /api/state` 的 `speaker.active_microphones` 由受管 worker 在成功開啟收音後回報，每項含 `channel`、`index`、`name`。`speaker.calibration` 顯示校正套用訊息，`speaker.live_features` 與 `speaker.worker_status` 由 `voice_worker_bridge.py` 即時回傳方位盤原始角度 `azimuth_deg`、`zone`、`work_area`（`A → Place_L`、`B → Place_R`）、各軌 `level_dbfs` 與聲紋收音軌診斷。套用音量定位時，worker 使用逐軌 `level_reference_dbfs - level_trim_db`，再由音量定位器取各軌與平均值的差。

```json
{"device":14,"settings":{"threshold":0.65,"margin":0.08,"window_seconds":1.5,"update_seconds":0.5,"sample_rate_hz":48000},"profile_map":{"測試 profile":"U_A"},"restart":true}
```

## 5. Inventory Service：所有 action

實際型別：

```text
string action
string item
string location
string person
string text
string user_id
---
bool ok
string result_json
string error
```

未使用欄位給空字串。item 可用物品 ID／名稱；person 可用使用者 ID／名稱／@me。@me 以 user_id 解析，text 必須含「我」。text 是驗證依據，不能省略含有物品／位置的原句；非空 item、location、person 需能由文字確認，位置查詢接受同義詞正規化。set_home 更要求明確修改規則的句型。

### 位置與使用者

| 分區 | 位置字串 | 用途 |
| --- | --- | --- |
| A 區 · U_A 員工A | A1–A4 | 每格一件。預設 P01 在 A1、E01 在 A4。 |
| B 區 · U_B 員工B | B1–B4 | 每格一件。預設 CT01 在 B1、LEAD01 在 B2。 |
| 工作檯 | Workbrench | 共用暫放，`pick` 的預設目的地 |
| 交付 | Place_L、Place_R | 各自獨立、共用暫放 |

`objects` 的 `location` 可使用 `A`、`B` 查詢該區所有物品，或用 `交付區` 一起查左右交付區。`place`、`move` 送交付區需明確指定方向，自然語言別名會轉為上表字串；所有 tasks、快照及手臂命令都使用精確位置。`set_home` 必須使用物主所屬的收納區。`users[].storage_zone` 為 `A`、`B`，或 `null`（未分區的自訂使用者）。聲紋的方向與入站語音 `target_zone` 是說話者觀測，不會自動選出交付區。

以下為九種 action 的完整請求範例（陣列僅方便展示；每個物件須個別呼叫 Service，沒有批次 API）：

```json
[
  {"action":"status","item":"","location":"","person":"","text":"查看工作台狀態","user_id":"U_A"},
  {"action":"objects","item":"筆","location":"","person":"@me","text":"我的筆在哪裡","user_id":"U_A"},
  {"action":"users","item":"","location":"","person":"U_B","text":"查詢 U_B","user_id":"U_A"},
  {"action":"pick","item":"P01","location":"","person":"@me","text":"幫我拿 P01","user_id":"U_A"},
  {"action":"place","item":"P01","location":"Place_L","person":"","text":"把 P01 放到Place_L","user_id":"U_A"},
  {"action":"restore","item":"P01","location":"","person":"","text":"把 P01 歸位","user_id":"U_A"},
  {"action":"tidy","item":"","location":"","person":"","text":"清理桌面","user_id":"U_A"},
  {"action":"set_home","item":"立可帶","location":"B3","person":"","text":"把立可帶的預設位置改為 B3","user_id":"U_A"},
  {"action":"move","item":"P01","location":"A1","person":"","text":"將 P01 的位置登記為 A1","user_id":"U_A"}
]
```

| action | 成功 result_json 解碼後 | 副作用與限制 |
| --- | --- | --- |
| status | objects、users、locations 陣列 | 只讀；可受 item/person 篩選 |
| objects | objects 陣列；按 location 查時另有 location | 只讀；支援收納區、工作檯和兩個交付區 |
| users | users 陣列 | 只讀，person 篩選 |
| pick | tasks 陣列或 clarification | 目的地為Workbrench；無唯一物品／未知來源可澄清 |
| place | tasks 陣列 | 目的地只能為該物品 home、桌面或交付區，檢查占用 |
| restore | tasks 陣列 | 單件回 home；location 留空 |
| tidy | tasks 陣列 | 只整理桌面；全員或 person 篩選；location 留空 |
| set_home | object_id、home_location、location | 寫預設位置；目前位置不變；桌面／交付區不能作 home |
| move | object_id、previous_location、location | 直接寫目前登記位置，不派送手臂 |

需要澄清時由合法 action 回覆 `clarification`。下表適用回傳 `tasks` 的動作。空陣列代表目前無需搬運。Service 本身沒有去重 ID，呼叫逾時後先查物品位置及已知任務狀態。

| admin 的 state 模式 | Inventory 回傳 | 執行與寫回 |
| --- | --- | --- |
| `arm_simulation` | `tasks`、`arm_backend:"v1_sim"` | Chat 逐件派送 v1；state 依手臂里程碑寫入 SQLite 並發布回執 |
| `simulation` | `tasks`、`simulated:true` | state 在服務呼叫的交易內寫入位置 |
| `normal` | `tasks` | Chat 或舊 Agent 派送相容 `arm/command`，此流程只確認派送 |

成功 response 的 result_json 是**字串**：

```json
{"ok":true,"result_json":"{\"tasks\":[{\"object_id\":\"P01\",\"source_location\":\"A1\",\"target_location\":\"Workbrench\"}],\"simulated\":true}","error":""}
```

錯誤與澄清 response：

```json
{"ok":false,"result_json":"","error":"找不到唯一物品，請指定正確的物品 ID。"}
```

```json
{"ok":true,"result_json":"{\"clarification\":\"請指定唯一的物品名稱或編號。\"}","error":""}
```

其餘解碼結果範例：

```json
{"users":[{"user_id":"U_B","name":"員工B","storage_zone":"B"}]}
```

```json
{"location":"A","objects":[{"object_id":"P01","name":"筆","owner":"U_A","location":"A1","home_location":"A1"},{"object_id":"E01","name":"橡皮擦","owner":"U_A","location":"A4","home_location":"A4"}]}
```

```json
{"object_id":"CT01","home_location":"B3","location":"B1"}
```

```json
{"object_id":"P01","previous_location":"Workbrench","location":"A1"}
```

Chat 工具層額外檢查身分、單件、明確意圖與參數長度；直接呼叫 state 不會經過 Chat 的限制，不能把 user_id 當身分驗證。Chat 送往 Service 的 text 通常重組為可驗證的結構化文字，set_home 保留原句；move 額外要求原句含登記／記錄／紀錄。

## 6. workbench/state 快照

```json
{
  "objects":[{"object_id":"P01","name":"筆","owner":"U_A","location":"A1","home_location":"A1"}],
  "users":[{"user_id":"U_A","name":"員工A","storage_zone":"A"},{"user_id":"U_B","name":"員工B","storage_zone":"B"}],
  "locations":[
    {"location":"A1","zone":"A","capacity":1},
    {"location":"A2","zone":"A","capacity":1},
    {"location":"A3","zone":"A","capacity":1},
    {"location":"A4","zone":"A","capacity":1},
    {"location":"B1","zone":"B","capacity":1},
    {"location":"B2","zone":"B","capacity":1},
    {"location":"B3","zone":"B","capacity":1},
    {"location":"B4","zone":"B","capacity":1},
    {"location":"Workbrench","zone":"Workbrench","capacity":null},
    {"location":"Place_L","zone":"Place_L","capacity":null},
    {"location":"Place_R","zone":"Place_R","capacity":null}
  ]
}
```

此例節錄資料；實際快照包含所有 rows。capacity=null 為未設定容量上限。location 是資料庫登記位置，不等於相機／手臂即時量測。state 啟動、內部異動提交時發布；每秒檢查外部 SQLite 提交，有改變才重新發布，不是每秒心跳。無 timestamp／版本號欄位，admin 的 received 是它的接收時間。

## 7. 手臂傳輸與資料庫回執

### 交付傳輸範例

以下以資料庫副本內的 P01 位於 A1 為例。對話入口可在 8767 建立 `U_A` 的會話，提交「把我的筆放到Place_R」。若整合端自行呼叫 Inventory 規劃，請依序處理下列資料；同一筆搬運只由一個派送端負責。

1. 呼叫 `/project_a/workbench/inventory`。中文位置須送 UTF-8；查詢用的集合 `交付區` 不能用作搬運目的地。

   ```json
   {"action":"place","item":"P01","location":"Place_R","person":"","text":"把 P01 放到Place_R","user_id":"U_A"}
   ```

   `ok=true` 後再將 `result_json` 解碼。3D 連動模式的規劃如下。

   ```json
   {"tasks":[{"object_id":"P01","source_location":"A1","target_location":"Place_R"}],"arm_backend":"v1_sim"}
   ```

2. 確認手臂心跳為 `IDLE` 且夾爪空，將每件任務發布到 `/project_a/arm/v1/command`。範例的 `sent_at` 要換成送出當下的 Unix 秒，新的動作使用新 `request_id`。

   ```json
   {"schema_version":"1.0","request_id":"delivery-001","command":"handover","sent_at":1795392000.0,"timeout_sec":120,"user_id":"U_A","object_id":"P01","source_location":"A1","target_location":"Place_R"}
   ```

3. 訂閱 `/project_a/arm/v1/event` 取得接受、拒絕和搬運里程碑。state 在 `pick_completed` 把目前位置記成 `GRIPPER`，並在放置事件回報 `verified=true` 後寫入指定交付區。

   ```json
   {"schema_version":"1.0","boot_id":"simulator-boot-uuid","request_id":"delivery-001","seq":16,"timestamp":1795392015.0,"simulated":true,"event":"place_completed","state":"BUSY","phase":"VERIFYING_PLACE","object_id":"P01","target_location":"Place_R","verified":true,"terminal":false}
   ```

4. 等待 `/project_a/workbench/arm_result` 的同一 `boot_id` 和 `request_id`。整筆交付成功須有 `terminal=true`、`execution="completed"`，且 `database_location` 等於請求的目的地。

   ```json
   {"schema_version":"1.0","boot_id":"simulator-boot-uuid","request_id":"delivery-001","simulated":true,"terminal":true,"execution":"completed","outcome":"SUCCEEDED","error":null,"database_location":"Place_R","milestone":"task_completed","physical_completion":false}
   ```

目前 3D 連動回執固定 `simulated=true`。手臂拒絕請求時看 v1 `rejected` 事件；資料庫端可能回 `failed`、`tracking_error` 或 `uncertain`。逾時或回執遺失時先核對心跳和 Inventory 位置，避免以新 ID 重送未確認任務。既有 `GRIPPER` 或 `UNKNOWN` 位置是追蹤狀態，不能當作搬運目的地。

### 舊版 arm/command

```json
{"utterance_id":"demo-001","task_id":"task-uuid","user_id":"U_A","api":"place_object","args":{"object_id":"P01","source_location":"A1","target_location":"Place_L"}}
```

外層欄位均由發布端產生，args 三個欄位皆為 string。api 只有 place_object、return_object：pick/place 送Workbrench或左、前、右任一交付區用 place_object，其餘歸位用 return_object。每件物品一筆，沒有批次 ID、姿態、速度、座標、超時或取消欄位。

手臂端需自行把位置名稱對應到校正座標。task_id 為 UUID5，應當作 opaque ID 去重：舊 Agent 種子含 action/utterance/object；Chat 另含 target_location，兩版本不可自行重算後互相比較。去重紀錄須由執行器自行實作，目前尚無執行器。

**舊介面尚無 arm/result、arm/status 或完成 Action。** 新 v1 模擬回報見 ARM_API_V1.md，尚未用於真實完成登記。 本 Topic 的命令不是完成證明。外部確認完成後可以呼叫 Inventory move 登記位置，但目前沒有自動關聯 task_id 的完成確認機制；請與主控組協調再實作，不要自行發布猜測的回報 Topic。

## 8. speech/command 與 agent/result

語音命令：

```json
{"utterance_id":"demo-001","text":"筆在 A1。"}
```

speaker 必須收到非空 text；utterance_id 用於日誌，無完成回覆 Topic、取消或去重協定。Jarvis 自己的語音使用內部播放流程，不經此 Topic；Chat 只有 ROS agent/input 輪次發布此命令。

舊 Agent 結果（不同狀態欄位不同）：

```json
{"utterance_id":"demo-001","status":"ok","tool":"objects","result":{"objects":[{"object_id":"P01","name":"筆","owner":"U_A","location":"A1","home_location":"A1"}]},"message":"筆在 A1。"}
```

```json
{"utterance_id":"demo-002","status":"clarify","message":"請先確認使用者身分。"}
```

```json
{"utterance_id":"demo-003","status":"error","error":"STATE_UNAVAILABLE","message":"這次指令未能完成，STATE_UNAVAILABLE。"}
```

Chat 已執行輪次的結果（**沒有 result 欄位，也沒有固定 error 欄位**）：

```json
{"utterance_id":"demo-001","session_id":"session-uuid","turn_id":"turn-uuid","status":"ok","tool":"chat","message":"筆在 A1。"}
```

Chat 處理失敗時同一結構 status=error，message 是錯誤文字；收到輸入時即拒絕則是：

```json
{"utterance_id":"demo-001","status":"error","message":"ID_CONFLICT","error":"ID_CONFLICT"}
```

Chat 不以 status=clarify 回報澄清，可能用正常回答追問。工具失敗可被模型解釋後仍以 status=ok 結束，因此 status=ok 代表對話輪次正常結束，不能當作搬運成功。工具細節見 trace 的 tool_end／action_result。

### 去重、排隊、逾時

| 行為 | 舊 Agent | Chat |
| --- | --- | --- |
| 同時處理 | 單 worker；最多 16 筆含排隊，超過 QUEUE_FULL | 全節點一次一輪；忙碌直接拒絕，沒有排隊 |
| 相同 ID／內容 | 最近 512 筆成功／澄清回覆重播，不重做／不重播 TTS | ROS 入口快取最近 512 筆完成結果；進行中重送忽略，完成後重播結果 |
| 同 ID 不同內容 | ID_CONFLICT | ID_CONFLICT；fingerprint 包含整個輸入 JSON |
| Service 等待 | discovery 2 秒、response 10 秒 | 同樣 2 秒／10 秒，錯誤文字不同 |
| 模型循環 | 非串流單次解析／回覆 | 每輪最多 6 次模型往返、8 個工具呼叫，120 秒 deadline 檢查及 socket timeout |

快取僅 RAM，重啟不保證去重。HTTP /api/chat 沒有冪等鍵，每次成功提交都產生新 turn_id，不應盲目重送動作。Chat 已啟動語音時會拒絕外部文字輸入（HTTP 與 ROS），直到語音停止。

## 9. Chat trace 與工具執行收據

一般事件外層：

```json
{"seq":3,"timestamp":1795392000.0,"session_id":"session-uuid","turn_id":"turn-uuid","kind":"tool_start","call_id":"1","api":"/project_a/workbench/inventory","request":{"function":{"name":"inventory","arguments":{"action":"objects","item":"筆","person":"@me"}}}}
```

seq 是每會話遞增序號；timestamp 是 Unix 秒。語音事件有 session_id 但沒有 turn_id；接收端不可強制該欄位必填。模型 delta 不發到 trace，而是累加在 HTTP state 的 turns.content／thinking。

| kind | 額外欄位 |
| --- | --- |
| turn_start | model、history_turns |
| model_start | api、step、message_count、think |
| model_metrics | 上游有提供時：total_duration、load_duration、prompt_eval_count、eval_count、eval_duration、done_reason |
| model_end | step |
| tool_start | call_id、api、request |
| tool_validated | call_id、arguments（正規化四個工具字串） |
| tool_end | call_id、result、duration_ms |
| tool_error | call_id、error、duration_ms |
| tool_replay | call_id、arguments |
| arm_dispatch | api、command（依 api 判別 v1 或舊版的完整命令） |
| arm_progress | result（v1 event；用 boot_id ＋ request_id 關聯） |
| action_result | action、result（以下收據） |
| turn_end | 無 |
| turn_error | error |
| voice_* | 見第 12 節 phase／事件欄位；例如 voice_wake 含 keyword |

action_result 的 result 在 Inventory 解碼結果上附加：

| execution | 意義 | 額外欄位 |
| --- | --- | --- |
| clarify | 需要澄清 | clarification；此分支直接回工具，不另發 action_result |
| updated | move/set_home 登記已更新 | physical_completion=false |
| simulated | 模擬位置更新 | simulated=true、physical_completion=false |
| simulated_completed | 3D 連動批次完成，或 tasks 為空 | arm_backend、receipts、remaining=0、physical_completion=false |
| incomplete | 3D 連動部分完成、失敗或結果不確定 | arm_backend、receipts、remaining、physical_completion=false |
| dispatched | 已發布手臂命令 | commands 陣列、physical_completion=false |
| noop | 無需搬運 | commands=[]、physical_completion=false |

3D 模式的 `remaining` 是尚無項目結果的任務數。已回報 `unavailable`、`rejected` 或 `uncertain` 的項目詳見 `receipts`。判定成功請讀 `execution`，單看 `remaining=0` 無法分辨成功與失敗。

```json
{"tasks":[{"object_id":"P01","source_location":"A1","target_location":"Workbrench"}],"simulated":true,"execution":"simulated","physical_completion":false}
```

## 10. admin HTTP：8765 全部端點

`GET /api/arm-bridge` 回報串聯模式、`has_token` 和手臂狀態。`POST /api/arm-bridge` 的 `probe` 回報遠端 `simulated`、上線狀態、持物、活動請求與 `inventory_match`（`match`／`remote_empty`／`diff`）。`push_inventory` 在串聯關閉、手臂上線待命且空爪時將主控台 SQLite 庫存發布至遠端 `/api/arm/v1/inventory`；`pull_inventory` 則校驗相同物品身分後將遠端現址與歸位格寫入主控台 SQLite（若不一致會列出具體差異項目）。`set_linkage` 啟用實機前會驗證兩邊庫存一致。回應只提供 Token 是否已載入。

| 方法／路徑 | Request JSON | 成功 HTTP／回覆 |
| --- | --- | --- |
| GET / | 無 | 200 HTML |
| GET /api/state | 無 | 200 管理狀態，格式如下 |
| POST /api/control | {"node":"state","action":"start","mode":"simulation"} | 200 {"ok":true} |
| POST /api/control | {"node":"chat","action":"stop"} | 200 {"ok":true} |
| POST /api/workbench-inventory | `{"action":"read","compare_remote":true}`，或 `save`／`save_and_sync` 搭配讀回的版本與 `objects` | 讀取兩端庫存、校正現址及歸位格。同步回覆含 `saved`、`synced`，遠端同步未確認時附 `sync_error` |
| POST /api/speaker | {"user_id":"U_A","location":"front","azimuth_deg":30.0} | 200 {"ok":true,"config":{"user_id":"U_A","location":"front","azimuth_deg":30.0}} |
| POST /api/record | {"user_id":"U_A"} | 200 {"ok":true}；只代表已觸發 |
| POST /api/send | {"text":"我的筆在哪裡","user_id":"U_A","target_zone":"UNKNOWN"} | 200 回完整輸入 event，含新 utterance_id |
| GET /api/voice-detect | 無 | 200 聲紋設定、對應與使用者 |
| GET /api/voice-detect/devices | 無 | 200 `{"devices":[...]}` |
| POST /api/voice-detect | 第 4 節的設定 JSON | 200 套用後的設定 |
| POST /api/voice-detect/profile-map | `{"profile_map":{...}}` | 200 套用後的設定；未知 profile 或未登記使用者回 400 |
| POST /api/speaker-source | `{"source":"voice_detect"}` | 200 目前聲紋來源 |
| GET /api/tts | 無 | 200 TTS 設定、精選男聲預設與 Kokoro 模型狀態 |
| POST /api/tts | `{"action":"save","settings":{...}}` / `{"action":"reset"}` / `{"action":"preview","text":"..."}` / `{"action":"speak_device","text":"..."}` | 200 JSON 狀態，或 `preview` 回傳 `audio/wav` 試聽音檔 |
| GET /logs/{node} | 無 | 200 text/plain 目前日誌 |

`node` 可用 state、chat、agent、monitor、mock_speech、microphone、speaker、mock_speaker、voice_detect、arm_sim。`action` 為 start 或 stop。state 的 mode 為 arm_simulation、simulation、normal，API 省略時為 simulation（網頁預設 arm_simulation）。chat 啟動接受選填 bool `use_speaker_identity`（預設 false），report 的 mode 為 manual 或 speaker。執行中可用 `/api/speaker-source` 更新下一輪來源。實際聲紋與模擬聲紋互斥。主控台可停止自己啟動的子程序。

record 的 user_id 預設空，須先由 admin 啟動 microphone 並等到 ready；不適用 Jarvis 的連續語音。send 要求 mock_speech 與 agent/input 有訂閱者；回覆不代表模型處理完成，需以 utterance_id 比對 results。

GET /api/state 範例（nodes 只展示一項；實際包含上述全部十項）：

```json
{
  "nodes":{"state":{"name":"workbench_state","online":true,"managed":true,"exit_code":null,"mode":"simulation"}},
  "microphone":{"phase":"ready","text":""},
  "snapshot":null,
  "received":null,
  "results":[],
  "admin":"workbench_admin",
  "logs":"/home/user/.local/state/project_a/logs",
  "chat_port":8767,
  "arm_port":8768,
  "speaker":{"config":{"user_id":"","location":"","azimuth_deg":0.0},"observation":{"user_id":"","status":"unavailable"}}
}
```

snapshot 收到後為第 6 節物件；received 為帶時區 ISO 字串；results 最近 40 筆、最新在前；managed 代表程序由此管理端啟動且未退出，online 是 ROS graph 名稱存在。exit_code 尚未退出為 null；mode 對管理中的 state、chat、arm_sim 有值。

/api/speaker 的三個欄位皆必填，驗證規則同聲紋 Topic。節點停止時保存下次啟動設定；管理中的節點運行時呼叫 /mock_speaker_identity/set_parameters_atomically（rcl_interfaces/srv/SetParametersAtomically）一次更新三項，服務等待 2 秒、回覆等待 5 秒。外部啟動的節點拒絕修改。設定只存在 admin RAM；逾時後須核對觀測，不保證尚未套用。GET /api/state 的 speaker.config 是已接受設定，speaker.observation 是目前有效觀測，過期回 unavailable。

錯誤格式 `{"error":"說明"}`；一般無效操作 400、來源限制 403、不存在端點 404。沒有登入／token 驗證，僅限本機來源。

### 表情視窗

主控台 `GET /face` 以唯讀方式輪詢 `/api/state` 與 `/ui/chat/api/state?session_id=…`。同一會話的 `voice.playing` 表示播放程序是否正在執行。播放期間 `voice.speech_levels` 包含從估計播放位置開始最多 12 個峰值，每格 40 ms，範圍 0–1。僅提供合成語音振幅，無 PCM 資料。無可用振幅時使用預設動畫。音效裝置緩衝可能使動畫與實際聲音略有時間差。

### 快速啟動設定檔

主控台提供 `GET /quick`。以下 POST 使用主控台同源及 `X-Workbench: 1` 檢查。

| 端點 | 用途 |
| --- | --- |
| GET /api/profiles | 列出本機設定檔摘要、無法讀取的檔名及資料庫模式 |
| POST /api/profiles/save | `{"name":"示範","voice":{"wake_name":"Jarvis","wake_threshold":0.25,"microphone":"","user_id":"","think":false,"always_listen":false,"start_voice":true},"overwrite":false}` 由伺服器補入目前管理的節點與已存參數 |
| POST /api/profiles/launch | `{"name":"示範"}`。跨機時另傳與設定檔一致的 `confirm_url`。等待節點上線後回傳摘要。快速頁再透過 Chat session、voice、state API 建立會話與啟動收音 |

## 11. Chat HTTP：8767 全部端點

| 方法／路徑 | Request JSON／參數 | 成功 HTTP／回覆 |
| --- | --- | --- |
| GET / | 無 | 200 HTML |
| GET /api/voice/capture | 無 | 200 回傳 settings 與 defaults |
| POST /api/voice/capture | `{"settings":{"pause_seconds":1.5,"max_seconds":25,"start_seconds":0.3,"floor_dbfs":-54}}` | 200 回傳 settings。欄位或範圍錯誤回 400。[設定範圍](LIVE_CHAT.md#收音與斷句設定) |
| POST /api/session | {"user_id":"U_B"} | 200 {"session_id":"session-uuid"} |
| POST /api/chat | {"session_id":"session-uuid","text":"我的筆在哪裡？","think":false} | 202 {"turn_id":"turn-uuid"} |
| POST /api/identity | `{"session_id":"session-uuid","bypass_speaker_identity":true,"user_id":"U_B"}` | 200 身分設定，詳見第 13 節 |
| GET /api/state?session_id=session-uuid | query string 必填 | 200 會話快照 |
| GET /api/voice/devices | 無 | 200，devices 及 warnings |
| GET /api/tts | 無 | 200 TTS 設定、男聲預設清單、Kokoro 模型與 worker 狀態 |
| POST /api/tts | `{"action":"save","settings":{...}}` / `{"action":"reset"}` / `{"action":"preview","text":"..."}` | 200 JSON 狀態，或 `preview` 回傳 `audio/wav` 二進位試聽音檔 |
| POST /api/voice | {"session_id":"session-uuid","action":"start","think":false,"wake_name":"Jarvis","wake_threshold":0.25,"microphone":"pulse:RDPSource"} | 200 {"ok":true} |
| POST /api/voice | {"session_id":"session-uuid","action":"wake"} | 200 {"ok":true} |
| POST /api/voice | {"session_id":"session-uuid","action":"stop"} | 200 {"ok":true} |

session 的 user_id 選填、≤64 字元。chat 的 text 必填 1–2000 字元，think 選填 bool，預設 false。voice start 的 wake_name 預設 Jarvis、3–40 字元、最多四個英文單字。wake_threshold 可省略以採環境設定（預設 0.25），數字 0.01–0.99。`microphone` 選填清單回傳的 ID，格式為 `pulse:<來源>`、`wasapi:<裝置編號>` 或空字串（沿用環境預設）。手動 wake 只允許該語音會話 waiting_wake 狀態，stop 設定停止旗標，需輪詢到 active=false。

語音啟用成功後，該會話的 `assistant_name` 採用請求的 `wake_name`。停用麥克風後，同一會話仍沿用已套用的名字。新會話預設 Jarvis。`turns[].assistant_name` 記錄每輪當時的名字，`actor` 記錄使用者 ID。

會話最多 32 個，滿時淘汰未忙碌且非目前語音會話者。錯誤格式 `{"error":"說明"}`；POST 參數／忙碌／不存在會話通常 400；GET 找不到會話為 404；來源限制 403；未知路徑 404。無 WebSocket／SSE，前端輪詢快照。

完整頂層快照範例：

```json
{
  "session_id":"session-uuid","model":"qwen3.5:4b","actor":"U_A","assistant_name":"Jarvis",
  "busy":false,"phase":"idle","service_ready":true,
  "bypass_speaker_identity":false,"identity_source":"manual",
  "speaker_observation":null,"speaker_diagnostics":{"status":"unavailable"},
  "turns":[{"turn_id":"turn-uuid","user":"我的筆在哪裡？","content":"筆在 A1。","thinking":"","error":"","speaker_context":null,"actor":"U_A","assistant_name":"Jarvis","identity_source":"manual","final":"筆在 A1。"}],
  "events":[],
  "voice":{"active":false,"phase":"off","text":"","error":""}
}
```

turns 最多 20 筆、events 最多 300 筆。final 成功才加入；error 為失敗字串。content 是模型逐段累加，可能包含多次模型往返；顯示最終答案優先用 final。聲紋模式下 turns[].speaker_context 是第 4 節觀測，turns[].actor 才是當輪身分；頂層 actor 仍為建立會話的手動值。busy=false 不保證成功，須同時檢查目標 turn_id 的 error/final。

voice.phase 包含 off、other_session、loading_asr、ready、wake_ready、waiting_wake、awakened、listening、recording、recognizing、transcript、empty、processing、notice、progress_speech、speaking_final、interrupted、interruption_reply、idle_timeout、task_finished、error（以實際事件為準）。最終播報可打斷時為 `phase=speaking_final` 且 `interruptible=true`，介面使用 `voice.wake_name` 顯示喚醒詞。`interruption_reply` 播放 `spoken_text="怎麼了？"`，完成後進入 `listening`。`voice_task_finished` 的 `source` 為 `phrase` 或 `model`，並將 `voice.always_listen` 設為 false。收尾播報後回到 `waiting_wake`。voice 可能另有 text、error、device、model、duration_ms、keyword、spoken_text 及 diagnostics 等累積欄位，請搭配 phase 判讀。

模型判定語音收尾時，該筆 `turn` 含 `end_voice_conversation: true`。固定收尾語句直接由語音流程處理，並記錄 `voice_task_finished`。

## 12. 內部音訊與模型協定（維護／替換模組用）

### 12.1 admin ↔ microphone

web_control=true 時，stdin 每行一個錄音請求：

```json
{"user_id":"U_A"}
```

stdout 狀態不是純 JSON，前綴固定：

```text
MIC_STATUS ["recording", ""]
MIC_STATUS ["recognizing", ""]
MIC_STATUS ["done", "我的筆在哪裡？"]
MIC_STATUS ["ready", ""]
```

節點輸出 phase=ready/recording/recognizing/done/empty；admin 另維護 offline/loading/requested。一般 stdout 混有日誌，只解析 MIC_STATUS 前綴。

### 12.2 VoiceLoop ↔ chat_audio_worker

stdin 支援以下請求（每行一筆）：

```json
{"op":"wake","enabled":true}
```

```json
{"op":"listen","timeout":15,"capture":{"pause_seconds":1.5,"max_seconds":25,"start_seconds":0.3,"floor_dbfs":-54}}
```

```json
{"op":"listen","timeout":15,"use_wake_buffer":false}
```

```json
{"op":"listen","wav":"/absolute/path/test.wav"}
```

wake.enabled 可設 false 關閉 KWS；listen.timeout 單位秒，worker 預設 30，VoiceLoop 通常取剩餘閒置時間與 15 秒較小值。`use_wake_buffer` 預設 true，打斷提示播完後設為 false，從當下開始收音。wav 是內部測試檔案入口，父程序管理 worker 生命週期。

stdout 事件：

| phase | 額外欄位 |
| --- | --- |
| loading_asr | 無 |
| ready | device、model |
| wake_ready、listening、recording、recognizing | 無 |
| wake | keyword |
| transcript | text、duration_ms、speech_ended_at（Unix 秒，檔案輸入時 null） |
| empty | 可能無額外欄位，或 text、duration_ms、speech_ended_at |
| error | error |
| telemetry | source、keyword、rms、peak、dbfs、voice_rms_threshold、wake_threshold、keyword_boost、confidence、kws_enabled、audio_frames、decode_steps、hit_count、last_hit、last_tokens |

```json
{"phase":"transcript","text":"我的筆在哪裡？","duration_ms":240}
```

telemetry 約每 0.5 秒，confidence 目前 null，不可當作聲紋置信度；last_hit 為最近喚醒 Unix 時間。VoiceLoop 把 telemetry 存成 HTTP voice.diagnostics，另加 age_seconds，不逐筆發 trace。其他狀態經 voice_event 轉成 kind=voice_階段。

VoiceLoop 與獨立 `speaker` 節點透過 `jarvis_tts.TtsSynthesizer` 管理常駐 `jarvis_tts_worker.py`（stdin 每行 `{"id":1,"text":"...","path":"/tmp/raw.wav","speaker_id":58,"speed":1.25}`，stdout 回傳 `{"id":1,"ok":true,"sample_rate":24000,"duration":...}`），經 `ffmpeg loudnorm` 響度正規化後交由 WSLg 的 `paplay` 播放；無模型時備援呼叫 Windows WinRT／SAPI 合成子程序（stdin 為 `{"text":"回答","path":"Windows WAV 路徑","speed":1.25}`）。這項內部協定獨立於 ROS 的 `speech/command`。工作樹中的 Kokoro 合成與 Windows 備援入口見 [現行配置與程式索引](CURRENT_WORKSPACE.md#內部模組腳本與資料)。

### 12.3 Chat → Ollama HTTP

目前程式呼叫 `http://127.0.0.1:11434/api/chat`；以下是程式實際使用欄位，不是宣稱完整上游 API 規格。Chat 使用串流 JSON Lines；工具清單由 chat_core.TOOLS 產生。

```json
{
  "model":"qwen3.5:4b","stream":true,"think":false,
  "options":{"num_ctx":8192,"num_predict":1024,"temperature":0.3},
  "messages":[{"role":"system","content":"系統規則與當輪身分資訊"},{"role":"user","content":"我的筆在哪裡？"}],
  "tools":[{"type":"function","function":{"name":"inventory","description":"查詢工作台資料庫現況、物品或使用者。只讀。","parameters":{"type":"object","additionalProperties":false,"properties":{"action":{"type":"string","enum":["objects","users","status"]},"item":{"type":"string"},"location":{"type":"string"},"person":{"type":"string"}},"required":["action"]}}}]
}
```

上例 tools 節錄 inventory；正式第二個工具 workbench_action 使用相同四個參數，action enum=pick/place/restore/tidy/set_home/move。模型只提供這四個字串；user_id 由 Chat 注入，不由模型指定。缺少 item/location/person 時填空，參數每項最多 128 字元。

模型工具回覆與工具結果訊息：

```json
{"message":{"role":"assistant","content":"","tool_calls":[{"function":{"name":"inventory","arguments":{"action":"objects","item":"筆","location":"","person":"@me"}}}]},"done":true}
```

```json
{"role":"tool","tool_name":"inventory","content":"{\"objects\":[]}"}
```

串流也可能包含 message.content／thinking 增量；最後需 done=true，否則當作中斷。done_reason=length 當作輸出達上限錯誤。tool_name、content 目前不含 tool_call_id；trace 的 call_id 是本地計數，不是上游模型 ID。

舊 Agent 經 inventory.interpret 使用非串流 `stream:false`、`think:false` 與 JSON format schema，解碼 message.content 得到 `{"action":"objects","item":"筆","location":"","person":"@me"}`；明確句型可能完全略過模型。不是 Chat 的 tool_calls 協定，不可混用。

## 13. ROS 參數與非 JSON 標準介面

### Chat 會話身分覆寫 API

`POST http://localhost:8767/api/identity`，沿用 Chat 同源限制及 application/json：

```json
{"session_id":"existing-session-id","bypass_speaker_identity":true,"user_id":"U_B"}
```

啟用時 user_id 必須存在於 Inventory users；停用可省略 user_id。成功 200 回 `{"ok":true,"bypass_speaker_identity":true,"user_id":"U_B"}`；停用回 user_id=null。格式錯誤、未知使用者、會話忙碌或不存在回 400。Inventory 離線／逾時回 503，開關不生效。

開關只作用於指定會話；預設 false。生效後跳過 speaker_identity，使用指定手動 actor；切換來源或覆寫使用者會清除模型歷史，不重送舊任務。GET /api/state 新增 bypass_speaker_identity 與 identity_source（manual／speaker／manual_override）；turns[].identity_source 記錄提交當時來源。口述身分成功時 trace 增加 identity_resolved；因缺少身分停止工具循環時增加 identity_required。查詢工具回覆的 arm 限於 online、state、phase、held_object、active_request_id、progress、error，避免把過去故障當作當前狀態。

| 節點 | 本套件參數與預設 |
| --- | --- |
| admin | port=8765、chat_port=8767、arm_port=8768 |
| arm_sim | port=8768、accept_legacy=false；詳細 API 見 ARM_API_V1.md |
| chat | model=PROJECT_A_CHAT_MODEL 或 qwen3.5:4b、port=8767、speaker_source=manual，舊參數 use_speaker_identity=true 時預設為 auto |
| agent | model=PROJECT_A_MODEL 或 qwen3:4b |
| state | db_path=PROJECT_A_DB 或 /mnt/d/Robotics/project_a_ws/data/workbench.sqlite3、simulate_motion=false、arm_tracking=false；後兩者不可同時 true |
| microphone | seconds=5（1–30）、source=RDPSource、user_id=""、wav=""、web_control=false |
| mock_speaker | user_id=""、location=""、azimuth_deg=0.0 |
| speaker、monitor、mock_speech | 無額外業務參數 |

一般參數由啟動時讀取，不承諾執行時 ros2 param set 能改變應用行為；mock_speaker 每次發布讀參數，支援即時更新與格式驗證。標準 ROS parameter services 位於 /節點名/get_parameters、set_parameters、set_parameters_atomically、list_parameters、describe_parameters、get_parameter_types，使用 rcl_interfaces 的強型別，並非上述 JSON API。/parameter_events 同為 ROS 標準訊息。可用 `ros2 interface show rcl_interfaces/srv/SetParameters` 查完整型別。

## 14. 各組對接流程與驗收

| 負責端 | 最小流程 | 應核對 |
| --- | --- | --- |
| ASR 組 | 確認訂閱者 → 新 utterance_id + text 發 agent/input → 訂閱 agent/result | ID 相符、繁體文字、忙碌／錯誤；不重送新 ID 造成重複動作 |
| 聲紋／方向組 | 啟動 voice_detect 或 mock_speaker → 開 Chat 聲紋模式 → 說話或送文字 | 核對 actor/context、來源、有效期與方位缺失；精確分段及真人收音仍待驗收 |
| 資料庫組 | Inventory request → ok → 解析 result_json → 訂閱 state | 九種 action、澄清、無結果、規則衝突、模擬與一般差異 |
| 手臂組 | 優先依 ARM_API_V1.md 對接 command/control/event/state | 3D 連動已提供完整模擬閉環；實機仍需驗收與額外恢復設計。舊 arm/command 為相容介面 |
| 語音輸出組 | 訂閱 speech/command，播放 text | Jarvis 內部 TTS 不走此 Topic；避免兩套重複播報 |
| 前端組 | POST session → POST chat → 輪詢 state／turn_id | 202 是接受；busy/error/final、每輪 actor；admin 與 chat 的 API 不同埠 |
| 監控組 | transient_local 訂閱 state、訂閱 result/trace | 快照非心跳；trace 可無 turn_id；結果依 Chat／Agent 版本解析 |

Ubuntu-D 只讀查詢範例：

```bash
cd /mnt/d/Robotics/project_a_ws
source install/setup.bash
ros2 interface show workbench_interfaces/srv/Inventory
ros2 service call /project_a/workbench/inventory workbench_interfaces/srv/Inventory '{action: status}'
ros2 topic echo /project_a/agent/result
ros2 topic echo /project_a/arm/command
ros2 topic echo /project_a/workbench/state --qos-durability transient_local
```

跨程序須一致 ROS_DOMAIN_ID；chat_demo 預設 88。寫入／搬運測試用 SQLite 副本與獨立 domain；不要對正式資料直接跑本文全部動作範例。

本次為文件整理，已依 node、Inventory.srv、chat_core、chat_actions、voice worker 原始碼核對自訂端點；未重跑真實模型、硬體或跨機互通測試。未知輸入、並發、重啟去重與實體完成回報仍需各組整合驗收。

## 15. 契約原始碼

- [Inventory.srv](../src/workbench_interfaces/srv/Inventory.srv)、[state_node.py](../src/project_a_llm/project_a_llm/state_node.py)、[inventory.py](../src/project_a_llm/project_a_llm/inventory.py)
- [chat_node.py](../src/project_a_llm/project_a_llm/chat_node.py)、[chat_core.py](../src/project_a_llm/project_a_llm/chat_core.py)、[chat_actions.py](../src/project_a_llm/project_a_llm/chat_actions.py)
- [agent_node.py](../src/project_a_llm/project_a_llm/agent_node.py)、[admin_node.py](../src/project_a_llm/project_a_llm/admin_node.py)
- [mock_speaker_node.py](../src/project_a_llm/project_a_llm/mock_speaker_node.py)、[speaker_identity.py](../src/project_a_llm/project_a_llm/speaker_identity.py)
- [microphone_node.py](../src/project_a_llm/project_a_llm/microphone_node.py)、[speaker_node.py](../src/project_a_llm/project_a_llm/speaker_node.py)、[mock_speech.py](../src/project_a_llm/project_a_llm/mock_speech.py)
- [chat_voice.py](../src/project_a_llm/project_a_llm/chat_voice.py)、[chat_audio_worker.py](../src/project_a_llm/project_a_llm/chat_audio_worker.py)、[jarvis_tts.py](../src/project_a_llm/project_a_llm/jarvis_tts.py)、[jarvis_tts_worker.py](../src/project_a_llm/project_a_llm/jarvis_tts_worker.py)
