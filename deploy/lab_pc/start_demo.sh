#!/usr/bin/env bash
# Jarvis 展示一鍵啟動（開機後執行這一個就好；可以重複執行，已經在跑的會跳過）
#
#   bash ~/team16/start_demo.sh          全部啟動：麥克風、Jarvis、聲紋、手臂驅動、相機、手臂節點、展示頁面
#   bash ~/team16/start_demo.sh --sim    只用 3D 手臂（不碰真實手臂）
#   bash ~/team16/start_demo.sh --align  （選用）先用手臂鏡頭把 5 張紙推回正確位置，再照常啟動
#   bash ~/team16/start_demo.sh status   看每一項有沒有在跑（只讀）
#   bash ~/team16/start_demo.sh stop     鎖定手臂並全部關閉
#   bash ~/team16/start_demo.sh logs     看紀錄（Ctrl+C 離開，不影響展示）
#
# 唯一會停下來問人的地方：手臂移回待命點、手臂解鎖（加 --align 時還有紙張定位）。沒有按 Enter 就不會動手臂。
# (no "set -u": the ROS setup scripts reference unset variables)

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LAB="${JARVIS_LAB_DIR:-$HOME/jarvis_lab_v3/jarvis_lab_allinone}"
VOICE="$HOME/jarvis_voiceprint"
SITE="$HOME/project_a_arm/tm5_site.json"
RUN="${JARVIS_DEMO_RUN:-$HOME/.local/state/jarvis_demo}"   # pid files and logs
TOKEN_FILE="$HOME/.config/jarvis_lab/arm_token"
ALIGN_TOOL="$HOME/project_a_arm/paper_align.sh"   # --align: paper sheets back where the empty-bench photos saw them
ADMIN="http://127.0.0.1:${PROJECT_A_ADMIN_PORT:-8765}"
CHAT="http://127.0.0.1:${PROJECT_A_CHAT_PORT:-8767}"
ARM="http://127.0.0.1:${ARM_PORT:-8769}"
mkdir -p "$RUN"

# The same environment from a desktop icon and from a terminal.  A desktop icon does not read ~/.bashrc,
# so the robot's ROS network number (line 123 there) has to be set here.
export ROS_DOMAIN_ID="${JARVIS_ARM_DOMAIN:-1}"
export PATH="$HOME/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/games:/snap/bin"
unset PYTHONPATH PYTHONHOME AMENT_PREFIX_PATH CMAKE_PREFIX_PATH COLCON_PREFIX_PATH LD_LIBRARY_PATH ROS_LOCALHOST_ONLY

DRIVER_P='lib/tm_driver/tm_driver'
CAMERA_P='lib/tm_image/image_talker'
NODE_P='lib/project_a_arm_node/robot_node'
FAKE_P='lib/project_a_arm_node/fake_tm_driver'

if [ -t 1 ]; then R=$'\033[31m'; G=$'\033[32m'; Y=$'\033[33m'; B=$'\033[1m'; N=$'\033[0m'; else R= G= Y= B= N=; fi
good() { printf '  %s✔%s %s\n' "$G" "$N" "$*"; }
note() { printf '  %s!%s %s\n' "$Y" "$N" "$*"; NOTES+=("$*"); }
oops() { printf '  %s✘%s %s\n' "$R" "$N" "$*"; }   # asked again right away: not repeated in the summary
bad()  { printf '  %s✘%s %s\n' "$R" "$N" "$*"; NOTES+=("$*"); }
step() { printf '\n%s[%s] %s%s\n' "$B" "$1" "$2" "$N"; }
NOTES=()

