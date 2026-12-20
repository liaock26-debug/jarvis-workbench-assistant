# 桌面視覺交接（給手臂組）

> 功能：使用者說「Jarvis，看一下桌上有什麼」→ 手臂移到**固定拍照點** → TM5 手上相機拍一張 → 影像送到電腦 → Gemini 認出每個物品（比對資料庫、新物品自動登記給說話的人）→ 之後可以用語音叫手臂去夾新物品。
>
> 標記 **【未實機測試】** 的內容來自官方文件或原始碼，還沒有在我們的 TM5 上跑過。

## 1. 整體資料流

```
TM5 (TMflow 拍照子流程)
  └─ Vision 節點「External Detection」 ──HTTP POST /api/DET (multipart 欄位 image)──▶
Windows 電腦: python -m project_a_llm.camera_inbox --port 6189 --forward http://127.0.0.1:8767/api/camera
  └─ 原封不動轉送影像 ──▶ WSL 內 chat 節點 /api/camera ──▶ vision.detect() ──▶ 資料庫登記 + 夾取提示
                                                                         └─▶ 手臂指令的 hints 欄位
```

為什麼接收程式跑在 Windows：WSL 收不到區網連進來的連線，所以由 Windows 這端開 6189 埠，再轉送給 WSL（本機轉送可以通）。

## 2. 機器人端要做的事（TMflow）

1. **教一個固定拍照點**（例如 `P_photo`）：桌面正上方、相機**盡量垂直朝下**、整個工作區都在畫面裡，夾爪不要擋到桌面（擋到一點沒關係，程式會忽略夾爪）。**之後每次都用同一點**，校正只對這個姿態有效；這個點動了就要重新校正。
2. **建立 Vision 工作**：Vision 節點選 **External Detection**，HTTP 設定填
   `http://<電腦的區網IP>:6189/api/DET`　　連線測試用 `http://<電腦的區網IP>:6189/api`（應回 `{"result": "api", "message": "running"}`）。**【未實機測試】**
3. **拍照子流程**：移到 `P_photo` → 停穩 → Vision 節點（External Detection）→ 結束/回原處。我們的伺服器對 DET 回傳官方範例的固定 3 個框（`apple/car/mobilephone`），只是為了讓 TMflow 能正常解析；**請忽略這個結果，不要拿去動手臂**。如果 TMflow 因為那些框走錯分支，接收程式加 `--det-reply empty` 改回空清單。**【未實機測試】**
4. **觸發方式**：chat 端會送手臂指令 `{"command": "photo", "location": "Workbrench"}`（見 `src/project_a_arm_node/project_a_arm_node/protocol.py` 的 `PHOTO_COMMAND`）。你們的手臂節點收到後執行上面的拍照子流程即可（例如 Listen Node 流程多一個分支）。拍完可選擇回報事件 `photo_captured`；chat 端主要以「影像有沒有送到」為準，最多等一段時間，拿不到就改用最近一張照片並告知使用者。

## 3. 電腦端：啟動接收程式

在 **Windows**（一般 Python 3 即可，不需要 ROS、不需要安裝套件）：

```powershell
cd C:\Users\<user>\OneDrive\NTU\NTU\Robotics\Final_Project\TM-LLM-Robot\src\project_a_llm
```

```powershell
python -m project_a_llm.camera_inbox --port 6189 --forward http://127.0.0.1:8767/api/camera --save-dir C:\temp\tm_photos
```

- 第一次執行時 Windows 防火牆會問要不要允許，請允許「私人網路」。
- `--save-dir` 會把每張收到的照片存檔（校正時要用）。
- 不接機器人也能測：另開一個視窗用模擬器「假裝是機器人」送一張圖：

```powershell
python -m project_a_llm.camera_inbox --send C:\temp\any.png --to http://127.0.0.1:6189
```

