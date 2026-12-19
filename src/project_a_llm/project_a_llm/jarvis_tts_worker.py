"""Persistent sherpa-onnx Kokoro v1.1 TTS worker (stdin/stdout JSON protocol)."""
from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import subprocess
import sys
import time

# The JSON protocol gets its own copy of the original stdout; file descriptor 1 is pointed at
# stderr so log lines printed by native code (onnxruntime, espeak) cannot corrupt the protocol.
PROTOCOL_OUT = sys.stdout
try:
    _protocol_fd = os.dup(1)
    os.dup2(2, 1)
    PROTOCOL_OUT = os.fdopen(_protocol_fd, "w", buffering=1, encoding="utf-8")
    sys.stdout = sys.stderr
except OSError:
    pass


def emit(**fields):
    print(json.dumps(fields, ensure_ascii=False), file=PROTOCOL_OUT, flush=True)


def resolve_model_dir() -> Path:
    explicit = os.getenv("PROJECT_A_TTS_MODEL_DIR", "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_dir():
            return path
        raise FileNotFoundError(f"找不到指定的 TTS 模型目錄：{path}")
    cache_root = Path.home() / ".cache/project_a/tts"
    for name in ("kokoro-multi-lang-v1_1", "kokoro-int8-multi-lang-v1_1"):
        candidate = cache_root / name
        if (candidate / "voices.bin").is_file():
            return candidate
    raise FileNotFoundError(
        "尚未安裝 Kokoro v1.1 語音模型，請執行 python3 scripts/setup_jarvis_voice.py"
    )


def to_simplified_preserving_english(text: str) -> str:
    proc = subprocess.run(
        ["uconv", "-f", "UTF-8", "-t", "UTF-8", "-x", "Traditional-Simplified"],
        input=text,
        text=True,
        capture_output=True,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 and proc.stdout else text


def apply_gain(samples, gain_db: float):
    """Fixed per-speaker gain (calibrated by the parent against its loudness filter) with a soft
    limit above 0.85 so peaks never clip; replaces an ffmpeg loudnorm pass per sentence."""
    if not samples or abs(gain_db) < 0.05:
        return samples
    import numpy as np

    x = np.asarray(samples, dtype=np.float32) * (10.0 ** (gain_db / 20.0))
    t = 0.85
    over = np.abs(x) > t
    if over.any():
        x[over] = np.sign(x[over]) * (t + (1.0 - t) * np.tanh((np.abs(x[over]) - t) / (1.0 - t)))
    return x.tolist()


def load_kokoro():
    import sherpa_onnx

    model_dir = resolve_model_dir()
    model_file = model_dir / "model.onnx"
    if not model_file.is_file():
        model_file = model_dir / "model.int8.onnx"
    if not model_file.is_file():
        raise FileNotFoundError(f"TTS 模型缺少 model.onnx：{model_dir}")

    lexicons = [
        str(model_dir / name)
        for name in ("lexicon-us-en.txt", "lexicon-zh.txt")
        if (model_dir / name).is_file()
    ]
    rule_fsts = ",".join(
        str(model_dir / name)
        for name in ("phone-zh.fst", "date-zh.fst", "number-zh.fst")
        if (model_dir / name).is_file()
    )
    threads = max(1, min(16, int(os.getenv("PROJECT_A_TTS_THREADS", "4"))))

    kokoro_kwargs = dict(
        model=str(model_file),
        voices=str(model_dir / "voices.bin"),
        tokens=str(model_dir / "tokens.txt"),
        data_dir=str(model_dir / "espeak-ng-data"),
        lexicon=",".join(lexicons),
    )
    if hasattr(sherpa_onnx.OfflineTtsKokoroModelConfig(), "dict_dir") and (model_dir / "dict").is_dir():
        kokoro_kwargs["dict_dir"] = str(model_dir / "dict")

    config = sherpa_onnx.OfflineTtsConfig(
        model=sherpa_onnx.OfflineTtsModelConfig(
            kokoro=sherpa_onnx.OfflineTtsKokoroModelConfig(**kokoro_kwargs),
            num_threads=threads,
            provider="cpu",
        ),
        rule_fsts=rule_fsts,
        max_num_sentences=1,
    )
    tts = sherpa_onnx.OfflineTts(config)
    tts.generate("你好。", sid=0, speed=1.0)  # the first inference is slow: pay it before "ready"
    return sherpa_onnx, tts, model_dir.name, model_file.name


def main():
    nice = int(os.getenv("PROJECT_A_TTS_NICE", "0") or 0)
    if nice > 0:  # the background pre-warm worker yields the CPU to speech recognition
        try:
            os.nice(nice)
        except OSError:
            pass
    try:
        with redirect_stdout(sys.stderr):
            sherpa_onnx, tts, variant, weight_name = load_kokoro()
        emit(
            phase="ready",
            model=variant,
            weights=weight_name,
            num_speakers=tts.num_speakers,
            threads=max(1, min(16, int(os.getenv("PROJECT_A_TTS_THREADS", "4")))),
            nice=nice,
        )
    except Exception as error:
        emit(phase="error", error=str(error))
        return

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req_id = None
        try:
            req = json.loads(line)
            req_id = req.get("id")
            if req.get("op") == "ping":
                emit(id=req_id, ok=True)
                continue
            text = str(req.get("text", "")).strip()
            out_path = str(req.get("path", "")).strip()
            speaker_id = int(req.get("speaker_id", 58))
            speed = float(req.get("speed", 1.25))
            if not text or not out_path:
                raise ValueError("TTS 缺少 text 或輸出路徑")
            if not 0 <= speaker_id < tts.num_speakers:
                raise ValueError(f"speaker_id 須介於 0 與 {tts.num_speakers - 1}")
            if not 0.5 <= speed <= 2.5:
                raise ValueError("speed 須介於 0.5 與 2.5")

            prep_started = time.monotonic()
            zh_en_text = to_simplified_preserving_english(text)
            prep_ms = round((time.monotonic() - prep_started) * 1000)
            started = time.monotonic()
            with redirect_stdout(sys.stderr):
                audio = tts.generate(zh_en_text, sid=speaker_id, speed=speed)
            synth_ms = round((time.monotonic() - started) * 1000)
            samples = list(audio.samples) if audio.samples is not None else []
            if not samples:
                samples = [0.0] * int(audio.sample_rate * 0.1)
            samples = apply_gain(samples, float(req.get("gain_db") or 0.0))
            sherpa_onnx.write_wave(out_path, samples, audio.sample_rate)
            emit(
                id=req_id,
                ok=True,
                sample_rate=audio.sample_rate,
                duration=round(len(samples) / max(1, audio.sample_rate), 3),
                prep_ms=prep_ms,
                synth_ms=synth_ms,
            )
        except Exception as error:
            emit(id=req_id, ok=False, error=str(error))


if __name__ == "__main__":
    main()
