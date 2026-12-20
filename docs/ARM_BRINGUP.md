# 真實 TM5 手臂上線步驟（展示當天用）

> 標記說明：【模擬已驗證】= 在沒有手臂的情況下，用「假 TM 驅動」跑過完整流程；【未驗證】= 還沒碰過真手臂，
> 只是根據官方原始碼、作業三（hw3_team16）程式或隊友資料推論。**今天沒有接手臂，所有關於真 TM5 的說法都是未驗證。**

## 0. 一句話

**實驗室電腦**（Ubuntu 22.04，作業三跑過手臂的那台）跑 TA 的 `tm_driver` + 我們的 `robot_node`（真手臂驅動）；
**筆電**跑 Jarvis 對話，透過區網 HTTP（實驗室電腦的 8769 埠）指揮手臂。兩台不需要共用 ROS 網路。

```
筆電（WSL：chat + 控制室）──HTTP 8769──▶ 實驗室電腦：robot_node ──ROS──▶ tm_driver ──▶ TM5
         ▲                                     │ 拍照時 POST PNG
         └──── Windows camera_inbox :6189 ◀────┘
```

動作走作業三驗證過的介面：`/send_script` 送 `PTP("CPP",x,y,z,rx,ry,rz,速度%,200,0,false)`（mm/度），
夾爪走 `/set_io`（末端模組 DO0，1=夾緊），到點判斷看 `/feedback_states` 的 TCP 位置「停穩且離目標 6 mm 內」。

**展示當天順序**（每步細節在下面）：
`install` → **`discover`** → `driver` → `check` → `teach` → `goto` 逐點看 → `guided` → `verify` → `node` → `arm` → 筆電 `use-real`

**一個人操作（教導器 + 急停 + 鍵盤都是你）**：把實驗室電腦的鍵盤／螢幕搬到教導器旁邊、站在手臂工作範圍外，
教導器拿在手上（教導器上就有急停鈕）。**每一個會動的步驟都要你在實驗室電腦按 Enter 才開始**，
不需要同時操作兩台設備：教點時手臂不動（你用教導器或手拉把它擺好，放手、走回鍵盤按 Enter 記錄）；
`goto` / `guided` 每步先印出要去哪裡，你看清楚、手放在急停上，再按 Enter。夾爪：使用者確認和作業三相同（末端 DO0，1 = 夾緊）。

---

## 1. 今晚：把部署包放進 USB

在這台筆電（Windows PowerShell，repo 目錄）：

```powershell
python scripts\make_lab_bundle.py
```