接收程式只用 Python 標準庫，協定對照官方驅動 `TechmanRobotInc/tm2_ros2`（branch `humble`）的 `tm_image/tm_image/image_pub.py`（`image_talker`）：`GET /api`、`GET /api/status`、`POST /api/<方法>`，影像在 multipart 欄位 `image`。

## 4. 桌面校正（一次性，4 點以上）

目的：把照片上的像素 (px) 換成手臂基座座標 (mm)。用的是「平面單應性」（桌面是平的，所以 4 個點就能算出換算關係，不需要完整手眼校正）。

1. 在桌面工作區**四個角附近**貼 4 個以上清楚的小十字標記（越分散越準，不要排成一直線）。
2. 手臂到 `P_photo` 拍一張（接收程式要開 `--save-dir`），得到例如 `C:\temp\tm_photos\tm_..._1.png`。
3. 讀每個標記的**像素座標**：

```powershell
python ..\..\scripts\vision_probe.py --calibrate C:\temp\tm_photos\tm_xxx.png --pick
```

   用瀏覽器打開產生的 `tm_xxx.png.pick.html`，依序點每個標記中心，下方會列出像素座標。
4. 讀每個標記的**手臂座標**：用 TMflow 手動把 TCP（夾爪中心）移到標記正上方，記下基座座標 X、Y（mm）。
5. 產生校正檔（像素=手臂 mm，用分號隔開）：

```powershell
python ..\..\scripts\vision_probe.py --calibrate C:\temp\tm_photos\tm_xxx.png --out desk_calibration.json --points "112,95=300,200; 845,101=600,200; 860,640=600,-100; 98,630=300,-100"
```

   印出的 `reprojection RMS` 應在 **2–3 mm 以內**；太大代表某點點錯或手臂座標抄錯。只有剛好 4 點時 RMS 一定是 0（無法自我檢查），**建議 5–6 點**。
6. 把檔案路徑設給 chat 節點的環境變數 `PROJECT_A_VISION_CALIBRATION`（由 chat 端讀取）。

**校正檔格式**（`vision.Calibration.load` 讀取）：二選一——有 `matrix`（3×3 單應性矩陣，像素→mm）就直接用；否則用 `pixels` + `table_mm` 點對（≥4 點，不可共線）當場計算。`--calibrate` 寫出的檔案兩者都有，另含 `image_size`、`created_at`、`rms_mm`。手寫的最小範例（1280×960、每像素 0.5 mm、影像中心 = 手臂 (410, 0) mm；示範/測試用，不是真實校正）：

```json
{"pixels": [[0, 0], [1280, 0], [1280, 960], [0, 960]],
 "table_mm": [[650, 320], [650, -320], [170, -320], [170, 320]],
 "image_size": [1280, 960]}
```

`grasp_plan` 只接受落在這些點圍成的範圍內（外加 `PROJECT_A_VISION_AREA_MARGIN_MM`）的物品，所以範例的點直接取影像四角。

注意：校正的是**桌面高度**的平面。很高的物品（例如立起來的杯子）頂面在照片上會偏移一點，相機越垂直朝下偏移越小。

## 5. 夾取提示：會收到什麼、要做什麼

新登記的物品被要求 pick / place / handover / store 時，手臂指令會多一個選填欄位 `hints`（欄位定義見 `protocol.py` 的 `HINT_FIELDS`）：

```json
"hints": {"name_en": "scissors", "xy_mm": [452.3, -38.1], "yaw_deg": 35.0, "width_mm": 18.5}
```

| 欄位 | 意思 |
|---|---|
| `xy_mm` | 物品中心在**手臂基座座標系**的 X、Y（mm），在桌面平面上 |
| `yaw_deg` | **夾爪手指閉合的方向**（沿物品短邊），在基座 XY 平面上從 +X 往 +Y 量的角度，範圍 (-90, 90]。例如筆平行於 X 軸擺放 → `yaw_deg = 90`（手指沿 Y 方向夾） |
| `width_mm` | 物品短邊寬度（mm）。夾爪請張開 `width_mm + 餘量`（建議 +10~15 mm） |
| `name_en` | 英文名稱，只供紀錄/顯示 |