# ---------------------------------------------------------------- helpers
running() {  # pid of a program started on this robot's ROS network number (other networks are ignored)
  local p d
  for p in $(pgrep -u "$(id -u)" -f -- "$1"); do
    d="$(tr '\0' '\n' <"/proc/$p/environ" 2>/dev/null | sed -n 's/^ROS_DOMAIN_ID=//p' | tail -1)"
    [ "${d:-0}" = "$ROS_DOMAIN_ID" ] && { echo "$p"; return 0; }
  done
  return 1
}
spawn() {  # name command...  -> background, survives closing this window, log in $RUN
  local name="$1"; shift
  [ -f "$RUN/$name.log" ] && mv -f "$RUN/$name.log" "$RUN/$name.before.log"
  setsid nohup "$@" >"$RUN/$name.log" 2>&1 </dev/null &
}
wait_for() {  # seconds command...
  local end=$((SECONDS + $1)); shift
  while ! "$@"; do [ $SECONDS -ge $end ] && return 1; sleep 0.5; done
}
ask() {  # question -> $REPLY; no keyboard (end of input) always means the safe answer "3"
  printf '\n  %s%s%s\n  > ' "$B" "$1" "$N"
  read -r REPLY || REPLY=3
}
lab() { (cd "$LAB" && bash lab.sh "$@"); }
http_ok() { [ "$(curl -s -o /dev/null -m 3 -w '%{http_code}' "$1" 2>/dev/null)" = 200 ]; }
json() { python3 -c 'import json,sys
try: d = json.load(sys.stdin)
except ValueError: sys.exit(1)
sys.exit(0 if eval(sys.argv[1], {}, {"d": d}) else 1)' "$1"; }
arm_health() { curl -s -m 2 -H "X-Arm-Token: $(cat "$TOKEN_FILE" 2>/dev/null)" "$ARM/api/arm/v1/health" 2>/dev/null; }
node_ready() { arm_health | json 'd.get("ok") and d.get("executor_online") and d.get("physical_driver")'; }
arm_still() { arm_health | json 'd.get("state") == "IDLE" and not d.get("held_object")'; }
linked_real() {
  curl -s -m 3 "$ADMIN/api/arm-bridge" 2>/dev/null |
    json 'd.get("enabled") and d.get("backend") == "lan" and d["arm"].get("online") and d["arm"].get("physical_driver")'
}
unlocked() {  # only known when the arm node was started by this script
  [ "$(grep -aoE 'operator (ARMED|DISARMED)' "$RUN/arm_node.log" 2>/dev/null | tail -1)" = "operator ARMED" ]
}
mic_ready() { [ "$(pactl get-default-source 2>/dev/null)" = jarvis_usb_mic ] && bash "$VOICE/usbmic.sh" status 2>/dev/null | grep -q '合併：開'; }
mic_on() { mic_ready || bash "$VOICE/usbmic.sh" on >"$RUN/usbmic.log" 2>&1; }
voiceprint_running() { bash "$VOICE/voiceprint.sh" status 2>/dev/null | grep -q '聲紋程式：運行中'; }

# ---------------------------------------------------------------- 1-3: sound, Jarvis, voiceprint
start_sound() {
  step 1 "網路、喇叭、麥克風"
  if [ "$(curl -s -o /dev/null -m 6 -w '%{http_code}' https://generativelanguage.googleapis.com/ 2>/dev/null)" != 000 ]
  then good "網路連得到 Gemini"; else note "連不到 Gemini：對話會變很笨，請檢查網路（離線版在 /cue 按 O）"; fi
  local spk; spk="$(pactl list short sinks 2>/dev/null | awk '{print $2}' | grep -m1 'analog-stereo$')"
  # With the NVIDIA driver loaded the screen's HDMI sound can become the default: keep the loudspeaker.
  if [ -n "$spk" ] && pactl set-default-sink "$spk"; then good "喇叭：主機音源孔"; else note "找不到主機音源孔的喇叭，請看「設定 → 音效」"; fi
  if wait_for 15 mic_on; then good "麥克風：兩支 USB 合併"
  else bad "USB 麥克風沒接好：$(tail -1 "$RUN/usbmic.log" 2>/dev/null)。重插後再按一次啟動"; fi
  if nvidia-smi -L >/dev/null 2>&1; then
    if ls -d "$HOME"/project_a_asr/lib/python3*/site-packages/torch-*+cpu.dist-info >/dev/null 2>&1
    then good "顯示卡已就緒（語音辨識還是 CPU 版，可以再換成顯示卡版）"; else good "語音辨識用顯示卡"; fi
  fi
}
start_jarvis() {
  step 2 "Jarvis 控制室、資料庫、對話（約 10–60 秒）"
  if http_ok "$CHAT/cue" && http_ok "$ADMIN/"; then good "已經在跑（物品位置維持現況，沒有重設）"; return 0; fi
  if lab start >"$RUN/jarvis.log" 2>&1 </dev/null && wait_for 10 http_ok "$CHAT/cue"; then
    FRESH=1; good "Jarvis 啟動完成，物品資料已回到初始位置"
  else bad "Jarvis 沒有啟動，最後幾行紀錄："; tail -8 "$RUN/jarvis.log" | sed 's/^/      /'; return 1; fi
}
start_voiceprint() {
  step 3 "聲紋認人"
  if voiceprint_running && [ -z "$FRESH" ]; then good "已經在跑"; return; fi
  if bash "$VOICE/voiceprint.sh" start >"$RUN/voiceprint.log" 2>&1 </dev/null; then good "聲紋開啟"
  else note "聲紋沒有啟動：改用口頭說「我是員工A／B」或 /cue 按鍵選人（$(grep -m1 FAIL "$RUN/voiceprint.log" | cut -c1-80)）"; fi
}

# ---------------------------------------------------------------- 4-6: real arm
start_driver() { running "$DRIVER_P" >/dev/null || { spawn tm_driver bash "$LAB/lab.sh" arm driver; wait_for 15 running "$DRIVER_P" >/dev/null && sleep 3; }; }
stop_program() {  # pattern: polite stop first
  local p sig
  for sig in INT TERM KILL; do
    p="$(running "$1")" || return 0
    kill -"$sig" "$p" 2>/dev/null
    for _ in $(seq 16); do running "$1" >/dev/null || return 0; sleep 0.5; done
  done
  ! running "$1" >/dev/null
}
check_arm() {  # read-only check; every [FAIL] line counts
  lab arm check >"$RUN/arm_check.log" 2>&1 </dev/null && ! grep -q '\[FAIL\]' "$RUN/arm_check.log"
}
home_gap() { sed -n 's/.*離 home \([0-9]*\) mm.*/\1/p' "$RUN/arm_check.log" | tail -1; }
go_home() {  # after check_arm; returns 1 = use the 3D arm instead
  local gap
  gap="$(home_gap)"
  while [ "${gap:-0}" -gt "${HOME_TOLERANCE_MM:-3}" ]; do
    echo; echo "  手臂離待命點 ${gap} mm。不先移回去，展示的第一個動作會被拒絕。"
    echo "  下面的程式會再問一次：【按 Enter 手臂就會慢慢移動】。請先清空手臂周圍，手放在急停上。"
    lab arm goto home
    check_arm; gap="$(home_gap)"
    [ "${gap:-0}" -le "${HOME_TOLERANCE_MM:-3}" ] && { good "手臂在待命點"; break; }
    ask "手臂還不在待命點。按 Enter 再移一次；輸入 3 再按 Enter＝改用 3D 手臂"
    [ "$REPLY" = 3 ] && { note "手臂不在待命點"; return 1; }
  done
  return 0
}
release_node() {  # --align while the arm node runs: the setup tools need the TM driver to themselves
  node_ready || running "$NODE_P" >/dev/null || return 0
  if node_ready && ! arm_still; then note "手臂正在動或夾著東西，這次不做紙張定位"; ALIGN=0; return 0; fi
  ask "手臂節點正在跑。對紙要先關掉它（這段時間 Jarvis 改用 3D 手臂），對完會重開、再請你解鎖一次。按 Enter 繼續；輸入 3 再按 Enter＝不對紙"
  [ "$REPLY" = 3 ] && { note "這次沒有做紙張定位"; ALIGN=0; return 0; }
  use_sim
  if stop_program "$NODE_P"; then good "手臂節點已關，Jarvis 暫時用 3D 手臂"
  else bad "手臂節點關不掉，這次不做紙張定位"; ALIGN=0; fi
}
align_paper() {  # optional (--align): the arm camera looks at the 5 sheets, people push them into place
  local rc
  step 4+ "紙張定位（選用）：手臂鏡頭看 5 張紙，人推紙對準"
  [ -f "$ALIGN_TOOL" ] || { note "找不到紙張定位工具 $ALIGN_TOOL，跳過"; return 0; }
  [ -t 0 ] || { note "沒有鍵盤可以確認，跳過紙張定位"; return 0; }
  running "$CAMERA_P" >/dev/null || { note "相機程式沒有在跑，跳過紙張定位"; return 0; }
  echo "  等一下會開一個網頁：照網頁推紙，每張變綠色就貼膠帶，做完按「全部完成，回待命點」。"
  bash "$ALIGN_TOOL"; rc=$?
  case $rc in
    0) good "紙張定位完成：5 張紙都對準了" ;;
    3) note "這次跳過紙張定位" ;;
    4) note "紙張定位做完，但有紙沒對準：那幾區的格子可能找不到東西（看 ~/project_a_arm/logs/paper_align.log）" ;;
    *) note "紙張定位沒有做完（代碼 $rc）：沒對準的那幾區，手臂可能找不到東西" ;;
  esac
  return 0
}
start_arm() {  # returns 1 = use the 3D arm instead
  local ip gap
  step 4 "真實手臂：驅動、相機、檢查"
  if running "$FAKE_P" >/dev/null; then bad "假的手臂驅動（練習用）正在跑，不能同時開真的手臂。請先關掉它"; return 1; fi
  ip="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["robot_ip"])' "$SITE")" || { bad "讀不到手臂設定檔 $SITE"; return 1; }
  while ! wait_for 20 ping -c1 -W1 "$ip" >/dev/null 2>&1; do
    ask "連不到手臂（$ip）。請確認手臂已開機、網路線接好，再按 Enter 重試；輸入 3 再按 Enter＝改用 3D 手臂"
    [ "$REPLY" = 3 ] && { note "連不到真實手臂"; return 1; }
  done
  good "手臂網路通（$ip）"
  if running "$CAMERA_P" >/dev/null; then good "相機程式已經在跑"
  else
    spawn camera bash "$LAB/lab.sh" arm camera
    if wait_for 15 running "$CAMERA_P" >/dev/null && sleep 2 && running "$CAMERA_P" >/dev/null; then good "相機程式啟動"
    else bad "相機程式沒有啟動：$(tail -1 "$RUN/camera.log")"; fi
  fi
  if node_ready; then good "手臂節點已經在跑"; return 0; fi
  if running "$NODE_P" >/dev/null && ! wait_for 20 node_ready; then   # never start a second one
    bad "手臂節點在跑但沒有回應。請先執行 bash $HERE/start_demo.sh stop，再按一次啟動"; return 1
  fi
  if node_ready; then good "手臂節點已經在跑"; return 0; fi
  while :; do
    start_driver
    if running "$DRIVER_P" >/dev/null && { check_arm || { sleep 4; check_arm; }; }; then good "手臂檢查通過"; break; fi
    oops "手臂檢查沒過："
    if running "$DRIVER_P" >/dev/null; then grep -E '\[FAIL\]|下一步' "$RUN/arm_check.log" | sed 's/^/      /'
    else tail -4 "$RUN/tm_driver.log" | sed 's/^/      /'; fi
    ask "教導器：急停要放開，打開 Listen 專案並按 Play。好了按 Enter 重試；輸入 3 再按 Enter＝改用 3D 手臂"
    [ "$REPLY" = 3 ] && { note "真實手臂檢查沒過"; return 1; }
    stop_program "$DRIVER_P"   # a fresh driver connects at once; an old one may keep retrying
  done

  go_home || return 1
  if [ "$ALIGN" = 1 ]; then
    align_paper
    check_arm; go_home || return 1   # the tool ends at home; after Ctrl+C the arm may stand elsewhere
  fi

  step 5 "手臂節點（啟動後是鎖住的，不會動）"
  spawn arm_node bash "$LAB/lab.sh" arm node
  if wait_for 40 node_ready; then good "手臂節點就緒"
  else bad "手臂節點沒有就緒，最後幾行紀錄："; tail -6 "$RUN/arm_node.log" | sed 's/^/      /'; return 1; fi
}
unlock_arm() {
  step 6 "手臂解鎖，Jarvis 接上真實手臂"
  if linked_real && { unlocked || [ ! -f "$RUN/arm_node.log" ] || ! grep -q 'Nothing moves until' "$RUN/arm_node.log"; }; then
    good "已經接在真實手臂上"; return 0
  fi
  echo "  請確認三件事："
  echo "    1. 手臂周圍沒有人、沒有雜物"
  echo "    2. 有一個人的手放在急停旁"
  if [ -n "$FRESH" ]; then echo "    3. 物品在初始位置：筆 A1、橡皮擦 A4、立可帶 B1、筆芯盒 B2；桌面、左右交付區清空"
  else echo "    3. 物品的實際位置和操作頁顯示的一樣"; fi
  ask "都好了按 Enter 解鎖（之後 Jarvis 一聽到指令就會動手臂）；輸入 3 再按 Enter＝先用 3D 手臂"
  [ -z "$REPLY" ] || { note "手臂沒有解鎖。要接真實手臂時，再按一次啟動"; return 1; }
  if ! lab arm arm >"$RUN/unlock.log" 2>&1 </dev/null; then bad "解鎖失敗：$(tail -1 "$RUN/unlock.log")"; return 1; fi
  lab use-real >"$RUN/use_real.log" 2>&1 </dev/null
  if wait_for 20 linked_real; then good "Jarvis 已接上真實手臂"
  else bad "Jarvis 沒有接上真實手臂，紀錄："; grep -iE 'error|錯' "$RUN/use_real.log" | head -3 | cut -c1-200 | sed 's/^/      /'; lab arm disarm >/dev/null 2>&1 </dev/null; return 1; fi
}

