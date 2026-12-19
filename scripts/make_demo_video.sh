#!/bin/bash
# WSL side of scripts/make_demo_video.mjs (called by it; you normally do not run this by hand).
#
#   bash scripts/make_demo_video.sh replay <run-dir-name> <scenario.json>   # timeline JSON lines
#   bash scripts/make_demo_video.sh tts <jobs.json>                          # Jarvis voice WAVs
#   bash scripts/make_demo_video.sh vision-stack start|stop                  # isolated stack, fake vision
#   bash scripts/make_demo_video.sh plain-stack                              # isolated stack, plain
#
# <run-dir-name> is the stack's run directory under $PROJECT_A_WS (run_iso = the isolated
# rehearsal stack on ports 8775/8777/8778, ROS domain 89).  The vision-stack/plain-stack helpers
# (re)start ONLY that isolated stack, with the mock notifier and no Discord token; they never touch
# the live stack (8765/8767/8768).
cd "$(dirname "$0")/.." || exit 1
source scripts/dev_env.sh >/dev/null 2>&1

iso_env() {
  export PROJECT_A_RUN_DIR="$PROJECT_A_WS/run_iso" PROJECT_A_ADMIN_PORT=8775 PROJECT_A_CHAT_PORT=8777
  export PROJECT_A_ARM_PORT=8778 PROJECT_A_CHAT_DOMAIN=89 CHAT_PORT=8777
  export XDG_STATE_HOME="$PROJECT_A_RUN_DIR/state" DISCORD_BOT_TOKEN=" " DISCORD_CHANNEL_ID=" "
  # Settings saved from the isolated stack go to its private copy of .env, never the real one.
  mkdir -p "$PROJECT_A_RUN_DIR"; [ -f "$PROJECT_A_RUN_DIR/.env" ] || cp "$PROJECT_A_ENV_FILE" "$PROJECT_A_RUN_DIR/.env"
  export PROJECT_A_ENV_FILE="$PROJECT_A_RUN_DIR/.env"
}

case "$1" in
  replay)
    export PROJECT_A_RUN_DIR="$PROJECT_A_WS/${2:-run_iso}"
    exec python3 -u scripts/make_demo_video_replay.py "$3" ;;
  tts)
    exec python3 -u scripts/make_demo_video_tts.py "$2" ;;
  vision-stack)
    iso_env
    # Desk-scan fixtures: the scenario's first step copies picture/detections/calibration here.
    mkdir -p /tmp/jarvis_video_vision
    export PROJECT_A_SIM_CAMERA_IMAGE=/tmp/jarvis_video_vision/camera.png
    export PROJECT_A_VISION_FAKE=/tmp/jarvis_video_vision/detect.json
    export PROJECT_A_VISION_CALIBRATION=/tmp/jarvis_video_vision/calibration.json
    bash scripts/run_demo.sh restart 2>&1 | tail -3 ;;
  plain-stack)
    iso_env
    bash scripts/run_demo.sh restart 2>&1 | tail -3 ;;
  *) echo "usage: $0 replay|tts|vision-stack|plain-stack ..."; exit 2 ;;
esac
