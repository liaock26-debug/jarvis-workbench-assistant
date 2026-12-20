#!/usr/bin/env bash
# One-command text-mode demo inside WSL (Ubuntu-22.04):
#   控制室 admin (8765) + 資料庫 state (arm_simulation) + 3D 手臂模擬 arm_sim (8768) + Jarvis chat (8767)
#
#   scripts/run_demo.sh            # = start：背景啟動，印出網址後返回
#   scripts/run_demo.sh fg [--open]# 前景執行（Ctrl+C 或關閉視窗即停止）；--open 用 Windows 瀏覽器開頁面
#   scripts/run_demo.sh stop       # 停止所有示範節點
#   scripts/run_demo.sh status     # 顯示是否運行與網址
#   scripts/run_demo.sh restart    # 停止後重新啟動（資料庫重設為示範初始值）
#   scripts/run_demo.sh logs       # 追蹤啟動器日誌
#   scripts/run_demo.sh reset      # 不重啟，把資料庫、3D 世界、協調紀錄重設為初始值
#   scripts/run_demo.sh check      # 場地檢查（約 1 分鐘，只讀）：每項 PASS/WARN/FAIL＋修正方法；--json、--quick
#
# 真實聲紋模式（雙麥克風 voice-detect → Jarvis 依聲紋決定每一輪的使用者）：
#   scripts/run_demo.sh start --voiceprint     # 以上全部 + 雙麥克風聲紋節點 + Jarvis 改用聲紋身分
#   scripts/run_demo.sh restart --voiceprint   # fg --voiceprint [--open] 亦可
#   scripts/run_demo.sh speaker-node restart     # 只重啟聲紋節點（例如重新註冊聲紋後）；也可 start|stop|status
#   相關環境變數：PROJECT_A_VOICE_DETECT_DIR（預設為同層的 voice-detect）、
#   PROJECT_A_VOICEPRINT_CONFIG（預設 voice-detect/config/live_two_mic.json，Windows 或 WSL 路徑皆可）。
#   stop / status / logs 一併處理聲紋節點。不加 --voiceprint 時行為與文字模式完全相同。
#   PROJECT_A_RUN_DIR 可另指執行目錄（搭配 PROJECT_A_*_PORT 與 PROJECT_A_CHAT_DOMAIN 開第二套隔離堆疊）。
#
# 模擬相機（「看一下桌上有什麼」時，3D 手臂拍照改用指定的照片，交給 Jarvis 辨識）：
#   scripts/run_demo.sh start --camera <照片.jpg|.png|.webp>   # restart / fg 亦可，可與 --voiceprint 併用
#   照片路徑可用 Windows 或 WSL 路徑；相對路徑以目前目錄或專案根目錄為準。
#   若 config/vision_calibration.json 存在（或已設定 PROJECT_A_VISION_CALIBRATION）就一併載入平面校正；
#   沒有校正時新物品仍會登記，但不安排收納格。不加 --camera 時行為完全不變。
#
# Every start copies a pristine demo database ($PROJECT_A_WS/data/demo_template.sqlite3) to
# $PROJECT_A_WS/run/workbench.sqlite3, so demos and tests always begin from the same state.

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CALLER_DIR="$PWD"
cd "$ROOT" || exit 1
# shellcheck disable=SC1091
source "$ROOT/scripts/dev_env.sh" >/dev/null
RUN_DIR="${PROJECT_A_RUN_DIR:-$PROJECT_A_WS/run}"
TEMPLATE="$PROJECT_A_WS/data/demo_template.sqlite3"
LIVE_DB="$RUN_DIR/workbench.sqlite3"
INFO="$RUN_DIR/stack.json"
LOG="$RUN_DIR/demo.log"
PIDFILE="$RUN_DIR/demo.pid"
MODEFILE="$RUN_DIR/demo.mode"
VP_PIDFILE="$RUN_DIR/voiceprint.pid"
VP_LOG="$RUN_DIR/voiceprint.log"
VOICEPRINT=0
CAMERA=""
CAMFILE="$RUN_DIR/camera.mode"
DEFAULT_CALIBRATION="$ROOT/config/vision_calibration.json"
export PROJECT_A_CHAT_DOMAIN="${PROJECT_A_CHAT_DOMAIN:-88}"
mkdir -p "$RUN_DIR" "$PROJECT_A_WS/data"

