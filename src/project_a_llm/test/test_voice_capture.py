"""Synthetic 100 ms frames, no microphone or model required."""
import threading
import time

import numpy as np
import pytest

from project_a_llm.chat_audio_worker import AudioInput
from project_a_llm.voice_capture import DEFAULTS, load_settings, save_settings


def capture(levels, on_endpoint=None, on_partial=None, ambient=0.0, **settings):
    mic = AudioInput.__new__(AudioInput)
    mic.np = np
    mic.error = None
    mic.noise_rms = 0.0006
    mic.condition = threading.Condition()
    mic.seq = mic.wake_seq = 0
    mic.wake_at = time.monotonic()
    mic.ambient_rms = ambient
    mic.frames = [(i, bytes(3200), rms) for i, rms in enumerate(levels, 1)]
    return mic.capture(timeout=0.05, settings=dict(DEFAULTS, **settings), on_endpoint=on_endpoint,
                       on_partial=on_partial)


def test_pause_and_preroll():
    levels = [0]*5 + [.04]*5 + [0]*10 + [.04]*5 + [0]*15
    samples, _, _, seen, timing = capture(levels)
    assert timing["early_text"] is None
    assert seen == 40 and len(samples) == 38 * 1600
    assert capture(levels, pause_seconds=.8)[3] == 18


def test_noise_and_maximum():
    assert capture(([.04, .04, 0]*5) + [0]*20)[0] is None
    assert capture([.006]*10 + [0]*20, floor_dbfs=-40)[0] is None
    assert capture([.006]*10 + [0]*20)[0] is not None
    assert capture([.04]*80, max_seconds=5)[3] == 50


def test_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    values = dict(DEFAULTS, pause_seconds=2.2, floor_dbfs=-43)
    save_settings(values)
    assert load_settings() == values
    for bad in [None, {}, dict(values, max_seconds=True), dict(values, floor_dbfs=-100),
                dict(values, pause_seconds=.55), dict(values, start_seconds=float("nan"))]:
        with pytest.raises(ValueError):
            save_settings(bad)
    assert load_settings() == values


def test_early_endpoint_ends_a_complete_sentence_after_a_short_pause():
    levels = [0]*5 + [.04]*15 + [0]*20
    checks = []

    def complete(samples):
        checks.append(len(samples))
        return "把我的筆拿到桌面"
    samples, _, _, seen, timing = capture(levels, on_endpoint=complete)
    assert timing["early_text"] == "把我的筆拿到桌面" and len(checks) == 1
    assert seen == 5 + 15 + 4  # stopped after a 0.4 s pause instead of the 1.5 s timer

    def incomplete(samples):
        checks.append(len(samples))
        return None
    checks.clear()
    samples, _, _, seen, timing = capture(levels, on_endpoint=incomplete)
    assert timing["early_text"] is None and len(checks) == 1 and seen == 5 + 15 + 15


def test_complete_sentence_rules():
    from project_a_llm.chat_audio_worker import STOP_ONLY, complete_sentence, load_parsers
    parsers, classify = load_parsers()
    assert parsers, "parsers must import outside ROS"
    for text in ("把我的筆拿到桌面。", "Jarvis，清理桌面", "我的立可帶在哪裡？", "可以", "不行", "把筆的預設位置改成A三",
                 "停", "暫停一下"):
        assert complete_sentence(text, parsers, classify), text
    for text in ("把我的筆拿到", "我的", "幫我把", "那個"):
        assert not complete_sentence(text, parsers, classify), text
    assert STOP_ONLY.match("停。") and not STOP_ONLY.match("停車場在哪")


def test_unfinished_sentence_gets_extra_time():
    # speech, a 1.6 s pause (longer than the 1.5 s timer), then the rest of the sentence
    levels = [0]*5 + [.04]*10 + [0]*16 + [.04]*10 + [0]*20
    hold = lambda samples: dict(complete=None, hold=True)
    samples, _, _, seen, _ = capture(levels, on_endpoint=hold)
    assert seen == 5 + 10 + 16 + 10 + 15          # both halves in one recording
    samples, _, _, seen, _ = capture(levels, on_endpoint=lambda samples: dict(complete=None, hold=False))
    assert seen == 5 + 10 + 15                     # no hold: ends at the normal pause


def test_unfinished_sentence_rules():
    from project_a_llm.chat_audio_worker import unfinished_sentence
    for text in ("把我的筆。", "把我的筆和", "那個，嗯", "幫我把", "把員工B的立可帶"):
        assert unfinished_sentence(text), text
    for text in ("把我的筆拿到桌面", "我的立可帶在哪裡", "可以", "停", "你好", "清理桌面"):
        assert not unfinished_sentence(text), text


def test_crowd_noise_raises_the_speech_threshold():
    quiet = AudioInput.__new__(AudioInput)
    quiet.noise_rms, quiet.floor_rms, quiet.ambient_rms = 0.0006, 0.002, 0.0003
    assert quiet.effective_threshold() == 0.0021  # quiet room: same as before (noise_rms x 3.5)
    quiet.ambient_rms = 0.02                       # steady babble around -34 dBFS
    assert quiet.effective_threshold() == 0.044
    # babble at 0.03 is no longer "speech": a 1 s command at 0.1 ends after the normal pause
    levels = [.03]*5 + [.1]*10 + [.03]*30
    samples, _, _, seen, _ = capture(levels, ambient=0.02)
    assert samples is not None and seen == 5 + 10 + 15


def test_recording_ends_when_captions_stop_changing(monkeypatch):
    monkeypatch.setenv("PROJECT_A_ASR_PARTIAL_SECONDS", "0.03")
    monkeypatch.setenv("PROJECT_A_STABLE_CAPTION_SECONDS", "0.2")
    mic = AudioInput.__new__(AudioInput)
    mic.np, mic.error, mic.noise_rms, mic.ambient_rms = np, None, 0.0006, 0.0
    mic.condition = threading.Condition()
    mic.seq = mic.wake_seq = 0
    mic.wake_at = time.monotonic()
    mic.frames = []

    def feed():  # a loud room: the level never drops, frames arrive every 10 ms
        for i in range(1, 400):
            time.sleep(0.01)
            with mic.condition:
                mic.seq = i
                mic.frames.append((i, bytes(3200), .1))
                mic.condition.notify_all()
    threading.Thread(target=feed, daemon=True).start()
    said = iter(["把我的", "把我的橡皮擦", "把我的橡皮擦拿到桌面"] + ["把我的橡皮擦拿到桌面"] * 200)
    samples, _, _, seen, timing = mic.capture(timeout=2, settings=dict(DEFAULTS), on_partial=lambda s: next(said))
    assert timing["early_text"] == "把我的橡皮擦拿到桌面" and seen < 250


def test_desk_scan_requests_count_as_complete_sentences():
    from project_a_llm.chat_audio_worker import complete_sentence, load_parsers
    parsers, classify = load_parsers()
    for text in ("看一下桌上有什麼", "Jarvis，幫我看桌上多了什麼？", "掃描桌面。"):
        assert complete_sentence(text, parsers, classify), text
    assert not complete_sentence("幫我看一下", parsers, classify)
