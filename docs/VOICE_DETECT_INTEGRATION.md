# 真實聲紋接入 Project A

主控台「正式節點」中的「正式聲紋與方向辨識（組員節點）」管理 `/speaker_identity`。Windows worker 使用 WeSpeaker 比對聲紋 profile 並估計工作區，Ubuntu-D 將結果送給主控台與 Jarvis。此工作區使用 [voice-detect 的 bee7036](https://github.com/wdps100397-lang/voice-detect/commit/bee7036)。

## 雙麥克風一鍵啟動（期末示範用，`--voiceprint`）

不經主控台、直接用組員的雙麥克風設定（`voice-detect/config/live_two_mic.json`）把聲紋接進 Jarvis。`voice-detect` 放在本專案的同層資料夾（`Final_Project/voice-detect`）。

1. **第一次**：在 voice-detect 完成 `setup-demo`（配對左右麥、校準、註冊 `U_A`、`U_B`）。聲紋節點第一次啟動時會自動 `colcon build` 到 `voice-detect/runs/ros_install`。
2. **Windows 音效設定（每台電腦做一次，啟動前確認）**：
   - 「設定 → 系統 → 音效 → 輸入」把**預設錄音裝置設為內建「Microphone Array (Realtek)」**。Jarvis 的喚醒詞與語音辨識使用 WSLg 的 `RDPSource`，也就是 Windows 預設錄音裝置。
   - 兩支「USBAudio2.0」**不要設成預設裝置**，也不要在其他程式開啟；聲紋節點以 WASAPI 獨佔模式同時使用這兩支（獨佔才能拿到未經系統 AGC／音效處理的原始音量，左右判斷依此校準）。
   - 「裝置內容 → 進階」保持勾選「允許應用程式取得此裝置的獨佔控制權」（Windows 預設即勾選）。
3. **啟動**（WSL）：`bash scripts/run_demo.sh start --voiceprint`；Windows：`scripts\run_demo.cmd voiceprint`（前景，開瀏覽器）或 `scripts\run_demo.cmd start --voiceprint`。啟動內容 = 文字模式的全部節點 + 雙麥克風聲紋節點（同一個 `ROS_DOMAIN_ID=88`）+ Jarvis 以聲紋身分（`speaker_source=auto`）執行，`PROJECT_A_VOICE_DETECT_DIR` 自動指向同層的 voice-detect。
4. **停止／狀態／日誌**：`bash scripts/run_demo.sh stop|status|logs`（含聲紋節點，日誌在 `~/project_a_build/run/voiceprint.log`）。重新註冊聲紋後只重啟聲紋節點：`bash scripts/run_demo.sh speaker-node restart`。不加 `--voiceprint` 時與原本的文字模式完全相同。

為什麼不讓 Jarvis 共用一支 USB 麥克風：改用共享模式（`"capture_mode": "shared"`）時 Windows 會先套用 AGC／音效處理，兩支的音量差就不再可靠，而且聲紋節點與 Jarvis 互相影響裝置格式。內建陣列離講者較遠，但 Jarvis 只需要聽清楚指令；若現場收音太小聲，可在 Jarvis 頁「麥克風」改選其他 Windows 裝置（`wasapi:<編號>`，不可選兩支 USB）。

畫面：示範頁 `http://localhost:8767/demo` 自動跟隨正在語音對話的 session（`/api/active-session`）。`GET /api/state?session_id=…` 的 `speaker_observation` 即時提供「目前講者與站位」：`user_id`（`U_A`／`U_B`，未確認為空字串）、`status`（`recognized`／`unknown`／`unavailable`）、`location`（`A`／`B`）與 `delivery_location`（`Place_L`／`Place_R`）；`speaker_diagnostics` 另含分數與門檻。每一輪的結果在 `turns[i].actor` 與 `turns[i].speaker_context`。

無麥克風回歸測試：`bash scripts/voiceprint_e2e.sh`（約 4 分鐘，呼叫 Gemini 2–3 次）。它在 `ROS_DOMAIN_ID=89`、埠 8775/8777/8778 另起一套隔離堆疊，不影響正在運行的示範；聲紋節點以虛擬收音重播 `voice-detect/runs/20261124_speaker_test` 的兩位講者錄音（左右聲道依站位調整音量），Jarvis 經 `PROJECT_A_VOICE_TEST` 掛鉤聽 `~/voice_test_wavs/wake_then_cmd.wav`，聲音輸出到 null sink `silent`。檢查講者 U_A（A 區）、切換為 U_B（B 區）、未註冊聲音被拒。

## 本機設定

此工作區已將組員專案放在 `D:\Robotics\voice-detect`，安裝 Windows Python 環境並建置 ROS 套件。另一台電腦可從上游取得同一版本，在 Windows 執行 `setup.cmd`，再在 Ubuntu-D 建置。

```bash
cd /mnt/d/Robotics/project_a_ws
source /opt/ros/humble/setup.bash
colcon build --base-paths src ../voice-detect/ros2 --packages-up-to project_a_llm voice_detect_node --symlink-install
source install/setup.bash
```

本機設定檔為 `D:\Robotics\voice-detect\data\project_a_live.json`。若另用新工作區，將 [設定範本](../config/voice_detect.live.json) 複製到該處。`PROJECT_A_VOICE_DETECT_DIR` 與 `PROJECT_A_VOICE_DETECT_CONFIG` 也可在啟動主控台前指定其他 WSL 絕對路徑。同一個 `ROS_DOMAIN_ID` 中使用一個聲紋發布端。

本機 Profile 檔是 `voice-detect/data/speakers.json`。換檔後重新啟動正式聲紋節點，並在主控台「重新載入 Profile 名單」確認；帳號對應保留在 `project_a_live.json`。兩份檔案都留在本機。

## 從主控台啟用即時辨識

1. 啟動新版主控台與「資料庫狀態」，在「聲紋辨識」按「掃描輸入裝置」。只測聲紋時可設定麥克風 A。測方向時依陣列實際接線順序配對三或四支麥克風、勾選「啟用交付方向辨識」，並設定相同支數的已量測校正檔。組員四支配置使用 `config/array_level.json`。組員 worker 採用獨佔收音，Jarvis 須使用另一個輸入裝置。
2. 在「聲紋 profile 對應工作台使用者」逐列為 profile 名稱選擇工作台使用者（`profile → 使用者`），按「儲存 profile 對應（立即生效，不重啟節點）」。這個按鈕只寫入 `project_a_profile_map`，不檢查麥克風也不重啟聲紋節點，Jarvis 下一輪就採用。若 profile ID 本身與 `users.user_id` 完全相同，系統可直接採用。主控台從 SQLite 快照取得下拉選單；資料庫狀態節點尚未啟動時直接讀 SQLite。已有的 profile 不用重新註冊或更名。

   員工A `U_A`、員工B `U_B` 分別對應 A、B 收納區。若舊設定指向已移除的 `U_C`，請清除該對應，或在確認講者身分後選用目前登記的帳號。
3. 調整相似度門檻、最低分差、音窗、更新間隔與取樣率，按「儲存並套用設定」。設定寫入 `data/project_a_live.json`。由主控台管理且正在運行的聲紋節點會重新啟動並重讀設定。
4. 在「Jarvis 身分來源」選「實測（正式聲紋與交付方向）」並套用。主控台會啟動正式節點，或使用同一 ROS 網域已運行的正式節點。下一輪採用新來源。對話頁的「略過聲紋」須關閉才能使用正式來源的身分與交付方向。
5. 啟用 Jarvis 連續語音，使用已註冊且已對應工作台帳號的講者說「給我一支筆」或「把我的筆放到交付區」。主控台顯示 profile、對應帳號與交付方向。Jarvis 使用與這一輪語音時間配對的聲紋和方向診斷，`A` 用 `Place_L`，`B` 用 `Place_R`。交付區依講者站位，與物品預設收納區分開。明確指定左右時直接採用。身分未確認時不派送，方向未確認時詢問左右。

「實測」採用正式聲紋 Topic。觀測未知、過期或無法對應工作台 ID 時，該輪無有效身分。主控台會顯示上一筆有效分數及時間。更新後重新啟動原控制室即可載入新版節點和設定。

### 主控台即時辨識結果與方位盤

「聲紋辨識與四麥聲源定位」區頂端的四格卡片與右側**即時工作區方位盤**即時更新，不需展開原始訊息：

| 卡片／面板 | 內容 |
| --- | --- |
| 正式聲紋節點 | 運行中／未啟動、主控台管理或外部啟動、目前採用的聲紋收音軌（如 `B · -41.5 dBFS`）、Jarvis 是否採用實測來源 |
| 目前辨識講者（Profile） | 組員節點最近確認的 profile、本次辨識狀態（成功、未達門檻、累積語音秒數…）、分數與門檻、觀測秒數 |
| 對應工作台使用者（User） | 依 profile 對應顯示姓名與 ID（`U_A`／`U_B`）；未對應時標紅提示 |
| 聲源方向 → 交付區 | `A → 左交付區（Place_L）` 或 `B → 右交付區（Place_R）`；未確認時提示 Jarvis 會詢問左右 |
| 即時工作區方位盤 | 同步繪製組員陣列方位圓盤（前 `0°`、後 `180°`、陣列左 `+90° (B→右)`、陣列右 `−90° (A→左)`）、即時角度指針與各軌 dBFS 音量 |

下方「即時辨識分數」表另列每個 profile 的對應使用者、餘弦相似度與門檻判定。

## 四支／三支麥克風座標、配對、同點校正與定位參數

主控台直接內建組員 `麥克風測試台` 的完整設定（儲存後自動寫入 `data/project_a_live.json` 與 `data/project_a_array.json`）：

1. **裝置配對與預設載入**：可點「重新讀取裝置」、「配對麥克風（逐支拔插）」、「載入目前四支 MI-305」（帶入 `config/array_level.json` 量測座標與同點基準）、「帶入組員工具配對與座標」（讀取 `data/ui_settings.json`），或直接「匯入／匯出座標 JSON」。支援 3 支或 4 支麥克風、取樣率（預設 `48000 Hz`）與錄音模式（獨佔／共享／共享 RAW）。
2. **四孔三維座標與原點**：支援「工作台／陣列座標（m）」與「手臂 RobotBase（mm）」兩種座標格式切換，可填原點 `X / Y / Z`、A～D 各孔 `X / Y / Z` 與選填校準聲程（m），頁面即時換算並預覽各孔相對於原點的座標（m，X 向右、Y 向前、Z 向上），另可填校準喇叭 `X / Y / Z`、勾選「座標已量測」、調整封包跳變補償點數（預設 `256`）與外推上限（秒）。
3. **定位方式、同點基準與聲紋斷句參數**：可切換「人聲音量（`speech_level`）」、「所有聲音（`level`）」、「時間差（`tdoa`）」，調整各軌同點基準（dBFS）與增益微調（dB，即時顯示預計修正），以及聲紋收音軌優先順序（如 `B → A`）、VAD 嚴格度（0～3）、最低有效人聲秒數（預設 `0.45s`）、斷句靜音間隔（預設 `0.8s`）、相似度門檻與最低分差。

1. 保留實體麥克風的 A／B／C／D 標記並接上四支 USB 麥克風。主控台選「聲紋辨識 → 逐支拔插配對」，依提示只拔指定的一支，按「已拔掉，檢查」，再插回並按「已插回，檢查」。完成 A 至 D 後按「帶入配對與校正」。也可用原版工具配對，再按「帶入組員工具的配對與校正」。主控台保存 Windows 裝置身分，節點啟動時可依該身分找回重插後的 WASAPI 編號。
2. 「還原校正檔基準」使用陣列 JSON 的 `level_reference_dbfs`，並將各軌微調歸零。有新同點量測時可填寫各軌的 dBFS 基準，再輸入所需的 dB 微調。軟體修正以所有啟用音軌的平均值為基準，主控台顯示各軌預計修正。這些值作用於組員節點的「人聲音量」或「所有聲音」定位。TDOA 使用自己的時間校正。
3. 按「儲存全部設定並套用」，確認表單下方顯示「已寫入並讀回麥克風設定」與時間。表單會保留讀回的配對、座標、同點基準和增益。主控台管理的正式節點重啟後，「目前收音」會顯示已開啟的 A／B／C／D 孔位、WASAPI 編號與 Windows 裝置名稱。只做聲紋辨識時，依收音順序可只開 A，或開 A、B 供辨識切換；目前採用的聲紋軌顯示在上方節點狀態。
4. 使用音量定位時，核對「已套用逐支同點校準」與各軌修正值。增益微調在組員節點內以軟體處理，Windows 輸入音量由系統設定管理。

組員四麥校正檔的基準為 A −59.3959、B −61.5018、C −60.0760、D −60.9440 dBFS，原始條件是四支 Windows 輸入音量均為 100%。換了實體麥克風或輸入增益後，可依新量測更新基準。 [組員配對與校準流程](https://github.com/wdps100397-lang/voice-detect/blob/bee7036/README.md#換電腦後配對與套用校準)

## 首次註冊或補錄

1. 在主控台按 **開啟 open_test_ui（註冊、補樣本、改 User ID）**。原版工具依自身的網頁設定在新分頁開啟。若瀏覽器攔截彈出分頁，按「開啟原版工具」連結。進入「聲紋辨識」，確認使用主控台顯示的 Windows 資料庫路徑，通常是 `D:\Robotics\voice-detect\data\speakers.json`。
2. **新註冊**時，可用工作台 ID，例如 `U_A`。錄兩段不同的語音，每段至少含 2 秒有效語音。每次錄完按「加入樣本」，再按「註冊聲紋」。**補樣本**時，在講者名單按「補樣本」，錄一段新語音、加入樣本，按「更新聲紋樣本」。**改 User ID** 時，在同一名單按「修改 ID」，確認新的 ID 後保存。
3. 如原版工具與正式節點共用 USB 輸入，錄音前先停止正式聲紋節點。錄音結束後按「停止原版工具」，回主控台按「重新讀取設定」。新 ID 若等於工作台 ID 會直接對應，其餘 ID 在「聲紋 profile 對應工作台使用者」重新指定。儲存後重新啟動正式節點，使它讀到更新後的 profile。

沒有 profile 時，主控台可顯示註冊提示，該輪不會取得真實 ID。完成註冊或修改音訊裝置後，重新啟動真實聲紋節點即可載入。要先測搬運，可在 Jarvis 對話頁套用「略過聲紋身分檢查（測試）」。

## 四麥現場驗收順序

1. **配對和校正。** 逐支拔插配對後，將結果帶入表單。確認已勾選方向辨識，並選擇和實體孔位相符的校正檔。沿用組員孔位時使用 `config/array_level.json`。先用同點基準、每軌微調 0 dB 儲存。啟動正式節點後確認有「已套用逐支同點校準」及四軌修正值。
2. **驗證區位。** 同一位講者依序站到手臂要交付的左、右位置，各說幾句相似長度的話。左側核對組員節點回 A、主控台顯示左交付區，右側核對 B、右交付區。每側重複幾次。核對收音孔及相同 Windows 輸入音量後，再依同點量測數據微調增益。每次儲存都用相同的站位與語句重測。
3. **確認講者。** 套用「實測（正式聲紋與交付方向）」，在 Jarvis 關閉「略過聲紋身分檢查」。為 Jarvis 選和組員節點不同的麥克風。員工 A、員工 B 分別叫喚醒詞，再問「我的筆在哪裡？」或「我的立可帶在哪裡？」。在最近一輪核對 profile 及工作台帳號 `U_A`、`U_B`。
4. **確認 Jarvis 交付。** 同一位講者分別站在兩側，說「給我一支筆」。可以先用 3D 模擬。每筆後核對 `delivery_direction` 與手臂派送。A 應為 `Place_L`，B 應為 `Place_R`。兩筆之間將測試物品放回可取用位置並核對庫存。換另一位講者複測，確認交付側跟著站位變動。
5. **確認分流。** 說「把我的筆放到右交付區」時，應使用指定的右側。站位未確認時說泛稱交付區，應收到左右追問。改用 TM5 實機時，依實機流程確認兩端庫存和串聯，再核對實機終態。

## ROS 資料與時間配對

三個 Topic 使用 `std_msgs/msg/String` 的 JSON，QoS reliable、volatile、depth 10。新版 `identity` 約每半秒發布最後確認的講者與 A／B 區位，未確認的欄位是字串 `"none"`。`recognition` 提供分數與狀態，`direction` 提供區位與狀態。當輪有匹配到未知、錯誤或互相衝突的辨識觀測時，Jarvis 會要求確認身分。

```json
{"user_id":"U_A","location":"A","timestamp":1795478400.0,"source":"voice_detect"}
```

上例是 `/project_a/speaker/identity`。`user_id` 是組員節點註冊的 profile ID。Jarvis 以 `project_a_profile_map` 對應工作台 ID，再向 Inventory 確認使用者已登記。文字提交與主控台使用最近 3 秒內的觀測，連續語音配對發話結束時間前 1.5 秒至後 0.3 秒的觀測。主控台可檢查 `speaker_context` 及 `delivery_direction` 事件。真人同時發話、短句或背景聲需現場驗收。

相關文件：[聲紋 API](NODE_API_CONTRACTS.md#4-聲紋方向speakeridentity)、[主控台指南](CONSOLE_USER_GUIDE.md)、[現行節點圖](NODE_ARCHITECTURE.md)。

## 驗證方式

```bash
python3 src/project_a_llm/test/voice_detect_live_smoke.py
```

隔離整合測試使用組員新版 ROS 節點、測試 worker、3D 手臂及 SQLite 副本，驗證 A／B 路由、profile 對應、略過開關及未知身分處理。真人聲紋與站位精度需接上實體陣列後驗收。

## 本機辨識名單

正式候選人由 voice-detect 的 `data/speakers.json` 決定。`data/project_a_live.json` 中的 `project_a_profile_map` 將 profile 對應到工作台帳號。只移除對應仍會參與聲紋比對。主控台內嵌的 Jarvis 由工作台快照取得使用者顯示名稱，公開示範資料保留通用名稱。

本機兩人版採用門檻 0.60、最低分差 0.08。重新載入舊啟動設定檔前，請先確認其聲紋門檻和帳號對應。現場先關閉手臂串聯，讓兩位本人和未登記者分別試說，核對聲紋分數、辨識結果和帳號。範本自比無法衡量新語音的辨識率。