產生 `dist\arm_lab_bundle\`（資料夾）和 `dist\arm_lab_bundle.zip`，整個資料夾複製到 USB。
內容：`install.sh`、`start.sh`、`README.txt`、`src/project_a_arm_node/`（不含測試）。
**實驗室電腦只需要**：ROS 2（rclpy、std_msgs、sensor_msgs）、TA 驅動工作區裡的 `tm_msgs`、Python 標準函式庫。
不用網路、不用 sudo、不用 numpy/OpenCV。

支援的 ROS 版本：**Humble**（模擬驗證過）。Iron/Jazzy 理論上可以（只用到 rclpy 和標準訊息），但**未驗證**；
`install.sh` / `start.sh` 偵測到不是 humble 會提醒。

---

## 2. 實驗室電腦：安裝（約 2 分鐘）

1. USB 上的 `arm_lab_bundle` 資料夾複製到家目錄（只有 zip 時：`python3 -m zipfile -e arm_lab_bundle.zip ~`）。
2. 執行：

```bash
bash ~/arm_lab_bundle/install.sh
```

它會依序檢查：Ubuntu 版本 → ROS 2 → **找 TA 驅動工作區的 tm_msgs**（自動找 `~/colcon_ws`，作業三程式寫的就是
`/home/robot/colcon_ws`）→ 建置到 `~/project_a_arm_ws` → 建立 `~/project_a_arm/tm5_site.json`（只有 home）。
找不到 tm_msgs 時會停下來說明；指定位置：`TM_DRIVER_WS=<資料夾> bash ~/arm_lab_bundle/install.sh`。
重新安裝不會蓋掉教過的點位。【模擬已驗證：在乾淨的 HOME 上從 zip 安裝、啟動、連線】

之後所有操作都用 `bash ~/project_a_arm/start.sh <指令>`（不加指令會印說明）。

---

## 3. 先找出三個未知數：`discover`（只讀，不會動）

我們不知道：手臂 IP、TA 怎麼啟動驅動、Listen 專案還在不在。一條指令找：

```bash
bash ~/project_a_arm/start.sh discover
```

它會：列出這台電腦的網路位址 → 搜尋指令紀錄與檔案（`~/.bash_history`、`~/colcon_ws` 的 README/launch、桌面筆記）裡
含 `tm_driver` / `robot_ip` / `ROS_DOMAIN_ID` 的行，列出找到的 IP → 列出已安裝的 tm 套件與 ROS 版本 → 看有沒有驅動
已經在跑（也會試找到的 ROS_DOMAIN_ID）→ ping 每個候選 IP 和 192.168.50.108，並只「開了就關」地試 5891（狀態）和
5890（Listen）埠（驅動已連線時不碰這兩個埠）→ 最後一行是**白話結論與下一個指令**，例如
「手臂 192.168.50.108 連得到；5890 沒開 = Listen 專案沒在跑：到教導器打開作業三的 Listen 專案按 Play，然後執行：
`bash ~/project_a_arm/start.sh driver 192.168.50.108`」。IP 和設定檔不同時，它會叫你先 `start.sh set-ip <IP>`。

驅動起來之後**再跑一次 `discover`**：它會讀驅動回報的狀態（Listen 節點連線、專案執行／暫停、急停、錯誤碼、
教導器專案速度）並只印一個要做的動作（例如「到教導器打開 Listen 專案並按 Play」）。
TMflow 版本讀不到（驅動資料裡沒有這個欄位），**對我們不影響**：作業三在同一台手臂、同一台電腦上就是用
`/send_script` + `/set_io`，我們用的完全一樣；若是 TMflow 1.x，TA 用的應是 tmr_ros2，服務名稱與 TMscript 相同【未驗證】。
【模擬已驗證：沒有驅動時與假驅動在跑時的結論】

### 3.1 教導器上找不到 Listen 專案時：自己做一個（約 5 分鐘）【未驗證】

1. 教導器登入後新增專案（Project → New），取名例如 `jarvis_listen`。
2. 流程：從 **Start** 拉一個 **Listen** 節點接在後面；Listen 節點的「離開」出口（逾時／結束）接回 Listen 節點自己，
   讓它一直等指令。不用加別的節點（動作和夾爪都由我們的程式送）。
3. 存檔。教導器的系統設定裡確認 **Ethernet Slave** 已開啟、資料表用 **TM ROS** 預設的那份（若選單沒有，選有
   Robot_Error、Project_Run、Coord_Robot_Tool、End_DI/DO 等欄位的那份）。
4. 按 **Play**；畫面停在 Listen 節點 = 等待中。專案速度調到 100%（我們的速度會再乘上它）。
5. 回實驗室電腦再跑 `discover`：應該看到 5890 開了、結論是「另開終端執行 start.sh driver …」。

## 3.2 TMflow 與手臂驅動（終端 1，一直開著）【未驗證】

1. 教導器上開啟作業三用的 **Listen 節點專案**並按 **Play**，停在 Listen 節點。
2. 啟動驅動（IP 預設讀設定檔，隊友資料是 `192.168.50.108`，請跟 TA 確認）：

```bash
bash ~/project_a_arm/start.sh driver
```

   若 TA 給過不同的啟動指令（例如不同 domain），**以 TA 的為準**，並在每個終端設定相同的 `ROS_DOMAIN_ID`。
3. 要拍照才需要（終端 4）：`bash ~/project_a_arm/start.sh camera`（TA 的相機節點；找不到就用作業三的指令）。

---

## 4. 唯讀檢查（終端 2，不會動）

```bash
bash ~/project_a_arm/start.sh check
```

印出設定摘要、還沒教的位置、ping 手臂、5890/5891 埠、驅動服務（`/send_script`、`/set_io`）、
手臂回饋（急停、錯誤、Listen 節點）、目前 TCP 座標。全部 `[OK]` 才繼續。

---

## 5. 教點位（最花時間，約 20–30 分鐘）

把手臂用教導器或手拉（FREE 鍵）移到位置：**夾爪中心對準物品、停在「夾取高度」、夾爪朝下**，按 Enter 就記錄，
不用抄數字。手臂沒停穩會拒絕記錄。

```bash
bash ~/project_a_arm/start.sh teach floor home A1 A4 B1 B4 Workbrench#1 Workbrench#2 Place_L Place_R
```

- `floor`：夾爪尖端輕碰桌面 → 桌面安全下限 = 該高度 + 3 mm（之後任何低於它的點都會被拒絕，像作業三的「桌面 + 5 mm」）。
  **先教 floor 再教其他點**；如果某個點被說「outside workspace_limits_mm」，通常是還沒教 floor。
- **只教每排的兩端**：A1、A4 → A2、A3 自動內插（B 排同理）。內插不準的格子，單獨再教一次就會覆蓋：`teach A3`。
  最少 **10 個點**：floor、home、A1、A4、B1、B4、Workbrench#1、#2、Place_L、Place_R。
- `Workbrench#1`、`#2`：桌面上兩個放置點（展示時桌上會同時有筆和立可帶）。
- 選用：`photo`（拍照姿態；預設是作業三的 `230,230,400,-180,0,135`）、`mark1`..`mark8`（視覺校正標記，見第 11 節）。
- 隨時看進度：`bash ~/project_a_arm/start.sh list`（已教／內插／未教）。
- **沒教完也能用**：缺的位置手臂會拒絕，Jarvis 會念「A3 這個位置還沒有教點位，手臂不會過去…」，不會當機也不會動。
  收納時如果某物品的家還沒教，會跳過它（`LOCATION_NOT_TAUGHT`），不會夾起來放不回去。【模擬已驗證】

