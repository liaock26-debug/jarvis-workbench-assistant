"""Unit and local integration checks for configurable Kokoro TTS and loudness normalization."""
import math
from pathlib import Path
import struct
import wave
import pytest

from project_a_llm.jarvis_tts import (
    DEFAULT_TTS_SETTINGS,
    TtsSynthesizer,
    kokoro_model_status,
    load_tts_settings,
    postprocess_wav,
    save_tts_settings,
    split_speech_segments,
    validate_tts_settings,
)


def _write_quiet_sine(path: Path, freq=440.0, amp=1800, rate=24000, seconds=1.0):
    frames = [int(amp * math.sin(2 * math.pi * freq * i / rate)) for i in range(int(rate * seconds))]
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack("<" + "h" * len(frames), *frames))


def _rms(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        nf = w.getnframes()
        samples = struct.unpack("<" + "h" * nf, w.readframes(nf))
    return math.sqrt(sum(s * s for s in samples) / max(1, nf))


def test_settings_validation_and_persistence(tmp_path, monkeypatch):
    cfg = tmp_path / "tts.json"
    monkeypatch.setenv("PROJECT_A_TTS_CONFIG", str(cfg))
    assert load_tts_settings() == DEFAULT_TTS_SETTINGS

    saved = save_tts_settings({"speaker_id": 65, "speed": 1.4, "target_lufs": -12.5, "gain_db": 2.0})
    assert saved["speaker_id"] == 65
    assert saved["speed"] == 1.4
    assert load_tts_settings()["speaker_id"] == 65

    for bad in (
        {"engine": "unknown"},
        {"speaker_id": 103},
        {"speaker_id": -1},
        {"speaker_id": True},
        {"speed": 0.3},
        {"speed": 2.5},
        {"target_lufs": -5.0},
        {"gain_db": 20.0},
    ):
        with pytest.raises(ValueError):
            validate_tts_settings(bad)


def test_split_speech_segments():
    short = "語音喚醒已開啟。"
    assert split_speech_segments(short) == [short]
    long_text = "好的員工A，已經把 A 區的筆和 Apple Pencil 放到工作檯桌面了。Status OK，還需要其他幫忙嗎？"
    parts = split_speech_segments(long_text, enabled=True)
    assert len(parts) == 2
    assert "Apple Pencil" in parts[0]
    assert split_speech_segments(long_text, enabled=False) == [long_text]


def test_loudnorm_boosts_quiet_wav(tmp_path):
    raw = tmp_path / "quiet.wav"
    out = tmp_path / "loud.wav"
    _write_quiet_sine(raw)
    before = _rms(raw)
    postprocess_wav(raw, out, {**DEFAULT_TTS_SETTINGS, "loudnorm": True, "target_lufs": -13.5, "gain_db": 0.0})
    after = _rms(out)
    assert after > before * 1.8


def test_windows_default_synthesis(tmp_path, monkeypatch):
    monkeypatch.setenv("PROJECT_A_TTS_CONFIG", str(tmp_path / "tts.json"))
    monkeypatch.setenv("PROJECT_A_TTS_ENGINE", "windows")  # the online voice is the default; test Windows itself
    assert DEFAULT_TTS_SETTINGS["engine"] == "edge"
    synth = TtsSynthesizer()
    try:
        out = tmp_path / "win_out.wav"
        info = synth.synthesize_to_file("好的員工A，A 區的筆已就緒，Status OK！", out)
        assert info["engine_used"] == "windows"
        assert out.is_file() and out.stat().st_size > 8000
    finally:
        synth.close()


@pytest.mark.skipif(not kokoro_model_status()["installed"], reason="Kokoro model not installed")
def test_kokoro_bilingual_male_synthesis(tmp_path, monkeypatch):
    monkeypatch.setenv("PROJECT_A_TTS_CONFIG", str(tmp_path / "tts.json"))
    synth = TtsSynthesizer()
    try:
        out = tmp_path / "out.wav"
        info = synth.synthesize_to_file(
            "好的員工A，A 區的 Apple Pencil 已就緒，Status OK！",
            out,
            {"engine": "kokoro", "speaker_id": 58, "speed": 1.25},
        )
        assert info["engine_used"] == "kokoro"
        assert out.is_file() and out.stat().st_size > 10000
        # Verify cache hit on identical second call
        out2 = tmp_path / "out2.wav"
        info2 = synth.synthesize_to_file(
            "好的員工A，A 區的 Apple Pencil 已就緒，Status OK！",
            out2,
            {"engine": "kokoro", "speaker_id": 58, "speed": 1.25},
        )
        assert info2["cached"] is True
    finally:
        synth.close()