use_sim() {  # back to the 3D arm; the real one is locked again
  node_ready && lab arm disarm >"$RUN/unlock.log" 2>&1 </dev/null
  linked_real && lab use-twin >"$RUN/use_twin.log" 2>&1 </dev/null
  return 0
}

# ---------------------------------------------------------------- commands
start_all() {
  local t0=$SECONDS sim="$1" arm_text
  echo "${B}Jarvis 展示一鍵啟動${N}（紀錄在 $RUN）"
  FRESH=""
  start_sound
  start_jarvis || { finish_notes; return 1; }
  start_voiceprint
  [ "$sim" != 1 ] && [ "$ALIGN" = 1 ] && release_node
  if [ "$sim" = 1 ]; then arm_text="3D 手臂"; use_sim; [ "$ALIGN" = 1 ] && note "--sim 不碰真實手臂，所以沒有做紙張定位"
  elif start_arm && unlock_arm; then arm_text="真實手臂"
  else arm_text="3D 手臂"; use_sim; fi
  step 7 "打開展示頁面"
  if [ "${JARVIS_DEMO_OPEN:-1}" = 1 ]; then   # not xdg-open: the default browser here forwards to Chrome Remote Desktop
    setsid nohup firefox "$CHAT_PAGE/cue" "$CHAT_PAGE/stage" >/dev/null 2>&1 </dev/null &
  fi
  good "操作頁 $CHAT_PAGE/cue"; good "投影頁 $CHAT_PAGE/stage"
  printf '\n%s啟動完成，用了 %s 秒。現在用的是：%s%s\n' "$B" "$((SECONDS - t0))" "$arm_text" "$N"
  echo "最後一步：在操作頁按 V 開麥克風，等語音模型載入後，兩個人各說一句試試。"
  finish_notes
}
finish_notes() {
  [ ${#NOTES[@]} -eq 0 ] && return
  printf '\n%s要注意：%s\n' "$Y" "$N"; printf '  - %s\n' "${NOTES[@]}"
}
row() { if "${@:2}" >/dev/null 2>&1; then printf '  %s✔%s %s\n' "$G" "$N" "$1"; else printf '  %s✘%s %s\n' "$R" "$N" "$1"; fi; }
status_all() {
  echo "${B}目前狀態${N}"
  row "USB 麥克風合併" mic_ready
  row "Jarvis（控制室、對話）" http_ok "$CHAT/cue"
  row "聲紋" voiceprint_running
  row "手臂驅動" running "$DRIVER_P"
  row "相機程式" running "$CAMERA_P"
  row "手臂節點" node_ready
  row "Jarvis 接在真實手臂上" linked_real
  row "顯示卡驅動" nvidia-smi -L
}
stop_all() {
  echo "${B}全部關閉${N}"
  if node_ready && ! arm_still; then
    bad "手臂正在動或還夾著東西，先不關。危險時請按急停；等它停好再執行一次 stop"; return 1
  fi
  if node_ready; then
    if lab arm disarm >"$RUN/unlock.log" 2>&1 </dev/null; then good "手臂已鎖定"; else note "手臂鎖定指令沒有送到"; fi
  fi
  bash "$VOICE/voiceprint.sh" stop >/dev/null 2>&1; good "聲紋已關"
  lab stop >"$RUN/jarvis_stop.log" 2>&1 </dev/null; good "Jarvis 已關"
  if stop_program "$NODE_P"; then good "手臂節點已關"; else bad "手臂節點關不掉"; fi
  if stop_program "$CAMERA_P"; then good "相機程式已關"; else bad "相機程式關不掉"; fi
  if stop_program "$DRIVER_P"; then good "手臂驅動已關"; else bad "手臂驅動關不掉"; fi
}

CHAT_PAGE="${CHAT/127.0.0.1/localhost}"
WINDOW=0; SIM=0; ALIGN=0; VERB=start
for a in "$@"; do
  case "$a" in
    --window) WINDOW=1 ;;          # started from the desktop icon: keep the window open at the end
    --sim) SIM=1 ;;
    --align|align) ALIGN=1 ;;
    start|stop|status|logs) VERB="$a" ;;
    *) sed -n '2,11p' "${BASH_SOURCE[0]}"; exit 64 ;;
  esac
done

# Two starts at the same time (double click) would open two robot drivers.  -o: programs started here
# do not inherit the lock.
if [ "$VERB" = start ] || [ "$VERB" = stop ]; then
  if [ "${JARVIS_DEMO_LOCKED:-}" != 1 ]; then
    JARVIS_DEMO_LOCKED=1 flock -n -o -E 99 "$RUN/lock" bash "${BASH_SOURCE[0]}" "$@"; rc=$?
    [ $rc = 99 ] && { echo "另一個視窗正在啟動或關閉，請看那個視窗。"; [ $WINDOW = 1 ] && sleep 5; }
    exit $rc
  fi
  unset JARVIS_DEMO_LOCKED
fi
case "$VERB" in
  start) start_all "$SIM"; rc=$? ;;
  stop) stop_all; rc=$? ;;
  status) status_all; exit 0 ;;
  logs) exec tail -n 20 -F "$RUN"/{jarvis,tm_driver,camera,arm_node,voiceprint}.log ;;
esac
if [ $WINDOW = 1 ]; then echo; read -r -p "按 Enter 關閉這個視窗（展示會繼續跑）" _; fi
exit $rc