**每個物品的夾取高度微調**（選用）：編輯 `~/project_a_arm/tm5_site.json` 的 `items`，例如
`"E01": {"grasp_z_offset_mm": 10, "approach_height_mm": 100}`（夾高 10 mm、從 100 mm 上方下降）。
預設 0 = 就在教的高度夾；寧可夾高也不要撞桌子。

---

## 6. 逐點檢查與逐步測試（每一步都要按 Enter）

```bash
bash ~/project_a_arm/start.sh goto A1            # 慢慢移到 A1 上方懸停，用眼睛看有沒有對準
bash ~/project_a_arm/start.sh goto A1 --touch    # 下到真正的夾取高度（格子要空）
bash ~/project_a_arm/start.sh guided             # 夾爪開合 → home → 空格懸停 → 抬高 40 mm 乾跑 → 真的夾 P01：A1→桌面→放回
```

偏了就把手臂移到正確位置、`teach` 那一格再記一次。Ctrl+C 會立刻送停止（`StopAndClearBuffer()`）。
**現場一人手放在實體急停上。** 全部確認後：

```bash
bash ~/project_a_arm/start.sh verify   # 輸入 yes → operator_verified = true
```

---

## 7. 速度：首跑慢速 → 展示速度

| 模式 | 設定 | 來源 | 一次搬運估計 | 10 次搬運 |
| --- | --- | --- | --- | --- |
| 首跑慢速（預設） | PTP 5 %、加速 200 ms | 作業三校正時用 5 % | 約 28 秒 | 約 4.6 分 |
| 展示速度 | PTP 10 %、加速 200 ms | 作業三搬方塊用 10 % | 約 18 秒 | 約 3 分 |
| 隊友的 1 % | — | 隊友資料 | 約 110 秒 | 約 18 分（太慢，不採用） |

