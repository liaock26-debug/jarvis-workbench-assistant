#!/usr/bin/env bash
# Jarvis arm on the LAB PC.  Run without arguments for help.  Order on demo day:
#   0 discover   1 driver   2 check   3 teach ...   4 goto A1   5 guided   6 verify   7 node   8 arm
# Optional camera (after 5): camera, gripper-test, vision-reference, vision-calib, vision-reference,
#   vision-yaw, vision-touch, vision-summary, perception off|verify|areas
# (no "set -u": the ROS setup scripts reference unset variables)
SITE_DIR="$HOME/project_a_arm"
[ -f "$SITE_DIR/env.sh" ] || { echo "先執行 install.sh"; exit 1; }
# shellcheck disable=SC1091
source "$SITE_DIR/env.sh"
CFG="${TM5_CONFIG:-$SITE_DIR/tm5_site.json}"
TOKEN="${ARM_TOKEN:-arm-jarvis-demo}"
PORT="${ARM_PORT:-8769}"
HOST="${ARM_HOST:-0.0.0.0}"   # all-in-one mode sets 127.0.0.1 (chat stack on this PC)
SHOWTOK="$TOKEN"; [ "${ARM_HIDE_TOKEN:-0}" = 1 ] && SHOWTOK="（已隱藏，見 ~/.config/jarvis_lab/arm_token）"
[ "${ROS_DISTRO:-}" = "humble" ] || echo "注意：ROS_DISTRO=${ROS_DISTRO:-?}（只在 humble 驗證過）"
verb="${1:-help}"
if [ "$verb" != "discover" ] && [ "$verb" != "help" ]; then
  python3 -c "import tm_msgs" 2>/dev/null || { echo "找不到 tm_msgs：重新執行 install.sh（TM_DRIVER_WS=<TA 驅動工作區>）；或先跑 start.sh discover"; exit 1; }
fi
echo "ROS_DOMAIN_ID=${ROS_DOMAIN_ID:-0（預設）}  設定檔 $CFG"
cfg_get() { python3 -c "import json,sys; print(json.load(open('$CFG'))$1)"; }
shift || true
case "$verb" in
  discover) # READ-ONLY: where is the robot, how was the driver started, is it up, what to do next
    exec ros2 run project_a_arm_node arm_check discover --config "$CFG" ;;
  set-ip)
    [ -n "${1:-}" ] || { echo "用法：start.sh set-ip 192.168.50.108"; exit 2; }
    python3 -c "import json,sys; p='$CFG'; d=json.load(open(p)); d['robot_ip']=sys.argv[1]; json.dump(d,open(p,'w'),indent=1,ensure_ascii=False); print('robot_ip =', sys.argv[1])" "$1" ;;
  driver)   # Techman driver (same as hw3): needs the robot IP
    IP="${1:-$(cfg_get "['robot_ip']")}"
    echo "啟動 tm_driver → $IP（TMflow 要先按 Play，停在 Listen 節點）"
    exec ros2 run tm_driver tm_driver "robot_ip:=$IP" ;;
  camera)   # TA camera node: TMflow Vision_DoJob(job1) -> /techman_image (only for the photo act)
    if ros2 pkg list 2>/dev/null | grep -qx tm_image; then exec ros2 run tm_image image_talker; fi
    if ros2 pkg list 2>/dev/null | grep -qx tm_get_status; then exec ros2 run tm_get_status image_talker; fi
    echo "找不到相機節點套件；請用作業三 TA 給的指令啟動相機節點"; exit 1 ;;
  check)    exec ros2 run project_a_arm_node arm_check check --config "$CFG" "$@" ;;
  teach)    exec ros2 run project_a_arm_node arm_teach --config "$CFG" "$@" ;;
  list)     exec ros2 run project_a_arm_node arm_teach --config "$CFG" --list ;;
  goto)     exec ros2 run project_a_arm_node arm_check goto "$@" --config "$CFG" ;;
  guided)   exec ros2 run project_a_arm_node arm_check guided --config "$CFG" "$@" ;;
  slow|fast)
    python3 - "$CFG" "$verb" <<'PY'
