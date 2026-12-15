# Project A 八格工作台雙機部署與驗收

適用組員的 [project_a_control](https://github.com/lee940750/project_a_control/tree/e79b6a2cc1332d6c73faa6ddc1b2cc627845caf5)。這一版由主控電腦執行獨立網頁，TM5 電腦執行組員控制程式和本專案的閘道。

| 負責端 | 部署內容 | 第一輪驗收 |
| --- | --- | --- |
| TM5 電腦 | 以 ROS 2 Humble 執行組員 Mock、`lan_gateway` 與庫存服務 | 看到主控送來的物品、指令和回執 |
| 主控 Windows | 以 Python 3 啟動本機測試 UI 與測試 SQLite | 發布八格庫存，完成一筆搬運並核對原始儲位 |

完整欄位、舊資料轉換與組員端待更新項目見 [工作台位置規格](WORKBENCH_LOCATION_SPEC.md)。

## 工作台格位

| 區域 | 可用格位 | 測試初始物品與原始儲位 |
| --- | --- | --- |
| A 區 | `A1`、`A2`、`A3`、`A4` | 筆 `P01 → A1`，橡皮擦 `E01 → A4` |
| B 區 | `B1`、`B2`、`B3`、`B4` | 立可帶 `CT01 → B1`，筆芯盒 `LEAD01 → B2` |

每格最多一件。其餘格位初始為空。桌面為 `Workbrench`，左右交付區為 `Place_L`、`Place_R`。聯調指令使用確切格號，歸還使用每件物品自己的原始格號。

```mermaid
flowchart LR
    DB["主控 Windows<br/>SQLite 測試副本"] --> UI["本機測試 UI<br/>127.0.0.1:8770"]
    UI <-->|"HTTP + SSE · 8769<br/>庫存快照、指令、事件"| GW["TM5 電腦<br/>lan_gateway + 測試庫存"]
    GW <-->|"同機 ROS 2<br/>Arm v1、Inventory、ArmAuthorize"| ARM["組員 arm_node.py"]
    ARM --> TM["Mock 或現場 TM5"]
```

## 1. TM5 電腦建置

TM5 電腦需有 Git、ROS 2 Humble、colcon 和 ROS 介面建置工具。從 GitHub 取得此分支後，在該目錄建置兩個套件。

```bash
git clone --branch deploy/tm5-lan-eight-slots --single-branch \
  https://github.com/Ktliu-Tyler/TM-LLM-Robot.git ~/project_a_lan_ws
cd ~/project_a_lan_ws
source /opt/ros/humble/setup.bash
colcon build --base-paths src --symlink-install --packages-select workbench_interfaces project_a_arm_node
source install/setup.bash
ros2 pkg executables project_a_arm_node
ros2 interface show workbench_interfaces/srv/ArmAuthorize
```

離線部署也可在 `~/project_a_lan_ws` 建立 `src`，把聯調 ZIP 解壓到 `src` 後執行相同的建置指令。兩個機器人端終端都載入新建的 overlay。若現場原本有 `ArmAuthorize.srv`，先比對 `ros2 interface show`，確認請求為 `boot_id`、`request_json`，回覆為 `ok`、`error`。實機驗收時兩個程序使用同一份編譯產物。

若 TM5 電腦還沒有組員控制程式，可另開測試 checkout。已有的實機 checkout 可繼續依組員自己的部署方式管理。

```bash
git clone https://github.com/lee940750/project_a_control.git ~/project_a_control
git -C ~/project_a_control checkout e79b6a2cc1332d6c73faa6ddc1b2cc627845caf5
```

## 2. TM5 電腦先跑組員 Mock

**終端 A** 開組員的假手臂，供第一輪驗收。`team_mock` 使用組員的 `ArmNode` 和 `VisionFakeArm`，載入完整八格位置與上表的初始物品。組員無參數入口只支援舊的四格假手臂。改用其他測試 domain 時，兩個終端一併更改。

```bash
source /opt/ros/humble/setup.bash
source ~/project_a_lan_ws/install/setup.bash
export ROS_DOMAIN_ID=96
export ROS_LOCALHOST_ONLY=1
ros2 run project_a_arm_node team_mock ~/project_a_control
```

**終端 B** 開閘道並啟用資料庫服務。用 `ip -4 -brief address` 找出跟主控同網段的 IP，替換 `192.168.1.50`。若已有防火牆，允許主控 Windows IP 連 TM5 電腦的 TCP `8769`。

```bash
source /opt/ros/humble/setup.bash
source ~/project_a_lan_ws/install/setup.bash
export ROS_DOMAIN_ID=96
export ROS_LOCALHOST_ONLY=1
read -rsp 'Arm Token: ' ARM_TOKEN
printf '\n'
ros2 run project_a_arm_node lan_gateway --ros-args \
  -p enable_workbench:=true -p lan_host:=192.168.1.50 \
  -p lan_port:=8769 -p auth_token:="$ARM_TOKEN"
```

Token 使用兩端約定的非空測試值，例如以 `arm-` 開頭的英數字串。這兩個 ROS 程序共用本機 domain，Windows 只走 HTTP/SSE。域內各保留一個 arm v1 執行端和一組 `Inventory`／`ArmAuthorize` 服務。若現場 TM driver 位於同一台電腦，也使用相同 domain 和 localhost 設定；若現場 driver 使用不同 DDS 配置，實機模式改用組員已驗證的配置。

## 3. 在自己的 Windows 啟動 UI

Windows 需有 Git 和 Python 3.10 以上。新電腦可從同一個 GitHub 分支開始，直接生成四件示範物品的八格測試資料庫。已有八格測試副本時，從設定 `PYTHONPATH` 開始，略過資料庫生成。換成 TM5 電腦的實際 IP 與兩端共用的 Token。

```powershell
git clone --branch deploy/tm5-lan-eight-slots --single-branch https://github.com/Ktliu-Tyler/TM-LLM-Robot.git project-a-lan
Set-Location project-a-lan
$env:PYTHONPATH = "$PWD\src\project_a_arm_node"
$env:PROJECT_A_ARM_TOKEN = '<與 TM5 電腦相同的 Token>'

New-Item -ItemType Directory -Force -Path .\data | Out-Null
python -m project_a_arm_node.prepare_slot_db --demo --output .\data\workbench-lan-slots.sqlite3
Test-NetConnection 192.168.1.50 -Port 8769
python -m project_a_arm_node.local_panel --url http://192.168.1.50:8769 --db .\data\workbench-lan-slots.sqlite3
```

若要從原資料庫建立副本，將生成指令的 `--demo` 換成 `--source .\data\workbench.sqlite3`。程式會保留已有的精確格位與桌面現址，依上表轉換四件示範物品的舊 A／B 位置。已有的輸出檔會保留，舊區位無法唯一對應其他物品時需先在測試副本指定精確格號。

## 4. 雙機 Mock 驗收

請兩端一起對照下表。Windows 開 [本機測試介面](http://127.0.0.1:8770/)，TM5 電腦保留 Mock 和閘道兩個終端。

| 步驟 | 主控 Windows | TM5 電腦與通過條件 |
| --- | --- | --- |
| 1. 驗證連線 | `Test-NetConnection` 顯示 `TcpTestSucceeded=True`，UI 顯示 **ONLINE／IDLE**。 | 閘道監聽 TCP `8769`，Mock 有 v1 `state` 心跳。 |
| 2. 發布快照 | 按「發布本機 SQLite 快照」，應顯示 TM5 已收到 4 件物品和八格占用。 | 執行下方 Topic 與 Service 指令，`P01` 的 `location` 與 `home_location` 都是 `A1`。 |
| 3. 搬運 | 點 `P01`，來源 `A1`，目標 `B4`，按 **HANDOVER**。 | 同一請求依序看到 `accepted`、`pick_completed`、`place_completed`、`task_completed`。結尾為 `SUCCEEDED`，`simulated=true`。 |
| 4. 核對回報 | TM5 現址顯示 `B4`，原始儲位仍為 `A1`，本機測試副本仍顯示 `A1`。 | 再查 `P01`，回覆為 `location=B4`、`home_location=A1`。 |
| 5. 重測準備 | 以 `B4 → A1` 再送一筆 **HANDOVER**，等完成後才開始下一輪。 | 回覆現址回到 `A1`。也可停止並重啟 Mock 和閘道，再發布起始快照。 |

在 TM5 電腦開第三個終端，載入與前兩個終端相同的環境。

```bash
source /opt/ros/humble/setup.bash
source ~/project_a_lan_ws/install/setup.bash
export ROS_DOMAIN_ID=96
export ROS_LOCALHOST_ONLY=1
ros2 topic echo /project_a/workbench/state std_msgs/msg/String \
  --qos-durability transient_local --qos-reliability reliable --once
ros2 service call /project_a/workbench/inventory workbench_interfaces/srv/Inventory \
  "{action: objects, item: P01}"
```

快照只傳物品 ID、名稱、擁有者 ID、`location` 和 `home_location`。閘道驗證快照後發布 `/project_a/workbench/state`，同時從記憶體提供 Inventory 查詢。TM5 鏡像依取放里程碑及終態更新；有已接受但結果未確認的任務時可標為 `UNKNOWN`。

在 **Windows 測試 SQLite** 區可選物品，修改目前位置與預設歸位格，按 **儲存到本機 SQLite**。需要把搬運結果留下時，等 TM5 回到 `ONLINE / IDLE`，核對遠端鏡像與現場，再按 **將遠端庫存寫回本機 SQLite**。寫回涵蓋各件物品的目前位置和預設歸位格。**發布本機 SQLite 快照** 則把本機檔案的內容同步到 TM5。使用 `--db` 指定測試資料庫。

## 5. 歸還與實機驗收

- **歸還到原位** 發送組員的 `retrieve`，只指定物品 ID。組員節點會從 Inventory 查詢 `home_location`，以原請求 ID 轉成 `handover` 並回報。快照的物品現址要是 `Workbrench`，且該儲位和歸還區要有組員校正與設定。一般 `HOME` 是空爪回待命姿勢。
- `team_mock` 可先驗收搬運和庫存網路。它未配置歸還視覺，點「歸還到原位」會回 `UNCONFIGURED_SOURCE`。測歸還時請用組員已配置的歸還預覽，再進實機。
- 組員程式會拒絕已被占用的目的地。實機要在組員設定中為所用格位補齊相機 `sources` 與 `tm.destinations`，同步 `tm.initial_objects` 與現場擺放。例如 `A1` 要分別對應取物來源、放置點及正確物品的初始或原始格位。八格 UI 的排列表只表示格號和占用。
- 由現場操作員依[組員實機文件](https://github.com/lee940750/project_a_control/blob/e79b6a2cc1332d6c73faa6ddc1b2cc627845caf5/ARM_TEST.md)啟動已驗證的 TM driver、視覺與實機執行端。先停止 Mock。閘道需加 `-p allow_motion_authorization:=true` 才可回應實機授權。它會核對目前機器人 boot ID、這筆 UI 派送的完整命令、`accepted` 回報，以及快照中的擁有者、現址和原位。啟用後仍由組員執行端判斷硬體就緒與實際動作。
- 連實機前，組員需將舊程式中的歸還來源及現場校正設定改為[規格](WORKBENCH_LOCATION_SPEC.md)的 ID，兩端再一起重啟。既有 GitHub 對照版本的 `RETURN_SOURCE` 仍使用中文桌面名稱。
- 隔離測試 domain。使用現場實體急停監護；UI 的 ESTOP 走網路與軟體。實機成功需看到 `physical_completion: true` 並現場確認。

若 UI 顯示 TM5 無法連線，先在 Windows 執行 `Test-NetConnection 192.168.1.50 -Port 8769`。若可連卻 OFFLINE，在 TM5 電腦檢查 domain、`/project_a/arm/v1/state` 和組員程式終端。若回 `401`，核對兩端 Token 並重啟主控 UI。若回 `INVENTORY_REJECTED`，檢查所選使用者、來源、TM5 鏡像位置與實機開關。收到 `202 dispatched` 時用該請求 ID 等事件回執。