估計方法【未驗證】：TM5-900 關節最高約 180°/s，PTP 百分比約等於關節速度比例；一次搬運 =
到來源上方 → 下降 → 夾 → 上升 → 到目的上方 → 下降 → 放 → 上升，共 6 段移動 + 3 次夾爪（各約 1 秒）+ 每段約 0.7 秒的停穩判斷。
實際要看真實點位距離；guided 跑完會知道真實時間。**7–8 分鐘的劇本建議用展示速度。**

切換（要重啟 node 才生效）：

```bash
bash ~/project_a_arm/start.sh fast     # 展示速度 PTP 10 %
bash ~/project_a_arm/start.sh slow     # 回首跑慢速 PTP 5 %
```

---

## 8. 啟動手臂節點並解鎖（終端 2 → 終端 3）

```bash
bash ~/project_a_arm/start.sh node     # 終端 2，一直開著；會印出筆電要連的網址
bash ~/project_a_arm/start.sh arm      # 終端 3：確認安全後解鎖（之後 Jarvis 才能動手臂）
```

啟動時手臂不會動；沒解鎖時任何指令都回 `NOT_ARMED`；解鎖後第一個動作要求手臂靜止在 home。
`disarm` 立刻鎖住並送停止。

---

## 9. 網路：筆電 ⇄ 實驗室電腦【未驗證】

已從程式確認：筆電的控制室用 `lan_client` **主動**連實驗室電腦 `http://<IP>:8769`（送指令 = POST；收事件 = 定時查詢
＋ SSE 長連線，也是筆電主動連過去）。**不需要共用 ROS domain，筆電也不用開任何埠讓手臂連進來**（拍照除外）。

需要的條件：
1. 筆電和實驗室電腦在**同一個網段**（接同一台路由器／交換器，或同一個實驗室 Wi-Fi 且彼此不隔離）。
   實驗室電腦 IP：在它上面跑 `hostname -I`。
2. 實驗室電腦的 **8769 埠**能被連到（Ubuntu 預設防火牆 ufw 通常是關的）。
3. 在筆電測試（PowerShell 或 WSL 都可以）：

```powershell
curl.exe -H "X-Arm-Token: arm-jarvis-demo" http://<實驗室電腦IP>:8769/api/arm/v1/health
```

   回 `{"ok": true, "mode": "robot_node:tm5", ...}` 就通了。
4. **只有拍照**需要反方向：實驗室電腦 POST 照片到筆電 Windows 的 `camera_inbox`（6189 埠）。
   第一次執行 camera_inbox 時 Windows 防火牆會問，選「允許私人網路」。WSL 不用設定 port-forward（收件程式跑在 Windows）。
5. 筆電的 WSL 對外連線走 NAT，主動連出去本來就可以，不需要 mirrored networking。

---

## 10. 筆電：一條指令切換 3D ⇄ 真手臂

筆電的控制室（8765）要開著：

```bash
scripts/arm_check.sh use-real http://<實驗室電腦IP>:8769
```

四步各印一行：關串聯 → 測試節點 → 把筆電資料庫的物品位置送過去 → 開串聯。都沒有 `error` 才算成功。
出狀況切回 3D：`scripts/arm_check.sh use-twin`，然後 `scripts/run_demo.cmd reset`。**真手臂還在動就先按實體急停。**
token 兩邊相同：預設 `arm-jarvis-demo`（`ARM_TOKEN` 可改，不能留空）。【模擬已驗證：私人隔離堆疊】

---

## 11. 拍照（加分項，預設關閉）【拍照流程模擬已驗證；真相機未驗證】

作業三證明：送 `Vision_DoJob(job1)` 後，TA 的相機節點會把手臂相機的畫面發到 `/techman_image`。我們的做法：
移到 `photo_pose` → `Vision_DoJob(job1)` → 取下一張 `/techman_image` → 轉 PNG（純 Python）→ 存到 `~/project_a_photos/`
→ POST 到筆電 `camera_inbox`（`http://<筆電IP>:6189/api/DET`）→ 回 home。

