#!/usr/bin/env bash
# Install the Jarvis arm node on the LAB PC (Ubuntu 22.04 + ROS 2 Humble expected).
# No internet, no sudo: copies the package into its own colcon workspace and builds it there.
#   bash install.sh                 (env: TM_DRIVER_WS = workspace where TA's tm_driver/tm_msgs were built)
# (no "set -u": the ROS setup scripts reference unset variables)
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WS="${ARM_WS:-$HOME/project_a_arm_ws}"
SITE_DIR="$HOME/project_a_arm"
red() { printf '\033[31m%s\033[0m\n' "$*"; }
grn() { printf '\033[32m%s\033[0m\n' "$*"; }
ylw() { printf '\033[33m%s\033[0m\n' "$*"; }

echo "== 1/5 系統"
OS="$(lsb_release -ds 2>/dev/null || grep PRETTY_NAME /etc/os-release | cut -d= -f2)"
echo "   OS: $OS   Python: $(python3 --version 2>&1)"
case "$OS" in *22.04*) grn "   Ubuntu 22.04 OK";; *) ylw "   不是 Ubuntu 22.04：只在 22.04 + Humble 上測過（模擬），其他版本未驗證";; esac

echo "== 2/5 ROS 2"
if [ -z "${ROS_DISTRO:-}" ]; then
  for d in humble iron jazzy foxy; do
    if [ -f "/opt/ros/$d/setup.bash" ]; then source "/opt/ros/$d/setup.bash"; break; fi
  done
fi
if [ -z "${ROS_DISTRO:-}" ]; then red "   找不到 ROS 2（/opt/ros/*/setup.bash）。這台電腦不能跑手臂節點。"; exit 1; fi
if [ "$ROS_DISTRO" = "humble" ]; then grn "   ROS 2 humble OK"; else ylw "   ROS 2 $ROS_DISTRO：程式只用 rclpy/std_msgs/sensor_msgs，應該能跑，但只在 humble 驗證過"; fi
command -v colcon >/dev/null || { red "   找不到 colcon（作業三是用 colcon build 的，請確認是同一台電腦/同一個使用者）"; exit 1; }

echo "== 3/5 Techman 驅動訊息 tm_msgs"
CANDIDATES=("${TM_DRIVER_WS:-}" "$HOME/colcon_ws" "$HOME/tm2_ros2_ws" "$HOME/tm_ws" "$HOME/tm2_ws" "$HOME/tm_driver_ws")
for d in "$HOME"/*_ws; do CANDIDATES+=("$d"); done
TM_WS=""
for d in "${CANDIDATES[@]}"; do
  [ -n "$d" ] && [ -f "$d/install/setup.bash" ] && [ -d "$d/install/tm_msgs" ] && { TM_WS="$d"; break; }
done
if [ -n "$TM_WS" ]; then source "$TM_WS/install/setup.bash"; grn "   用 $TM_WS 的 tm_msgs"; fi
if ! python3 -c "from tm_msgs.srv import SendScript, SetIO; from tm_msgs.msg import FeedbackState" 2>/dev/null; then
  red "   找不到 tm_msgs（SendScript / SetIO / FeedbackState）。"
  red "   請找到 TA 的 tm_driver 工作區，執行：TM_DRIVER_WS=<那個資料夾> bash install.sh"
  red "   （作業三程式裡寫的是 /home/robot/colcon_ws）"
  exit 1
fi
grn "   tm_msgs OK"
# camera (perception) needs numpy only; Pillow / OpenCV are optional and never required
if python3 -c "import numpy" 2>/dev/null; then
  grn "   numpy $(python3 -c 'import numpy; print(numpy.__version__)') OK（相機視覺可用）"
else
  ylw "   沒有 numpy：手臂照樣能用（perception off），但相機視覺不能開。要開請：sudo apt install python3-numpy"
fi
for m in PIL cv2; do python3 -c "import $m" 2>/dev/null && grn "   選用 $m 有（不需要）" || true; done

echo "== 4/5 建置到 $WS"
mkdir -p "$WS/src"
rm -rf "$WS/src/project_a_arm_node"
cp -r "$HERE/src/project_a_arm_node" "$WS/src/"
( cd "$WS" && colcon build --packages-select project_a_arm_node 2>&1 | tail -3 )
[ -f "$WS/install/project_a_arm_node/share/project_a_arm_node/package.xml" ] || { red "   建置失敗（看上面訊息）"; exit 1; }
grn "   建置完成"

echo "== 5/5 設定檔"
mkdir -p "$SITE_DIR"
if [ -f "$SITE_DIR/tm5_site.json" ]; then
  ylw "   保留既有 $SITE_DIR/tm5_site.json（教過的點位不會被蓋掉）"
else
  cp "$HERE/src/project_a_arm_node/config/tm5_site.lab.json" "$SITE_DIR/tm5_site.json"
  grn "   新建 $SITE_DIR/tm5_site.json（只有 home，其他點位明天現場教）"
fi
cat > "$SITE_DIR/env.sh" <<ENV
# written by install.sh $(date)
source /opt/ros/$ROS_DISTRO/setup.bash
${TM_WS:+source $TM_WS/install/setup.bash}
source $WS/install/setup.bash
export TM5_CONFIG=$SITE_DIR/tm5_site.json
ENV
cp "$HERE/start.sh" "$SITE_DIR/start.sh"; chmod +x "$SITE_DIR/start.sh"
grn "安裝完成。之後都用：bash ~/project_a_arm/start.sh <指令>（直接執行 start.sh 看說明）"
