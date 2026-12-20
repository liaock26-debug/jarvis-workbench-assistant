"""Sentence endings must survive slow ASR passes (2026-12-19 take 3: 6 of 17 lines lost their last
syllables, e.g. 「我的筆在哪裡」 -> 「我的筆。」, while each ASR pass took about 2 s).

The capture ended through its "audio stream stalled for 2 s" check, which counted the time spent in
a live-caption ASR pass as a stall and finalized without the frames that had arrived meanwhile.
These tests feed the exact phrases (synthetic voices, test/data/tail_phrases) in real time with
2 s caption passes and check the recording reaches the end of the speech."""
import threading
import time
import wave
from pathlib import Path

import numpy as np
import pytest

from project_a_llm.chat_audio_worker import AudioInput
from project_a_llm.voice_capture import DEFAULTS

DATA = Path(__file__).with_name("data") / "tail_phrases"
PHRASES = {"clean_L01": "Jarvis，我的筆在哪裡", "clean_L03": "Jarvis，幫我把它拿到桌面",
           "clean_L09": "Jarvis，我先離開一下", "clean_L18": "Jarvis，桌面上現在有什麼"}


def frames_of(path, lead=1.0, tail=2.0):
    with wave.open(str(path)) as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1
        x = np.frombuffer(w.readframes(w.getnframes()), "<i2")
    x = np.concatenate([np.zeros(int(16000 * lead), "<i2"), x, np.zeros(int(16000 * tail), "<i2")])
    out = []
    for i in range(0, len(x) - 1599, 1600):
        f = x[i:i + 1600]
        out.append((f.tobytes(), float(np.sqrt(np.mean((f / 32768.0) ** 2)))))
    return out


def live_capture(frames, *, caption_seconds, endpoint=None, settings=None):
    """Frames arrive every 0.1 s like a microphone while capture() runs with slow caption passes."""
    mic = AudioInput.__new__(AudioInput)
    mic.np, mic.error, mic.noise_rms, mic.ambient_rms = np, None, 0.0006, 0.0
    mic.condition, mic.frames = threading.Condition(), []
    mic.seq = mic.wake_seq = mic.wake_at = 0
    mic.force_flag = threading.Event()
    start = time.monotonic()

    def feed():
        for i, (raw, rms) in enumerate(frames, 1):
            time.sleep(max(0.0, start + i * 0.1 - time.monotonic()))
            with mic.condition:
                mic.frames.append((i, raw, rms))
                mic.seq = i
                mic.condition.notify_all()
    threading.Thread(target=feed, daemon=True).start()
    passes = []

    def caption(samples):
        passes.append(len(samples))
        time.sleep(caption_seconds)  # a slow ASR pass (machine under load)
        return "（字幕）" + str(len(passes))
    samples, ended_at, *_ = mic.capture(timeout=6, settings=settings or dict(DEFAULTS), on_partial=caption,
                                        on_endpoint=endpoint)
    return samples, time.monotonic() - start, passes


def test_slow_caption_passes_do_not_cut_the_sentence_ending():
    results, ends = {}, {}

    def run(clip, kind, seconds):
        results[clip, kind] = live_capture(frames_of(DATA / (clip + ".wav")), caption_seconds=seconds)
    workers = []
    for clip in sorted(PHRASES):  # all eight captures at once: real time is the slow part
        frames = frames_of(DATA / (clip + ".wav"))
        ends[clip] = (max(i for i, (_, rms) in enumerate(frames) if rms > 0.01) + 1) * 0.1
        for kind, seconds in (("slow", 2.0), ("fast", 0.05)):
            workers.append(threading.Thread(target=run, args=(clip, kind, seconds)))
    for w in workers:
        w.start()
    for w in workers:
        w.join(30)
    lead = 1.0 - 0.1 * 3  # the recording begins about 0.3 s (pre-roll) before the speech
    for clip, phrase in PHRASES.items():
        slow, fast = results[clip, "slow"], results[clip, "fast"]
        for samples, _, _ in (slow, fast):
            assert samples is not None, phrase
            assert len(samples) / 16000 >= ends[clip] - lead - 0.05, phrase   # the whole phrase is in it
        assert len(slow[2]) >= 1                     # at least one slow caption pass ran
        # no slower than with fast captions beyond one caption pass (the frames were already waiting)
        assert slow[1] <= fast[1] + 2.2, phrase