開啟：設定檔 `photo.enabled: true`、`photo.inbox_url: "http://<筆電IP>:6189/api/DET"`，重啟 node（會自動帶 `allow_photo`）。
機器人端要有：TMflow 視覺工作 **job1**、Listen 節點專案在跑、TA 相機節點在跑（`start.sh camera`）。
12 秒內沒收到影像 → `CAMERA_TIMEOUT`，訊息會提示檢查相機節點與 job1；Jarvis 改用最近的照片。

**桌面校正可以直接用 arm_teach**：在桌面貼 4–6 個標記，手臂在 photo 姿態拍一張；再把夾爪尖端逐一對準標記，
`teach mark1 mark2 …` 記下 X、Y（mm）。`start.sh list` 會印出 `--points` 要填的手臂座標，像素座標照 VISION_HANDOFF.md 第 4 節讀。
平面 4 點校正只需要「標記在手臂座標的 X、Y」，所以 arm_teach 記到的就夠用；作業三的完整手眼校正不需要。

---

## 11.5 相機視覺：搬之前、搬之後看一眼（選用，預設關閉）【假手臂已驗證；真相機、真燈光、真夾爪都未驗證】

**為什麼要做：** 沒有相機時手臂是「盲搬」：物品不在、沒夾到、半路掉了，程式都會回報成功，資料庫就錯了。
開了視覺之後，這些情況會變成誠實的失敗訊息（Jarvis 會念出原因），而且手臂回到安全位置、可以馬上接下一個指令。
完全在實驗室電腦本機算（numpy），**不用 Gemini、不花 token**。

### 三個等級（隨時切換，node 開著也會立刻生效）

```bash
bash ~/project_a_arm/start.sh perception off      # 盲搬（預設；和以前一模一樣）
bash ~/project_a_arm/start.sh perception verify   # 照教點搬，但搬前、夾後、放後各看一眼
bash ~/project_a_arm/start.sh perception areas    # 在整個格子/區域裡找物品，照偵測到的中心和方向去夾；放到空位
```

| 等級 | 會抓到什麼 | 現場要準備 | 準備時間 | 每次搬運多花 | 今晚證明到哪 |
| --- | --- | --- | --- | --- | --- |
| off | 什麼都不檢查 | 無 | 0 | 0 | 假手臂全部通過（行為與舊版逐字相同） |
| verify | 物品不在（不去夾）、沒夾到（自動重試 1 次）、半路掉了／被拿走（位置標「未知」）、照片壞掉 | 相機節點 + 校正 + 空桌照 | 約 15 分鐘 | 約 +11 秒（PTP 10%）／+16 秒（首跑 5%） | 假手臂 + 假相機（ROS 端到端）通過 |
| verify 省時版（`after_pick_only`） | 只在夾起後看一眼：沒夾到 | 同上 | 同上 | 約 +3 秒 | 同上 |
| areas | 上面全部 + 物品歪了／轉了也夾得到、會挑外觀相符的那個、目的地滿了先不夾、太擠或太寬會拒絕 | 上面 + 轉角校正 + 對準測試 | 再 +10 分鐘 | 同 verify | 假手臂通過；**真手臂最沒把握** |

每次「看一眼」= 移到拍照姿態 + TMflow 視覺工作 + 傳影像。時間是用假手臂的速度模型量的，加上每張照片 1.35 秒的估計；
真的 TMflow 視覺工作要多久不知道。夾爪若有「夾到東西」的訊號（下面第 1 步），夾空和半路掉落會**立刻**被抓到，不花時間。

### 設定步驟（教點、guided 都過了之後；每一步都會先說要做什麼，按 Enter 才動）

robot_node 要**關著**（這些步驟自己控制手臂）。另開一個視窗先跑 `start.sh camera`（TA 的相機節點）。