手臂節點要做的：

1. `hints` 存在且物品沒有教過的格位時，用它來夾：先到 `xy_mm` 上方安全高度 → 旋轉工具使手指閉合方向對齊 `yaw_deg` → 張開到 `width_mm + 餘量` → 下降到桌面高度+夾取高度 → 閉合 → 抬起。
2. **工具旋轉角與 `yaw_deg` 的換算要實測一次**：手指安裝方向不同，可能差 90° 或正負號相反。方法：把筆沿基座 X 軸放好，拍照辨識，看 `yaw_deg`（應接近 ±90），再調整換算直到夾爪正確橫跨筆身。
3. 夾取高度 Z 不在 hints 裡（照片看不出高度），沿用你們現有的桌面夾取高度。
4. 視覺端會為每個物品算出 `graspable`（能不能夾）與原因（太寬、太小、方向未知、在校正範圍外），由 chat 端決定要不要下夾取指令並用語音說明。手臂端收到 hints 時仍請自行檢查 `width_mm` 是否在夾爪範圍內。

夾爪限制目前是**佔位值**，請換成真實數值（環境變數，設在 chat 節點那邊）：

| 變數 | 預設（佔位） | 意思 |
|---|---|---|
| `PROJECT_A_GRIPPER_MAX_MM` | 80 | 可用的最大張開寬度 |
| `PROJECT_A_GRIPPER_MIN_MM` | 2 | 比這更薄就不夾 |
| `PROJECT_A_VISION_AREA_MARGIN_MM` | 30 | 允許超出校正點範圍多少 mm |

## 6. 其他設定（chat 端，供參考）

- `PROJECT_A_VISION_MODELS`：Gemini 模型順序，預設 `gemini-robotics-er-2-preview,gemini-3-flash-preview,gemini-3.1-flash-lite,gemini-3.5-flash-lite`（前一個失敗或回傳壞掉就換下一個）。
- `PROJECT_A_VISION_FAKE`：指定一個 JSON 檔時完全不連網，直接回傳檔案內容（Demo 備案、情境測試用）。格式：

```json
{"image_size": [960, 720], "model": "fake", "objects": [
  {"name": "剪刀", "name_en": "scissors", "color": "紅色", "match": null, "confidence": 0.9,
   "box_2d": [400, 300, 600, 500], "angle_deg": 35.0}]}
```

  `box_2d` 是 [ymin, xmin, ymax, xmax]，0–1000 的比例；`center_px`、`size_px` 沒寫會自動算。
- `PROJECT_A_VISION_WIDTH_MARGIN`（預設 1.4）：只靠 Gemini 回報的寬度點時（JPEG 且沒有 OpenCV），寬度乘上這個倍數。原因是在生成照片上，模型量的寬度中位數只有像素實量的 0.6 倍；寬度報太小會讓夾爪張得不夠開而撞到物品。
- 影像解析：有 OpenCV 時，用 OpenCV 精修角度與尺寸。目前 WSL 沒有 OpenCV，只有 numpy，所以 **PNG/BMP 照片**可以精修，**JPEG** 只能用 Gemini 回報的長軸與寬度點。精修的背景色取自物品框四周邊緣的中位數，**不假設桌面是淺色**，黑桌面也適用。深色物品放在黑桌面上（例如滑鼠）分不出來時，會自動退回 Gemini 的框與軸。
- **建議**：相機若能設定格式，請用 PNG 或 BMP。只能用 JPEG 時，粗短物品（橡皮擦、筆芯盒、釘書機）的角度會偏 10–20°，因為模型的長軸容易沿著框的對角線。替代辦法是在 WSL 安裝 OpenCV（`sudo apt install python3-opencv`），但這條程式路徑在這台電腦上沒跑過。

## 7. 已驗證 vs 只能在實機驗證

**在電腦上已驗證（2026-12-19）**

