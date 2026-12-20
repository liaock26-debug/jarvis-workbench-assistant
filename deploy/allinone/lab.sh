#!/usr/bin/env bash
# Jarvis 智慧工作台：實驗室電腦一台搞定（Ubuntu 22.04 + ROS 2 Humble + TA 的 tm 驅動工作區）。
# 不需要筆電、不需要 Windows。每個階段印 PASS / WARN / FAIL，可以重跑，低階段永遠不會被高階段卡住。
#
#   bash lab.sh doctor          現在到第幾級、下一步做什麼（只讀）
#   bash lab.sh stage0          系統檢查（只讀；缺套件時印一行 apt 指令給人執行，自己不跑 sudo）
#   bash lab.sh stage1          建置 → 啟動控制室／資料庫／Jarvis／3D 手臂 → 不用金鑰的 14 句離線重播  ⇒ 第 1 級
#   bash lab.sh stage2          金鑰：請人在本機 /keys 頁面貼上（這裡只檢查「有沒有」，不顯示內容）
#   bash lab.sh stage3          語音安裝（pip／Hugging Face 下載 2.6–4.7 GB）＋自動檢查（嗶聲回錄）⇒ 第 2 級
#   bash lab.sh voice-check     真人檢查（人在麥克風前說「Jarvis 你好」；建議做一次）
#   bash lab.sh stage4          聲音認人：Linux 上還不能用，改用 /cue 按鍵選講者
#   bash lab.sh stage5          真實手臂：列出步驟（每個會動手臂的步驟都要人在教導器旁確認）
#   bash lab.sh auto            依序跑 stage0 → stage1 → stage2（只檢查）→ stage3，然後停下來交給人
#
#   bash lab.sh start | stop | status | urls | logs | reset | replay
#   bash lab.sh arm-install     安裝手臂節點（只建置，不動手臂）
#   bash lab.sh arm <指令>      = ~/project_a_arm/start.sh <指令>（discover、check、teach、goto、guided、node、arm…）
#   bash lab.sh use-real        Jarvis 改用真實手臂（robot_node 要先開、已解鎖）
#   bash lab.sh use-twin        Jarvis 改回 3D 模擬手臂
#
# 環境變數（都有預設值）：PROJECT_A_ADMIN_PORT=8765 PROJECT_A_CHAT_PORT=8767 PROJECT_A_ARM_PORT=8768
#   PROJECT_A_CHAT_DOMAIN=88（對話堆疊的 ROS domain；手臂驅動維持 TA 的 ROS_DOMAIN_ID，兩者分開）
#   ARM_PORT=8769 ARM_HOST=127.0.0.1（手臂閘道只聽本機）ARM_TOKEN（不設就在本機產生一組隨機值）
#   TM_DRIVER_WS（TA 的 tm 驅動工作區；不設就自動找）
# (no "set -u": the ROS setup scripts reference unset variables)

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$HERE/TM-LLM-Robot"
ARMB="$HERE/arm_lab_bundle"
CONF="${JARVIS_LAB_HOME:-$HOME/.config/jarvis_lab}"
STATE="$CONF/state"
mkdir -p "$STATE" && chmod 700 "$CONF"

# --- secrets live OUTSIDE the unpacked folder, never printed ------------------------------------
export PROJECT_A_ENV_FILE="${PROJECT_A_ENV_FILE:-$CONF/keys.env}"
[ -f "$PROJECT_A_ENV_FILE" ] || { : > "$PROJECT_A_ENV_FILE"; }
chmod 600 "$PROJECT_A_ENV_FILE" 2>/dev/null
if [ -z "${ARM_TOKEN:-}" ]; then
  [ -s "$CONF/arm_token" ] || { python3 -c 'import secrets; print(secrets.token_urlsafe(18))' > "$CONF/arm_token"; chmod 600 "$CONF/arm_token"; }
  ARM_TOKEN="$(cat "$CONF/arm_token")"
