#!/usr/bin/env bash
# End-to-end check of the voiceprint -> Jarvis path WITHOUT live microphones or speakers.
#
#   bash scripts/voiceprint_e2e.sh            # prints PASS/FAIL per check and a final PASS/FAIL line
#
# It starts a SECOND, isolated stack (ROS_DOMAIN_ID 89, ports 8775/8777/8778, own run dir and
# database copy) with `run_demo.sh start --voiceprint`, so a running demo (domain 88, 8765-8768)
# is not touched. The voiceprint node replays archived two-speaker recordings from
# voice-detect/runs/20261124_speaker_test as a [left, right] pair (virtual capture) against a
# scratch profile database (U_A, U_B) built from that run; Jarvis hears
# ~/voice_test_wavs/wake_then_cmd.wav (「Jarvis，把我的筆拿到桌面」) through the PROJECT_A_VOICE_TEST hook.
# Audio output goes to the Pulse null sink "silent". About 4 minutes; 2-3 Gemini calls.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1
# shellcheck disable=SC1091
source "$ROOT/scripts/dev_env.sh" >/dev/null

export PROJECT_A_RUN_DIR="$PROJECT_A_WS/run_voiceprint_e2e"
export PROJECT_A_ADMIN_PORT="${E2E_ADMIN_PORT:-8775}" PROJECT_A_CHAT_PORT="${E2E_CHAT_PORT:-8777}"
export PROJECT_A_ARM_PORT="${E2E_ARM_PORT:-8778}" PROJECT_A_CHAT_DOMAIN="${E2E_DOMAIN:-89}"
export XDG_STATE_HOME="$PROJECT_A_RUN_DIR/state"            # keep the live stack's admin logs untouched
export DISCORD_BOT_TOKEN=" " DISCORD_CHANNEL_ID=" "           # never notify real people from a test
export PROJECT_A_VOICE_TEST=1 PROJECT_A_VOICE_TEST_DELAY="${E2E_VOICE_DELAY:-32}" HF_HUB_OFFLINE=1
export PULSE_SINK=silent PROJECT_A_TTS_SINK=silent
if [ "$PROJECT_A_CHAT_DOMAIN" = 88 ] || [ "$PROJECT_A_CHAT_PORT" = 8767 ]; then
  echo "FAIL: refusing to run against the live demo domain/ports"; exit 2
fi
VD="${PROJECT_A_VOICE_DETECT_DIR:-$(dirname "$ROOT")/voice-detect}"
PY="$VD/.venv-audio/Scripts/python.exe"
WAV="${E2E_COMMAND_WAV:-$HOME/voice_test_wavs/wake_then_cmd.wav}"
for need in "$PY" "$VD/runs/20261124_speaker_test/query.wav" "$WAV"; do
  [ -e "$need" ] || { echo "FAIL: missing $need"; exit 2; }
done
pactl list short sinks 2>/dev/null | grep -q $'\tsilent\t' || pactl load-module module-null-sink sink_name=silent >/dev/null

# Fixtures live on the Windows side so the Windows capture worker can read them.
WIN_TEMP="$(cd /mnt/c && cmd.exe /c 'echo %TEMP%' 2>/dev/null | tr -d '\r')"
FIX="$(wslpath "$WIN_TEMP")/project_a_voiceprint_e2e"
rm -rf "$FIX" && mkdir -p "$FIX"
echo "[1/4] 產生重播音檔與暫存聲紋資料庫（$FIX）"
"$PY" -X utf8 "$(wslpath -w "$ROOT/scripts/voiceprint_fixtures.py")" "$(wslpath -w "$FIX")" \
  "$(wslpath -w "$VD/runs/20261124_speaker_test")" --seconds "${E2E_REPLAY_SECONDS:-80}" >"$FIX/fixtures_raw.json" \
  || { echo "FAIL: fixture generation"; exit 1; }
for user in U_A U_B; do
  mapfile -t files < <(python3 -c 'import json,sys; [print(f) for f in json.load(open(sys.argv[1]))["enroll"][sys.argv[2]]]' "$FIX/fixtures_raw.json" "$user")
  (cd "$VD" && "$PY" -X utf8 voice_app.py enroll --user-id "$user" --files "${files[@]}" \
     --database "$(wslpath -w "$FIX/speakers.json")" >/dev/null) || { echo "FAIL: enroll $user"; exit 1; }
done
# Replay configs: copies of the two-mic live config pointing at the scratch database; the real
# config, data/speakers.json and data/two_mic.json are only read.
python3 - "$VD/config/live_two_mic.json" "$FIX" "$(wslpath -w "$FIX")" <<'EOF' || { echo "FAIL: configs"; exit 1; }
import json, sys
src, fix, win = sys.argv[1:]
base = json.load(open(src, encoding="utf-8"))
raw = json.load(open(f"{fix}/fixtures_raw.json", encoding="utf-8"))
base.update(database=win + "\\speakers.json", threshold=0.48, margin=0.08,  # pinned for the scratch profiles
            speaker_thresholds_from_ui=False, devices_from_ui_pairing=False)
base["two_mic"] = dict(base.get("two_mic", {}), settings_file=win + "\\two_mic_replay.json")
configs = {}
for name, scenario in raw["scenarios"].items():
    path = f"{fix}/replay_{name}.json"
    json.dump(dict(base, ros_test_source="wav", ros_test_tracks=scenario["tracks"]),
              open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    configs[name] = path
json.dump(dict(raw, configs=configs), open(f"{fix}/fixtures.json", "w", encoding="utf-8"), ensure_ascii=False)
EOF

echo "[2/4] 啟動隔離堆疊：run_demo.sh start --voiceprint（ROS_DOMAIN_ID=$PROJECT_A_CHAT_DOMAIN，Jarvis :$PROJECT_A_CHAT_PORT）"
bash scripts/run_demo.sh stop >/dev/null 2>&1
if ! PROJECT_A_VOICEPRINT_CONFIG="$FIX/replay_ua_A.json" bash scripts/run_demo.sh start --voiceprint; then
  echo "FAIL: isolated stack did not start"; bash scripts/run_demo.sh stop >/dev/null 2>&1; exit 1
fi
mode="$(python3 -c 'import json,sys,urllib.request as u; print(json.load(u.urlopen(sys.argv[1]))["identity_source"])' \
        "http://127.0.0.1:$PROJECT_A_CHAT_PORT/api/state?session_id=$(curl -s -X POST -H 'Content-Type: application/json' \
        -d '{"user_id":""}' "http://127.0.0.1:$PROJECT_A_CHAT_PORT/api/session" | python3 -c 'import json,sys; print(json.load(sys.stdin)["session_id"])')")"
[ "$mode" = speaker ] && echo "PASS Jarvis runs with real speaker identity (identity_source=speaker)" \
                     || echo "FAIL Jarvis identity mode is '$mode', expected speaker"

echo "[3/4] 重播講者並送出語音指令"
python3 "$ROOT/scripts/voiceprint_e2e.py" "$FIX/fixtures.json" "$WAV"
result=$?
[ "$mode" = speaker ] || result=1

echo "[4/4] 停止隔離堆疊"
bash scripts/run_demo.sh stop >/dev/null 2>&1
if [ $result = 0 ]; then echo "PASS: voiceprint end-to-end"; else echo "FAIL: voiceprint end-to-end (logs: $PROJECT_A_RUN_DIR)"; fi
exit $result
