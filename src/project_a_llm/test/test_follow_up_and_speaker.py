"""The voice conversation goes on after an answer, and its speaker is one steady judgement per sentence
(2026-12-20: every answer ended in standby, and a long sentence got 「無法確認」)."""
import queue
import subprocess
import sys
import textwrap
import threading
import time
from types import SimpleNamespace

import pytest

from project_a_llm.chat_node import ChatNode
from project_a_llm.chat_voice import VoiceLoop
from project_a_llm.speaker_identity import IdentityCache


def feed(cache, at, user, side="B", held=False, repeat=False, scores=None):
    """One answer of ~/jarvis_voiceprint/vp_core.py: recognition, direction, then both together."""
    stamp = dict(source="voice_detect", mono=at, timestamp=1_797_000_000 + at)
    scores = scores or {"U_A": 0.55 if user == "U_A" else 0.1, "U_B": 0.55 if user == "U_B" else 0.1}
    cache.update_feature(dict(stamp, status="recognized" if user else "unknown", user_id=user, held=held,
                              repeat=repeat, scores=scores, score=max(scores.values()), threshold=0.4))
    cache.update_feature(dict(stamp, status="ok" if side else "ambiguous", location=side or "none",
                              azimuth_deg=None, repeat=repeat), direction=True)
    cache.update(dict(stamp, user_id=user or "none", location=side or "none"))


def jarvis(cache, source="auto"):
    fake = SimpleNamespace(speaker_identity=cache, conversation_speaker=None, woken_at=None, sessions={},
                           lock=threading.RLock(), get_parameter=lambda name: SimpleNamespace(value=source))
    fake.context = lambda start, end: ChatNode.speaker_context(fake, 1_797_000_000 + end, end, start)
    return fake


def test_a_sentence_is_judged_by_all_its_answers_not_by_the_newest():
    cache = IdentityCache()
    feed(cache, 9.0, "U_B", "A")                                    # before this sentence
    for at in (10.5, 10.7, 10.9, 11.1):
        feed(cache, at, "U_A", "A")
    feed(cache, 11.3, "U_A", "")
    feed(cache, 11.5, "U_B", "B")                                   # one jump right at the end
    result = jarvis(cache).context(10.0, 11.6)
    assert (result["user_id"], result["location"], result["delivery_location"]) == ("U_A", "A", "Place_L")
    assert result["votes"] == {"U_A": 5, "U_B": 1} and "scores" not in result


def test_repeats_of_an_old_answer_are_not_votes():
    cache = IdentityCache()
    for at in (10.5, 10.7):
        feed(cache, at, "U_B", "B")
    for at in (11.0, 11.5, 12.0, 12.5):
        feed(cache, at, "U_A", "A", held=True, repeat=True)
    assert jarvis(cache).context(10.0, 12.6)["user_id"] == "U_B"


def test_a_sentence_whose_recording_ended_late_still_has_its_speaker():
    # 16:22:16: the last clear voice was 9 s before the end of the recording -> "unavailable" -> 「無法確認」.
    cache = IdentityCache()
    for at in (100.5, 101.0, 107.5):
        feed(cache, at, "U_A")
    feed(cache, 112.5, "", "", repeat=True)                         # the held identity ran out
    assert cache.snapshot(speech_ended_at=1_797_000_116.5, speech_ended_mono=116.5, now=1_797_000_120.0,
                          now_mono=120.0, require_live_match=True)["user_id"] == ""   # the old reading
    assert jarvis(cache).context(100.0, 116.5)["user_id"] == "U_A"


def test_the_accepted_person_stays_until_standby_and_a_clear_new_voice_replaces_them():
    node = jarvis(IdentityCache())
    assert node.context(10.0, 12.0)["status"] == "unavailable"      # nobody accepted yet: nothing is made up
    node.conversation_speaker = dict(user_id="U_A", location="A", delivery_location="Place_L", status="recognized",
                                     source="voice_detect", profile_id="U_A")
    kept = node.context(20.0, 22.0)                                 # too short or too quiet to judge
    assert (kept["user_id"], kept["status"], kept["delivery_location"], kept["kept"]) == (
        "U_A", "recognized", "Place_L", True)
    feed(node.speaker_identity, 31.0, "U_B", "B")
    assert node.context(30.0, 32.0)["user_id"] == "U_B"             # a new sentence, a new judgement
    for at in (41.0, 41.2, 41.4):                                   # unsure, but clearly not U_A
        feed(node.speaker_identity, at, "", "B", scores={"U_A": 0.04, "U_B": 0.37})
    other = node.context(40.0, 42.0)
    assert (other["user_id"], other["location"], other["kept"]) == ("U_B", "B", False)
    ChatNode.voice_event(node, "s", "listening")
    assert node.conversation_speaker
    ChatNode.voice_event(node, "s", "waiting_wake")                 # standby
    assert node.conversation_speaker is None and node.context(50.0, 52.0)["user_id"] == ""