fi
export ARM_TOKEN ARM_HIDE_TOKEN=1
export ARM_HOST="${ARM_HOST:-127.0.0.1}" ARM_PORT="${ARM_PORT:-8769}"

# --- chat stack (same scripts as the laptop; its own build folder and run folder) ---------------
export PROJECT_A_WS="${PROJECT_A_WS:-$HOME/jarvis_lab_ws}"
export PROJECT_A_DB="${PROJECT_A_DB:-$PROJECT_A_WS/data/workbench.sqlite3}"
export PROJECT_A_ADMIN_PORT="${PROJECT_A_ADMIN_PORT:-8765}"
export PROJECT_A_CHAT_PORT="${PROJECT_A_CHAT_PORT:-8767}"
export PROJECT_A_ARM_PORT="${PROJECT_A_ARM_PORT:-8768}"
export PROJECT_A_CHAT_DOMAIN="${PROJECT_A_CHAT_DOMAIN:-88}"
# Speaker source "auto" (voiceprint mode) WITHOUT a voiceprint node: the chat node then accepts a spoken
# 「我是員工A」 / 「我是員工B，…」 and switches identity by voice; /cue keys still choose the speaker (typed_speaker).
# In "manual" mode a second person could not switch by voice.  Override: PROJECT_A_DEMO_SPEAKER_SOURCE=manual.
export PROJECT_A_DEMO_SPEAKER_SOURCE="${PROJECT_A_DEMO_SPEAKER_SOURCE:-auto}"
RUN_DIR="${PROJECT_A_RUN_DIR:-$PROJECT_A_WS/run}"
CHAT="http://127.0.0.1:$PROJECT_A_CHAT_PORT"
ADMIN="http://127.0.0.1:$PROJECT_A_ADMIN_PORT"
TWIN="http://127.0.0.1:$PROJECT_A_ARM_PORT"
[ -f "$CONF/voice.env" ] && source "$CONF/voice.env"   # written by stage 3 (native audio settings)

if [ -t 1 ]; then R=$'\033[31m'; G=$'\033[32m'; Y=$'\033[33m'; B=$'\033[1m'; N=$'\033[0m'; else R= G= Y= B= N=; fi
pass() { printf '%s[PASS]%s %s\n' "$G" "$N" "$*"; }
warn() { printf '%s[WARN]%s %s\n' "$Y" "$N" "$*"; }
fail() { printf '%s[FAIL]%s %s\n' "$R" "$N" "$*"; }
hint() { printf '       → %s\n' "$*"; }
head1() { printf '\n%s== %s ==%s\n' "$B" "$*" "$N"; }
mark() { date '+%F %T' > "$STATE/$1.ok"; }
unmark() { rm -f "$STATE/$1.ok"; }
has() { [ -f "$STATE/$1.ok" ]; }
http_code() { curl -s -o /dev/null -m "${2:-3}" -w '%{http_code}' "$1" 2>/dev/null; }