import json, sys
path, mode = sys.argv[1], sys.argv[2]
d = json.load(open(path, encoding="utf-8"))
d.setdefault("motion", {})["first_run"] = (mode == "slow")
json.dump(d, open(path, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
print("已切到", "首跑慢速（PTP 5%）" if mode == "slow" else "展示速度（PTP 10%）", "；重啟 node 生效")
PY
    ;;
  verify)
    read -r -p "點位都用 goto / guided 確認過了嗎？輸入 yes 把 operator_verified 設成 true > " a
    [ "$a" = "yes" ] || exit 1
    python3 -c "import json; p='$CFG'; d=json.load(open(p)); d['operator_verified']=True; json.dump(d,open(p,'w'),indent=1,ensure_ascii=False); print('operator_verified = true')" ;;
  node)     # robot_node with the real TM5 driver; LAN API for the demo laptop
    PHOTO="$(cfg_get ".get('photo',{}).get('enabled',False)")"
    echo "robot_node：LAN API $HOST:$PORT（token=$SHOWTOK），拍照=$PHOTO"
    [ "$HOST" = 0.0.0.0 ] && echo "筆電測試：curl -H 'X-Arm-Token: $SHOWTOK' http://$(hostname -I | awk '{print $1}'):$PORT/api/arm/v1/health"
    EXTRA=()
    [ "${ALLOW_UNVERIFIED:-0}" = "1" ] && EXTRA+=(-p tm5_allow_unverified:=true)
    LEVEL="$(cfg_get ".get('perception',{}).get('level','off')")"
    echo "視覺等級 perception=$LEVEL（start.sh perception off|verify|areas 可隨時切換）"
    exec ros2 run project_a_arm_node robot_node --ros-args -p driver_class:=tm5 -p "driver_config:=$CFG" \
      -p "lan_host:=$HOST" -p "lan_port:=$PORT" -p "auth_token:=$TOKEN" -p allow_look:=true \
      -p "allow_photo:=$( [ "$PHOTO" = "True" ] && echo true || echo false )" "${EXTRA[@]}" ;;
  arm|disarm) exec ros2 run project_a_arm_node arm_check "$verb" ;;
  gripper-test)     exec ros2 run project_a_arm_node arm_vision gripper --config "$CFG" ;;
  vision-reference) exec ros2 run project_a_arm_node arm_vision reference "$@" --config "$CFG" ;;
  vision-calib)     exec ros2 run project_a_arm_node arm_vision calib "$@" --config "$CFG" ;;
  vision-yaw)       exec ros2 run project_a_arm_node arm_vision yaw "$@" --config "$CFG" ;;
  vision-touch)     exec ros2 run project_a_arm_node arm_vision touch "$@" --config "$CFG" ;;
  vision-look)      exec ros2 run project_a_arm_node arm_vision look "$@" --config "$CFG" ;;
  vision-summary)   exec ros2 run project_a_arm_node arm_vision summary --config "$CFG" ;;
  perception)       exec ros2 run project_a_arm_node arm_vision level "$@" --config "$CFG" ;;
  status)   curl -s -H "X-Arm-Token: $TOKEN" "http://127.0.0.1:$PORT/api/arm/v1/health"; echo ;;
  fake)     # rehearsal without the robot: fake tm_driver (DO NOT run while the real driver runs)
    exec ros2 run project_a_arm_node fake_tm_driver --ros-args -p "config:=$CFG" ;;
  *)
    cat <<HELP
用法：bash ~/project_a_arm/start.sh <指令>
  discover       先跑這個：找手臂 IP、以前怎麼啟動驅動、驅動狀態，告訴你下一步（只讀，不會動）
  set-ip IP      把手臂 IP 存進設定檔
  driver [IP]    啟動 TM 驅動（另開視窗，一直開著）
  camera         啟動 TA 相機節點（只有拍照才需要）
  check          唯讀檢查：網路、驅動、回饋、設定檔
  teach A1 A4 …  教點位（手臂移到位置後按 Enter）；teach 不加名稱 = 互動模式
  list           哪些點已教 / 內插 / 未教
  goto A1 [--touch]  慢慢移到點位上方檢查（--touch 下到夾取高度）
  guided         逐步動作測試（每步按 Enter）
  slow | fast    首跑慢速 PTP 5% / 展示速度 PTP 10%
  verify         確認點位後把 operator_verified 設成 true
  node           啟動手臂節點（給筆電連，port $PORT）
  arm | disarm   解鎖 / 鎖定手臂（node 啟動後）
  status         node 狀態
 相機（選用，教點與 guided 都過了才做；每步都會先問）：
  camera                 先開 TA 相機節點（另開視窗）
  gripper-test           2 分鐘：夾爪有沒有「夾到東西」的訊號（張開／空夾／夾筆）
  vision-reference       拍空桌參考照（物品都拿開）
  vision-calib           放 5 個硬幣 → 拍照 → 夾爪尖端逐一輕碰 → 自動校正
  vision-reference       校正後拿走硬幣，再拍一次參考照
  vision-yaw [A1]        筆擺成夾得起來的方向 → 算轉角偏移
  vision-touch [A1]      物品故意放歪 → 手臂停在它正上方給你看（不夾）
  vision-look [ALL]      列出每個區域看到什麼
  vision-summary         還缺什麼、建議用哪個等級
  perception off|verify|areas   切換視覺等級（node 開著也會立刻生效）
HELP
    ;;
esac
