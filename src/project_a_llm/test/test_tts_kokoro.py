"""Offline Kokoro engine: sentence cache, level calibration, timeout/crash -> Windows, low-priority pre-warm.

No model is loaded: a tiny fake worker script speaks the same stdin/stdout protocol.
"""
import json
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import wave

import pytest

from project_a_llm import jarvis_tts as tts

FAKE_WORKER = textwrap.dedent('''
    import json, sys, time, wave
    print("noise on stderr " * 400, file=sys.stderr, flush=True)
    print(json.dumps({"phase": "ready", "model": "fake", "num_speakers": 103}), flush=True)
    for line in sys.stdin:
        req = json.loads(line)
        text = req["text"]
        if "HANG" in text:
            time.sleep(30)
        if "CRASH" in text:
            sys.exit(3)
        for _ in range(50):
            print("chatty native log line " * 40, file=sys.stderr, flush=True)  # must not block
        with wave.open(req["path"], "wb") as out:
            out.setnchannels(1); out.setsampwidth(2); out.setframerate(24000)
            out.writeframes(b"\\0\\0" * 2400)
        print(json.dumps({"id": req["id"], "ok": True, "synth_ms": 5, "gain": req.get("gain_db")}), flush=True)
''')


def write_wav(path, seconds=0.1):
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(24000)
        out.writeframes(b"\0\0" * int(24000 * seconds))


@pytest.fixture
def fake_popen(tmp_path, monkeypatch):
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE_WORKER, encoding="utf-8")
    monkeypatch.setattr(tts, "kokoro_model_status", lambda: dict(installed=True, variant="fake", weights="m.onnx"))

    def popen(cmd, **kwargs):
        kwargs.pop("env", None)
        return subprocess.Popen([sys.executable, "-u", str(script)], **kwargs)
    return popen


@pytest.fixture
def synth(tmp_path, monkeypatch, fake_popen):
    monkeypatch.setenv("PROJECT_A_TTS_CONFIG", str(tmp_path / "tts.json"))
    monkeypatch.setenv("PROJECT_A_TTS_KOKORO_CACHE_DIR", str(tmp_path / "kokoro"))
    monkeypatch.setenv("PROJECT_A_TTS_KOKORO_TIMEOUT", "1.0")
    monkeypatch.setattr(tts, "postprocess_wav", lambda src, dst, settings: shutil.copy2(src, dst))
    monkeypatch.setattr(tts, "KokoroWorker", _patched_worker(fake_popen))
    s = tts.TtsSynthesizer()
    s.windows_calls = []
    monkeypatch.setattr(s, "_synthesize_windows",
                        lambda text, raw, settings, voice="male": (s.windows_calls.append(text), write_wav(raw)))
    yield s
    s.close()


def _patched_worker(popen):
    real = tts.KokoroWorker

    class Worker(real):
        def __init__(self, threads, nice=0, name="live", popen_=None):
            super().__init__(threads, nice, name, popen=popen)
    return Worker


KOKORO = dict(engine="kokoro", speaker_id=3, speed=1.0)


def test_kokoro_replies_are_spoken_sentence_by_sentence():
    assert tts.speech_segments("好的，我現在去拿筆。筆已經拿到桌面了。", KOKORO) == ["好的，我現在去拿筆。", "筆已經拿到桌面了。"]


def test_worker_answers_through_pipes_without_blocking_on_stderr(fake_popen, tmp_path):
    worker = tts.KokoroWorker(8, popen=fake_popen)
    try:
        for i in range(3):
            resp = worker.request("好的。", tmp_path / f"{i}.wav", 3, 1.0, timeout=5, gain_db=4.0)
            assert resp["ok"] and resp["gain"] == 4.0 and (tmp_path / f"{i}.wav").is_file()
        assert worker.alive()
    finally:
        worker.stop()
    assert not worker.alive()


def test_worker_timeout_and_crash_raise_quickly_and_restart(fake_popen, tmp_path):
    worker = tts.KokoroWorker(8, popen=fake_popen)
    try:
        started = time.monotonic()
        with pytest.raises(tts.KokoroFailure, match="沒有完成"):
            worker.request("HANG", tmp_path / "a.wav", 3, 1.0, timeout=0.5)
        assert time.monotonic() - started < 3 and not worker.alive()
        with pytest.raises(tts.KokoroFailure, match="中斷"):
            worker.request("CRASH", tmp_path / "b.wav", 3, 1.0, timeout=5)
        assert worker.request("好。", tmp_path / "c.wav", 3, 1.0, timeout=5)["ok"]  # a fresh worker
    finally:
        worker.stop()