- 單元測試 `src/project_a_llm/test/test_vision.py`（29 項，不連網）：JSON 修復、重複框/過大框過濾、資料庫比對、離線 fake 模式、單應性（含透視）、`grasp_plan` 各種拒絕情況、影像收件匣時序、接收程式 ↔ 模擬器來回。
- Windows 一般 Python 上：模擬器送圖 → 接收程式回官方格式 JSON → 原始位元組**完全一致**地轉送並存檔。
- 8 張合成桌面照片（960×720，木紋/灰色桌面、陰影、透視、夾爪入鏡，共 51 個物品，含資料庫 4 樣 筆/橡皮擦/立可帶/筆芯盒），每個模型每張呼叫一次：

| 模型 | 找到 | 資料庫比對正確 | 名稱合理 | 中心誤差 px（中位/最大） | 閉合方向誤差（PNG 精修 / 只用 Gemini 的點） | 時間 s（中位） |
|---|---|---|---|---|---|---|
| gemini-robotics-er-2-preview | 51/51 | 90% | 80% | 1.1 / 9.3 | 0.5° / 3.1° | 4.5 |
| gemini-3-flash-preview | 51/51 | 94% | 84% | 1.0 / 9.8 | 0.5° / 5.0° | 4.7 |
| gemini-3.1-flash-lite | 51/51 | 88% | 78% | 0.9 / 35.4 | 0.5° / 6.8° | 3.0 |
| gemini-3.5-flash-lite | 50/51 | 94% | 84% | 1.6 / 9.8 | 0.5° / 6.7° | 3.5 |

  robotics-er 的夾取點誤差：中位 0.7 mm，最大 5.4 mm（用合成圖的「完美」校正點）。閉合方向誤差：PNG 精修時中位 0.5°、最大 10°；只用 Gemini 的點時中位 3°、最大 20°。
  比對錯誤主要是合成圖裡外觀相近的東西（灰色釘書機、黑色隨身碟被當成筆芯盒）。夾取點誤差是用合成圖的「完美」校正點算的，實機還要加上校正與手臂本身的誤差。

- 6 張 **Gemini 生成的合成照片**（`vision_samples/`，黑色桌面，**不是實拍，也不是手臂相機拍的**），以 robotics-er、3-flash-preview、3.1-flash-lite 各跑一次（目前的提示詞）：
  - 三個模型在 6 張圖上**全部物品都找到**，資料庫 4 樣全部比對正確，沒有多報或漏報。
  - 04：物品互相碰觸或重疊，上緣有夾爪入鏡。夾爪**沒有**被當成物品。
  - 05：空桌面三個模型都回 **0 個物品**，灰塵、刮痕、反光都沒有被報出來。
  - 06：斜角、反光、黑色物品放在黑桌面上，也全部找到。黑色麥克筆正確命名為「麥克筆」，沒有被比對成資料庫的「筆」。舊版提示詞時，3-flash 和 3.1-flash-lite 曾把它當成 P01，已修正。
  - 名稱都是繁體中文，例如 剪刀、便利貼／便條紙／便貼紙、隨身碟、螺絲起子、鑰匙、螢光筆、釘書機／訂書機、滑鼠、紙箱、直尺。
  - 時間中位數：robotics-er 3.9 s、3-flash 4.0 s、3.1-flash-lite 6.2 s（同一模型在不同時段差異很大）。
  - 夾取判斷：假設約 0.35 mm/px、夾爪上限用佔位值 80 mm、用 JPEG 路徑（沒有像素精修）時，robotics-er 只把 04 的便利貼（91 mm）和 06 的紙箱（85 mm）判為「太寬」，其他都可夾。另外兩個模型會報出不合理的寬度，例如剪刀量成跨過握把的寬度、螺絲起子寬 1 px，導致多個誤判。
  - 標註圖在 `vision_samples/overlays/*.overlay.svg`（用瀏覽器打開）。

**只能在實機驗證（全部【未實機測試】）**

