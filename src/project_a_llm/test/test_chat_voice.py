"""Wake admission, task end, progress and playback cancellation checks."""
import json
import subprocess
import threading
from types import SimpleNamespace
import pytest
from project_a_llm.chat_voice import VoiceLoop, normalize_utterance, task_finished
from project_a_llm.chat_core import Ollama, run_turn


def voice():
    node = SimpleNamespace(lock=threading.RLock(), voice_event=lambda *a, **k: None,
        sessions={"s": {"busy": False, "phase": "idle", "turns": [
            {"turn_id": "t", "final": "筆在 A", "content": "", "error": ""}]}})
    result = VoiceLoop(node)
    result.sid = "s"
    return result


@pytest.mark.parametrize("phase,accepted", [("waiting_wake", True), ("speaking_final", True),
    ("interruption_reply", False), ("progress_speech", False), ("notice", False),
    ("processing", False), ("recognizing", False)])
def test_wake_only_standby_or_final_playback(phase, accepted):
    v = voice()
    v.status.update(phase=phase, interruptible=phase == "speaking_final")
    assert v.on_wake() is accepted
    assert v.wake_event.is_set() is accepted


def test_noninterruptible_final_playback_rejects_wake():
    v = voice()
    v.status.update(phase="speaking_final", interruptible=False)
    assert not v.on_wake()
    assert not v.wake_event.is_set()


def test_name_prefix_and_task_end():
    assert normalize_utterance("Hey Computer，我的筆在哪？", "Computer") == "我的筆在哪？"
    assert normalize_utterance("Hey Jarvis，我的筆在哪？") == "我的筆在哪？"
    assert normalize_utterance("Jarvis") == ""
    assert task_finished("任務結束。")
    assert task_finished("好的，任務結束，謝謝。")
    assert not task_finished("任務結束是什麼意思？")

@pytest.mark.parametrize("text", ["結束工作", "任務完成", "好，就這樣就好。", "好的，今天先到這裡。", "任务完成了"])
def test_explicit_voice_close_phrases(text):
    assert task_finished(text)


@pytest.mark.parametrize("text", ["任務完成了嗎？", "先不要結束工作", "好，就這樣就好，另外幫我查筆在哪裡", "謝謝"])
def test_open_conversation_phrases(text):
    assert not task_finished(text)


def test_model_can_end_a_voice_turn_without_using_workbench(monkeypatch):
    model = Ollama("test")
    monkeypatch.setattr(model, "ends_voice_conversation", lambda phrase: True)
    monkeypatch.setattr(model, "stream", lambda *args: pytest.fail("A closed turn needs no second model call"))
    group = run_turn(model, [], "目前沒有別的事情要請你處理了。", "", False,
                     lambda *args: pytest.fail("Closing should not reach a workbench tool"),
                     lambda *args, **kwargs: None, voice=True)
    assert group[-1]["end_voice_conversation"] is True


def test_explicit_close_disables_always_listening_and_allows_next_wake():
    v = voice()
    v.always_listen = True
    spoken = []
    v.speak = lambda text, *args: spoken.append(text)
    v.finish_conversation("結束工作", "phrase")
    assert not v.always_listen
    assert not v.status["always_listen"]
    assert v.status["phase"] == "task_finished"
    assert spoken == ["好的，我回到待機。"]
    def command(**data):
        if data == {"op": "wake", "enabled": True}:
            assert v.status["phase"] == "waiting_wake"
            assert v.on_wake()
    v.command = command
    assert v.wait_for_wake()
    assert v.status["phase"] == "awakened"


def test_slow_model_announces_once():
    v = voice()
    v.node.sessions["s"]["busy"] = True
    spoken = []
    v.speak = lambda text, *a, **k: spoken.append(text)
    threading.Timer(4.4, lambda: v.node.sessions["s"].update(busy=False)).start()
    assert v.wait_for_answer("t")["final"] == "筆在 A"
    assert spoken == ["我還在處理，請稍等一下。"]


def test_stop_drops_pending_speech():
    v = voice()
    v.stop_event.set()
    assert v.wait_for_answer("t") is None
    assert v.speak("不應播出") is False


def test_interrupt_kills_playback_process(monkeypatch):
    v = voice()
    killed = []
    def communicate(**kwargs):
        v.wake_event.set()
        raise subprocess.TimeoutExpired("paplay", 0.1)
    proc = SimpleNamespace(communicate=communicate, poll=lambda: None,
                           kill=lambda: killed.append(True), wait=lambda: 0)
    monkeypatch.setattr("project_a_llm.chat_voice.subprocess.Popen", lambda *a, **k: proc)
    assert v.run_process(["paplay", "test.wav"], interruptible=True) is False
    assert killed == [True]


