"""Speech during a notice (2026-12-19 night): 「Jarvis」 and the stop words get through while Jarvis
reads a notice, and a command that starts during a notice is kept instead of lost, without taking
Jarvis's own voice (echo from the loudspeaker) for the person."""
import json
import queue
import threading
import time

import numpy as np

from project_a_llm import chat_audio_worker as worker
from project_a_llm.chat_audio_worker import AudioInput, echo_share, strip_echo


def monitor(transcripts, *, notice=True, spoken="員工A，立可帶已經幫你拿好了。", frames=30):
    """Run the barge monitor over loud frames; each transcription returns the next text given."""
    mic = AudioInput.__new__(AudioInput)
    mic.np, mic.error, mic.noise_rms, mic.ambient_rms, mic.floor_rms = np, None, 0.0006, 0.0, 0.002
    mic.condition, mic.frames, mic.seq, mic.wake_seq, mic.wake_at = threading.Condition(), [], 0, 0, 0
    mic.notice_speech = None
    events, commands, texts = [], queue.Queue(), list(transcripts)
    original = worker.emit
    worker.emit = lambda phase, **fields: events.append(dict(phase=phase, **fields))

    def feed():
        for i in range(1, frames + 1):
            time.sleep(0.02)
            with mic.condition:
                mic.frames.append((i, (np.ones(1600) * 2000).astype("<i2").tobytes(), 0.06))
                mic.seq = i
                mic.condition.notify_all()
        time.sleep(0.3)
        commands.put("stop")
    threading.Thread(target=feed, daemon=True).start()
    try:
        mic.barge_monitor(commands, spoken, lambda samples: texts.pop(0) if texts else "", None, notice)
    finally:
        worker.emit = original
    return mic, events


def test_the_name_during_a_notice_wakes_and_keeps_the_command_from_there():
    mic, events = monitor(["賈維斯，把筆拿過來"])
    wake = [e for e in events if e["phase"] == "barge_word" and e["command"] == "wake"]
    assert wake and wake[0]["word"] == "賈維斯"
    assert mic.wake_at > 0 and mic.wake_seq < mic.seq      # the next capture starts at the name


def test_jarvis_own_words_during_a_notice_are_neither_a_wake_nor_a_command():
    mic, events = monitor(["員工A立可帶已經幫你拿好了", "立可帶已經幫你"])
    assert not [e for e in events if e["phase"] in ("barge_word", "notice_speech")]
    assert mic.notice_speech is None


def test_someone_talking_during_a_notice_is_remembered_for_the_next_capture():
    mic, events = monitor(["", "我先離開一下"])
    assert [e for e in events if e["phase"] == "notice_speech"]
    seq, at, own = mic.notice_speech
    assert 0 <= seq < mic.seq and "立可帶" in own


def test_the_stop_monitor_outside_a_notice_ignores_the_name():
    mic, events = monitor(["Jarvis 把筆拿過來"], notice=False)
    assert not [e for e in events if e["phase"] == "barge_word"]


def test_echo_is_stripped_from_a_transcript_that_began_during_a_notice():
    own = "員工A，立可帶已經幫你拿好了，用完記得還給員工B。"
    assert strip_echo("立可帶已經幫你拿好了，我先離開一下。", own) == "我先離開一下。"
    assert strip_echo("我先離開一下。", own) == "我先離開一下。"
    assert strip_echo("我先離開一下，用完記得還給員工B。", own) == "我先離開一下，"   # echo after the words too
    assert strip_echo("員工B回復：桌上現在有甚麼？", "員工A，員工B回覆同意了。") == "桌上現在有甚麼？"
    assert echo_share("用完記得還給員工B", own) > 0.9 and echo_share("我先離開一下", own) < 0.2


def make_voice():
    from test_voice_mute import make_loop
    v, voice_events, synthesized, _ = make_loop()
    v.sid = "s"
    v.stop_event = threading.Event()
    v.status["phase"] = "notice"
    return v, voice_events


def test_the_voice_loop_cuts_a_notice_on_the_name_and_listens():
    v, voice_events = make_voice()
    v.on_barge_word("wake", "Jarvis", "jarvis 把筆拿過來")
    assert v.notice_wake and v.wake_event.is_set()
    assert any(e["kind"] == "notice_wake" for e in voice_events)


def test_a_stop_word_cuts_a_notice_without_pausing_anything():
    v, voice_events = make_voice()
    v.barge_hold = False
    v.on_barge_word("stop", "停", "停")
    assert v.wake_event.is_set() and v.barge_word == ""


def test_queued_notices_after_one_cut_short_wait_for_the_next_pause():
    v, voice_events = make_voice()
    said = []

    def speak(text, phase="notice", interruptible=False):
        said.append(text)
        v.notice_wake = True
        return False
    v.speak = speak
    v.pending_announcements = ["第一則。", "第二則。", "第三則。"]
    v.speak_announcements()
    assert said == ["第一則。"] and v.pending_announcements == ["第二則。", "第三則。"]


def test_notice_listening_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("PROJECT_A_NOTICE_LISTEN", "0")
    v, voice_events = make_voice()
    v.barge_hold = False
    v.on_barge_word("wake", "Jarvis", "jarvis")
    assert not getattr(v, "notice_wake", False) and not v.wake_event.is_set()


