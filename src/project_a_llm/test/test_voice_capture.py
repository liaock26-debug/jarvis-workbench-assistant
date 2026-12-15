"""Synthetic 100 ms frames, no microphone or model required."""
import threading
import time

import numpy as np
import pytest

from project_a_llm.chat_audio_worker import AudioInput
from project_a_llm.voice_capture import DEFAULTS, load_settings, save_settings


def capture(levels, **settings):
    mic = AudioInput.__new__(AudioInput)
    mic.np = np
    mic.error = None
    mic.noise_rms = 0.0006
    mic.condition = threading.Condition()
    mic.seq = mic.wake_seq = 0
    mic.wake_at = time.monotonic()
    mic.frames = [(i, bytes(3200), rms) for i, rms in enumerate(levels, 1)]
    return mic.capture(timeout=0.05, settings=dict(DEFAULTS, **settings))


def test_pause_and_preroll():
    levels = [0]*5 + [.04]*5 + [0]*10 + [.04]*5 + [0]*15
    samples, _, _, seen = capture(levels)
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