| # | 指令 | 你要做的 | 約 |
| --- | --- | --- | --- |
| 1 | `start.sh gripper-test` | 手臂不動，夾爪會「張開 → 空夾 → 夾一支筆（你拿筆尾）」；有訊號就問你要不要打開夾取感測 | 2 分 |
| 2 | `start.sh vision-reference` | 桌上要搬的東西都拿開 → 手臂到拍照姿態拍空桌 | 1 分 |
| 3 | `start.sh vision-calib` | 桌上放 **5 個硬幣／瓶蓋**（顏色和桌面不同、分散、不要排成直線或正方形）→ 拍照 → 用教導器或手拉讓**閉合的夾爪尖端**依序輕碰每個硬幣中心、按 Enter（順序隨意，程式自己配對）→ 印出誤差（< 3 mm 好、< 6 mm 可用） | 6 分 |
| 4 | `start.sh vision-reference` | 拿走硬幣，再拍一次空桌照 | 1 分 |
| 5 | `start.sh vision-yaw A1` | 一支筆放在 A1，擺成「教點姿態下夾得起來」的方向 → 算出相機與夾爪的轉角差，寫進設定檔 | 2 分 |
| 6 | `start.sh vision-touch A1` | 物品**故意放歪**在 A1 → 手臂停在偵測到的中心**上方**給你看，再下到夾取高度上方 15 mm（不夾）→ 你回答 y/n | 2 分 |
| 7 | `start.sh vision-look` | 列出每一格看到什麼（確認 A/B 格、桌面、交付區都在畫面裡） | 1 分 |
| 8 | `start.sh vision-summary` | 列出還缺什麼，並建議該用哪個等級 | — |

燈光或窗簾改了 → 重拍第 2/4 步。相機看不到某些格子 → 設定檔 `perception.looks` 加第二個視角（例如只看桌面的），
在 `areas.<格子>.look` 指定，再對那個視角做第 2–4 步。每張照片都存在 `~/project_a_arm/vision/shots/` 方便除錯。

**物品外觀（signature）：** 每次偵測都附 `signature`（版本 `rgb8`：平均 RGB、標準差、長、寬）；實驗室電腦有 vision-core 的
`desk_vision` 時，另外附 `signature_hue12v1`（20 個數，比較耐光線變化）。對話端在 hints 送任一種並標 `signature_version`，
手臂只比對看得懂的版本，看不懂就略過；`match_distance` ≤ 1 代表「同一件」。
**`look` 指令：** `{"command":"look","location":"ALL"|"<格子>"}`（可附 hints 讓手臂幫忙認物品）。只在 node 參數 `allow_look:=true`
（start.sh 預設開）時接受，忙碌或夾著東西時拒絕；等級 off 時回 `PERCEPTION_NOT_READY`。
**3D 模擬手臂**講同一套回報：`/api/config {"perception":"verify"|"areas"}`，可注入 `{"vision_fault": "item_missing" | "grasp_missed" |
"grasp_missed_once" | "lost_in_transit" | "area_full" | "grasp_refused" | "bad_photo"}`（一次有效）；模擬不演「放回原位」的情況。

**已知限制：** 被夾著的物品若出現在照片裡（相機和夾爪同一隻手），夾後那張照片可能把它當成桌上的東西——
`vision-look` 時夾著東西看一次；有怪東西出現在固定位置，就在校正檔加 `ignore_px` 遮掉那塊。白色物品放白色桌面很難分辨。

### 早上的決定規則（10:00 開始，16:00 展示）

1. **先讓 off 完全可用**（教點、goto、guided、node、arm、筆電連上）。這是保底，沒做完不要碰相機。
2. 有空檔（目標 13:00 前）才做上面的 1–8 步。**第 1 步（夾爪測試）最划算**：2 分鐘、不花時間，有訊號就打開。
3. 切 `perception verify`，做 3 次正常搬運：**3 次都成功、沒有誤報 → 留在 verify**；有任何一次把「有東西」看成「沒有」→ 回 `off`
   （重拍參考照、檢查燈光後可以再試一次）。