- TMflow External Detection 實際送出的請求格式（欄位名稱 `image`、影像格式 PNG/JPEG/BMP、解析度）與 TMflow 是否接受我們的回應。
- 機器人連得到電腦的 6189 埠（區網 IP、防火牆）。
- 真實照片上的辨識率（真實反光、模糊、真實物品外觀）：目前只測過合成圖和 Gemini 生成圖，**沒有任何實拍**。把實拍照片放進 `TM-LLM-Robot/vision_samples/` 後，執行 `python3 scripts/vision_probe.py vision_samples/ --overlay-dir vision_samples/overlays` 會產生表格和標註圖。
- 校正精度、`yaw_deg` 與工具旋轉的換算、夾爪實際能夾的寬度範圍、夾取高度。
- OpenCV 精修路徑（這台電腦沒有 OpenCV，沒跑過；出錯時會自動退回較粗的方法，不會讓辨識失敗）。

## 8. 本地感知（手臂端，不用 Gemini、不連網）

手臂每搬一次東西要看好幾次桌面（找物品、確認夾到、確認放好），用 Gemini 太慢也太花 token。所以手臂端改用**本地影像處理**：只用 numpy，每張照片約 0.15 秒。Gemini 只在「登記新東西、幫它取名字」時才用。

### 8.1 原理（一句話版）

先拍一張**空桌面參考照**（同一個拍照姿勢）。之後每張照片和它比較，「不一樣的地方」就是物品，再用校正把像素換算成手臂座標（mm）。

為了在真實環境穩定，比較之前會先自動處理：

| 狀況 | 怎麼處理 |
|---|---|
| 相機每次停的位置差幾個像素 | 先自動對齊（相位相關，可到 0.1 像素） |
| 曝光變亮／變暗 | 每個顏色通道估一個亮度倍率再比較 |
| 反光（白色光斑） | 平滑、無色的「加亮」會先被扣掉 |
| 陰影 | 「變暗但顏色一樣」視為陰影，不算物品 |
| 黑色物品放在黑桌上 | 「夠厚」或「單獨存在」的暗區算物品（陰影只是物品旁邊的細條） |
| 桌上的膠帶標線 | 參考照裡的邊緣有容許度，相機微動不會變成假物品 |
| 夾爪入鏡 | 碰到畫面邊緣的東西會回報，但一律「不可夾」 |
| 壞照片（雜訊、全黑、過曝、姿勢不對） | 丟出 `BadPhoto`，手臂端當成相機問題處理 |

### 8.2 檔案

- `src/project_a_arm_node/project_a_arm_node/perception.py`：主程式庫。
  - `Site.analyze(照片)`：所有物品，每個有 `xy_mm`、`yaw_deg`（夾爪閉合方向）、`long_mm`/`short_mm`、`open_mm`（建議張開寬度）、`graspable` + `reason`、所在區域 `area`、外觀特徵 `signature`。
  - `objects_in(區域)`、`area_occupied(區域)`：某區域裡有什麼、有沒有東西。
  - `free_spot(區域, 物品尺寸)`：區域裡哪裡放得下；放不下回 `AREA_FULL`。
  - `compare(前, 後)`：兩張照片之間哪些東西離開、哪些新出現。
  - `match(偵測結果, 已登記物品)`：依外觀認物品，附信心分數；分不出來時標 `ambiguous`（應該再看一次或問使用者，不要用猜的）。
- `desk_vision.py`：接到 arm-oneshot 的 `tm5_perception.detect`（以及 chat 端 `desk_local`），讓它們改用上面的程式庫。可用 `mask_polygons_mm` 指定要忽略的桌面範圍。外觀特徵另有可傳輸的版本：`signature_vector(偵測)`（20 個數字，版本 `SIGNATURE_VERSION = "hue12v1"`），用 `signature_distance(a, b) ≤ SAME_ITEM_MAX_DISTANCE`（0.45）判斷是不是同一樣東西；比只看平均顏色更能分辨顏色相近的物品。
- `perception_setup.py`：現場校正工具（見 8.4）。
- `perception_sim.py`：模擬相機，產生有擾動的假照片（給假手臂和測試用）。
- `scripts/perception_eval.py`：統計準確度的程式。
- 測試：`src/project_a_arm_node/test/test_perception.py`（32 項）。

