# Jarvis 語音環境安裝（ASR／喚醒詞／TTS）

在另一台 Windows 11 + WSL2 `Ubuntu-22.04` 電腦重現 2026-12-18 的設定。以下指令都在 WSL 內執行，`$REPO` 指本 repo 在 `/mnt/c/...` 的路徑。

## 1. 系統套件（root）

```bash
sudo apt-get update
sudo apt-get install -y python3-venv python3-dev pulseaudio-utils icu-devtools ffmpeg python3-pytest
```

`parec`／`paplay` 收放音，`uconv` 簡轉繁，`ffmpeg` 正規化 TTS 音量。

## 2. ASR 虛擬環境（`~/project_a_asr`）

```bash
python3 -m venv ~/project_a_asr
~/project_a_asr/bin/pip install -U pip wheel
~/project_a_asr/bin/pip install torch==2.7.1 torchaudio==2.7.1 --index-url https://download.pytorch.org/whl/cu126
~/project_a_asr/bin/pip install qwen-asr==0.0.6 sherpa-onnx==2.0.1 sentencepiece==0.2.3 numpy scipy soundfile
```

Torch 下載約 3 GB。GPU 驅動需支援 CUDA 12.6 以上（本機 566.07）。確認 GPU：

```bash
~/project_a_asr/bin/python -c "import torch; print(torch.cuda.is_available(), torch.cuda.get_device_name(0))"
```

## 3. 喚醒詞、VAD、Kokoro 模型與 ASR 模型

```bash
PROJECT_A_ASR_PYTHON=~/project_a_asr/bin/python python3 $REPO/scripts/setup_jarvis_voice.py
~/project_a_asr/bin/python -c "from huggingface_hub import snapshot_download; snapshot_download('Qwen/Qwen3-ASR-0.6B')"
```

模型位置：`~/.cache/project_a/{kws,vad,tts}`、`~/.cache/huggingface/hub`。若出現 `Temporary failure in name resolution`，是 WSL DNS 偶發失敗，直接重跑（已下載的會略過）。

## 4. 環境變數

`scripts/dev_env.sh` 已加入標示區塊，`source scripts/dev_env.sh` 會設定 `PROJECT_A_ASR_PYTHON`、`PROJECT_A_ASR_MODEL`、`PROJECT_A_KWS_MODEL_DIR`、`PROJECT_A_VOICE_SOURCE=RDPSource`。`PROJECT_A_ASR_DEVICE` 不設時自動選 `cuda:0`。展示當天若網路不穩，可另外 `export HF_HUB_OFFLINE=1` 只用本機快取。

## 5. 驗證

```bash
pactl list sources short          # 應看到 RDPSource（Windows 預設麥克風）
timeout 2 parec --raw --format=s16le --channels=1 --rate=16000 --device RDPSource > /tmp/mic.raw
powershell.exe -NoProfile -Command 'echo ok'   # WSL→Windows 互通，TTS 需要
cd $REPO && source scripts/dev_env.sh
timeout 120 python3 -m pytest src/project_a_llm/test/test_jarvis_tts.py src/project_a_llm/test/test_chat_voice.py src/project_a_llm/test/test_voice_capture.py -q -p no:cacheprovider
```

若 `powershell.exe` 出現 `Exec format error`，以 root 執行（僅本次開機有效）：

```bash
echo ':WSLInterop:M::MZ::/init:PF' > /proc/sys/fs/binfmt_misc/register
```

## 6. 實測（RTX 4060 Laptop）

- Windows TTS（Microsoft Zhiwei，常駐 worker）：暖機 0.81 秒，之後每句 0.09–0.18 秒（含 ffmpeg 正規化）；`paplay` 經 RDPSink 播放成功。
- RDPSource 收音 2 秒成功（環境噪音 RMS 約 0.0003）。
- 測試：42 passed、1 skipped（Kokoro 模型下載後該項不再跳過）。
- Qwen3-ASR 載入時間與辨識準確度：尚未量測（待補）。
