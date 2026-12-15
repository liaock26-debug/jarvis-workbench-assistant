# Jarvis：工作台控制室的語音對話 Agent

從開啟主控台到聲紋設定、文字／語音測試、關閉與排錯，請依 [完整操作指南](CONSOLE_USER_GUIDE.md)。主控台支援手動、模擬和真實聲紋身分來源。主要節點與檔案見 [現行配置與程式索引](CURRENT_WORKSPACE.md)。

跨組對接請參考 [現行完整架構圖](NODE_ARCHITECTURE.md) 與 [API／JSON 對接規格](NODE_API_CONTRACTS.md)，兩份文件已同步 2026-12-01 本機配置。

獨立聲紋／方向模擬 Topic 與對話整合方式見 [SPEAKER_IDENTITY.md](SPEAKER_IDENTITY.md)。預設為手動選人。可在主控台切換身分來源，或以 `speaker_source:=mock`、`voice_detect` 指定外部觀測。

連續對話節點為 `/workbench_chat`，`/workbench_agent` 提供單次指令相容入口。控制室入口 **http://localhost:8765**，透過同埠代理 `/ui/chat/` 與 `/ui/arm/` 內嵌 Jarvis 對話與 3D 手臂畫面（自動避開 Windows Hyper-V 保留埠段阻擋）。

新版承接舊輸入／結果 Topic，提供自然對話、上下文、資料庫查詢、開始前 **3 秒麥克風錄音回放測試**（`/api/voice/test`）、語音喚醒（或勾選「免喚醒詞直接連續對話」）、醒目的即時語音狀態燈號橫幅，以及可打斷的最終朗讀。新版已整合機械手臂控制（預設關閉串聯，可於主控台一鍵開啟）。語音喚醒不是身分驗證；執行動作前須選擇使用者。

## 操作方式

1. 執行 `python3 scripts/chat_demo.py` 後開啟 http://localhost:8765，確認「資料庫狀態」與「Jarvis 對話 Agent」在線（需要操控機械手臂時，於主控台上方開啟「機械手臂串聯」或啟動「3D 手臂模擬」）。
2. **開始前先測麥克風**：在 Jarvis 面板選擇麥克風（建議優先使用 **`目前預設 · RDPSource（推薦）`**），點擊 **「🎙️ 測試麥克風（3 秒錄音回放）」** 並對麥克風說一句話；確認顯示 `✅ 收音正常` 並能從播放器聽見自己的聲音（若選到全 0 靜音或無串流的虛擬／停用裝置會直接紅燈警告）。
3. 在 Jarvis 面板選「員工A U_A」（或勾選略過聲紋測試），按「啟用語音對話」（若不想每次喊喚醒詞，可先勾選 **「免喚醒詞直接連續對話」**）。
4. 觀察醒目狀態面板：
   - **🟡 待機中**：請說喚醒詞 **Jarvis**，或直接點 **「⏭️ 立即開始說話（跳過喚醒）」**。
   - **🟢 現在請直接說話！**：麥克風正在聆聽，直接說出問題（如「我的筆在哪裡？」）。
   - **🔴 已偵測到你的聲音 — 正在收音中…**：說完停頓達句尾等待時間（預設 1.5 秒）自動結束收音，進入 **🟣 語音轉文字辨識中** → **🔵 模型思考中**（面板即時顯示 `📝 最新語音轉文字`）。
5. **🔊 正在語音回答中**：回答播完會自動變回 **🟢 現在請直接說話！** 讓你直接追問；朗讀途中也可喊喚醒詞或點 **「⏹ 打斷朗讀並開始說話」** 插話。
6. 說「結束工作」「任務完成」「好，就這樣就好」等收尾語句，Jarvis 會簡短確認並回到喚醒詞待機。其他明確的收尾說法可由模型判斷。詢問「任務完成了嗎？」、道謝或接著交辦工作會繼續對話。開啟免喚醒詞模式時，主動結束同樣會切回喚醒待機。喚醒模式下，約 60 秒沒有有效輸入也會回待機。
7. 按「關閉麥克風」才會完全關閉音訊程序。

