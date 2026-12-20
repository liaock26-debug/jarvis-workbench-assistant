#!/bin/bash
# Two USB microphones -> who is speaking (員工A / 員工B) and from which side (Place_L / Place_R), for Jarvis.
#   bash ~/jarvis_voiceprint/voiceprint.sh levels      看兩支麥克風的即時音量
#   bash ~/jarvis_voiceprint/voiceprint.sh setup       校正（兩位都錄，4 段）；setup A 或 setup B 只重錄一位
#   bash ~/jarvis_voiceprint/voiceprint.sh test        試講：印出是誰、在哪一側（不影響 Jarvis）
#   bash ~/jarvis_voiceprint/voiceprint.sh start       Jarvis 開始用聲紋認人
#   bash ~/jarvis_voiceprint/voiceprint.sh stop        Jarvis 改回不用聲紋（口頭說「我是員工A」）
#   bash ~/jarvis_voiceprint/voiceprint.sh status|report
set -uo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PROJECT_A_ASR_PYTHON:-$HOME/project_a_asr/bin/python}"
RUN="$DIR/run"; PIDFILE="$RUN/node.pid"; LOG="$RUN/node.log"
ADMIN="http://127.0.0.1:8765"
DOMAIN="${PROJECT_A_CHAT_DOMAIN:-88}"
mkdir -p "$RUN"

node_pid() {
  local pid; pid="$(cat "$PIDFILE" 2>/dev/null)" || return 1
  [ -n "$pid" ] && grep -qa "$DIR/vp_node.py" "/proc/$pid/cmdline" 2>/dev/null && echo "$pid"
}
core() { env -u PYTHONPATH -u PYTHONHOME "$PY" -u "$DIR/vp_core.py" "$@"; }
source_set() {  # which identity Jarvis uses: auto = voiceprint, else a spoken 「我是員工A」
  local reply; reply="$(curl -s -m 15 -X POST -H 'Content-Type: application/json' -H 'X-Workbench: 1' \
    -d "{\"source\":\"$1\"}" "$ADMIN/api/speaker-source")"
  case "$reply" in *'"ok": true'*) return 0 ;; *) echo "       控制室回覆：${reply:-連不上}"; return 1 ;; esac
}
stop_node() {
  local pid; pid="$(node_pid)" || return 0
  kill "$pid"
  for _ in $(seq 25); do node_pid >/dev/null || break; sleep 0.2; done
  node_pid >/dev/null && kill -9 "$pid"
  rm -f "$PIDFILE"
}
start_node() {
  node_pid >/dev/null && return 0
  : >"$LOG"
  # LOCALHOST: who is speaking stays on this computer, away from the lab network.
  ( set +u; source /opt/ros/jazzy/setup.bash; export ROS_DOMAIN_ID="$DOMAIN" ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST
    exec setsid nohup /usr/bin/python3 "$DIR/vp_node.py" >>"$LOG" 2>&1 </dev/null ) &
  echo $! >"$PIDFILE"
  for _ in $(seq 60); do
    grep -q READY "$LOG" && return 0
    grep -q FAIL "$LOG" && break
    sleep 0.25
  done
  grep -E 'FAIL|Error|請' "$LOG" | head -5; stop_node; return 1
}

case "${1:-}" in
  setup)
    was=0; node_pid >/dev/null && was=1
    core "$@" || exit $?
    [ $was = 1 ] && { stop_node; start_node && echo "聲紋程式已用新的校正重新啟動。"; }
    ;;
  test|levels|report) core "$@" ;;
  start)
    start_node || { echo "[FAIL] 聲紋程式沒有啟動，Jarvis 維持原樣。日誌：$LOG"; exit 1; }
    sleep 2  # let the control room notice the node
    if source_set auto; then echo "[OK] Jarvis 現在用聲紋認人；認不出來時，以口頭說的「我是員工A／B」為準。/cue 的按鍵照常可用。"
    else echo "[FAIL] 聲紋程式在跑，但 Jarvis 沒有切換過去。請再執行一次 start。"; exit 1; fi
    ;;
  stop)
    source_set auto && echo "[OK] Jarvis 已改回不用聲紋，以口頭說的「我是員工A／B」為準。"
    stop_node; echo "[OK] 聲紋程式已停止。"
    ;;
  status)
    if pid="$(node_pid)"; then echo "聲紋程式：運行中（pid $pid）"; grep -E 'speaker=|READY|注意|WARN' "$LOG" | tail -3
    else echo "聲紋程式：沒有在跑"; fi
    curl -s -m 4 http://127.0.0.1:8767/api/active-session | grep -q session_id && echo "Jarvis：運行中" || echo "Jarvis：連不上"
    ;;
  *) sed -n '2,9p' "${BASH_SOURCE[0]}"; exit 64 ;;
esac
