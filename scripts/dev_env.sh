#!/usr/bin/env bash
# Source this file inside WSL to get a ready Project A shell on any machine:
#   source scripts/dev_env.sh          (build on first use: scripts/dev_env.sh build)
# Build artifacts live in the Linux home so the Windows/OneDrive checkout stays clean.
_here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PROJECT_A_ROOT="$_here"
export PROJECT_A_WS="${PROJECT_A_WS:-$HOME/project_a_build}"
export PROJECT_A_DB="${PROJECT_A_DB:-$PROJECT_A_WS/data/workbench.sqlite3}"
export PROJECT_A_ENV_FILE="${PROJECT_A_ENV_FILE:-$(dirname "$_here")/.env}"
export PROJECT_A_CHAT_MODEL="${PROJECT_A_CHAT_MODEL:-gemini}"
# --- Jarvis voice (ASR / wake word / TTS) env; setup steps in docs/VOICE_ENV_SETUP.md ---
export PROJECT_A_ASR_PYTHON="${PROJECT_A_ASR_PYTHON:-$HOME/project_a_asr/bin/python}"
export PROJECT_A_ASR_MODEL="${PROJECT_A_ASR_MODEL:-Qwen/Qwen3-ASR-0.6B}"
export PROJECT_A_KWS_MODEL_DIR="${PROJECT_A_KWS_MODEL_DIR:-$HOME/.cache/project_a/kws/sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01}"
export PROJECT_A_VOICE_SOURCE="${PROJECT_A_VOICE_SOURCE:-RDPSource}"
# PROJECT_A_ASR_DEVICE left unset: worker picks cuda:0 when torch sees the GPU, else cpu.
# --- end Jarvis voice env ---
# lab-PC patch 2026-12-20: this machine has ROS 2 Jazzy only; Humble is still preferred when present.
if [ -f /opt/ros/humble/setup.bash ]; then source /opt/ros/humble/setup.bash; else source /opt/ros/jazzy/setup.bash; fi
project_a_build() {
  mkdir -p "$PROJECT_A_WS/data" && (cd "$PROJECT_A_WS" && colcon build --base-paths "$PROJECT_A_ROOT/src" \
    --symlink-install --packages-select workbench_interfaces project_a_arm_node project_a_llm "$@")
}
if [ "${1:-}" = "build" ]; then project_a_build; fi
if [ -f "$PROJECT_A_WS/install/setup.bash" ]; then source "$PROJECT_A_WS/install/setup.bash"; fi