`reason` 可能的值：`touches_image_edge`（碰到畫面邊緣，例如夾爪）、`outside_calibration`（在校正範圍外）、`too_small`、`too_thin`、`too_wide`（比夾爪最大開口還寬）、`fingers_blocked`（旁邊東西太近，夾爪手指會碰到）。

### 8.3 準確度需求（夾筆）

10 mm 寬的筆，夾爪張開約 26 mm（筆寬 + 兩邊各 8 mm 餘裕）。所以：

- **垂直於筆的方向，中心誤差要 ≤ 5 mm**（沿著筆的方向差 20 mm 也夾得到）。
- **角度誤差 ≤ 10°**，≤ 5° 比較安心。
- 校正的 leave-one-out 誤差（見下）要 **≤ 2 mm**；放東西在標記點上的檢查誤差要 **≤ 3 mm**。

### 8.4 現場步驟（約 25–35 分鐘）

主要流程用手臂組（arm-oneshot）已經做好的 `start.sh vision-*`：它會讓夾爪尖端自動量標記位置，比手點像素準。偵測部分已經接到這個程式庫（透過 `desk_vision.py`）。

1. `start.sh vision-reference`（3 分鐘）：桌面清空，拍空桌參考照。
2. `start.sh vision-calib`（10 分鐘）：放 5 個硬幣（不規則分散、不要排成直線或正方形）→ 拍照 → 依指示用夾爪尖端逐一輕碰硬幣中心 → 自動算校正。
3. `start.sh vision-reference`（2 分鐘）：拿走硬幣，再拍一次空桌參考照。**之後燈光、桌墊或拍照姿勢一改，就要重拍這張。**
4. 檢查校正誤差（1 分鐘，本程式庫的工具；在 WSL、`TM-LLM-Robot/src/project_a_arm_node` 目錄下執行）：

   `python3 -m project_a_arm_node.perception_setup report --site config/tm5_site.lab.json`

   看 leave-one-out RMS：每次拿掉一個硬幣、用其他 4 個校正，再看拿掉的那個差多少。這比校正程式自己報的誤差更誠實。**≤ 2 mm** 才夠夾筆。太大就重做步驟 2，硬幣碰準一點。
5. `start.sh vision-yaw A1`（5 分鐘）：筆擺成夾得起來的方向，算出轉角偏移。
6. `start.sh vision-touch A1`（5 分鐘）：物品故意放歪，手臂停在它正上方（不夾），用眼睛確認對準。
7. 隨時可看偵測結果（不動手臂）：

   `python3 -m project_a_arm_node.perception_setup analyze --site config/tm5_site.lab.json --image vision/shots/某張.png --svg 看結果.svg`

   用瀏覽器打開 svg：綠框 = 可夾，紅框 = 不可夾（附原因），黃線 = 夾爪閉合方向。
8. 單點檢查（可選）：放一個和標記顏色不同的小物品在已知座標，拍照後執行

   `... perception_setup check --site config/tm5_site.lab.json --image 照片.png --expect X,Y`

   誤差 ≤ 3 mm 就 OK。注意：物品顏色若和桌上膠帶標線很像，壓在線上的那部分會看不清楚，中心會偏（模擬裡硬幣壓在膠帶上偏了 7 mm）。

沒有手臂組流程時，也可以全部用本工具：`pick`（產生點選頁面）→ `calibrate --points "像素=手臂座標; ..."` → `reference` → `areas` → `check`。說明在 `perception_setup.py` 檔頭。

### 8.5 已驗證（模擬照片，2026-12-19 晚上）

