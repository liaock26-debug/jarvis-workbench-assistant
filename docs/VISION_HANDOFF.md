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
cd C:\Users\jacob\OneDrive\NTU\NTU\Robotics\Final_Project\TM-LLM-Robot\src\project_a_llm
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