def test_early_endpoint_waits_when_the_speaker_goes_on_during_the_check():
    """「我的筆…在哪裡」 with a pause: the early check transcribes 「我的筆」 (complete enough) while the
    speaker resumes; the recording must go on and keep 「在哪裡」."""
    loud, quiet = 0.03, 0.001
    levels = [quiet] * 6 + [loud] * 8 + [quiet] * 5 + [loud] * 8 + [quiet] * 25
    frames = [(bytes(3200), rms) for rms in levels]

    def endpoint(samples):
        time.sleep(1.0)        # slow check; the second half of the sentence arrives meanwhile
        return "我的筆。"
    samples, _, _ = live_capture(frames, caption_seconds=0.05, endpoint=endpoint)
    assert len(samples) / 1600 >= 8 + 5 + 8    # both parts of the sentence


def test_a_real_stream_stall_still_ends_the_recording():
    """No new audio at all for 2 s (microphone gone) still ends the recording instead of hanging."""
    loud = 0.03
    frames = [(bytes(3200), rms) for rms in [0.001] * 5 + [loud] * 10]   # the stream stops mid-word
    samples, took, _ = live_capture(frames, caption_seconds=0.05)
    assert samples is not None and 2.0 <= took - 1.5 <= 4.5


def test_a_sentence_the_recogniser_closed_ends_after_one_second_not_the_full_pause():
    """「幫我把筆拿過來，我要寫字。」: not a parsed command, but finished; the reply starts 0.5 s sooner."""
    loud, quiet = 0.03, 0.001
    frames = [(bytes(3200), rms) for rms in [quiet] * 6 + [loud] * 20 + [quiet] * 40]

    def endpoint(samples):
        return dict(complete=None, hold=False, likely=True)
    _, took, _ = live_capture(frames, caption_seconds=0.05, endpoint=endpoint)
    assert took < 0.6 + 2.0 + 1.0 + 0.4          # speech ends at 2.6 s, then ~1.0 s (was 1.5 s)


def test_a_pause_after_a_closed_sentence_that_goes_on_keeps_the_rest():
    """The speaker resumes 0.7 s into the pause: the likely-end timer restarts and nothing is cut."""
    loud, quiet = 0.03, 0.001
    levels = [quiet] * 6 + [loud] * 10 + [quiet] * 7 + [loud] * 10 + [quiet] * 30
    frames = [(bytes(3200), rms) for rms in levels]
    checks = []

    def endpoint(samples):
        checks.append(len(samples))
        return dict(complete=None, hold=False, likely=True)
    samples, _, _ = live_capture(frames, caption_seconds=0.05, endpoint=endpoint)
    assert len(samples) / 1600 >= 10 + 7 + 10


def test_the_likely_endpoint_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("PROJECT_A_LIKELY_ENDPOINT_SECONDS", "0")
    loud, quiet = 0.03, 0.001
    frames = [(bytes(3200), rms) for rms in [quiet] * 6 + [loud] * 20 + [quiet] * 40]
    _, took, _ = live_capture(frames, caption_seconds=0.05,
                              endpoint=lambda samples: dict(complete=None, hold=False, likely=True))
    assert took >= 0.6 + 2.0 + 1.4


@pytest.mark.parametrize("text, complete", [("桌面上現在有甚麼？", True), ("你可以幫我做甚麼？", True),
                                            ("筆在哪裡", True), ("我的筆", False), ("幫我把", False)])
def test_question_forms_end_early(text, complete):
    from project_a_llm.chat_audio_worker import complete_sentence
    assert complete_sentence(text, (), None) is complete