**單元測試**：`src/project_a_arm_node/test/test_perception.py` 32 項全過（不需要 OpenCV；另有一項強制關掉 OpenCV 的測試）。手臂組的 `test_tm5_perception.py` 接上本程式庫後 29/29 通過（原本的簡易版是 25/26）。chat 端單元測試 542 項全過。

**隨機模擬場景**（`scripts/perception_eval.py`，每個場景 2–6 樣隨機物品、隨機位置與角度，加上隨機擾動：曝光 0.75–1.3 倍、亮度漸層、相機偏移 0–3 像素、雜訊、模糊；30% 有反光、20% 夾爪入鏡）：

| 項目 | 1280×960，200 場景、800 個物品 | 2592×1944（5 MP），30 場景、134 個物品 |
|---|---|---|
| 找到 | 795/800（99.4%） | 133/134（99.3%） |
| 中心誤差（一般物品） | 中位約 1 mm | 中位 0.5 mm、p90 1.0 mm、最大 4 mm |
| 中心誤差（全部，含黑色物品） | 中位 1.1 mm、p90 6.9 mm | 中位 0.6 mm、p90 4.8 mm |
| 長軸角度誤差 | 中位 0.2°、p90 2.4° | 中位 0.1°、p90 1.4° |
| 區域判斷正確 | 794/795 | 133/133 |
| 誤報 | 51 個（每場景約 0.25 個，多半是黑色物品的碎片）＋55 個碰到畫面邊緣（夾爪，一律不可夾） | 7 個＋4 個邊緣 |
| 每張時間 | 約 0.15–0.2 s | 0.13–0.22 s（看電腦忙不忙） |

另外 8 種固定擾動（曝光 0.75/1.3、漸層、偏移 3 px、兩種反光、強雜訊＋模糊、夾爪＋偏移＋暗）各自全部物品中心 ≤ 4 mm、角度 ≤ 3°、沒有誤報；空桌在曝光變化、偏移、反光下都回 0 個物品；雜訊／全黑／全白照片都會被拒絕。

**6 張 Gemini 生成的黑桌照片**（不是實拍、**沒有空桌參考照**，所以走「後備模式」）：分散擺放的 02、03 全部找到，中心離 Gemini 框中心幾個像素；物品互相碰觸的 04、反光的 05、雜亂的 06 表現差（30 個找到 20 個，另有 15 個多報）。結論：**現場一定要拍空桌參考照**；後備模式只適合物品分開擺的照片。

### 8.6 已知限制

- **黑色物品放在黑桌上**（麥克筆、黑色隨身碟、手機）：找得到，但自己的影子會黏上去，中心可能偏 7–15 mm。模擬裡的影子比實際暗；手臂相機旁有環形燈，實際影子應該較淡，但沒驗證過。黑色物品要夾的話，最好桌上鋪淺色墊子。
- **互相碰觸的物品**會變成一個大物品（通常「太寬」或「手指會碰到」→ 不夾）。整理雜亂桌面時要先撥開，或請使用者分開擺。
- 物品顏色和膠帶標線很像、又壓在線上時，壓到的那段看不清楚。
- 參考照拍完後，燈光、桌墊或拍照姿勢改變 → 要重拍參考照，否則會到處誤報（嚴重時直接回報 `BadPhoto`）。

### 8.7 只能在實機驗證（全部【未實機測試】）

- 真實相機的照片（鏡頭變形、自動曝光、環形燈反光、真實陰影）下的辨識率。
- 手臂每次回到拍照姿勢的重複性（程式可自動修正約 10 像素內的偏移，更大就要重拍參考照）。
- 校正精度：leave-one-out ≤ 2 mm、單點檢查 ≤ 3 mm 是否做得到。
- `yaw_deg` 和工具 RZ 的換算方向、夾爪實際可夾寬度（目前佔位值：最大 80 mm、手臂設定檔寫 60 mm）。
- 速度：實驗室電腦上的時間（這台筆電 5 MP 約 0.13–0.22 s）。