say() { printf '%s\n' "$*"; }

running_pid() {
  local pid
  pid="$(cat "$PIDFILE" 2>/dev/null)" || return 1
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && echo "$pid"
}

info_field() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$INFO" "$1" 2>/dev/null; }

ensure_build() {
  if ! ros2 pkg prefix project_a_llm >/dev/null 2>&1 || [ ! -f "$PROJECT_A_WS/install/setup.bash" ]; then
    say "[建置] 第一次使用，正在 colcon build（約 1–2 分鐘）…"
    project_a_build >"$RUN_DIR/build.log" 2>&1 || { say "建置失敗，見 $RUN_DIR/build.log"; tail -20 "$RUN_DIR/build.log"; exit 1; }
    # shellcheck disable=SC1091
    source "$PROJECT_A_WS/install/setup.bash"
  fi
}

ensure_template() {
  if [ ! -s "$TEMPLATE" ]; then
    say "[資料庫] 建立示範資料庫 $TEMPLATE"
    rm -f "$TEMPLATE"
    ros2 run project_a_llm inventory --init-demo --db "$TEMPLATE" >/dev/null || { say "示範資料庫建立失敗"; exit 1; }
  fi
}

print_urls() {
  local admin chat arm
  admin="$(info_field admin_port)"; chat="$(info_field chat_port)"; arm="$(info_field arm_port)"
  say ""
  if [ "$(cat "$MODEFILE" 2>/dev/null)" = voiceprint ]; then
    say "=== 智慧工作台示範已啟動（真實聲紋模式，3D 模擬手臂）==="
  else
    say "=== 智慧工作台示範已啟動（文字模式，3D 模擬手臂）==="
  fi
  say "  控制室        http://localhost:${admin}/"
  say "  Jarvis 對話   http://localhost:${chat}/"
  say "  3D 手臂／數位孿生 http://localhost:${arm}/"
  say "  資料庫副本    $(info_field db)"
  say "  日誌          $LOG"
  [ "$(cat "$MODEFILE" 2>/dev/null)" = voiceprint ] && voiceprint_status
  [ -s "$CAMFILE" ] && say "  模擬相機      $(cat "$CAMFILE")"
  say "  停止          bash scripts/run_demo.sh stop   （Windows：scripts\\run_demo.cmd stop）"
  say ""
}

http_ok() { curl -s -o /dev/null -m 2 -w '%{http_code}' "$1" | grep -q '^200$'; }

wait_ready() {
  local deadline=$((SECONDS + ${1:-120})) chat arm sid
  while [ $SECONDS -lt $deadline ]; do
    if ! running_pid >/dev/null; then say "啟動器已結束，最後的日誌："; tail -30 "$LOG"; return 1; fi
    if [ -s "$INFO" ]; then
      chat="$(info_field chat_port)"; arm="$(info_field arm_port)"
      if http_ok "http://127.0.0.1:${arm}/api/state" && http_ok "http://127.0.0.1:${chat}/api/coordinator"; then
        sid="$(curl -s -m 3 -X POST -H 'Content-Type: application/json' -d '{"user_id":""}' \
              "http://127.0.0.1:${chat}/api/session" | python3 -c 'import json,sys; print(json.load(sys.stdin)["session_id"])' 2>/dev/null)"
        if [ -n "$sid" ] && curl -s -m 3 "http://127.0.0.1:${chat}/api/state?session_id=${sid}" \
            | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d["service_ready"] and d["arm"]["online"] else 1)' 2>/dev/null; then
          return 0
        fi
      fi
    fi
    sleep 1
  done
  say "等待逾時（${1:-120}s），最後的日誌："; tail -30 "$LOG"; return 1
}

our_leftovers() {
  # Only processes launched by this script (their environment points at our live DB copy).
  local p
  for p in $(pgrep -u "$(id -u)" -f 'project_a_llm|chat_demo\.py' || true); do
    [ "$p" = "$$" ] && continue
    tr '\0' '\n' <"/proc/$p/environ" 2>/dev/null | grep -qx "PROJECT_A_DB=$LIVE_DB" && echo "$p"
  done
}

