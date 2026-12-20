"""Operator-page hooks: say typed replies aloud without the speech worker, and mute/unmute the
microphones without unloading the speech model."""
import queue
import subprocess
import sys
import textwrap
import threading
import time
import wave
from types import SimpleNamespace

import pytest

from project_a_llm.chat_voice import VoiceLoop


def write_wav(path, seconds=0.05):
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(24000)
        out.writeframes(b"\0\0" * int(24000 * seconds))


def make_loop(sessions=None):
    events = []
    node = SimpleNamespace(lock=threading.RLock(), sessions=sessions or {"s": {"busy": False, "turns": []}},
                           voice_event=lambda sid, kind, **f: events.append(dict(kind=kind, sid=sid, **f)))
    v = VoiceLoop(node)
    synthesized, played = [], []
    v.tts = SimpleNamespace(
        synthesize_to_file=lambda text, wav, overrides=None: (synthesized.append(text), write_wav(wav)),
        warm_up=lambda: None, status=lambda: {})

    def play(command):
        played.append(command[-1])
        return not v.speaker.cancelled.wait(0.05)
    v.speaker.play = play
    return v, events, synthesized, played


def wait_for(cond, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_speak_while_voice_was_never_started():
    v, events, synthesized, played = make_loop()
    assert v.worker is None and not v.status["active"]
    v.say("好的，我現在去拿筆。筆已經拿到桌面了。", "s")
    assert wait_for(lambda: any(e["kind"] == "say_end" for e in events))
    assert synthesized == ["好的，我現在去拿筆。", "筆已經拿到桌面了。"]  # one sentence at a time, cache-friendly
    assert len(played) == 2 and events[-1]["completed"] is True


def test_typed_turn_reply_is_said_when_the_turn_finishes():
    sessions = {"s": {"busy": True, "turns": [{"turn_id": "t1", "final": "", "content": "", "error": ""}]}}
    v, events, synthesized, _ = make_loop(sessions)
    v.say_reply("s", "t1")
    time.sleep(0.3)
    assert synthesized == []  # still thinking: nothing said yet
    with v.node.lock:
        sessions["s"]["turns"][0]["final"] = "您的筆目前在 A1 儲位。"
        sessions["s"]["busy"] = False
    assert wait_for(lambda: synthesized == ["您的筆目前在 A1 儲位。"])


def test_cancel_cuts_the_sentence_and_drops_the_queue():
    v, events, synthesized, played = make_loop()
    v.speaker.play = lambda command: (played.append(command[-1]), not v.speaker.cancelled.wait(5))[1]
    v.say("第一句。第二句。第三句。", "s")
    v.say("排隊的下一段。", "s")
    assert wait_for(lambda: len(played) == 1)
    started = time.monotonic()
    v.speaker.cancel()
    assert wait_for(lambda: not v.speaker.busy())
    assert time.monotonic() - started < 1.0 and len(played) == 1 and "排隊的下一段。" not in synthesized


def test_announcements_follow_the_voice_state():
    v, events, synthesized, _ = make_loop()
    v.announce("員工A，員工B回覆同意了。")
    time.sleep(0.2)
    assert synthesized == []  # voice off and keyboard mode never used: unchanged (silent)
    v.status.update(active=True)
    v.announce("排隊等語音迴圈說。")
    assert v.pending_announcements == ["排隊等語音迴圈說。"] and synthesized == []  # normal voice path
    v.sid = "s"
    v.set_muted("s", True)
    assert v.pending_announcements == []
    v.announce("員工A，員工B回覆同意了，我現在幫你拿筆芯盒。")
    assert wait_for(lambda: synthesized == ["員工A，員工B回覆同意了，我現在幫你拿筆芯盒。"])
    v.status.update(active=False)
    v.muted = False
    v.say("鍵盤模式。", "s")
    v.announce("語音關著也會說。")
    assert wait_for(lambda: "語音關著也會說。" in synthesized)


def test_muted_ignores_wake_and_push_to_talk():
    v, events, _, _ = make_loop()
    v.sid = "s"
    v.status.update(active=True, phase="waiting_wake")
    v.command = lambda **data: None
    v.set_muted("s", True)
    assert v.snapshot("s")["muted"] is True
    assert not v.on_wake()
    with pytest.raises(ValueError, match="靜音"):
        v.manual_wake("s")
    v.set_muted("s", False)
    assert v.on_wake()


def test_typed_turns_are_accepted_while_muted_and_refused_while_listening():
    from project_a_llm.chat_node import ChatNode

    class Reached(Exception):
        pass
    voice = SimpleNamespace(status={"active": True}, muted=False, snapshot=lambda sid: {})
    fake = SimpleNamespace(voice=voice, lock=threading.RLock(), sessions={"s": {}},
                           capacity=SimpleNamespace(acquire=lambda blocking=False: (_ for _ in ()).throw(Reached())))
    with pytest.raises(ValueError, match="語音對話進行中"):
        ChatNode.submit(fake, "s", "我的筆在哪裡", False)
    voice.muted = True
    with pytest.raises(Reached):  # past the voice check: the turn would run
        ChatNode.submit(fake, "s", "我的筆在哪裡", False)
    voice.status["active"] = False
    voice.muted = False
    with pytest.raises(Reached):
        ChatNode.submit(fake, "s", "我的筆在哪裡", False)


FAKE_ASR = textwrap.dedent('''
    import json, sys, time
    def emit(**f): print(json.dumps(f, ensure_ascii=False), flush=True)
    emit(phase="ready", device="cpu")
    for line in sys.stdin:
        cmd = json.loads(line)
        print(json.dumps({"phase": "cmd", "cmd": cmd}), file=sys.stderr, flush=True)
        if cmd.get("op") == "wake" and cmd.get("enabled"):
            time.sleep(0.3); emit(phase="wake")
        elif cmd.get("op") == "listen":
            time.sleep(0.2); emit(phase="empty", max_rms=0.0)
''')


def test_mute_survives_a_turn_and_unmute_restores_the_wake_word(tmp_path, monkeypatch):
    monkeypatch.setenv("PROJECT_A_WAKE_CHIME", "0")
    monkeypatch.setenv("PROJECT_A_VOICE_PRELOAD", "0")
    script = tmp_path / "fake_asr.py"
    script.write_text(FAKE_ASR, encoding="utf-8")
    sessions = {"s": {"busy": False, "turns": [{"turn_id": "t1", "final": "好的。", "content": "", "error": ""}]}}
    v, events, synthesized, _ = make_loop(sessions)
    v.sid, v.spec, v.idle_seconds = "s", ("python",), 0.5
    spoken = []
    v.speak = lambda text, phase, interruptible=False: spoken.append(text) or True

    def spawn(spec):
        proc = subprocess.Popen([sys.executable, "-u", str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, start_new_session=True)
        holder = dict(proc=proc, events=queue.Queue(), spec=spec, ready=False)
        threading.Thread(target=v.read_worker, args=(holder,), daemon=True).start()
        return holder
    v.spawn_worker = spawn
    v.status["active"] = True
    thread = threading.Thread(target=v.run, args=("python", False, "", "", None), daemon=True)
    thread.start()
    try:
        assert wait_for(lambda: any(e["kind"] == "wake" for e in events), 10)  # normal wake works
        v.set_muted("s", True)
        assert wait_for(lambda: v.status.get("phase") == "muted", 5)
        wakes = sum(e["kind"] == "wake" for e in events)
        v.say_reply("s", "t1")  # a typed turn finishes while muted
        assert wait_for(lambda: synthesized == ["好的。"])
        time.sleep(1.0)
        assert v.muted and v.status["phase"] == "muted"  # mute survives the turn
        assert sum(e["kind"] == "wake" for e in events) == wakes  # no wake word while muted
        unmuted_at = time.monotonic()
        v.set_muted("s", False)
        assert wait_for(lambda: sum(e["kind"] == "wake" for e in events) > wakes, 3)
        assert time.monotonic() - unmuted_at < 1.5  # back within about a second (0.3 s is the fake's own delay)
        assert thread.is_alive() and v.worker is not None and v.worker.poll() is None  # never reloaded
    finally:
        v.stop_event.set()
        thread.join(timeout=10)


def test_wake_threshold_can_be_changed_live_and_is_kept(tmp_path, monkeypatch):
    """The threshold can be tried on site from the page: sent to the running worker at once, kept
    for the next start, and an explicit PROJECT_A_WAKE_THRESHOLD still wins at launch."""
    from project_a_llm import chat_voice
    monkeypatch.setattr(chat_voice, "WAKE_SETTINGS", tmp_path / "voice_settings.json")
    monkeypatch.delenv("PROJECT_A_WAKE_THRESHOLD", raising=False)
    assert chat_voice.default_wake_threshold() == 0.15
    v, events, _, _ = make_loop()
    sent = []
    v.command = lambda **data: sent.append(data)
    v.sid = "s"
    v.spec = ("py", "src", "label", ["cmd"], 0.25, "Jarvis")
    assert v.set_wake_threshold(0.15) == 0.15
    assert sent == [dict(op="threshold", value=0.15)]
    assert v.spec[4] == 0.15 and chat_voice.default_wake_threshold() == 0.15
    assert events[-1]["kind"] == "threshold" and v.snapshot("other")["wake_threshold"] == 0.15
    for bad in (0, 1.5, True, "0.2", None):
        with pytest.raises(ValueError):
            v.set_wake_threshold(bad)
    monkeypatch.setenv("PROJECT_A_WAKE_THRESHOLD", "0.3")
    assert chat_voice.default_wake_threshold() == 0.3
    v.set_wake_threshold(0.2)  # a page change also overrides the launch setting
    assert chat_voice.default_wake_threshold() == 0.2


def test_worker_applies_a_threshold_command_before_and_after_the_mic_opens(tmp_path):
    """The ASR worker takes {"op": "threshold"} at once: before the mic opens it becomes the value
    the spotter is built with; afterwards the spotter is rebuilt in place."""
    import project_a_llm.chat_audio_worker as worker
    calls = []
    spotter = SimpleNamespace(set_threshold=lambda value: calls.append(value))
    audio = worker.AudioInput.__new__(worker.AudioInput)
    audio.kws_lock, audio.spotter = threading.Lock(), spotter
    audio.set_wake_threshold(0.15)
    assert calls == [0.15]
    source = open(worker.__file__, encoding="utf-8").read()
    assert '"op": "threshold"' in source and 'os.environ["PROJECT_A_WAKE_THRESHOLD"]' in source


def test_queued_announcement_is_checked_again_right_before_it_is_spoken():
    v, events, _, _ = make_loop()
    v.status.update(active=True, phase="listening")
    v.stop_event = threading.Event()
    v.sid = "s"
    spoken = []
    v.speak = lambda text, phase="notice", interruptible=False: spoken.append(text)
    answered = {"yes": False}
    v.announce("員工B沒有回應，我改傳訊息問他，員工A請稍等。", valid=lambda: not answered["yes"])
    v.announce("還在等員工B回覆。", valid=lambda: True)
    v.announce("檢查出錯也照念。", valid=lambda: 1 / 0)
    v.announce("一般提醒（沒有檢查）。")
    answered["yes"] = True      # the owner answered while the notices were waiting
    assert v.speak_announcements() is True
    assert spoken == ["還在等員工B回覆。", "檢查出錯也照念。", "一般提醒（沒有檢查）。"]
    dropped = [e for e in events if e["kind"] == "announcement_dropped"]
    assert [e["text"] for e in dropped] == ["員工B沒有回應，我改傳訊息問他，員工A請稍等。"]
    assert v.pending_announcements == []


def test_announcement_said_at_once_while_muted_is_also_checked():
    v, events, synthesized, _ = make_loop()
    v.status.update(active=True, phase="muted")
    v.muted, v.sid = True, "s"
    v.announce("員工B沒有回應，我改傳訊息問他。", valid=lambda: False)
    v.announce("員工B回覆同意了。", valid=lambda: True)
    assert wait_for(lambda: any(e["kind"] == "say_end" for e in events))
    assert synthesized == ["員工B回覆同意了。"]
    assert [e["text"] for e in events if e["kind"] == "announcement_dropped"] == ["員工B沒有回應，我改傳訊息問他。"]


def test_floor_busy_covers_recording_recognising_and_speaking_but_not_idle_listening():
    v, _, _, _ = make_loop()
    for phase, busy in (("listening", False), ("waiting_wake", False), ("recording", True),
                        ("recognizing", True), ("processing", True), ("speaking_final", True), ("notice", True)):
        v.status.update(active=True, phase=phase)
        assert v.floor_busy() is busy, phase
    v.status.update(active=False, phase="off")
    assert not v.floor_busy()
    v.speaker.say("回覆朗讀中。")
    assert v.floor_busy()        # the typed-turn speaker counts too