def test_telemetry_does_not_overwrite_wake_phase():
    v = voice()
    v.status.update(active=True, phase="waiting_wake")
    v.telemetry(dict(phase="telemetry", rms=.02, confidence=None, kws_enabled=True))
    s = v.snapshot("s")
    assert s["phase"] == "waiting_wake"
    assert s["diagnostics"]["confidence"] is None
    assert s["diagnostics"]["age_seconds"] < 1
    assert v.on_wake()


@pytest.mark.parametrize("threshold,name", [(0,"Jarvis"),(1,"Jarvis"),(True,"Jarvis"),(.25,"小賈"),(.25,""),(.25,"a/b")])
def test_invalid_wake_settings_rejected(threshold, name):
    with pytest.raises(ValueError):
        voice().start("s", False, threshold, name)


def test_spoken_introduction_uses_wake_name_without_enabling_detection():
    v = voice()
    v.wake_name = "Computer"
    commands, synthesized, played = [], [], []
    v.command = lambda **data: commands.append(data)
    v.synthesize_segment = lambda text, wav, interruptible=False: (
        synthesized.append((text, interruptible)) or True)
    v.run_process = lambda cmd, data=None, interruptible=False, timeout=None: (
        played.append(interruptible) or True)

    assert v.speak("我是 Computer，你的智慧工作台助理。", "speaking_final", interruptible=True)
    assert synthesized == [("我是 Computer，你的智慧工作台助理。", False)]
    assert played == [False]
    assert all(not call["enabled"] for call in commands)
    synthesized.clear()
    played.clear()
    assert v.speak("請叫 Computer。", "speaking_final", interruptible=True)
    assert synthesized == [("請叫 助理。", True)]
    assert played == [True]


def test_pipelined_multi_clause_stops_on_interruption():
    v = voice()
    segments_played = []
    v.command = lambda **data: None
    v.synthesize_segment = lambda text, wav, interruptible=False: (wav.write_bytes(b"RIFF") or True)
    def fake_play(cmd, data=None, interruptible=False, timeout=None):
        segments_played.append(cmd[-1])
        return False  # Simulate wake-word interruption during first clause
    v.run_process = fake_play
    import os
    os.environ["PROJECT_A_TTS_SPLIT_CLAUSES"] = "1"
    try:
        long_reply = "好的員工A，已經把 A 區的筆和橡皮擦放到工作檯桌面了。還需要其他幫忙嗎？"
        assert v.speak(long_reply, "speaking_final", interruptible=True) is False
        assert len(segments_played) == 1
    finally:
        os.environ.pop("PROJECT_A_TTS_SPLIT_CLAUSES", None)


def test_manual_wake_supports_standby_recovery_and_playback_interruption():
    v = voice()
    for standby_phase in ("waiting_wake", "idle_timeout", "task_finished", "wake_ready"):
        v.wake_event.clear()
        v.status.update(active=True, phase=standby_phase)
        v.manual_wake("s")
        assert v.wake_event.is_set()

    # Interruptible final speech can also be skipped/interrupted via button
    v.wake_event.clear()
    v.status.update(active=True, phase="speaking_final", interruptible=True)
    v.manual_wake("s")
    assert v.wake_event.is_set()

    # Already listening is a safe no-op rather than an error
    v.wake_event.clear()
    v.status.update(active=True, phase="listening")
    v.manual_wake("s")


def test_last_transcript_and_zero_signal_tracking():
    v = voice()
    v.status.update(active=True, phase="listening", zero_signal=False, last_transcript="")
    v.update("empty", max_rms=0.0, zero_signal=True)
    assert v.snapshot("s")["zero_signal"] is True
    v.update("transcript", text="我的筆在哪裡")
    snap = v.snapshot("s")
    assert snap["zero_signal"] is False
    assert snap["last_transcript"] == "我的筆在哪裡"


