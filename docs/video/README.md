# 這個資料夾的三支影片

| 檔案 | 是什麼 |
| --- | --- |
| `jarvis_demo_simulation.mp4` | 展示腳本的**模擬預覽**（5 分 7 秒）：文字輸入代替語音、3D 模擬手臂，全部通過。下面詳細說明。 |
| `jarvis_voice_test.mp4` | **失敗的語音測試紀錄**（7 分 12 秒，17 句只成功 5 句）：原因是當時測試用的假麥克風越跑越慢（WSL 時鐘問題，已修正），不是展示影片。 |
| `jarvis_voice_test_take3.mp4` | **修正後的第三次語音測試**（9 分 49 秒，17 句中 13 句正確）：第 14 句剛好講在 Jarvis 不可打斷的播報期間被蓋掉（測試腳本時序問題），連帶 15–16 句沒完成；另發現句尾常被切掉。不是展示影片。 |

語音測試兩支都用合成語音代替兩位使用者、身分用模擬聲紋；細節在 `Final_Project/voice_test_2026-12-19/RESULTS.md`。

# jarvis_demo_simulation.mp4（展示模擬預覽）

`jarvis_demo_simulation.mp4`：把 `docs/DEMO_SCRIPT.md` 的五幕在**測試環境**上整段重播一次，錄下觀眾會看到的 `/stage` 畫面（右下角加上 3D 模擬手臂的子畫面），再接一段「視覺登記」加分段落。

**這是模擬預覽，不是真實展示成功的證據**：說話者是用文字指定的（沒有麥克風、沒有聲紋），手臂是 3D 模擬，員工B 的 Discord 回覆由腳本注入。片頭、每幕卡片和左上角的「模擬」標籤都有寫明。

## 怎麼看

在檔案總管雙擊 `jarvis_demo_simulation.mp4`（Windows 預設播放器即可），或把檔案拖進 Chrome／Edge。

## 片子裡有什麼

| 段落 | 內容 |
| --- | --- |
| 片頭 | 專案名稱、第二組、「模擬預覽：文字輸入代替語音、3D 模擬手臂代替 TM5」 |
| 第一～五幕 | 每幕前一張卡片（這一幕要看什麼＋台詞），接著是 `scenarios/demo/full_script.json` 的真實重播畫面 |
| 加分段落 | `scenarios/demo/vision_register.json`：看桌面 → 新東西登記給說話者 → 員工B 要拿被擋 → 清理桌面（相機照片與辨識結果是預先準備的） |
| 片尾 | 這支預覽**沒有**呈現的東西，以及實際重播時間 |

- 聲音：Jarvis 的回答用正式系統同一套 Windows 語音（`jarvis_tts.TtsSynthesizer`，讀取正式的語音設定）合成，對在字幕出現的時間點。使用者那一方沒有聲音，看畫面中間的字幕（「員工A：『…』」）。沒有配樂。
- 快轉：手臂移動的片段以 ×3 播放，右上角會出現「快轉 ×3」。句與句之間的空檔依「讀完字幕＋Jarvis 說完」的長度剪短。
- 腳本中的「停！」「繼續」需要真實語音，文字重播不含；重播另外多一句員工B「清理桌面」。加分段落中「再看一次不重複登記」那一句有重播、有通過檢查，但影片略過。

## 重新產生

需要：Windows 上的 Node 22 以上、Chrome 或 Edge、PATH 上的 ffmpeg（含 libx264）、WSL Ubuntu-22.04 的工作區，以及**隔離的第二套服務**（chat 8777、3D 手臂 8778、ROS domain 89、mock 通知，不會發 Discord）正在運行。不需要另外安裝套件。

```powershell
node scripts/make_demo_video.mjs
```

這一行會：把隔離服務重啟成「模擬相機」模式 → 錄加分段落 → 錄主腳本（會呼叫 Gemini 約 17 次，請不要反覆跑）→ 把隔離服務重啟回一般模式 → 合成影片。正式服務（8765／8767／8768）完全不會被碰到。重播沒有 PASS 的那一段不會被使用。

其他用法：`--capture script`（只重錄主腳本）、`--capture vision`（只重錄加分段落）、`--capture none`（不重播，只用上次的錄影重新剪輯）、`--no-audio`、`--arm-speed 3`。暫存的錄影畫面在 `%TEMP%\jarvis_demo_video`（約 3 GB，可刪；刪了就不能用 `--capture none` 重剪）。

檔案：`scripts/make_demo_video.mjs`（主程式）、`make_demo_video_capture.mjs`（錄影）、`make_demo_video_content.mjs`（卡片文字）、`make_demo_video_lib.mjs`、`make_demo_video.sh`（WSL 端）、`make_demo_video_replay.py`（重播並輸出時間軸）、`make_demo_video_tts.py`（語音）。

## jarvis_voice_test.mp4（失敗的測試紀錄，不是展示影片）

2026-12-19 18:32 用「說的」跑完整腳本一次的錄影：兩位使用者由合成語音代替，背景有人小聲聊天，Jarvis 的聲音是系統實際播出的。**未通過**（17 句只成功 5 句，手臂沒有動），原因分析在 `Final_Project/voice_test_2026-12-19/RESULTS.md`「第二輪」；重跑方法在同資料夾 `tools/README.md`。請不要拿來當展示影片。

## jarvis_voice_test_take3.mp4（修正後重測，13/17）

2026-12-19 20:32 的語音實測：每句都等 Jarvis 說完才說，喚醒詞沒反應時按空白鍵重說。17 句中 13 句正確；第 14 句剛好講在 Jarvis 不可打斷的播報期間被蓋掉（測試腳本時序問題），連帶 15–16 句沒完成。兩位使用者是合成語音、身分用模擬聲紋。細節見 `Final_Project/voice_test_2026-12-19/RESULTS.md`「第三輪」。這是測試紀錄，不是展示影片。
