# 真實手臂現況報告（2026-12-20 00:20 更新：加上相機視覺）

## ★ 相機視覺（今晚新增）— 一張表看完

**結論：** 程式已能讓手臂「搬前、夾後、放後各看一眼」，物品不在／沒夾到／半路掉了會誠實回報、不再假裝成功；
更進一步的 `areas` 等級會在整個格子裡找物品、照偵測到的中心和方向去夾、放到空位。全部在本機算（numpy），不用 Gemini。
**預設關閉（off），關閉時行為和以前逐字相同。** 怎麼設定、怎麼決定用哪一級：見 [ARM_BRINGUP.md §11.5](ARM_BRINGUP.md)。

| 等級 | 現場要準備 | 準備時間 | 每次搬運多花（估） | 今晚證明 | 只有真手臂能證明 |
| --- | --- | --- | --- | --- | --- |
| off | 無 | 0 | 0 | 59 個舊測試 + 26 項 ROS 端到端全過；指令序列與舊版相同 | 現場教點 |
| verify | 相機節點、5 硬幣校正、空桌照 | ~15 分 | +11 秒（PTP 10%）／+16 秒（5%） | 假相機 ROS 端到端 12/12；單元測試涵蓋每種失敗 | 真照片下偵測準不準（燈光、陰影、桌面顏色）、TMflow 視覺工作要幾秒 |
| verify 省時版 | 同上 | 同上 | +3 秒 | 同上 | 同上 |
| areas | 上面 + 轉角校正 + 對準測試 | 再 ~10 分 | 同 verify | 假手臂：歪了／轉了也夾到、挑對外觀、滿了不夾、太擠拒絕 | 校正誤差夠不夠小（夾爪容許約 ±7 mm）、相機/工具角度關係 |
| 夾爪感測 | `start.sh gripper-test` | 2 分 | 0 | 假夾爪：自動找到訊號並寫入設定 | hw3 夾爪到底有沒有這個訊號 |

失敗時的回報（都回到安全位置、IDLE、可馬上下一個指令）：`OBJECT_NOT_FOUND`/`ITEM_NOT_IN_AREA`（沒去夾）、
`GRASP_FAILED`/`GRASP_MISSED`（重試 1 次後仍沒夾到，物品還在原格）、`ITEM_LOST_IN_TRANSIT`（位置未知）、
`WORKTOP_FULL`/`AREA_FULL`（夾之前就發現目的地滿了；夾起後才發現則預設放回原位並回報 `returned_to`）、`GRASP_REFUSED`（幾何上不安全，附中文原因）、`PERCEPTION_NOT_READY`。
安全：視覺結果只能改變教點的 X、Y 和夾爪轉角，而且只能在該區域的多邊形內；高度、rx、ry 永遠用教點的值；速度、安全方塊、
解鎖、急停規則全部照舊。

**早上的決定規則：** off 先完全可用 → 有空才做視覺 → verify 3 次正常搬運都對才留著 → `vision-touch` 對準且 verify 通過才試
areas，3/3 才用於展示 → 任何一次出錯一條指令降級（`start.sh perception verify` 或 `off`），不用重開。

新檔：`tm5_perception.py`（偵測、校正、空位、合成相機）、`tm5_look.py`（等級、夾取/放置幾何與拒絕理由）、`arm_vision.py`
（現場設定步驟）、`fake_tm_world.py`（假桌面：真的會夾、會掉、會拍照）、測試 `test_tm5_perception.py`（34）、
`test_arm_vision.py`（4）、`tm5_perception_smoke.py`（ROS 12 項）。協定只加了可選欄位：hints 的 `signature`/`size_mm`、
`signature_version`（`rgb8`；有 desk_vision 時也懂 `hue12v1`）、opt-in 的 `look` 指令、等級 off 也附 `perception` 回報、
3D 模擬手臂同一套欄位與 `vision_fault` 注入、新錯誤碼 `ITEM_LOST_IN_TRANSIT`、`GRASP_REFUSED`、`PERCEPTION_NOT_READY`。

---

## 〇、使用者已回答（2026-12-19 晚）