使用英文發音 Jarvis 或 Hey Jarvis。名字辨識使用獨立的本機 KWS 模型，不讓 LLM 猜測是否喚醒。個人口音、噪音及外放回音仍需現場驗收；建議先用耳機。系統不具備完整聲學回音消除，朗讀時會將回答內的喚醒名字替換成「助理」，降低自我喚醒機會。

助理的名字取自目前會話啟用的喚醒詞。員工A、員工B是工作台使用者。若把喚醒詞改成 Computer 並重新啟用，問「你叫什麼名字」就會收到「我是 Computer」。這句短介紹播放時暫停喚醒偵測，讓助理能讀出自己的名字。

已在控制室驗證 `U_A` 的文字提問仍保留使用者身分，助理回答 Jarvis。另用隔離的虛擬麥克風送入同一問題，確認自訂 Computer 時經 ASR 辨識、答覆並送入 TTS；停止麥克風後該會話保留名稱，新會話預設為 Jarvis。

待機和可打斷的最終回答共用同一個喚醒詞。改成 Computer 並再次啟用語音後，兩個階段都叫 Computer。狀態列會顯示已套用的名字。ASR、LLM 推論、工具查詢及提示播放期間暫停喚醒偵測。按「關閉麥克風」會停止後續播放／收音，但已開始的模型與工具輪次仍可能完成並顯示在畫面。

## 啟動測試控制室

在 Ubuntu-D：

```bash
cd /mnt/d/Robotics/project_a_ws
source /opt/ros/humble/setup.bash
colcon build --base-paths src --symlink-install --packages-select workbench_interfaces project_a_arm_node project_a_llm
source install/setup.bash
python3 scripts/chat_demo.py
```