def test_whoever_said_the_wake_word_counts_until_the_first_clear_sentence():
    node = jarvis(IdentityCache())
    now = time.monotonic()
    feed(node.speaker_identity, now - 0.4, "U_B", "B")
    ChatNode.voice_event(node, "s", "wake", keyword="Jarvis")
    assert node.context(now + 5, now + 7)["user_id"] == "U_B"
    ChatNode.voice_event(node, "s", "waiting_wake")
    ChatNode.voice_event(node, "s", "wake", keyword="Jarvis", manual=True)  # a key press says nothing about who
    assert node.context(now + 5, now + 7)["user_id"] == ""


@pytest.fixture(autouse=True)
def ros_is_up(monkeypatch):
    monkeypatch.setattr("project_a_llm.chat_node.rclpy.ok", lambda: True)


# ---- the loop: what happens after an answer -------------------------------------------------------

FAKE_ASR = textwrap.dedent('''
    import json, sys, time
    def emit(**f): print(json.dumps(f, ensure_ascii=False), flush=True)
    emit(phase="ready", device="cpu")
    said, woken = ["我的筆在哪裡", "那橡皮擦呢"], 0
    for line in sys.stdin:
        cmd = json.loads(line)
        if cmd.get("op") == "wake" and cmd.get("enabled") and not woken:
            woken = 1; time.sleep(0.2); emit(phase="wake")
        elif cmd.get("op") == "listen":
            emit(phase="listening"); time.sleep(0.2)
            if said:
                emit(phase="transcript", text=said.pop(0), speech_ended_at=1.0, speech_ended_mono=9.0,
                     speech_started_mono=7.0)
            else:
                emit(phase="empty", max_rms=0.0)
''')


def conversation(tmp_path, monkeypatch, ambient, voiceprint=True, known=lambda *_: True):
    """Say the wake word once, then two sentences. Returns (what Jarvis was asked, voice events, seconds shown)."""
    monkeypatch.setenv("PROJECT_A_WAKE_CHIME", "0")
    monkeypatch.setenv("PROJECT_A_VOICE_PRELOAD", "0")
    script = tmp_path / "fake_asr.py"
    script.write_text(FAKE_ASR, encoding="utf-8")
    asked, events, shown, session = [], [], [], dict(busy=False, phase="idle", turns=[])
    fake = SimpleNamespace(lock=threading.RLock(), sessions={"s": session}, known_voice=known,
                           voiceprint_running=lambda: voiceprint)

    def submit(sid, text, think, **extra):
        asked.append((text, extra))
        session["turns"].append(dict(turn_id="t%d" % len(asked), content="好的。", final="好的。", error=""))
        return "t%d" % len(asked)
    fake.submit = submit
    v = VoiceLoop(fake)
    fake.voice_event = lambda sid, phase, **f: (events.append(phase), phase == "listening" and shown.append(
        v.snapshot("s").get("listen_seconds_left")))
    v.sid, v.spec, v.idle_seconds = "s", ("python",), 2.0
    v.tts = SimpleNamespace(warm_up=lambda: None, status=lambda: {})
    v.speak = lambda text, phase="notice", interruptible=False: True

    def spawn(spec):
        proc = subprocess.Popen([sys.executable, "-u", str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                text=True, start_new_session=True)
        holder = dict(proc=proc, events=queue.Queue(), spec=spec, ready=False)
        threading.Thread(target=v.read_worker, args=(holder,), daemon=True).start()
        return holder
    v.spawn_worker = spawn
    v.status.update(active=True)
    v.telemetry(dict(ambient_dbfs=ambient))
    thread = threading.Thread(target=v.run, args=("python", False, "", "", None), daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and events.count("waiting_wake") < 2 and thread.is_alive():
        time.sleep(0.05)
    v.stop_event.set()
    thread.join(timeout=10)
    return asked, events, shown


def test_after_an_answer_jarvis_keeps_listening_and_says_how_long(tmp_path, monkeypatch):
    asked, events, shown = conversation(tmp_path, monkeypatch, ambient=-40.1)   # this lab, measured 16:29
    assert [text for text, _ in asked] == ["我的筆在哪裡", "那橡皮擦呢"]
    assert asked[0][1]["speech_started_mono"] == 7.0
    assert "noisy_wake_only" not in events
    assert events.index("idle_timeout") > events.index("listening")             # standby only after the quiet time
    assert all(isinstance(left, int) and 0 <= left <= 2 for left in shown)


def test_in_a_crowd_only_registered_voices_can_follow_up(tmp_path, monkeypatch):
    asked, events, _ = conversation(tmp_path, monkeypatch, ambient=-20.0, known=lambda *_: False)
    assert [text for text, _ in asked] == ["我的筆在哪裡"] and "other_voice" in events   # after the wake word: always


def test_in_a_crowd_without_voiceprint_the_wake_word_is_needed_again(tmp_path, monkeypatch):
    asked, events, _ = conversation(tmp_path, monkeypatch, ambient=-20.0, voiceprint=False)
    assert len(asked) == 1 and "noisy_wake_only" in events