TMflow 版本、手臂 IP、實驗室電腦 IP、Listen 專案名稱：不確定 → **明天 10:00 由 `start.sh discover` 現場找**（只讀）。
夾爪和作業三相同（已寫進設定檔）；教導器操作與急停都是使用者本人；10 點開始架設；所有位置搆得到、物品平放。

## 一、需要你們提供的（短版，原清單）

**A. 在實驗室電腦上跑這幾行，把輸出拍照或貼過來（2 分鐘）**

```bash
lsb_release -a ; printenv ROS_DISTRO ; python3 --version ; hostname -I
ls ~/colcon_ws/src ; ros2 pkg list | grep -i tm
```

（作業三程式寫死 `/home/robot/colcon_ws`，所以我們猜 TA 的驅動在那裡；安裝程式會自動找。）

**B. 作業三時 TA 怎麼啟動手臂？** 請給「原樣的指令」：通常是 `ros2 run tm_driver tm_driver robot_ip:=<IP>` 和相機節點那一行；
以及手臂 IP（隊友資料寫 `192.168.50.108`，未確認）、有沒有設 `ROS_DOMAIN_ID`。

**C. 手臂上確認**：作業三的 Listen 節點專案還在、能 Play；視覺工作 `job1` 還在（只有拍照要）；夾爪還是末端 DO0、1 = 夾緊；
有沒有夾取感測器（隊友寫末端 DI2）——不確定就說不確定，預設不用它。

**D. 明天現場**：可以用 USB 把一個資料夾放到實驗室電腦並建置（不用網路、不用 sudo）；筆電要和實驗室電腦在同一個網段
（實驗室電腦怎麼接網路？接手臂的那條線是直連還是經過交換器？）；實驗室電腦的 8769 埠要能連；
預留約 30 分鐘教點位＋慢速試跑；一位隊友整場手放在急停上；明天幾點能拿到手臂。

---

## 二、一句話結論

手臂端程式已改成**照抄作業三在實驗室電腦上跑過的做法**（`send_script` + `PTP("CPP",…)`、`set_io` 夾爪、看 TCP 位置停穩判斷到點），
並做成一個 USB 部署包、一套教點工具。全部在「假 TM 手臂」上測過；**明天剩下的未知數是現場數字（點位、IP），不是程式**。
真手臂上有沒有問題，只有明天接上才知道。

## 三、這一輪改了什麼（白話）