4. `vision-touch` 回答「對準」且 verify 3/3 通過，才試 `perception areas`：把物品故意放歪做 3 次。
   **3/3 夾到 → 展示用 areas**；只要有一次夾偏或撞到 → 立刻 `perception verify`（一條指令，不用重開）。
5. 展示前 30 分鐘不再改等級。現場出狀況就 `start.sh perception off`，馬上回到盲搬。

---

## 12. 錯誤訊息怎麼看（Jarvis 會直接念出中文原因）

| 代碼 | 意思 | 手臂狀態 | 怎麼辦 |
| --- | --- | --- | --- |
| `NOT_ARMED` | 還沒解鎖，或軟體急停後沒重新解鎖 | IDLE，沒動 | 確認安全 → `start.sh arm` |
| `NOT_AT_HOME` | 第一個動作前手臂不在 home（或沒停穩） | IDLE，沒動 | 教導器把手臂移回 home 再試 |
| `LOCATION_NOT_TAUGHT` | 任務需要的位置還沒教 | IDLE，沒動 | `start.sh teach <位置>` |
| `ROBOT_NOT_READY` | 驅動沒連上／Listen 節點斷了／急停／回饋沒了（動作前發現） | IDLE，沒動 | 看訊息後半句；多半是 TMflow 專案沒停在 Listen 節點 |
| `WORKTOP_FULL` | 桌面教好的放置點都被占了 | IDLE，沒動 | 先清桌面，或多教 `Workbrench#3` |
| `FEEDBACK_STALE` | 動作中超過 2 秒沒收到手臂狀態 | FAULT，已送停止 | 看驅動終端與網路線；控制室「解除故障」再「放棄」 |
| `ROBOT_OFFLINE` | 驅動和 Listen 節點的連線斷了 | FAULT，已送停止 | TMflow 重新 Play 到 Listen 節點 |
| `ROBOT_ESTOP` | 急停被按下 | FAULT | 確認安全、解除急停、恢復專案 → 解除故障 |
| `ROBOT_ERROR` | 控制器報錯（訊息含錯誤碼） | FAULT，已送停止 | 教導器上看錯誤、清除 → 解除故障 |
| `TM_PROJECT_PAUSED` | 有人在教導器上按了暫停 | FAULT | 恢復專案 |
| `MOTION_TIMEOUT` | 120 秒內沒到目標點 | FAULT，已送停止 | 看手臂是否卡住、點位是否到不了 |
| `TM_SERVICE_TIMEOUT` / `TM_COMMAND_REJECTED` | 驅動沒回應／拒絕指令 | FAULT | 重開驅動（終端 1），確認 Listen 節點 |
| `GRIPPER_IO_*` | 夾爪指令沒回應／被拒 | FAULT | 檢查 `gripper.module/pin` |
| `GRASP_FAILED` | 感測器說沒夾到（已張開並抬起）；只有 `use_grasp_sensor: true` 才會檢查 | FAULT | 擺正物品或重教該格 |
| `POSE_OUT_OF_LIMITS` | 某個點低於桌面下限或超出安全方塊，拒絕下達 | 不動 | 檢查點位或 `workspace_limits_mm` |
| `OBJECT_NOT_FOUND` | 不知道物品在桌上的哪個點（沒有相機） | IDLE | 手動擺回，在控制室校正位置 |
| `CAMERA_TIMEOUT` | 拍照沒收到影像（視覺等級開著時：照片無法判讀 → `reason: BAD_PHOTO`） | 拍照：FAULT；視覺檢查：IDLE | 相機節點、job1、燈光 |
| `OBJECT_NOT_FOUND` + `ITEM_NOT_IN_AREA` | 相機在該格沒看到物品，**沒去夾** | IDLE，在 home | 位置標未知；人工放回後再試 |
| `GRASP_FAILED` + `GRASP_MISSED` | 夾了兩次，相機/感測器都說物品還在原位 | IDLE，在 home，夾爪張開 | 擺正物品；或 `perception off` |
| `ITEM_LOST_IN_TRANSIT` | 放下後目的地沒看到它，或搬運途中感測器說掉了 | IDLE，在 home | 位置標未知；找回物品後在控制室更正 |
| `WORKTOP_FULL` + `AREA_FULL` | （areas）目的地區域沒有放得下的空位。多半**夾之前就發現**（沒動）；若夾起後才發現（單獨的 `place`、收回時），預設把物品**放回原位**，回報 `returned_to`（設定 `perception.return_if_target_full`；關掉則物品留在夾爪上，回報 `holding`） | IDLE，在 home | 清出空位，或改放別處 |
| `GRASP_REFUSED` | （areas）太寬／太細／旁邊太擠／太靠邊：程式拒絕夾，沒有下降 | IDLE，在 home | 照訊息擺好物品 |
| `PERCEPTION_NOT_READY` | 開了視覺但還沒校正／沒參考照／沒 numpy | IDLE，沒動 | 做第 11.5 節的步驟，或 `perception off` |