開啟 [工作台控制室](http://localhost:8765)。啟動器以 SQLite backup 複製工作台資料到臨時目錄，在 **ROS domain 88** 啟動 admin，由 admin 啟動 state、arm_sim 與 chat。state 使用 SQLite 副本及 `arm_simulation`，依手臂事件寫入並回報。Ctrl+C 關閉控制室與它管理的節點，並清除副本。

domain 88 必須留給這個測試；不要同時在該 domain 啟動第二個 state。控制室已運行時，再次執行啟動器只顯示網址，不接管或重啟原程序。若舊獨立 8767 示範仍在運行，先在其啟動終端 Ctrl+C 再啟動新版控制室。

```bash
# 自訂埠與未使用的 ROS domain
PROJECT_A_ADMIN_PORT=8775 PROJECT_A_CHAT_PORT=8777 PROJECT_A_ARM_PORT=8778 PROJECT_A_CHAT_DOMAIN=89 python3 scripts/chat_demo.py
```

使用原本的正式架構時，沿用既有 domain 及資料庫設定：

```bash
source /mnt/d/Robotics/project_a_ws/install/setup.bash
ros2 run project_a_llm admin
```

從控制室啟動所需節點。啟動 Jarvis 會停止由同一控制室管理的舊 Agent，啟動舊 Agent 也會停止 Jarvis；若另一版本是外部終端啟動，控制室會要求先在原終端停止，不強制殺掉未知程序。切換會清除被停止節點的 RAM 對話。

HTTP 預設埠為控制室 8765、Jarvis 8767、手臂模擬器 8768。

## 音訊依賴與配置

主 ROS Python 不需要載入模型庫。獨立 ASR venv 須包含 `qwen_asr`、Torch、NumPy。原開發機預設路徑為：

```text
/home/ktliu/MakeNTU/emotion_robot_controller/voice_stt_remote/windows_desktop_server_bundle/.venv/bin/python
```

其他機器先設定 `PROJECT_A_ASR_PYTHON`。喚醒依賴與官方小型模型可用以下指令安裝（目前開發機已完成）：

```bash
python3 scripts/setup_jarvis_voice.py
```

此腳本安裝 sherpa-onnx 2.0.1、sentencepiece 0.2.3 到指定 ASR venv，下載官方 English 3.3M KWS 模型到 `~/.cache/project_a/kws/`，並下載官方中英雙語 `kokoro-multi-lang-v1_1` 神經 TTS 模型到 `~/.cache/project_a/tts/`；不提交模型權重至 Git。首次 ASR 載入會下載／使用 Hugging Face 快取的 Qwen3-ASR-0.6B。

系統另需 `pulseaudio-utils`（parec、paplay）、`icu-devtools`（uconv）、`ffmpeg`（EBU R128 `loudnorm` 響度正規化與防破音限幅）。WSLg 的 RDPSource 取得 Windows 預設麥克風，或可選 Windows WASAPI 裝置。預設透過常駐極速 Windows WinRT（優先 `Microsoft Zhiwei` 男聲）合成並正規化 WAV 交由 WSLg `paplay` 播放，打斷時終止播放程序；主控台「語音輸出設定」（`GET/POST /api/tts`）可即時調整語速（預設 `1.25x`）、目標響度 LUFS、增益 dB 或切換選用 `kokoro` 神經男聲，並直接在網頁試聽。工作樹的新語音入口與目前服務版本見 [現行配置與程式索引](CURRENT_WORKSPACE.md#內部模組腳本與資料)。

### 收音與斷句設定

Jarvis 以 100 ms 音框計算 RMS。最低音量預設 −54 dBFS（可選 −75 至 −15），實際門檻取此值與動態底噪門檻中較高者。連續達標 0.3 秒（可選 0.1–1 秒）開始錄音，最多保留起音前 0.3 秒。連續低於門檻 1.5 秒（可選 0.4–4 秒）或整句達 25 秒（可選 5–60 秒）就送辨識。秒數以 0.1 秒調整，單句上限與 dBFS 用整數。

主控台透過 `/api/voice/capture` 儲存至 Ubuntu 的 `~/.config/project_a/voice_capture.json`，遵循 `XDG_CONFIG_HOME`。同一系統帳號的各會話和麥克風共用，下一次 listen 讀取。喚醒詞、聲紋與舊版單次錄音各自獨立。初次儲存前可用環境變數指定起始值。

| 環境變數 | 預設／用途 |
| --- | --- |
| PROJECT_A_CHAT_MODEL | qwen3.5:4b |
| PROJECT_A_ASR_PYTHON | 上述 venv 路徑 |
| PROJECT_A_ASR_MODEL | Qwen/Qwen3-ASR-0.6B |
| PROJECT_A_ASR_DEVICE | 有 CUDA 時 cuda:0，否則 cpu；記憶體不足可指定 cpu |
| PROJECT_A_ASR_THREADS | 6，CPU 運算執行緒 |
| PROJECT_A_VOICE_SOURCE | RDPSource |
| PROJECT_A_VOICE_RMS | 線性 RMS 換算成最低音量 dBFS，四捨五入至整數 |
| PROJECT_A_SILENCE_FRAMES | 句尾等待音框數，預設 15 |
| PROJECT_A_MAX_UTTERANCE_SECONDS | 單句上限，預設 25 秒 |
| PROJECT_A_VOICE_IDLE_SECONDS | 60；只計算等待使用者輸入時間，不計模型／播報耗時 |
| PROJECT_A_WAKE_THRESHOLD | 0.25；提高會較難喚醒，需現場校準 |
| PROJECT_A_KWS_MODEL_DIR | `~/.cache/project_a/kws/sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01` |
| PROJECT_A_TTS_SINK | 未指定時使用 PulseAudio 預設輸出；測試可指定虛擬輸出 |
| PROJECT_A_TTS_ENGINE | `windows`（預設，常駐極速）或 `kokoro` |
| PROJECT_A_TTS_SPEAKER_ID | `58`（選用 Kokoro 時的男聲預設，`58–102` 為男聲） |
| PROJECT_A_TTS_SPEED | `1.25`（預設語速倍率，可調 `0.70–2.00`） |
| PROJECT_A_TTS_TARGET_LUFS | `-13.5`（`ffmpeg loudnorm` 目標響度） |
| PROJECT_A_TTS_GAIN_DB | `0.0`（額外增益 dB） |
| PROJECT_A_TTS_CONFIG | 預設 `~/.config/project_a/tts_settings.json` |

這些配置在啟動控制室／chat 前設定。第一次初始化包含 ASR 暖機，完成後才進入待機。LLM 思考模式可在啟用喚醒前勾選，語音會話中固定不變。

## 搬運與清理桌面

| 指令範例 | 動作 |
| --- | --- |
| 幫我拿我的筆 | pick：拿到工作檯桌面 |
| 把我的筆放到右交付區 | place：放到指定位置 |
| 把我的筆歸位 | restore：放回預設儲位 |
| 清理桌面 | tidy：所有桌面物品依各自規則歸位 |
| 清理桌面上我的東西 | tidy + @me：只整理本人的桌面物品 |
| 把尺的預設位置改為 B | set_home：修改收納規則 |
| 將我的筆的位置登記為工作檯桌面 | move：只更新位置紀錄，不搬運 |

Jarvis 的提示詞、工具和 Inventory 使用同一份[工作台位置規格](WORKBENCH_LOCATION_SPEC.md)及[預設物品規格](WORKBENCH_DEFAULT_INVENTORY.md)。清理桌面只處理 Workbrench。交付請明確說左或右，工具會把中文轉成 Place_L 或 Place_R。「交付區有什麼」查這兩區。設定歸位要求當輪明確說明物品與格號。歷史訊息可辨認「它」，物品現址與原始儲位以本輪 Inventory 查詢為準。

同一輪完全相同的動作參數只執行一次；服務逾時後不自動重送。這是記憶體內防重，並非跨重啟的持久交易。一般模式回傳 execution=dispatched，表示已發布 Topic，尚未得到手臂完成回報；模擬模式為 simulated，且不發布手臂命令。set_home / move 即使在一般模式也會更新所選資料庫。

用喚醒詞打斷播報、任務結束、關閉麥克風都不是機械手臂急停，不能撤回已派送命令。現行 [3D 連動](ARM_CHAT_INTEGRATION.md) 使用 v1 JSON Topic 完成／失敗／取消回報，state 按里程碑更新 DB，Chat 等待終態與資料庫回執；尚非 ROS Action 型別。新版 chat_demo 自動啟動此模式及模擬手臂；緊急停止使用 3D 頁控制按鈕。

## 實際架構

![Jarvis 現行架構](JARVIS_ARCHITECTURE.png)

[SVG 向量圖](JARVIS_ARCHITECTURE.svg)；可用 `python3 docs/build_jarvis_architecture.py` 重建，安裝 resvg-py 時另輸出 PNG。

```mermaid
flowchart TD
    UI[工作台控制室 8765] --> MGMT[admin：新版／舊版互斥管理]
    UI --> PANEL[內嵌 Jarvis 對話及 API 監控 8767]
    MIC[WSL PulseAudio 或 Windows WASAPI] --> AUDIO[音訊 worker / RAM 緩衝]
    AUDIO --> KWS[sherpa-onnx：目前會話的喚醒詞]
    AUDIO --> ASR[Qwen3-ASR-0.6B / 繁體轉換]
    KWS --> VOICE[語音狀態機：待機／對話／最終朗讀]
    ASR --> VOICE
    VOICE --> CHAT[workbench_chat / session]
    INPUT[/project_a/agent/input] --> CHAT
    CHAT <--> MODEL[Ollama Qwen3.5-4B / 原生工具迴圈]
    CHAT <--> INV[Inventory Service / 查詢、規則、搬運規劃]
    INV --> DB[(SQLite)]
    CHAT -->|一般模式：派送| ARM[/project_a/arm/command]
    CHAT -->|3D 連動：arm/v1/command| SIM[workbench_arm_sim]
    SIM -->|arm/v1/event| INV
    INV -->|workbench/arm_result：提交後回執| CHAT
    CHAT --> RESULT[/project_a/agent/result]
    CHAT --> TRACE[/project_a/chat/trace]
    TRACE --> PANEL
    TRACE --> LOG[控制室 Jarvis 日誌]
    CHAT -->|最終文字| VOICE
    VOICE --> WAV[常駐 Windows TTS / loudnorm → WAV]
    WAV --> PLAYER[可取消的 paplay]
    KWS -->|僅最終朗讀時| PLAYER
    PLAYER -->|播完或被打斷| VOICE
```

一般語音輪次依序經過 `loading_asr → waiting_wake → listening → recognizing → processing → speaking_final → listening`。最終播報期間叫已套用的喚醒詞，會進入 `interrupted → interruption_reply → listening`。`interruption_reply` 朗讀「怎麼了？」。此提示播放完後從新的音訊開始收聽。主動收尾經過 `task_finished → notice → waiting_wake`。閒置逾時經過 `idle_timeout → waiting_wake`，關閉麥克風進入 `off`。

以虛擬音訊測試 Computer，已驗證它能在原回答播放中觸發打斷，助理播出「怎麼了？」後會接收下一句，並保留原本的對話上下文。

等待超過約 4 秒時最多播報一次處理提示。處理提示屬於介面狀態，模型內容只朗讀最後的 assistant 回答。語音模式提示模型通常用一到三句口語回答，使用者要求細節仍可展開。

ASR 的音量端點偵測使用 100 ms 音框、900 ms 靜音結句、單句約 15 秒上限。PulseAudio 收音延遲設定為 100 ms。從待機喚醒後可使用喚醒判定之後的音框；打斷播報則等「怎麼了？」播完，再從新的音框開始收音。音訊環形緩衝最多約 40 秒，只在 RAM。未喚醒的音訊用於喚醒偵測，喚醒後才送入 ASR 和 LLM。

## 舊 ROS 架構的接法

| 介面 | 新版行為 |
| --- | --- |
| `/project_a/agent/input` String | 接收 utterance_id、text、user_id；同 user_id 的舊輸入沿用會話；同 ID 相同內容去重，不同內容報 ID_CONFLICT |
| `/project_a/agent/result` String | 保留 utterance_id、status、message，新增 session_id、turn_id，tool=chat |
| `/project_a/speech/command` String | 從舊 input 進來的結果仍發送，供既有 speaker 使用；Jarvis 麥克風對話由自身播放器處理，不重複發布 |
| `/project_a/workbench/inventory` | 沿用原 srv 型別，支援查詢與六種工作台動作 |
| `/project_a/chat/trace` String | 模型、工具與 voice_* 事件；控制室寫入 chat 日誌 |
| `/project_a/arm/command` | 一般模式發布相容的 place_object／return_object |
| `/project_a/arm/v1/command`、`/project_a/workbench/arm_result` | 3D 模式透過 v1 逐件搬運並等待 SQLite 終態，詳見 [3D 連動](ARM_CHAT_INTEGRATION.md) |

控制室的模擬語音仍經 mock_speech 進正式 input；舊 microphone 單次錄音也可以送到新版。使用 Jarvis 喚醒時不需啟動舊 microphone 或 speaker。不要手動同時啟動兩個版本；新版偵測到舊節點時不處理正式 input，控制室互斥管理是主要切換機制。

正式 input 的工具細節可從控制室選「Jarvis」日誌查看；內嵌對話面板顯示該瀏覽器會話的完整時序。

## 監控、工具與記憶

模型自由決定是否查詢，role=tool 結果會回到 messages，允許多次查詢後回答。工具分為只讀 inventory 與 workbench_action；不暴露 SQL、shell 或手臂腳本。`我的` 若模型漏填 person，程式補 @me；未選 actor 就回錯誤。

這是本機可信操作者介面，手動 user_id 不是聲紋驗證／登入，未實作資料列存取控制。HTTP 只綁 loopback，校驗 Host/Origin；控制室的節點操作另要求 X-Workbench 標頭。

動作另外產生 arm_dispatch、action_result 與 tool_replay；最終派送回覆由執行回條產生，模擬回覆加上模擬標示，避免模型把派送說成搬完。

監控事件包含 model_start/end、model_metrics、tool_start/validated/end/error、turn_start/end/error 及 voice_*。可展開參數、工具結果、錯誤、時間與實際播報文字。Ollama duration 單位 ns，工具及 ASR duration_ms 為毫秒。

頁面顯示本輪成功查詢次數，避免將舊工具結果誤當成新查詢。thinking 面板只呈現外部本機模型實際提供的欄位，不代表工具已執行，也不是模型內部的完整狀態。

```bash
ROS_DOMAIN_ID=88 ros2 topic echo /project_a/chat/trace std_msgs/msg/String --full-length
```

最多保留 10 個完整成功輪次，每輪前將歷史縮到約 10000 個 JSON 字元內；保持完整工具呼叫／結果組。頁面最多 20 輪與 300 個事件，session 最多 32 個。這是字元預算，不是精準 tokenizer 計數；較早內容會被移除。失敗輪次不寫入模型歷史，thinking 不重播。

所有對話記憶在 RAM，重啟清空。任務結束會關閉當前聆聽階段但保留同一 session 近期上下文；要清空請關閉麥克風後開始新對話。模型最多 6 次往返／8 次工具，輸出上限 1024 tokens、context 8192。模型 deadline 120 秒、socket 30 秒、Inventory 2 秒 discovery／10 秒回覆；阻塞 I/O 可能再多等一次 socket timeout。

## 原始碼與驗證

舊版 U_B 身分切換與 SQLite 回執的驗收紀錄見 [兩區兩位使用者驗收](ARM_CHAT_INTEGRATION.md#兩區兩位使用者驗收)。

| 檔案 | 用途 |
| --- | --- |
| [chat_node.py](../src/project_a_llm/project_a_llm/chat_node.py) | ROS 相容入口、HTTP、session、trace |
| [chat_core.py](../src/project_a_llm/project_a_llm/chat_core.py) | 自然對話、Ollama 串流、查詢與動作工具迴圈 |
| [chat_voice.py](../src/project_a_llm/project_a_llm/chat_voice.py) | 喚醒／對話／打斷／閒置狀態機及分段串流播放 |
| [jarvis_tts.py](../src/project_a_llm/project_a_llm/jarvis_tts.py) | TTS 參數管理、LRU 快取、`ffmpeg` 響度正規化與備援 |
| [jarvis_tts_worker.py](../src/project_a_llm/project_a_llm/jarvis_tts_worker.py) | 常駐 `sherpa-onnx` Kokoro v1.1 中英雙語合成 worker |
| [chat_audio_worker.py](../src/project_a_llm/project_a_llm/chat_audio_worker.py) | 持續音訊環形緩衝、端點判斷、ASR |
| [chat_kws.py](../src/project_a_llm/project_a_llm/chat_kws.py) | Jarvis／Hey Jarvis 關鍵字模型 |
| [chat.html](../src/project_a_llm/project_a_llm/chat.html) | 對話與 API 時序 |
| [chat_demo.py](../scripts/chat_demo.py) | 資料庫副本與控制室啟動器 |
| [setup_jarvis_voice.py](../scripts/setup_jarvis_voice.py) | 官方喚醒模型與依賴安裝 |

執行測試：

```bash
python3 -m pytest src/project_a_llm/test/test_chat_core.py src/project_a_llm/test/test_chat_voice.py -q
python3 src/project_a_llm/test/chat_live_smoke.py
python3 src/project_a_llm/test/jarvis_live_smoke.py
python3 -m pytest src/project_a_llm/test/test_chat_actions.py -q
python3 src/project_a_llm/test/chat_actions_live_smoke.py
```

語音測試使用 domain 87、port 18767、資料庫副本與兩個臨時 PulseAudio 虛擬裝置；合成測試語音，不錄使用者麥克風，退出時清除音訊裝置及副本。測試以 HF_HUB_OFFLINE 使用已快取的 ASR 模型，請先完成一般語音初始化。請勿與使用同 domain／port 的另一個測試同時執行。

2026-11-17 已驗證 colcon 建置、20 項核心／語音測試、控制室內嵌面板與新舊 Agent 雙向互斥切換。完整虛擬音訊測試通過：一般中文不喚醒、Jarvis 開始收音、ASR 正確轉寫「我的筆在哪裡」、Inventory 查詢成功、最終 WAV 已開始播放後由 Jarvis 中止、追問沿用筆的上下文、播完自動續聽、「任務結束」回待機、閒置回待機、手動停止與資料庫不變。閒置測試縮短為 8 秒，產品預設 60 秒。

四輪真實文字／Ollama／Inventory 整合測試再次通過，包含跨輪記憶、工具往返、會話隔離、資料庫不變；原 ROS input/result 也通過查詢、相同 ID 重送回放及不同內容 ID_CONFLICT。Qwen3-ASR-0.6B 在本機 GPU 的三次同句獨立測試為首次約 8.9 秒、暖機後約 1.04／0.82 秒；這不是多模型併行或現場語音的 p95。

小模型仍可能沿用舊查詢、混淆稱呼或編造說明。監控證據用來檢查架構與結果，不保證模型每句都正確。現場口音、喇叭回音、多人說話及喚醒閾值仍需使用者實際測試。

參考：[Ollama tool calling](https://docs.ollama.com/capabilities/tool-calling)、[Ollama thinking](https://docs.ollama.com/capabilities/thinking)、[Qwen3-ASR-0.6B](https://huggingface.co/Qwen/Qwen3-ASR-0.6B)、[sherpa-onnx 官方喚醒模型](https://k2-fsa.github.io/sherpa/onnx/kws/pretrained_models/index.html)。

搬運整合測試使用 domain 86、port 18768 與臨時資料庫；一般派送測試只接收 Topic，不連實體手臂。`chat_actions.py` 負責將 Inventory 任務轉成舊版手臂命令與執行回條。

本次搬運版驗證：Ubuntu-D colcon 建置通過，核心／語音／動作共 33 項測試通過。真實 Qwen + ROS 測試通過拿取、桌面清理、修改預設儲位、交付、歸位及位置登記；假設且要求不要執行的問題沒有產生動作。模擬搬運核對副本位置且無 arm 訊息；一般模式核對單一 arm 命令、任務 ID、來源／目的地，並確認派送後資料庫位置不變。實體手臂完成／失敗回報及現場搬運尚未驗證。

## 喚醒診斷與自訂名字

控制室內嵌面板新增「喚醒診斷」：每 0.5 秒更新輸入 RMS、Peak、dBFS、音訊心跳時間、音框數、KWS 解碼步數、實際門檻、偵測是否啟用、命中次數、最後命中時間與 tokens。喚醒 API 不公開逐次候選可信度，顯示「未提供」，不以音量當作辨識率。沒有命中不能單憑此判定發音不準。

- 心跳超過 3 秒：收音或解碼可能停滯，停止後重新啟用。
- 音量說話時沒有變化：檢查 Windows 預設輸入與麥克風權限。戴耳機不代表系統已切換到耳機麥克風。
- 音框、解碼步數增加但沒命中：模型有處理聲音，可試不同短語或較低門檻；噪音、音量及口音也會影響結果。
- KWS 暫停：辨識整句、處理工具或播報等待提示時屬預期行為；待機及最終回答才啟用。

先關閉麥克風，可將門檻由 0.25 調為 0.15 再啟用比較；越低越容易觸發也越易誤觸。0.25 是模型觸發參數，不是使用者的發音百分比。RMS 0.012 是整句收音的音量端點門檻，與 KWS 門檻不同。

目前英文模型支援在頁面輸入 3–40 字元、最多四個英文單字，預設 Jarvis；例如可試 Computer。系統亦接受 Hey 加上該短語。按「直接開始聆聽」可跳過喚醒詞測試整句 ASR 與對話，僅在待機可用。

若要中文名字，須改用中文／中英混合 KWS 模型並修改 chat_kws.py 的詞彙編碼與模型檔案對應；現有 BPE 英文設定不能直接替換中文模型檔。Qwen3-ASR 是喚醒後的整句辨識模型，換它不會改變目前的英文喚醒辨識能力。

`GET /api/voice/devices` 回傳 `{devices:[{id,label}],warnings:[...]}`。`POST /api/voice` 的 `start` 接受 `wake_name`、`wake_threshold` 與 `microphone`。`microphone` 為空字串時沿用 `PROJECT_A_VOICE_SOURCE`（預設 `RDPSource`），也可傳清單中的 `pulse:RDPSource` 或 `wasapi:14`。Windows 輸入由 voice-detect 的 Python 環境開啟 WASAPI 共享收音，轉成 16 kHz、單聲道 PCM 供原喚醒與 ASR 使用。`wake` 為待機時手動喚醒。`GET /api/state` 的 `voice.microphone`、`voice.microphone_label` 與 `voice.diagnostics.source` 可核對選擇與音訊來源。

「即時聲紋分數」取自真實聲紋 ROS 觀測，依相似度排序，顯示前兩名分差並標出門檻。觀測過期或音訊不足時清空分數。此處的聲紋比對分數與喚醒診斷的音量／KWS 門檻分屬不同功能。