def test_disk_cache_hit_and_persistence(synth, tmp_path):
    first = synth.synthesize_to_file("好的，我現在去拿筆。", tmp_path / "a.wav", KOKORO)
    assert first["engine_used"] == "kokoro" and not first["cached"]
    synth.close()
    again = tts.TtsSynthesizer()  # after a restart, no worker at all is needed for a cached sentence
    again.kokoro.request = lambda *a, **k: pytest.fail("cached sentence must not be synthesized")
    info = again.synthesize_to_file("好的，我現在去拿筆。", tmp_path / "b.wav", KOKORO)
    assert info["engine_used"] == "kokoro" and info["cached"] and (tmp_path / "b.wav").is_file()


def test_cache_key_includes_speaker_and_speed(synth, tmp_path):
    paths = {synth._kokoro_path("好。", {**tts.load_tts_settings(), **KOKORO, **change})
             for change in ({}, {"speaker_id": 10}, {"speed": 1.25})}
    assert len(paths) == 3


def test_timeout_falls_back_to_windows_then_cools_down(synth, tmp_path):
    started = time.monotonic()
    info = synth.synthesize_to_file("HANG 這句。", tmp_path / "a.wav", KOKORO)
    assert info["engine_used"] == "windows" and info["fallback"] and "沒有完成" in info["reason"]
    assert time.monotonic() - started < 4 and synth.windows_calls == ["HANG 這句。"]
    second = synth.synthesize_to_file("下一句。", tmp_path / "b.wav", KOKORO)
    assert second["fallback"] and "暫時" in second["reason"]  # no new 6 s wait right after a failure
    synth.kokoro_down_until = 0.0
    assert synth.synthesize_to_file("再下一句。", tmp_path / "c.wav", KOKORO)["engine_used"] == "kokoro"


def test_missing_model_uses_windows(synth, tmp_path, monkeypatch):
    monkeypatch.setattr(tts, "kokoro_model_status", lambda: dict(installed=False, variant=None, weights=None))
    info = synth.synthesize_to_file("好。", tmp_path / "a.wav", KOKORO)
    assert info["engine_used"] == "windows" and "未安裝" in info["reason"]


def test_level_calibration_is_measured_once_and_used(synth, tmp_path, monkeypatch):
    levels = iter([-24.0, -15.5])
    monkeypatch.setattr(tts, "measure_lufs", lambda path: next(levels))
    settings = {**tts.load_tts_settings(), **KOKORO}
    assert synth.kokoro_gain(settings) == 8.5
    assert synth.kokoro_gain(settings) == 8.5  # stored on disk: no second measurement
    seen = []
    real = synth.kokoro.request
    synth.kokoro.request = lambda *a, **k: (seen.append(k.get("gain_db")), real(*a, **k))[1]
    synth.synthesize_to_file("新的一句。", tmp_path / "a.wav", KOKORO)
    assert seen == [8.5]


def test_prewarm_uses_its_own_low_priority_worker_and_skips_cached(synth, tmp_path, monkeypatch):
    monkeypatch.setenv("PROJECT_A_TTS_PREWARM_GAP", "0")
    synth.synthesize_to_file("已經有了。", tmp_path / "a.wav", KOKORO)
    made = []
    real_init = tts.KokoroWorker.__init__

    def track(self, threads, nice=0, name="live", popen_=None):
        real_init(self, threads, nice, name)
        made.append((name, threads, nice))
    monkeypatch.setattr(tts.KokoroWorker, "__init__", track)
    settings = {**tts.load_tts_settings(), **KOKORO}
    synth.prewarm(["已經有了。", "第一句。第二句。", "第三句。"], settings)
    synth.prewarm_thread.join(timeout=20)
    state = synth.prewarm_state
    assert state["total"] == 3 and state["done"] == 3 and state["failed"] == 0 and not state["running"]
    assert made == [("prewarm", 2, 19)]
    synth.kokoro.request = lambda *a, **k: pytest.fail("pre-warmed sentence must come from the cache")
    assert synth.synthesize_to_file("第二句。", tmp_path / "b.wav", KOKORO)["cached"]


def test_prewarm_waits_while_a_live_sentence_is_made(synth, monkeypatch):
    monkeypatch.setenv("PROJECT_A_TTS_PREWARM_GAP", "0")
    synth.kokoro_live = 1
    synth.prewarm(["等一下。"], {**tts.load_tts_settings(), **KOKORO})
    time.sleep(0.6)
    assert synth.prewarm_state["done"] == 0
    synth.kokoro_live = 0
    synth.prewarm_thread.join(timeout=20)
    assert synth.prewarm_state["done"] == 1


def test_windows_engine_is_untouched(synth, tmp_path):
    info = synth.synthesize_to_file("好。", tmp_path / "a.wav", dict(engine="windows"))
    assert info["engine_used"] == "windows" and synth.windows_calls == ["好。"] and synth.worker is None
