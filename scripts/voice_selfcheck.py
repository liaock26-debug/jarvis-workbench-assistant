#!/usr/bin/env python3
"""Jarvis 語音自我檢查（約 60 秒，只讀，不改設定）：麥克風、喇叭、辨識模型、喚醒詞、線上與離線語音。

用法（在專案根目錄）：
    python3 scripts/voice_selfcheck.py              # 完整檢查：喇叭會「嗶」一聲，請在提示時說「Jarvis 你好」
    python3 scripts/voice_selfcheck.py --quick      # 不錄音、不出聲，只檢查程式與模型
    python3 scripts/voice_selfcheck.py --sink X --source Y   # 指定喇叭／麥克風（pactl list short sinks / sources）

每一項印出 PASS / FAIL / 注意，最後一行是總結。只有線上語音測試會把固定句「語音測試」送到微軟語音服務。
"""
import argparse
import array
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import wave

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "src/project_a_llm/project_a_llm"
RATE = 16000
AUTO_CLIP = ROOT / "src/project_a_llm/test/data/tail_phrases/clean_L01.wav"  # synthetic 「Jarvis，我的筆在哪裡」
results = []


def report(ok, name, detail=""):
    """ok: True = PASS, False = FAIL, None = 注意 (works, but check it)."""
    tag = {True: "PASS", False: "FAIL", None: "注意"}[ok]
    results.append(ok)
    print(f"[{tag}] {name}" + (f"：{detail}" if detail else ""), flush=True)


def native_linux():
    forced = os.getenv("PROJECT_A_PLATFORM", "").strip().lower()
    if forced in ("native", "linux"):
        return True
    if forced == "wsl":
        return False
    return shutil.which("powershell.exe") is None


def run(cmd, timeout=10, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False, **kw)


def pactl_info():
    out = run(["pactl", "info"]).stdout
    info = {}
    for line in out.splitlines():
        key, _, value = line.partition(":")
        info[key.strip()] = value.strip()
    return info


def tone_wav(path, freq=1000.0, seconds=0.6, level=0.35):
    n = int(RATE * seconds)
    samples = array.array("h", (int(32767 * level * math.sin(2 * math.pi * freq * i / RATE)
                                    * min(1.0, i / 400, (n - i) / 400)) for i in range(n)))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(samples.tobytes())


