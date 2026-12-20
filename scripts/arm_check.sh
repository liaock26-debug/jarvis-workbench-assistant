#!/usr/bin/env bash
# Real TM5 arm: bring-up check, robot-side processes, and the twin <-> real switch.  See docs/ARM_BRINGUP.md.
#
#   scripts/arm_check.sh check   [config]          # read-only: config, network, TM driver, feedback
#   scripts/arm_check.sh guided  [config]          # step-by-step motion test, Enter before every step
#   scripts/arm_check.sh teach   [config]          # record slot poses: jog the arm there, type the name, Enter
#   scripts/arm_check.sh driver  <robot_ip>        # start the Techman tm_driver (needs TM_DRIVER_WS)
#   scripts/arm_check.sh fake-driver [config]      # FAKE tm_driver for rehearsal (no robot)
#   scripts/arm_check.sh start-node [config] [port]# robot_node with the real TM5 driver, LAN API on :8769
#   scripts/arm_check.sh arm | disarm              # operator unlock / lock of the running robot_node
#   scripts/arm_check.sh use-real [url]            # chat stack -> real arm   (default http://127.0.0.1:8769)
#   scripts/arm_check.sh use-twin                  # chat stack -> 3D twin again
#   scripts/arm_check.sh status [url]
#
# Env: ARM_DOMAIN (ROS domain of TM driver + robot_node, default 20 like the classroom setup),
#      ARM_LOCALHOST_ONLY (default 1 = driver and robot_node on this machine), TM_DRIVER_WS (tm2_ros2
#      workspace, default ~/tm2_driver_ws), PROJECT_A_ADMIN_PORT (control room, default 8765),
#      TM5_CONFIG (default config/tm5_site.json).
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck disable=SC1091
source "$ROOT/scripts/dev_env.sh" >/dev/null 2>&1
TM_DRIVER_WS="${TM_DRIVER_WS:-$HOME/tm2_driver_ws}"
[ -f "$TM_DRIVER_WS/install/setup.bash" ] && source "$TM_DRIVER_WS/install/setup.bash"
[ -n "${ARM_EXTRA_OVERLAY:-}" ] && [ -f "$ARM_EXTRA_OVERLAY" ] && source "$ARM_EXTRA_OVERLAY"
CONFIG_DEFAULT="${TM5_CONFIG:-$ROOT/config/tm5_site.json}"
ADMIN="http://127.0.0.1:${PROJECT_A_ADMIN_PORT:-8765}"
# A non-empty token is REQUIRED: the control room starts lan_client with "-p auth_token:=<token>" and an
# empty value makes ROS refuse to start it.  Same default on both sides; override with ARM_TOKEN.
ARM_TOKEN="${ARM_TOKEN:-arm-jarvis-demo}"
verb="${1:-check}"; shift || true

robot_env() {
  export ROS_DOMAIN_ID="${ARM_DOMAIN:-20}" ROS_LOCALHOST_ONLY="${ARM_LOCALHOST_ONLY:-1}"
}
need_config() {
  CFG="${1:-$CONFIG_DEFAULT}"
  if [ ! -f "$CFG" ]; then
    echo "找不到設定檔 $CFG"
    echo "先複製範本再填數字： cp $ROOT/src/project_a_arm_node/config/tm5_site.example.json $ROOT/config/tm5_site.json"
    exit 2
  fi
}
admin_post() {  # $1 = JSON body
  curl -s -m 30 -X POST -H 'Content-Type: application/json' -H 'X-Workbench: 1' -d "$1" "$ADMIN/api/arm-bridge"
}
show() { python3 -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps(d, ensure_ascii=False)[:400])' 2>/dev/null || cat; }

case "$verb" in
  teach)
    CFG="${1:-$CONFIG_DEFAULT}"
    robot_env
    exec ros2 run project_a_arm_node arm_check teach --config "$CFG" ;;
  check|guided)
    need_config "${1:-}"; [ $# -gt 0 ] && shift
    robot_env
    exec ros2 run project_a_arm_node arm_check "$verb" --config "$CFG" "$@" ;;
  arm|disarm)
    robot_env
    exec ros2 run project_a_arm_node arm_check "$verb" ;;
  driver)
    [ -n "${1:-}" ] || { echo "用法: scripts/arm_check.sh driver <robot_ip>"; exit 2; }
    robot_env
    ros2 pkg prefix tm_driver >/dev/null 2>&1 || { echo "找不到 tm_driver：先建置 tm2_ros2 並設 TM_DRIVER_WS"; exit 2; }
    exec ros2 run tm_driver tm_driver "robot_ip:=$1" ;;
  fake-driver)
    need_config "${1:-}"
    robot_env
    echo "*** FAKE tm_driver（沒有接真的手臂）***"
    exec ros2 run project_a_arm_node fake_tm_driver --ros-args -p "config:=$CFG" -p speed_scale:="${FAKE_SPEED:-3.0}" ;;
  start-node)
    need_config "${1:-}"
    port="${2:-8769}"
    robot_env
    extra=()
    [ "${TM5_ALLOW_UNVERIFIED:-0}" = 1 ] && extra=(-p tm5_allow_unverified:=true)
    [ "${TM5_ALLOW_PHOTO:-0}" = 1 ] && extra+=(-p allow_photo:=true)
    echo "robot_node（實機 TM5）LAN API :$port   — 啟動後手臂是鎖定的，要 scripts/arm_check.sh arm 才會動"
    exec ros2 run project_a_arm_node robot_node --ros-args -p driver_class:=tm5 -p "driver_config:=$CFG" \
      -p lan_host:=0.0.0.0 -p "lan_port:=$port" -p "auth_token:=$ARM_TOKEN" "${extra[@]}" ;;
  use-real)
    url="${1:-http://127.0.0.1:8769}"
    echo "[1/4] 關閉目前的手臂串聯"; admin_post '{"action":"set_linkage","enabled":false}' | show
    echo "[2/4] 測試實機節點 $url"
    admin_post "{\"action\":\"probe\",\"backend\":\"lan\",\"remote_url\":\"$url\",\"auth_token\":\"$ARM_TOKEN\"}" | show
    echo "[3/4] 把主控台庫存發布到實機節點"; admin_post '{"action":"push_inventory"}' | show
    echo "[4/4] 開啟串聯（Jarvis 改用實機）"; admin_post '{"action":"set_linkage","enabled":true}' | show
    echo "完成。若上面有 error，照 docs/ARM_BRINGUP.md 第 6 節處理；退回模擬：scripts/arm_check.sh use-twin" ;;
  use-twin)
    echo "[1/3] 關閉目前的手臂串聯"; admin_post '{"action":"set_linkage","enabled":false}' | show
    echo "[2/3] 改選 3D 模擬手臂"; admin_post '{"action":"probe","backend":"sim_3d"}' | show
    echo "[3/3] 開啟串聯"; admin_post '{"action":"set_linkage","enabled":true}' | show
    echo "完成：Jarvis 改回 3D 模擬手臂（實機若還在動，請按實體急停）" ;;
  status)
    url="${1:-http://127.0.0.1:8769}"
    echo "--- 實機節點 $url"; curl -s -m 3 -H "X-Arm-Token: $ARM_TOKEN" "$url/api/arm/v1/health" | show || echo "連不上"
    echo "--- 控制室串聯"; curl -s -m 3 "$ADMIN/api/arm-bridge" | show || echo "控制室連不上" ;;
  *) sed -n 2,13p "$0"; exit 2 ;;
esac