**持物時出錯：** 手臂停在原地、夾爪不放。控制室按「解除故障」→「放棄」：手臂把物品放回原格並回 home，資料庫跟著更新【模擬已驗證】。

**夾取感測器**（隊友資料：末端 DI2）預設**關閉**，因為沒驗證過。guided 時 `check` 會顯示 DI2 的值；夾住時真的變 1，
才把設定檔 `gripper.use_grasp_sensor` 改成 `true`。

---

## 13. 安全規則（程式已經做的）【模擬已驗證，真機未驗證】

- 啟動不會動；要操作員 `arm` 解鎖；第一個動作要靜止在 home。
- 每個點下達前檢查安全方塊（z 下限 = 桌面 + 3 mm）；一次移動超過 900 mm 拒絕；沒教的位置拒絕。
- 回饋超過 2 秒沒更新、急停、控制器錯誤、Listen 節點斷線、教導器暫停 → 先送 `StopAndClearBuffer()` 再回報錯誤。
- 到點判斷不依賴速度欄位，只看 TCP 位置停穩（作業三的做法），所以 Ethernet Slave 沒送速度資料也能用。
- `暫停`：立刻送停止，暫停期間不送任何新動作；`繼續` 從原地重新走到同一個目標點。
- `放棄`：持物就放回原格（原格被占就放桌面）再回 home。
- **軟體停止不能取代實體急停。**

---

## 14. Plan B：筆電一台全包【未驗證】

實驗室電腦不能用時：筆電接上手臂的網路，在 WSL 跑 `tm_driver` + `robot_node`（`scripts/arm_check.sh driver <IP>` /
`start-node`）。WSL2 預設 NAT：從 WSL **主動連**手臂 `192.168.50.108:5890/5891` 一般可以，不需要 mirrored networking；
Windows 要接在手臂的網段，且 VPN 關掉。**前提是筆電 WSL 裡要有編好的 `tm_driver`**（需要下載 TechmanRobot 的 tm2_ros2
並編譯，目前還沒做——下載要先經過使用者同意）。手臂節點本身和 Plan A 是同一套程式、同一個設定檔格式。

---

## 附：排練用假 driver（沒有手臂也能跑全套）

```bash
bash ~/project_a_arm/start.sh fake        # 代替第 3 步（真驅動開著時不要跑！）
ALLOW_UNVERIFIED=1 bash ~/project_a_arm/start.sh node
```

假驅動提供 `/send_script`、`/set_io`、`/feedback_states`、`/tool_pose`，收到 `Vision_DoJob(job1)` 會發一張測試圖到
`/techman_image`；它會檢查單位（mm/度、加速 ms）、範圍、腳位，並可故意出錯：
`ros2 topic pub --once /fake_tm/control std_msgs/msg/String '{data: "{\"fault\": \"feedback_stop\"}"}'`
（`motion_error`、`never_arrive`、`estop`、`project_stop`、`drop_object`、`service_timeout`、`reject`、`no_image`、`none`）。
筆電上也可以：`scripts/arm_check.sh fake-driver` + `TM5_ALLOW_UNVERIFIED=1 scripts/arm_check.sh start-node`。