def record(source, seconds):
    cmd = ["parec", "--raw", "--latency-msec=100", "--format=s16le", "--channels=1", f"--rate={RATE}"]
    if source:
        cmd += ["--device", source]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    want, data, end = int(RATE * 2 * seconds), b"", time.monotonic() + seconds + 3
    os.set_blocking(proc.stdout.fileno(), False)
    while len(data) < want and time.monotonic() < end and proc.poll() is None:
        try:
            piece = proc.stdout.read(want - len(data))
        except BlockingIOError:
            piece = None
        if piece:
            data += piece
        else:
            time.sleep(0.02)
    proc.terminate()
    try:
        err = proc.communicate(timeout=2)[1].decode("utf-8", "replace").strip()
    except subprocess.TimeoutExpired:
        proc.kill()
        err = ""
    return array.array("h", data[: len(data) // 2 * 2]), err


def goertzel(samples, freq):
    """Relative power of ``freq`` in ``samples`` (0..1), robust to overall level."""
    if not samples:
        return 0.0
    k = 2 * math.cos(2 * math.pi * freq / RATE)
    s1 = s2 = 0.0
    energy = 0.0
    for x in samples:
        s0 = x + k * s1 - s2
        s2, s1 = s1, s0
        energy += x * x
    power = s1 * s1 + s2 * s2 - k * s1 * s2
    return power / (energy * len(samples) / 2 + 1e-9)


def level(samples):
    if not samples:
        return 0.0, 0.0
    peak = max(abs(x) for x in samples) / 32768
    rms = math.sqrt(sum(x * x for x in samples) / len(samples)) / 32768
    return rms, peak


def asr_python():
    return os.getenv("PROJECT_A_ASR_PYTHON", str(Path.home() / "project_a_asr/bin/python"))


def check_tools():
    missing = [t for t in ("pactl", "parec", "paplay", "ffmpeg") if not shutil.which(t)]
    report(not missing, "音訊工具 pactl/parec/paplay/ffmpeg",
           "齊全" if not missing else "缺少 " + "、".join(missing) + "（sudo apt install pulseaudio-utils ffmpeg）")
    report(bool(shutil.which("uconv")), "簡繁轉換工具 uconv",
           "齊全" if shutil.which("uconv") else "缺少：辨識結果無法轉成繁體、語音辨識會失敗（sudo apt install icu-devtools）")
    info = pactl_info()
    server = info.get("Server Name", "")
    report(bool(server), "音訊伺服器", (server or "連不上 PulseAudio/PipeWire（請先登入桌面，或執行 systemctl --user start pipewire-pulse）")
           + (f"；預設喇叭 {info.get('Default Sink', '?')}；預設麥克風 {info.get('Default Source', '?')}" if server else ""))
    return info


def check_models():
    py = asr_python()
    if not Path(py).is_file():
        report(False, "語音辨識環境", f"找不到 {py}（請依安裝說明建立 ~/project_a_asr）")
        return None
    code = r'''
import json, os, sys
out = {}
try:
    import torch; out["torch"] = torch.__version__; out["cuda"] = torch.cuda.is_available()
    out["gpu"] = torch.cuda.get_device_name(0) if out["cuda"] else ""
except Exception as e: out["torch_error"] = str(e)[:120]
for m in ("qwen_asr", "sherpa_onnx", "soundfile"):
    try: __import__(m); out[m] = True
    except Exception as e: out[m] = str(e)[:80]
print(json.dumps(out))
'''
    proc = run([py, "-c", code], timeout=60)
    try:
        info = json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        report(False, "語音辨識環境", (proc.stderr or "沒有回應")[-160:])
        return None
    bad = [m for m in ("qwen_asr", "sherpa_onnx", "soundfile") if info.get(m) is not True]
    report(not bad and "torch" in info, "語音辨識套件 torch/qwen-asr/sherpa-onnx",
           f"torch {info.get('torch', '?')}" if not bad else "缺少 " + "、".join(bad))
    device = os.getenv("PROJECT_A_ASR_DEVICE", "")
    if info.get("cuda") and not device.startswith("cpu"):
        report(True, "辨識運算裝置", f"GPU {info.get('gpu')}")
    else:
        report(None, "辨識運算裝置", "CPU（沒有可用的 NVIDIA GPU）：第一聲會慢 1-3 秒，見下方辨識時間")
    hub = Path(os.getenv("HF_HOME", Path.home() / ".cache/huggingface")) / "hub/models--Qwen--Qwen3-ASR-0.6B"
    report(hub.is_dir(), "辨識模型 Qwen3-ASR-0.6B", "已下載" if hub.is_dir() else f"缺少 {hub}")
    kws = Path.home() / ".cache/project_a/kws/sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01/tokens.txt"
    report(kws.is_file(), "喚醒詞模型", "已下載" if kws.is_file() else "缺少（python3 scripts/setup_jarvis_voice.py）")
    kokoro = [p for p in (Path.home() / ".cache/project_a/tts").glob("kokoro*multi-lang-v1_1") if (p / "voices.bin").is_file()]
    report(bool(kokoro) or None, "離線備援語音 Kokoro", "已下載" if kokoro else "缺少：網路斷線時只能用 espeak-ng 或沒有聲音")
    return info


def check_edge():
    code = ("import asyncio, edge_tts\n"
            "async def m():\n"
            "  b=b''\n"
            "  async for c in edge_tts.Communicate('語音測試','zh-TW-HsiaoChenNeural').stream():\n"
            "    b+=c.get('data',b'') if c['type']=='audio' else b''\n"
            "  print(len(b))\n"
            "asyncio.run(m())")
    started = time.monotonic()
    try:
        proc = run([sys.executable, "-c", code], timeout=15)
    except subprocess.TimeoutExpired:
        report(None, "線上語音 曉臻", "15 秒沒有回應：會改用離線語音（Kokoro）")
        return
    size = int(proc.stdout.strip() or 0) if proc.stdout.strip().isdigit() else 0
    if size > 1000:
        report(True, "線上語音 曉臻", f"{time.monotonic() - started:.1f} 秒取得")
    elif "No module named" in proc.stderr:
        report(False, "線上語音 曉臻", "沒有安裝 edge-tts（pip3 install --user edge-tts==7.4.2）")
    else:
        report(None, "線上語音 曉臻", "取不到（網路或服務問題）：會改用離線語音（Kokoro）")


def check_audio(sink, source, auto=False):
    with tempfile.TemporaryDirectory(prefix="jarvis-selfcheck-") as tmp:
        beep = Path(tmp) / "beep.wav"
        tone_wav(beep)
        play = ["paplay"] + (["--device", sink] if sink else []) + [str(beep)]
        print("… 喇叭會「嗶」一聲，同時用麥克風聽（約 2 秒）", flush=True)
        recorder = subprocess.Popen([sys.executable, __file__, "--_record", source or "", "2.2"],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(0.6)
        played = run(play, timeout=10)
        out, err = recorder.communicate(timeout=10)
        samples = array.array("h", out[: len(out) // 2 * 2])
        if played.returncode != 0:
            report(False, "喇叭播放", (played.stderr.strip() or "paplay 失敗")[:160])
        if len(samples) < RATE:
            report(False, "麥克風收音", "收不到音訊串流（" + (err.decode("utf-8", "replace").strip()[:120] or "parec 沒有輸出") + "）")
            return
        tone = goertzel(samples, 1000.0)
        if played.returncode == 0:
            if tone > 0.02:
                report(True, "喇叭＋麥克風回路", f"麥克風聽到喇叭的嗶聲（強度 {tone:.2f}）")
            else:
                report(None, "喇叭＋麥克風回路", "麥克風沒聽到嗶聲：請確認喇叭有聲音、音量、或麥克風是否選對（自己聽有沒有嗶一聲）")
        if auto:  # installer mode: nobody has to speak; the recogniser gets a bundled test clip
            quiet, err = record(source, 1.5)
            if len(quiet) < RATE // 2:
                report(False, "麥克風收音", "錄音中斷（" + err[:120] + "）")
                return
            peak = level(quiet)[1]
            report(peak > 0 or None, "麥克風訊號",
                   f"有訊號（環境音峰值 {peak:.3f}）" if peak > 0 else "完全是 0：麥克風可能被靜音（pavucontrol 檢查）")
            check_asr(AUTO_CLIP)
            return
        print("… 請在 4 秒內清楚說：「Jarvis 你好」", flush=True)
        time.sleep(0.3)
        speech, err = record(source, 4.0)
        rms, peak = level(speech)
        if len(speech) < RATE:
            report(False, "麥克風收音", "錄音中斷（" + err[:120] + "）")
            return
        if peak < 0.006:
            report(False, "麥克風音量", f"幾乎沒有聲音（峰值 {peak:.3f}）：麥克風靜音、選錯裝置或離太遠")
            return
        report(True if peak > 0.03 else None, "麥克風音量",
               f"峰值 {peak:.2f}，平均 {rms:.3f}" + ("" if peak > 0.03 else "（偏小：靠近一點或調高輸入音量）"))
        wav = Path(tmp) / "speech.wav"
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(speech.tobytes())
        check_asr(wav)


def check_asr(wav):
    code = r'''
import json, os, sys, time
t0 = time.monotonic()
import torch
from qwen_asr import Qwen3ASRModel
device = os.getenv("PROJECT_A_ASR_DEVICE", "cuda:0" if torch.cuda.is_available() else "cpu")
if device == "cpu":
    torch.set_num_threads(int(os.getenv("PROJECT_A_ASR_THREADS", str(min(8, os.cpu_count() or 4)))))
model = Qwen3ASRModel.from_pretrained("Qwen/Qwen3-ASR-0.6B", device_map=device,
    dtype=torch.bfloat16 if device.startswith("cuda") else torch.float32, max_new_tokens=64)
load = time.monotonic() - t0
import soundfile
samples, sr = soundfile.read(sys.argv[1], dtype="float32")
if samples.ndim > 1:
    samples = samples.mean(axis=1)
if sr != 16000:
    import librosa
    samples = librosa.resample(samples, orig_sr=sr, target_sr=16000)
best = None
for _ in range(2):  # the second run is the warm time a live turn sees
    t1 = time.monotonic()
    r = model.transcribe(audio=(samples, 16000), language="Chinese", context="工作台助理 Jarvis。")
    best = time.monotonic() - t1
text = r[0].text if isinstance(r, list) else getattr(r, "text", str(r))
print(json.dumps(dict(text=text, load=round(load, 1), warm=round(best, 2), device=device), ensure_ascii=False))
'''
    print("… 載入辨識模型並辨識剛才的錄音（GPU 約 10 秒，CPU 約 20-40 秒）", flush=True)
    try:
        proc = run([asr_python(), "-c", code, str(wav)], timeout=150,
                   env=dict(os.environ, HF_HUB_OFFLINE=os.getenv("HF_HUB_OFFLINE", "1"), TOKENIZERS_PARALLELISM="false"))
    except subprocess.TimeoutExpired:
        report(False, "語音辨識", "150 秒內沒有完成：這台電腦太慢，請改用按鍵說話或較小模型")
        return
    try:
        out = json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        report(False, "語音辨識", (proc.stderr.strip() or "沒有輸出")[-200:])
        return
    text, warm = out["text"].strip(), out["warm"]
    if shutil.which("uconv"):  # the system shows Traditional characters too
        text = run(["uconv", "-x", "Simplified-Traditional"], input=text).stdout.strip() or text
    heard = any(n in text.lower() for n in ("jarvis", "jervis", "維斯", "维斯"))
    report(True if heard else None, "語音辨識結果", f"「{text}」" + ("" if heard else "（沒聽到 Jarvis：再試一次，靠近麥克風）"))
    speed_ok = True if warm < 1.2 else (None if warm < 3.0 else False)
    report(speed_ok, "辨識速度", f"{out['device']}：一句 {warm:.2f} 秒（載入 {out['load']} 秒）"
           + ("" if speed_ok else "；太慢，建議改用按鍵說話（/cue），喚醒詞仍可用"))


def main():
    if len(sys.argv) >= 4 and sys.argv[1] == "--_record":  # helper: raw PCM of the mic to stdout
        samples, _ = record(sys.argv[2] or None, float(sys.argv[3]))
        sys.stdout.buffer.write(samples.tobytes())
        return 0
    ap = argparse.ArgumentParser(description="Jarvis 語音自我檢查")
    ap.add_argument("--quick", action="store_true", help="不錄音、不出聲")
    ap.add_argument("--auto", action="store_true", help="不需要有人說話：嗶聲回路＋用內附測試音檔測辨識")
    ap.add_argument("--sink", default=os.getenv("PROJECT_A_TTS_SINK", ""), help="喇叭（預設：系統預設）")
    ap.add_argument("--source", default="", help="麥克風（預設：系統預設）")
    args = ap.parse_args()
    started = time.monotonic()
    print("Jarvis 語音自我檢查 · " + ("原生 Linux" if native_linux() else "WSL（Windows）") + " 模式", flush=True)
    source = args.source or os.getenv("PROJECT_A_VOICE_SOURCE", "") or ("" if native_linux() else "RDPSource")
    if native_linux() and source == "RDPSource":
        source = ""  # a WSL-era setting: the system default on a native PC
    check_tools()
    check_models()
    check_edge()
    if not args.quick:
        check_audio(args.sink or None, source or None, auto=args.auto)
    fails = results.count(False)
    notes = results.count(None)
    took = time.monotonic() - started
    if fails:
        print(f"總結：FAIL（{fails} 項失敗、{notes} 項注意，{took:.0f} 秒）— 先處理上面的 FAIL 再開機示範", flush=True)
        return 1
    print(f"總結：PASS（{notes} 項注意，{took:.0f} 秒）" + ("— 看一下上面的「注意」" if notes else "— 可以開始"), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