| 項目 | 內容 |
| --- | --- |
| 動作介面 | 改用 `/send_script`（TMscript 字串，mm/度、速度 %、加速 ms），格式和作業三、官方驅動原始碼一致；舊的 `/set_positions` 留作備用選項 |
| 到點判斷 | 不再依賴速度欄位，改成「TCP 位置停穩 0.4 秒且離目標 6 mm 內」（作業三的做法）；Ethernet Slave 沒送速度資料也能用 |
| 部分教點 | 沒教的位置不會讓程式出錯；需要它的任務在動作前被拒絕，Jarvis 念中文原因；收納時跳過「家還沒教」的物品 |
| 內插 | 每排只教兩端（A1、A4），中間自動算；單獨教的格子會覆蓋內插 |
| 教點工具 `arm_teach` | 移到位置按 Enter 記錄；`--list` 看缺哪些；`--goto A1` 慢慢移到上方檢查；`floor` 量桌面下限；`mark1..8` 記視覺校正點 |
| 物品高度 | 每個物品可設夾取高度偏移與下降高度（預設 0 = 教的高度） |
| 夾取感測器 | 一個開關 `gripper.use_grasp_sensor`，預設關（沒驗證過） |
| 速度 | 首跑 PTP 5 %（作業三校正用）、展示 PTP 10 %（作業三搬方塊用），`start.sh fast/slow` 切換；估計一次搬運 28 / 18 秒 |
| 拍照（加分） | 真的拍：`Vision_DoJob(job1)` → `/techman_image` → PNG → 送筆電 camera_inbox；預設關 |
| 部署包 | `python scripts\make_lab_bundle.py` → `dist\arm_lab_bundle\`：`install.sh`、`start.sh`、5 行 README，只依賴 rclpy/std_msgs/sensor_msgs/tm_msgs |
| 網路 | 確認筆電只走 HTTP 主動連實驗室電腦 8769（事件也是筆電去拉），不需要共用 ROS 網路；只有拍照要實驗室電腦連筆電 6189 |

## 四、已在「假手臂」上證明的

- 單元測試 56 項全過（含新項目：TMscript 格式與作業三一致、沒有速度欄位也能到點、未教位置拒絕且不動、
  內插與覆蓋、收納跳過未教的家、物品高度偏移、感測器開關、拍照成功與沒影像逾時、PNG 編碼）。
- ROS 實跑 26 項全過：示範腳本全部動作、暫停／繼續、放棄放回、未教位置、拍照、8 種故障（驅動不回應、控制器報錯、
  到不了、回饋中斷、急停、專案停止、沒夾到、相機沒影像在單元測試）。
- 教點工具：新檔、教點、拒絕不合法的點（例如低於桌面下限）、內插、`goto` 移到內插的格子上方。
- 部署包：在「乾淨的家目錄」從 zip 安裝 → 找不到 tm_msgs 時清楚停下 → 找到後建置 → 唯讀檢查 → 啟動節點 → HTTP 健康檢查 → 解鎖。
  模擬時抓到並修好一個真 bug：安裝腳本的嚴格模式會讓 ROS 環境載入失敗。
- 程式風格檢查（flake8）通過。

## 五、只有明天接上真手臂才能證明的

驅動連得上；`send_script` 的 PTP 真的照我們格式動；回報座標和教導器一致；夾爪腳位與方向；停止與重新下達的實際行為；
速度與路徑不撞東西；夾得穩；相機與 job1；實際搬運時間。

## 六、明天現場時間（估計）

| 情況 | 時間 |
| --- | --- |
| 實驗室電腦的 TA 驅動能用、Listen 專案在 | 約 45 分鐘：安裝 3、開驅動 5、教 10 個點 20、goto+guided 10、切換+冒煙測試 5 |
| 驅動或專案有問題 | 再加 20–40 分鐘，風險高（需要會 TMflow 的人） |

T-30 冒煙測試全過才用真手臂，否則 `use-twin` 回 3D，展示照常。

## 七、改了哪些檔（都沒有 commit）

新增：`project_a_arm_node/{tm5_driver.py, tm5_link.py, tm5_config.py, tm5_image.py, fake_tm_core.py, fake_tm_driver.py, arm_check.py}`、
`config/{tm5_site.example.json, tm5_site.lab.json}`、`test/{test_tm5_driver.py, tm5_fake_stack_smoke.py}`（以上在 `src/project_a_arm_node/`）、
`deploy/lab_pc/{install.sh, start.sh, README.txt}`、`scripts/{arm_check.sh, make_lab_bundle.py}`、`docs/ARM_BRINGUP.md`、`docs/ARM_REAL_STATUS.md`。
產物（可刪、不要 commit）：`dist/arm_lab_bundle/`、`dist/arm_lab_bundle.zip`。

修改：`robot_executor.py`（動作前檢查失敗保持 IDLE；`photo` 只在 `allow_photo` 開啟時接受；收納跳過驅動說「沒教」的家）、
`robot_node.py`（`driver_config`、`tm5_allow_unverified`、`tm5_armed`、`allow_photo`；`driver_class:=tm5`；解鎖 topic）、
`setup.py`（`fake_tm_driver`、`arm_check`、`arm_teach` 指令、兩個設定範本）、`package.xml`（加 `sensor_msgs` 執行依賴）。

**通訊格式（wire contract）沒有改**：指令、事件、欄位都和 ARM_API_V1 相同；新的錯誤代碼（`LOCATION_NOT_TAUGHT` 等）只是
error.code 的新值、訊息是中文；收納結果多了一種跳過原因 `LOCATION_NOT_TAUGHT`；`photo_captured` 事件多帶
`width/height/png_bytes/delivered/saved_path`。