find_tm_ws() {
  local d
  for d in "${TM_DRIVER_WS:-}" "$HOME/colcon_ws" "$HOME/tm2_ros2_ws" "$HOME/tm_ws" "$HOME/tm2_ws" "$HOME/tm_driver_ws" \
           /home/robot/colcon_ws "$HOME"/*_ws; do
    [ -n "$d" ] && [ -f "$d/install/setup.bash" ] && [ -d "$d/install/tm_msgs" ] && { echo "$d"; return 0; }
  done
  return 1
}

# ================================================================================ stage 0
stage0() {
  head1 "第 0 階段：系統檢查（只讀，不安裝任何東西）"
  local hard=0 os missing=() pkg free gb
  os="$(lsb_release -ds 2>/dev/null || grep PRETTY_NAME /etc/os-release | cut -d= -f2 | tr -d '"')"
  case "$os" in *22.04*) pass "作業系統：$os" ;; *) warn "作業系統：$os（只在 Ubuntu 22.04 驗證過）" ;; esac
  if [ -f /opt/ros/humble/setup.bash ]; then pass "ROS 2 Humble：/opt/ros/humble"
  elif [ -f /opt/ros/jazzy/setup.bash ]; then warn "ROS 2 Jazzy：/opt/ros/jazzy（沒有 Humble；這個組合沒有正式驗證過）"   # lab-PC patch 2026-12-20
  else fail "找不到 ROS 2 Humble（/opt/ros/humble/setup.bash）"; hint "這台電腦不能跑 Jarvis；請改用有 ROS 2 Humble 的電腦"; hard=1; fi
  if command -v colcon >/dev/null; then pass "colcon 有"; else fail "沒有 colcon"; missing+=(python3-colcon-common-extensions); hard=1; fi
  if python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then pass "Python $(python3 -V 2>&1 | cut -d' ' -f2)"
  else fail "Python 版本太舊（要 3.10 以上）：$(python3 -V 2>&1)"; hard=1; fi
  local tmws
  if tmws="$(find_tm_ws)"; then pass "TA 的 tm 驅動工作區：$tmws（有 tm_msgs）"
  else warn "找不到 tm_msgs（TA 的 tm 驅動工作區）：第 1–4 級不受影響，真實手臂（第 5 階段）需要"; hint "找到那個資料夾後：TM_DRIVER_WS=<資料夾> bash lab.sh stage0"; fi
  if curl -s -o /dev/null -m 6 https://pypi.org/simple/pip/ && curl -s -o /dev/null -m 6 https://huggingface.co; then pass "網路：pypi.org、huggingface.co 連得上"
  else warn "網路：pypi.org 或 huggingface.co 連不上：第 1 級不需要網路，語音（第 3 階段）需要下載模型"; fi
  free="$(df -Pk "$HOME" | awk 'NR==2{print $4}')"; gb=$((free / 1024 / 1024))
  if [ "$gb" -ge 15 ]; then pass "硬碟剩 ${gb} GB"; elif [ "$gb" -ge 3 ]; then warn "硬碟剩 ${gb} GB：第 1 級夠，語音模型約需 6–10 GB"; else fail "硬碟只剩 ${gb} GB"; fi
  if command -v nvidia-smi >/dev/null && nvidia-smi -L >/dev/null 2>&1; then
    local drv cuda; drv="$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -1)"
    cuda="$(nvidia-smi 2>/dev/null | grep -o 'CUDA Version: [0-9.]*' | head -1 | cut -d' ' -f3)"
    pass "GPU：$(nvidia-smi -L | head -1 | cut -c1-60)；驅動 ${drv:-?}、CUDA ${cuda:-?}"
    if [ -n "$cuda" ] && [ "${cuda%%.*}" -lt 12 ]; then
      warn "驅動只支援 CUDA $cuda（語音用的 torch 是 CUDA 12.6 版）：語音辨識會自動改用 CPU；要用 GPU 請「人」更新 NVIDIA 驅動，或先用 JARVIS_TORCH=cpu bash lab.sh stage3 省下 2 GB 下載"
    fi
  else warn "沒有可用的 NVIDIA GPU（或沒裝驅動）：語音辨識改用 CPU（較慢，一句約 2 秒）"; fi
  local mics spk
  mics="$( (arecord -l 2>/dev/null | grep -c '^card') || echo 0)"; spk="$( (aplay -l 2>/dev/null | grep -c '^card') || echo 0)"
  if command -v pactl >/dev/null; then
    mics="$(pactl list short sources 2>/dev/null | grep -vc monitor)"; spk="$(pactl list short sinks 2>/dev/null | wc -l)"
  fi
  [ "${mics:-0}" -ge 1 ] && pass "錄音裝置 ${mics} 個" || warn "沒有錄音裝置：語音（第 3 階段）需要麥克風；按鍵模式（/cue）不需要"
  [ "${spk:-0}" -ge 1 ] && pass "播放裝置 ${spk} 個" || warn "沒有播放裝置：Jarvis 不會出聲；畫面照常"
  for pkg in python3-numpy python3-tk python3-venv python3-pip pulseaudio-utils alsa-utils icu-devtools espeak-ng curl unzip ffmpeg; do
    dpkg -s "$pkg" >/dev/null 2>&1 || missing+=("$pkg")
  done
  if [ ${#missing[@]} -eq 0 ]; then pass "需要的系統套件都有"
  else warn "缺少系統套件：${missing[*]}"
    hint "請「人」在終端機執行這一行（需要密碼；程式不會自己跑 sudo）："
    printf '       sudo apt install -y %s\n' "${missing[*]}"
  fi
  local p
  for p in "$PROJECT_A_ADMIN_PORT" "$PROJECT_A_CHAT_PORT" "$PROJECT_A_ARM_PORT" "$ARM_PORT"; do
    if (exec 3<>"/dev/tcp/127.0.0.1/$p") 2>/dev/null; then warn "埠 $p 已有程式在用（如果是 Jarvis 自己就沒關係）"; fi
  done
  if [ $hard = 0 ]; then mark stage0; pass "第 0 階段完成：可以做第 1 階段"; return 0; fi
  unmark stage0; fail "第 0 階段有必要項目沒過，第 1 階段無法進行"; return 1
}

# ================================================================================ stage 1
dev_env() { source "$REPO/scripts/dev_env.sh" >/dev/null 2>&1; }

build() {
  dev_env
  mkdir -p "$STATE"
  echo "建置中（約 1–3 分鐘）… 紀錄：$STATE/build.log"
  if (cd "$REPO" && source scripts/dev_env.sh >/dev/null 2>&1 && project_a_build) > "$STATE/build.log" 2>&1; then
    pass "建置完成：$PROJECT_A_WS"; return 0
  fi
  fail "建置失敗"; tail -15 "$STATE/build.log"; return 1
}

stack() { bash "$REPO/scripts/run_demo.sh" "$@"; }

pages_ok() {
  local ok=0 u code
  for u in "$CHAT/" "$CHAT/cue" "$CHAT/keys" "$CHAT/stage" "$ADMIN/" "$TWIN/"; do
    code="$(http_code "$u")"
    if [ "$code" = 200 ]; then pass "頁面 $u"; else fail "頁面 $u（HTTP $code）"; ok=1; fi
  done
  return $ok
}

replay() {
  echo "14 句離線重播（不用金鑰、不用網路；約 1–2 分鐘）…"
  if (cd "$REPO" && dev_env && python3 scripts/scenario_test.py scenarios/demo/offline_script.json) > "$STATE/replay.log" 2>&1; then
    pass "離線重播通過（$(grep -ao 'PASS[^\n]*' "$STATE/replay.log" | tail -1 | cut -c1-80)）"; return 0
  fi
  fail "離線重播沒通過，紀錄 $STATE/replay.log："; tail -12 "$STATE/replay.log"; return 1
}

stage1() {
  head1 "第 1 階段：建置 + 啟動 + 不用金鑰的離線重播"
  has stage0 || stage0 || return 1
  unmark tier1
  build || return 1
  echo "啟動控制室、資料庫、Jarvis、3D 手臂（文字模式）…"
  stack start || { fail "示範服務啟動失敗（見上面）"; return 1; }
  pages_ok || return 1
  replay || return 1
  stack reset >/dev/null 2>&1
  mark tier1
  pass "${B}第 1 級達成${N}：鍵盤 /cue 展示 + 3D 手臂（沒有語音、不用金鑰）"
  urls
}

urls() {
  echo "  按鍵展示（操作員）  http://localhost:$PROJECT_A_CHAT_PORT/cue   （O＝離線台詞，不用金鑰）"
  echo "  投影舞台畫面        http://localhost:$PROJECT_A_CHAT_PORT/stage"
  echo "  金鑰（不要投影）    http://localhost:$PROJECT_A_CHAT_PORT/keys"
  echo "  控制室              http://localhost:$PROJECT_A_ADMIN_PORT/"
  echo "  3D 手臂             http://localhost:$PROJECT_A_ARM_PORT/"
}

# ================================================================================ stage 2
key_count() {  # counts only; never prints a value
  python3 - "$PROJECT_A_ENV_FILE" "$1" <<'PY'
import sys
path, prefix = sys.argv[1], sys.argv[2]
n = 0
for line in open(path, encoding="utf-8-sig"):
    k, _, v = line.strip().partition("=")
    if k.strip().startswith(prefix) and v.strip() and not k.strip().endswith("LABELS"):
        n += len([x for x in v.replace(";", ",").split(",") if x.strip()]) if k.strip().endswith("KEYS") else 1
print(n)
PY
}

stage2() {
  head1 "第 2 階段：金鑰（由人貼上；程式只檢查有沒有）"
  local g d
  g="$(key_count GEMINI_API_KEY)"; d="$(key_count DISCORD_BOT_TOKEN)"
  if [ "${g:-0}" -ge 1 ]; then pass "Gemini 金鑰：已設定 $g 把（內容不顯示）"; mark keys
  else warn "還沒有 Gemini 金鑰：第 1 級（離線台詞）照常可用"; unmark keys
    hint "請「人」在這台電腦的瀏覽器開 http://localhost:$PROJECT_A_CHAT_PORT/keys → 貼上 → 按「驗證」"
    hint "金鑰不要貼到聊天、終端機、AI 助理或任何文件；貼完再跑一次 bash lab.sh stage2"; fi
  [ "${d:-0}" -ge 1 ] && pass "Discord：已設定（內容不顯示）" || warn "Discord 沒設定：遠端同意改用畫面上的模擬回覆（展示照樣可走）"
  return 0
}

# ================================================================================ stage 3 / 4 (voice team's script, called as-is)
VOICE="$REPO/scripts/voice_native.sh"
stage3() {
  head1 "第 3 階段：語音安裝（ASR、喚醒詞、離線語音）＋自動檢查"
  unmark tier2
  [ -f "$VOICE" ] || { warn "這個包裡沒有語音安裝程式：按鍵模式（第 1 級）照常"; return 0; }
  local gb rc; gb=$(( $(df -Pk "$HOME" | awk 'NR==2{print $4}') / 1024 / 1024 ))
  if command -v nvidia-smi >/dev/null && nvidia-smi >/dev/null 2>&1; then echo "有 GPU：下載約 4.7 GB、需要約 8 GB 硬碟（目前剩 ${gb} GB），約 10–20 分鐘"
  else echo "沒有 GPU（用 CPU）：下載約 2.6 GB、需要約 4 GB 硬碟（目前剩 ${gb} GB），約 6–12 分鐘"; fi
  echo "安裝中… 紀錄：$STATE/voice_install.log"
  (cd "$REPO" && bash scripts/voice_native.sh install) 2>&1 | tee "$STATE/voice_install.log"; rc=${PIPESTATUS[0]}
  if [ "$rc" = 2 ]; then warn "缺系統套件：請「人」執行上面那一行 sudo apt-get（程式不會自己跑 sudo），然後再跑 bash lab.sh stage3"; return 0; fi
  [ "$rc" = 0 ] || { fail "語音安裝沒完成（紀錄 $STATE/voice_install.log）；按鍵模式照常可用"; return 0; }
  pass "語音安裝完成"; mark voice_installed
  [ -f "$CONF/voice.env" ] && source "$CONF/voice.env"
  if (cd "$REPO" && dev_env && bash scripts/voice_native.sh check); then
    mark tier2; pass "${B}第 2 級達成${N}：可以用說的（/cue 按 V 切換語音／按鍵）"
    echo "重新啟動服務，讓 Jarvis 用上剛裝好的語音…"; stack restart >/dev/null 2>&1 && pass "服務已重啟" || warn "服務重啟失敗：bash lab.sh start"
    hint "要真的對麥克風說一次（建議）：人準備好說「Jarvis 你好」後執行 bash lab.sh voice-check"
  else warn "語音自動檢查沒全過（見上面）；按鍵模式照常可用"; fi
  return 0
}
voice_check() {
  head1 "語音真人檢查（會嗶一聲，請在麥克風前說「Jarvis 你好」；約 30 秒）"
  [ -f "$VOICE" ] || { warn "沒有語音程式"; return 0; }
  if (cd "$REPO" && dev_env && bash scripts/voice_native.sh check-live); then mark tier2; pass "${B}第 2 級達成${N}（真人說話也通過）"
  else warn "真人語音檢查沒全過（見上面）；按鍵模式照常可用"; fi
}
stage4() {
  head1 "第 4 階段：聲音認人"
  warn "聲紋在 Ubuntu 上不提供，用 /cue 按鍵選說話者"
  return 0
}

# ================================================================================ stage 5 (real arm)
arm_installed() { [ -f "$HOME/project_a_arm/start.sh" ] && [ -f "$HOME/project_a_arm/env.sh" ]; }
arm_install() {
  head1 "手臂節點安裝（只建置，不會動手臂）"
  local tmws; tmws="$(find_tm_ws)" || { fail "找不到 tm_msgs：設定 TM_DRIVER_WS=<TA 的驅動工作區> 再試"; return 1; }
  TM_DRIVER_WS="$tmws" bash "$ARMB/install.sh" && cp "$ARMB/start.sh" "$HOME/project_a_arm/start.sh" && pass "手臂節點已安裝：bash lab.sh arm <指令>"
}
arm() {
  arm_installed || { fail "手臂節點還沒安裝：先 bash lab.sh arm-install"; return 1; }
  bash "$HOME/project_a_arm/start.sh" "$@"
}
arm_health() { curl -s -m 2 -H "X-Arm-Token: $ARM_TOKEN" "http://127.0.0.1:$ARM_PORT/api/arm/v1/health" 2>/dev/null; }
use_real() { ARM_TOKEN="$ARM_TOKEN" bash "$REPO/scripts/arm_check.sh" use-real "http://127.0.0.1:$ARM_PORT"; }
use_twin() { bash "$REPO/scripts/arm_check.sh" use-twin; }

stage5() {
  head1 "第 5 階段：真實手臂（每個會動手臂的步驟都要人在教導器旁、手放急停）"
  cat <<EOF
以下指令由「人」決定什麼時候按 Enter；AI 助理只能在人當下說「好」之後才打字，而且不能跳過任何 Enter 確認。
完整說明：TM-LLM-Robot/docs/ARM_BRINGUP.md（同一份也在 arm_lab_bundle/docs/）。
  1  bash lab.sh arm-install            只建置（2 分）
  2  bash lab.sh arm discover           只讀：找手臂 IP、驅動怎麼開（2 分）
  3  bash lab.sh arm driver             另開視窗，一直開著；TMflow 先 Play 到 Listen 節點
  4  bash lab.sh arm check              只讀（1 分）
  5  bash lab.sh arm teach floor home A1 A4 B1 B4 Workbrench#1 Workbrench#2 Place_L Place_R   【會動，人控】20–30 分
  6  bash lab.sh arm goto A1 / goto A1 --touch                                               【會動】5 分
  7  bash lab.sh arm guided                                                                  【會動】5 分
  8  bash lab.sh arm verify  →  bash lab.sh arm fast
  9  bash lab.sh arm node               另開視窗，一直開著（閘道只聽本機 127.0.0.1:$ARM_PORT）
 10  bash lab.sh arm arm                【解鎖：之後 Jarvis 就能動手臂】
 11  bash lab.sh use-real               Jarvis 改用真實手臂（退回：bash lab.sh use-twin）
 相機（選用，off 完全可用之後、node 先關）：arm camera → arm gripper-test → arm vision-reference → arm vision-calib
   → arm vision-reference → arm vision-yaw A1 → arm vision-touch A1 → arm vision-look → arm vision-summary → arm perception verify
EOF
  if arm_installed; then pass "手臂節點已安裝"; else warn "手臂節點還沒安裝（步驟 1）"; fi
  if [ -n "$(arm_health)" ]; then pass "robot_node 在線（127.0.0.1:$ARM_PORT）"; else warn "robot_node 沒在跑（步驟 9）"; fi
}

# ================================================================================ doctor
doctor() {
  head1 "目前狀態"
  local tier=0 next="" running=0 g
  has stage0 && tier=0
  if [ "$(http_code "$CHAT/cue")" = 200 ]; then running=1; pass "示範服務在跑（$CHAT）"; else warn "示範服務沒在跑"; fi
  has tier1 && [ $running = 1 ] && tier=1
  g="$(key_count GEMINI_API_KEY)"
  [ "${g:-0}" -ge 1 ] && pass "Gemini 金鑰 $g 把（內容不顯示）" || warn "沒有 Gemini 金鑰（只能用離線台詞）"
  has tier2 && [ $tier -ge 1 ] && tier=2 && pass "語音檢查通過過（$(cat "$STATE/tier2.ok")）"
  has tier3 && [ $tier -ge 2 ] && tier=3 && pass "聲紋註冊完成（$(cat "$STATE/tier3.ok")）"
  if arm_installed; then pass "手臂節點已安裝"; else warn "手臂節點未安裝"; fi
  local h; h="$(arm_health)"
  if [ -n "$h" ]; then pass "robot_node 在線：$(echo "$h" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("mode=%s state=%s" % (d.get("mode"), d.get("state")))' 2>/dev/null)"
  else warn "robot_node 沒在跑（真實手臂未接）"; fi
  if   ! has stage0;               then next="bash lab.sh stage0"
  elif ! has tier1;                then next="bash lab.sh stage1"
  elif [ $running = 0 ];           then next="bash lab.sh start"
  elif [ "${g:-0}" -lt 1 ];        then next="（人）瀏覽器開 http://localhost:$PROJECT_A_CHAT_PORT/keys 貼金鑰，然後 bash lab.sh stage2"
  elif ! has tier2;                then next="bash lab.sh stage3（語音；下載 2.6–4.7 GB）"
  elif ! arm_installed;            then next="bash lab.sh arm-install，然後照 bash lab.sh stage5 的步驟（人在教導器旁）"
  else next="照 bash lab.sh stage5 的步驟接真實手臂（人在教導器旁）"; fi
  printf '\n%s目前是第 %s 級%s（1＝按鍵＋3D，2＝語音，3＝聲音認人）\n下一步：%s\n' "$B" "$tier" "$N" "$next"
}

auto() {
  stage0; stage1 || { fail "第 1 階段沒過，停下來"; doctor; return 1; }
  stage2; stage3; doctor
  echo
  echo "自動部分到此為止。金鑰由人貼、聲紋要人說話、手臂要人在教導器旁：接下來請人看上面「下一步」。"
}

verb="${1:-help}"; shift || true
case "$verb" in
  stage0|stage1|stage2|stage3|stage4|stage5|doctor|auto|replay|urls) "$verb" "$@" ;;
  voice-check) voice_check ;;
  build) build ;;
  start) stack start "$@" && urls ;;
  stop|status|logs|reset) stack "$verb" "$@" ;;
  arm-install) arm_install ;;
  arm) arm "$@" ;;
  use-real) use_real ;;
  use-twin) use_twin ;;
  *) sed -n 2,25p "$0" ;;
esac