free_ports() {
  local pids
  pids="$(our_leftovers)"
  if [ -n "$pids" ]; then
    say "[清理] 結束殘留的示範程序：$(echo "$pids" | tr '\n' ' ')"
    kill -INT $pids 2>/dev/null; sleep 3
    pids="$(our_leftovers)"
    [ -n "$pids" ] && kill -KILL $pids 2>/dev/null
  fi
  return 0
}

# ---- 真實聲紋（voice-detect 雙麥克風節點）-------------------------------------------------
voice_detect_dir() { echo "${PROJECT_A_VOICE_DETECT_DIR:-$(dirname "$ROOT")/voice-detect}"; }

voiceprint_pid() {
  local pid
  pid="$(cat "$VP_PIDFILE" 2>/dev/null)" || return 1
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && echo "$pid"
}

voiceprint_config() {
  local cfg="${PROJECT_A_VOICEPRINT_CONFIG:-$(voice_detect_dir)/config/live_two_mic.json}"
  case "$cfg" in /*) wslpath -w "$cfg" ;; *) echo "$cfg" ;; esac
}

voiceprint_start() {
  local vd cfg pid deadline
  if pid="$(voiceprint_pid)"; then say "聲紋節點已在運行（pid $pid）。"; return 0; fi
  vd="$(voice_detect_dir)"
  [ -f "$vd/scripts/run_speaker_node.sh" ] || { say "找不到 voice-detect：$vd（請設定 PROJECT_A_VOICE_DETECT_DIR）"; return 1; }
  [ -x "$vd/.venv-audio/Scripts/python.exe" ] || { say "voice-detect 尚未安裝 Windows 環境（請在 Windows 執行 setup.cmd）"; return 1; }
  if [ ! -f "$vd/runs/ros_install/setup.bash" ]; then
    say "[建置] 第一次使用聲紋節點，colcon build voice_detect_node…"
    (cd "$vd" && colcon build --base-paths ros2 --build-base runs/ros_build --install-base runs/ros_install) \
      >"$RUN_DIR/voiceprint_build.log" 2>&1 || { say "聲紋節點建置失敗，見 $RUN_DIR/voiceprint_build.log"; return 1; }
  fi
  cfg="$(voiceprint_config)"
  say "[聲紋] 啟動雙麥克風聲紋節點（ROS_DOMAIN_ID=$PROJECT_A_CHAT_DOMAIN，設定 $cfg）…"
  echo "$cfg" >"$RUN_DIR/voiceprint.config"
  (
    cd "$vd" || exit 1
    VOICE_DETECT_CONFIG="$cfg" ROS_DOMAIN_ID="$PROJECT_A_CHAT_DOMAIN" \
      setsid nohup bash scripts/run_speaker_node.sh >"$VP_LOG" 2>&1 < /dev/null &
    echo $! >"$VP_PIDFILE"
  )
  deadline=$((SECONDS + 60))
  while [ $SECONDS -lt $deadline ]; do
    if grep -q "Capture worker: ready" "$VP_LOG" 2>/dev/null; then say "[聲紋] 節點就緒，正在發布 /project_a/speaker/identity。"; return 0; fi
    if ! voiceprint_pid >/dev/null; then say "聲紋節點已結束，最後的日誌："; tail -15 "$VP_LOG"; return 1; fi
    sleep 1
  done
  say "聲紋節點 60 秒內未就緒（仍保留運行），見 $VP_LOG"; tail -5 "$VP_LOG"; return 1
}

voiceprint_stop() {
  local pid
  if pid="$(voiceprint_pid)"; then
    say "[停止] 結束聲紋節點（pid $pid）…"
    # SIGINT lets the node stop its Windows capture worker (releases the USB microphones).
    kill -INT -- "-$pid" 2>/dev/null || kill -INT "$pid" 2>/dev/null
    for _ in $(seq 1 30); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
    kill -0 "$pid" 2>/dev/null && kill -KILL -- "-$pid" 2>/dev/null
  fi
  rm -f "$VP_PIDFILE"
  return 0
}

voiceprint_status() {
  local pid last
  last="$(grep -o 'Capture worker: [a-z_]*\|\[ERROR\].*' "$VP_LOG" 2>/dev/null | tail -1)"
  if pid="$(voiceprint_pid)"; then
    say "  聲紋節點      運行中（pid $pid）· $(cat "$RUN_DIR/voiceprint.config" 2>/dev/null) · ${last:-啟動中}"
  else
    say "  聲紋節點      未運行 ${last:+（最後狀態：$last）}  日誌 $VP_LOG"
  fi
  say "  聲紋日誌      $VP_LOG"
}

parse_flags() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --voiceprint) VOICEPRINT=1 ;;
      --open) OPEN=1 ;;
      --camera)
        [ -n "${2:-}" ] || { say "--camera 需要一張照片的路徑，例如 --camera scenarios/demo/vision_register/desk.png"; exit 2; }
        CAMERA="$2"; shift ;;
      --camera=*) CAMERA="${1#--camera=}" ;;
      *) say "未知選項：$1"; exit 2 ;;
    esac
    shift
  done
}

# ---- 模擬相機（--camera）-------------------------------------------------------------------
camera_path() {
  # Windows path (C:\... or C:/...) → WSL path; relative → caller's directory, then the repo root.
  local raw="$1" candidate
  case "$raw" in
    [A-Za-z]:\\*|[A-Za-z]:/*) wslpath -u "$raw" 2>/dev/null; return ;;
    /*) echo "$raw"; return ;;
  esac
  for candidate in "$CALLER_DIR/$raw" "$ROOT/$raw"; do
    [ -f "$candidate" ] && { readlink -f "$candidate"; return; }
  done
  echo "$ROOT/$raw"
}

camera_check() {
  # Validate --camera before anything is stopped or started (a typo must leave a running stack up).
  [ -n "$CAMERA" ] || return 0
  local image
  image="$(camera_path "$CAMERA")"
  [ -f "$image" ] || { say "[相機] 找不到照片：$CAMERA（目前的示範沒有被停止）"; exit 2; }
  case "${image,,}" in
    *.jpg|*.jpeg|*.png|*.webp) ;;
    *) say "[相機] 照片必須是 .jpg、.png 或 .webp：$image（目前的示範沒有被停止）"; exit 2 ;;
  esac
  [ "$(stat -c %s "$image")" -le 8388608 ] || { say "[相機] 照片超過 8 MB：$image（目前的示範沒有被停止）"; exit 2; }
  return 0
}

camera_setup() {
  # Only called with --camera (already checked by camera_check). Exports what the arm twin and Jarvis read.
  local image calibration note err
  camera_check
  image="$(camera_path "$CAMERA")"
  export PROJECT_A_SIM_CAMERA_IMAGE="$image"
  # The twin posts the picture to Jarvis's /api/camera; the launcher may move Jarvis off 8767.
  export PROJECT_A_STACK_INFO="$INFO"
  calibration="${PROJECT_A_VISION_CALIBRATION:-}"
  if [ -z "$calibration" ] && [ -f "$DEFAULT_CALIBRATION" ]; then
    calibration="$DEFAULT_CALIBRATION"
    export PROJECT_A_VISION_CALIBRATION="$calibration"
  fi
  if [ -z "$calibration" ]; then
    note="平面校正：未設定（新物品仍會登記，但不安排收納格；校正檔放在 config/vision_calibration.json）"
  elif ! [ -f "$calibration" ]; then
    note="平面校正：找不到 $calibration（新物品仍會登記，但不安排收納格）"
  elif err="$(python3 -c 'import sys; from project_a_llm import vision; vision.Calibration.load(sys.argv[1])' "$calibration" 2>&1 >/dev/null)"; then
    note="平面校正：已載入 $calibration"
  else
    note="平面校正：無法讀取 $calibration（$(echo "$err" | tail -1)）"
  fi
  echo "照片 $image；$note" >"$CAMFILE"
  say "[相機] 模擬相機照片：$image；$note"
}

start() {
  parse_flags "$@"
  camera_check
  if pid="$(running_pid)"; then
    say "示範已在運行（pid $pid）。"
    [ -n "$CAMERA" ] && say "[相機] 已在運行，--camera 這次沒有套用；請改用 restart --camera <照片>。"
    print_urls; return 0
  fi
  free_ports
  ensure_build
  ensure_template
  rm -f "$INFO" "$CAMFILE"
  [ -n "$CAMERA" ] && camera_setup
  if [ $VOICEPRINT = 1 ]; then
    echo voiceprint >"$MODEFILE"
    export PROJECT_A_VOICE_DETECT_DIR="$(voice_detect_dir)"
    export PROJECT_A_DEMO_SPEAKER_SOURCE=auto
    say "[聲紋] Jarvis 使用 Windows 預設錄音裝置（請設為內建 Microphone Array）；兩支 USB 麥克風留給聲紋節點。"
  else
    echo text >"$MODEFILE"
  fi
  say "[啟動] 控制室、資料庫狀態節點、3D 手臂模擬、Jarvis（ROS_DOMAIN_ID=$PROJECT_A_CHAT_DOMAIN）…"
  PROJECT_A_DB="$LIVE_DB" setsid nohup python3 -u "$ROOT/scripts/chat_demo.py" --arm --source-db "$TEMPLATE" \
    --live-db "$LIVE_DB" --info-file "$INFO" >"$LOG" 2>&1 < /dev/null &
  echo $! >"$PIDFILE"
  if [ $VOICEPRINT = 1 ]; then
    voiceprint_start || say "[警告] 聲紋節點未就緒；Jarvis 會把每一輪當作未確認身分。修正後執行：bash scripts/run_demo.sh speaker-node restart"
  fi
  if wait_ready 150; then print_urls; else stop; return 1; fi
}

stop() {
  local pid
  voiceprint_stop
  if pid="$(running_pid)"; then
    say "[停止] 結束示範（pid $pid）…"
    # The launcher forwards a graceful SIGINT to admin and every node it manages, then exits.
    kill -TERM "$pid" 2>/dev/null
    for _ in $(seq 1 60); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
    kill -0 "$pid" 2>/dev/null && kill -KILL -- "-$pid" 2>/dev/null
  else
    say "示範目前沒有運行。"
  fi
  rm -f "$PIDFILE" "$INFO" "$MODEFILE" "$CAMFILE"
  free_ports
}

status() {
  if pid="$(running_pid)"; then say "運行中（pid $pid）"; print_urls; else say "未運行"; voiceprint_pid >/dev/null && voiceprint_status; return 1; fi
}

open_windows_browser() {
  local url
  for url in "$@"; do
    if command -v cmd.exe >/dev/null 2>&1; then
      (cd /mnt/c 2>/dev/null && cmd.exe /c start "" "$url" >/dev/null 2>&1) || say "無法自動開啟 $url（請手動開啟）"
    fi
  done
}

foreground() {
  OPEN=0
  start "$@" || exit 1
  if [ $OPEN = 1 ]; then
    open_windows_browser "http://localhost:$(info_field arm_port)/" "http://localhost:$(info_field chat_port)/"
  fi
  trap 'say ""; stop; exit 0' INT TERM HUP
  say "前景模式：按 Ctrl+C（或關閉此視窗）即可停止示範。"
  while running_pid >/dev/null; do sleep 2; done
  say "示範程序已結束，最後的日誌："; tail -20 "$LOG"
}

case "${1:-start}" in
  start) shift; start "$@" ;;
  stop) stop ;;
  status) status ;;
  restart) shift; parse_flags "$@"; camera_check; stop; start "$@" ;;
  fg) shift; foreground "$@" ;;
  logs) if [ -f "$VP_LOG" ]; then tail -f "$LOG" "$VP_LOG"; else tail -f "$LOG"; fi ;;
  speaker-node)
    case "${2:-status}" in
      start) voiceprint_start ;;
      stop) voiceprint_stop ;;
      restart) voiceprint_stop; voiceprint_start ;;
      status) voiceprint_status ;;
      *) say "用法：scripts/run_demo.sh speaker-node [start|stop|restart|status]"; exit 2 ;;
    esac ;;
  reset) python3 "$ROOT/scripts/scenario_test.py" --reset-only ;;
  check|preflight) shift; bash "$ROOT/scripts/preflight.sh" "$@" ;;
  *) say "用法：scripts/run_demo.sh [start|fg [--open]|stop|status|restart|logs|reset|check] [--voiceprint] [--camera <照片>] | speaker-node [start|stop|restart|status]"; exit 2 ;;
esac