def wake_monitor(transcripts, frames=40):
    """Run the ASR wake monitor over loud frames while waiting for the wake word."""
    mic = AudioInput.__new__(AudioInput)
    mic.np, mic.error, mic.noise_rms, mic.ambient_rms, mic.floor_rms = np, None, 0.0006, 0.0, 0.002
    mic.condition, mic.frames, mic.seq, mic.wake_seq, mic.wake_at = threading.Condition(), [], 0, 0, 0
    mic.kws_lock, mic.enabled, mic.hit_count, mic.last_hit = threading.Lock(), True, 0, 0
    mic.spotter = type("S", (), {"keyword": "Jarvis"})()
    events, commands, texts = [], queue.Queue(), list(transcripts)
    original = worker.emit
    worker.emit = lambda phase, **fields: events.append(dict(phase=phase, **fields))

    def feed():
        for i in range(1, frames + 1):
            time.sleep(0.02)
            with mic.condition:
                mic.frames.append((i, (np.ones(1600) * 2000).astype("<i2").tobytes(), 0.06))
                mic.seq = i
                mic.condition.notify_all()
        time.sleep(0.6)
        commands.put("next")
    threading.Thread(target=feed, daemon=True).start()
    try:
        mic.wake_monitor(commands, lambda samples: texts.pop(0) if texts else "", step=0.1)
    finally:
        worker.emit = original
    return mic, events


def test_the_recogniser_hearing_the_name_wakes_and_keeps_the_whole_sentence(monkeypatch):
    monkeypatch.setenv("PROJECT_A_ASR_WAKE_CONFIRM", "1")   # one check is enough with this setting
    mic, events = wake_monitor(["", "Jarvis，我的筆在哪裡"])
    wakes = [e for e in events if e["phase"] == "wake"]
    assert len(wakes) == 1 and wakes[0]["source"] == "asr"
    assert not mic.enabled and mic.wake_at > 0 and mic.wake_seq < mic.seq


def test_speech_without_the_name_does_not_wake():
    mic, events = wake_monitor(["今天天氣很好", "我們去吃午餐", "把那個箱子搬過去"])
    assert not [e for e in events if e["phase"] == "wake"] and mic.enabled


def test_the_asr_wake_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("PROJECT_A_ASR_WAKE", "0")
    source = open(worker.__file__, encoding="utf-8").read()
    # on by default with a GPU, off by default on a CPU-only PC (a check takes ~2 s there)
    assert '"PROJECT_A_ASR_WAKE", "1" if str(device).startswith("cuda") else "0") != "0"' in source


def test_the_key_during_a_notice_stops_it_and_the_next_capture_is_push_to_talk():
    v, voice_events = make_voice()
    v.status["active"] = True
    v.muted = False
    v.manual_wake("s")
    assert v.wake_event.is_set() and v.notice_stopped
    assert time.monotonic() - v.manual_wake_at < 1     # the next listen is forced, from the press


def test_the_name_inside_a_sentence_once_does_not_wake():
    """A one-off misrecognition (2026-12-19 corpus: 「让 Jarvis 爬去爬山吧」 in 6 min of babble) does not wake."""
    mic, events = wake_monitor(["让 Jarvis 爬去爬山吧", "", "", "今天天氣很好"])
    assert not [e for e in events if e["phase"] == "wake"]


def test_the_name_as_a_call_wakes_at_once_and_twice_in_a_row_also_wakes():
    for texts in (["Jarvis，我的筆在哪裡"], ["嘿 賈維斯 清理桌面"], ["我說贾维斯幫"], ["我說贾维斯幫", "我說贾维斯幫我"]):
        mic, events = wake_monitor(texts)
        woke = bool([e for e in events if e["phase"] == "wake"])
        assert woke is (texts != ["我說贾维斯幫"]), texts


def test_two_in_a_row_mode_ignores_a_single_call(monkeypatch):
    monkeypatch.setenv("PROJECT_A_ASR_WAKE_CONFIRM", "2")
    mic, events = wake_monitor(["Jarvis，我的筆在哪裡"])
    assert not [e for e in events if e["phase"] == "wake"]


def test_an_ignored_wake_switches_listening_for_the_name_back_on():
    """The spotter fired but the voice loop did not take it (no next command): not deaf afterwards."""
    mic = AudioInput.__new__(AudioInput)
    mic.np, mic.error, mic.noise_rms, mic.ambient_rms, mic.floor_rms = np, None, 0.0006, 0.0, 0.002
    mic.condition, mic.frames, mic.seq, mic.wake_seq, mic.wake_at = threading.Condition(), [], 0, 0, 0
    mic.kws_lock, mic.enabled, mic.hit_count, mic.last_hit = threading.Lock(), False, 0, 0   # the spotter just fired
    mic.spotter = type("S", (), {"keyword": "Jarvis", "reset": lambda self: None})()
    commands, events = queue.Queue(), []
    original = worker.emit
    worker.emit = lambda phase, **fields: events.append(dict(phase=phase, **fields))
    threading.Timer(0.6, lambda: commands.put("next")).start()
    try:
        mic.wake_monitor(commands, lambda samples: "", rearm_seconds=0.3)
    finally:
        worker.emit = original
    assert mic.enabled and [e for e in events if e["phase"] == "warning"]