def test_face_playback_levels_are_local_to_session(tmp_path):
    import wave
    from array import array
    from project_a_llm.chat_voice import speech_levels

    wav = tmp_path / "segment.wav"
    with wave.open(str(wav), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(array("h", [0] * 640 + [-12000] * 640 + [30000] * 640).tobytes())
    assert speech_levels(wav) == [0, .5, 1]
    v = voice()

    def play(*args, **kwargs):
        current = v.snapshot("s")
        assert current["playing"] and current["speech_levels"][-1] == 1
        assert "speech_levels" not in v.snapshot("another")
        return False

    v.run_process = play
    assert not v.play_segment(["paplay"], wav, True)
    assert not v.snapshot("s")["playing"]


def test_fix_transcript_repairs_slot_names_and_variants():
    from project_a_llm.chat_voice import fix_transcript
    assert fix_transcript("把筆的預設位置改成A三。") == "把筆的預設位置改成A3。"
    assert fix_transcript("把筆芯盒放到 a 二") == "把筆芯盒放到 A2"
    assert fix_transcript("我的立可帶在哪裏？") == "我的立可帶在哪裡？"
    assert fix_transcript("放到B4，再拿A1") == "放到B4，再拿A1"
    assert fix_transcript("USB 一條、LAB 三樓") == "USB 一條、LAB 三樓"


def test_voice_waits_for_a_busy_node_instead_of_stopping(monkeypatch):
    from project_a_llm import chat_voice
    loop = chat_voice.VoiceLoop.__new__(chat_voice.VoiceLoop)
    import threading
    loop.stop_event = threading.Event()
    spoken, phases, calls = [], [], []

    class Node:
        def submit(self, sid, text, think, from_voice, speech_ended_at):
            calls.append(text)
            if len(calls) < 3:
                raise ValueError("模型正在處理上一輪，請等待完成")
            return "tid-1"
    loop.node, loop.sid = Node(), "s"
    loop.speak = lambda text, phase, **kw: spoken.append(text) or True
    loop.update = lambda phase, **kw: phases.append(phase)
    monkeypatch.setattr(loop.stop_event, "wait", lambda seconds: False)
    assert loop.submit_when_free("立可帶", False, None) == "tid-1"
    assert len(calls) == 3 and phases == ["waiting_busy"] and len(spoken) == 1

    class Bad:
        def submit(self, *a, **k):
            raise ValueError("請輸入 1–2000 字")
    loop.node, spoken[:], phases[:] = Bad(), [], []
    assert loop.submit_when_free("x", False, None) is None
    assert phases == ["rejected"] and "沒辦法處理" in spoken[0]


def test_spoken_text_hides_location_codes_and_tool_names():
    from project_a_llm.jarvis_tts import clean_spoken_text
    said = clean_spoken_text("我會呼叫 `workbench_action` 工具，把筆（P01）放到 `Workbrench`，或Place_L。放到Workbrench")
    assert "workbench_action" not in said and "Workbrench" not in said and "P01" not in said
    assert "桌面" in said and "左交付區" in said and "筆" in said


def test_set_home_with_a_leading_time_word():
    from project_a_llm.inventory import storage_command
    for text in ("以後我的筆的預設位置改成A3。", "從現在開始我的筆的預設位置改成A3", "我的筆的預設位置改成A3"):
        command = storage_command(text)
        assert command and command["item"] == "筆" and command["location"] == "A3" and command["person"] == "@me", text


def test_streamed_sentences_are_not_spoken_twice():
    from project_a_llm.chat_voice import unspoken_part
    streamed = "好的，我現在去拿筆。好的，筆已經幫您拿到桌面上了。"
    assert unspoken_part("好的，筆已經幫您拿到桌面上了。", streamed) == ""
    assert unspoken_part("好的，筆已經幫您拿到桌面上了。還需要別的嗎？", streamed) == "還需要別的嗎？"
    assert unspoken_part("我現在去拿筆。筆到了。", "我現在去拿筆。") == "筆到了。"


def test_wake_chime_is_short_and_can_be_turned_off(monkeypatch, tmp_path):
    import wave as wavemod
    from project_a_llm import chat_voice
    started = []
    monkeypatch.setattr(chat_voice.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(chat_voice.subprocess, "Popen", lambda command, **kw: started.append(command))
    voice = chat_voice.VoiceLoop.__new__(chat_voice.VoiceLoop)
    voice.chime()
    assert started and started[0][0] == "paplay"
    with wavemod.open(str(tmp_path / "jarvis-wake-chime.wav")) as w:
        assert w.getnframes() / w.getframerate() < 0.2   # shorter than the 0.3 s speech start
    monkeypatch.setenv("PROJECT_A_WAKE_CHIME", "0")
    voice.chime()
    assert len(started) == 1


def test_noisy_room_turns_off_follow_up_listening(monkeypatch):
    from project_a_llm.chat_voice import VoiceLoop
    import threading
    voice = VoiceLoop.__new__(VoiceLoop)
    voice.lock, voice.status = threading.RLock(), {}
    assert not voice.room_is_noisy()                       # no measurement yet
    voice.status["diagnostics"] = {"ambient_dbfs": -40.0}  # quiet lab, two USB microphones at +18 dB
    assert not voice.room_is_noisy()
    voice.status["diagnostics"] = {"ambient_dbfs": -20.0}  # crowd talking nearby
    assert voice.room_is_noisy()
    monkeypatch.setenv("PROJECT_A_FOLLOWUP_NOISE_DBFS", "-10")
    assert not voice.room_is_noisy()
