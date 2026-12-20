#!/bin/bash
# Jarvis voice on a native Ubuntu 22.04 lab PC (no Windows). Called by lab.sh; run from the repo root.
#   bash scripts/voice_native.sh install       # ASR venv + torch (CUDA if nvidia-smi works, else CPU) + models
#   bash scripts/voice_native.sh check         # stage 3: tools, models, online voice, beep loopback, ASR on a test clip
#   bash scripts/voice_native.sh check-live    # same, but a person says 「Jarvis 你好」 instead of the test clip
#   bash scripts/voice_native.sh enroll|enroll-check   # stage 4: voiceprints, not available on Linux (exit 3)
# No sudo: missing system packages are printed as one apt line (exit 2). Never prints keys.
# Downloads: GPU PC ~4.7 GB (~10-20 min), CPU-only PC ~2.6 GB (~6-12 min) at 50-100 Mbit/s.
# Writes ~/.config/jarvis_lab/voice.env (lab.sh sources it). No recordings or enrolments are stored.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1
VENV="${PROJECT_A_ASR_VENV:-$HOME/project_a_asr}"
ENV_DIR="$HOME/.config/jarvis_lab"
ENV_FILE="$ENV_DIR/voice.env"

need_apt() {
  local missing=()
  for pair in pactl:pulseaudio-utils parec:pulseaudio-utils paplay:pulseaudio-utils ffmpeg:ffmpeg uconv:icu-devtools; do
    command -v "${pair%%:*}" >/dev/null 2>&1 || missing+=("${pair#*:}")
  done
  python3 -c "import ensurepip, venv" 2>/dev/null || missing+=(python3-venv)
  python3 -m pip --version >/dev/null 2>&1 || missing+=(python3-pip)
  if [ ${#missing[@]} -gt 0 ]; then
    echo "[FAIL] 缺少系統套件，請先執行（需要管理員密碼）："
    echo "  sudo apt-get install -y $(printf '%s\n' "${missing[@]}" | sort -u | tr '\n' ' ')espeak-ng"
    return 2
  fi
  command -v espeak-ng >/dev/null 2>&1 || echo "[注意] 沒有 espeak-ng（離線備援的備援）：sudo apt-get install -y espeak-ng"
  return 0
}

write_env() {
  mkdir -p "$ENV_DIR"
  local threads=""
  if ! nvidia-smi >/dev/null 2>&1; then
    local cores
    cores=$(lscpu -p=core 2>/dev/null | grep -v '^#' | sort -u | wc -l)
    [ "${cores:-0}" -gt 8 ] && cores=8
    [ "${cores:-0}" -ge 1 ] && threads="export PROJECT_A_ASR_THREADS=$cores"
  fi
  cat >"$ENV_FILE" <<EOF
# Jarvis native-Linux voice (written by scripts/voice_native.sh; no secrets here)
export PROJECT_A_PLATFORM=native
export PROJECT_A_VOICE_SOURCE=@DEFAULT_SOURCE@
export PROJECT_A_ASR_PYTHON="$VENV/bin/python"
$threads
EOF
  echo "已寫入 $ENV_FILE"
}

case "${1:-}" in
  install)
    need_apt || exit 2
    echo "[1/4] 線上語音 edge-tts（系統 python3）"
    # lab-PC patch 2026-12-20: Ubuntu 24.04 marks the system python as externally managed (PEP 668); still --user only.
    PEP668=(); ls /usr/lib/python3*/EXTERNALLY-MANAGED >/dev/null 2>&1 && PEP668=(--break-system-packages)
    python3 -m pip install --user --quiet "${PEP668[@]}" "edge-tts==7.4.2" || exit 1
    echo "[2/4] 語音辨識環境 $VENV"
    [ -x "$VENV/bin/python" ] || python3 -m venv "$VENV" || exit 1
    "$VENV/bin/pip" install --quiet --upgrade pip || exit 1
    TORCH="${JARVIS_TORCH:-auto}"
    if [ "$TORCH" = auto ]; then nvidia-smi >/dev/null 2>&1 && TORCH=cu126 || TORCH=cpu; fi
    echo "    torch 版本：$TORCH（GPU 約 2.5 GB、CPU 約 0.2 GB）"
    "$VENV/bin/pip" install --quiet torch==2.7.1 torchaudio==2.7.1 --index-url "https://download.pytorch.org/whl/$TORCH" || exit 1
    "$VENV/bin/pip" install --quiet -r scripts/requirements-voice-asr.txt || exit 1
    echo "[3/4] 辨識模型 Qwen3-ASR-0.6B（1.8 GB）"
    "$VENV/bin/python" -c "from huggingface_hub import snapshot_download; snapshot_download('Qwen/Qwen3-ASR-0.6B')" || exit 1
    echo "[4/4] 喚醒詞、VAD、離線語音 Kokoro（約 0.4 GB）"
    PROJECT_A_ASR_PYTHON="$VENV/bin/python" python3 scripts/setup_jarvis_voice.py || exit 1
    write_env
    echo "安裝完成。下一步：bash scripts/voice_native.sh check"
    ;;
  check|check-live)
    need_apt || exit 2
    [ -f "$ENV_FILE" ] || write_env
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    if [ "$1" = check ]; then python3 scripts/voice_selfcheck.py --auto; else python3 scripts/voice_selfcheck.py; fi
    ;;
  enroll|enroll-check)
    echo "[未支援] 聲紋辨識目前只能在 Windows 上執行（voice-detect 以 Windows 裝置 ID 配對麥克風）。"
    echo "        實驗室電腦請用 /cue 按鍵選說話者。"
    exit 3
    ;;
  *)
    sed -n '2,9p' "$0"; exit 64
    ;;
esac
