"""The voice loop survives damaged worker output and one failed sentence; ASR prompt echoes are dropped.

Background (2026-12-19 demo-video run): the test-WAV capture ffmpeg inherited the speech worker's
command pipe and ate the start of a JSON command; the worker reported
``Extra data: line 1 column 5 (char 4)`` as an error and the whole voice loop stopped for good.
"""
import json
import shutil
import subprocess
import sys
import textwrap
import threading
import time
from types import SimpleNamespace

import pytest

from project_a_llm import chat_audio_worker as worker
from project_a_llm.chat_voice import VoiceLoop


def node(events):
    return SimpleNamespace(lock=threading.RLock(), sessions={"s": {"busy": False, "phase": "idle", "turns": []}},
                           voice_event=lambda sid, kind, **fields: events.append(dict(kind=kind, **fields)))


# ---- P0 cause -----------------------------------------------------------------------------------

@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_capture_program_cannot_eat_the_worker_command_pipe(monkeypatch):
    """The capture process gets its own empty stdin, so every command line arrives whole."""
    child = textwrap.dedent('''
        import json, os, sys, time
        os.environ["PROJECT_A_VOICE_CAPTURE_COMMAND"] = json.dumps(
            ["ffmpeg", "-loglevel", "error", "-re", "-f", "lavfi", "-t", "3", "-i",
             "anullsrc=r=16000:cl=mono", "-f", "s16le", "-"])
        from project_a_llm.chat_audio_worker import AudioInput
        import numpy as np
        class Spotter:
            def reset(self): pass
            def accept(self, *a): return False
        audio = AudioInput(np, Spotter())
        time.sleep(1.0)
        print(json.dumps([line for line in sys.stdin]), flush=True)
        audio.close()
    ''')
    proc = subprocess.Popen([sys.executable, "-c", child], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True)
    sent = []
    for i in range(6):
        line = json.dumps({"op": "barge", "enabled": True, "spoken": f"第{i}句"}, ensure_ascii=False)
        sent.append(line + "\n")
        proc.stdin.write(line + "\n")
        proc.stdin.flush()
        time.sleep(0.25)
    proc.stdin.close()
    out = proc.stdout.read()
    proc.wait(timeout=30)
    assert json.loads(out.strip().splitlines()[-1]) == sent


def test_test_wav_hook_ffmpeg_does_not_read_stdin(monkeypatch, tmp_path):
    from project_a_llm.jarvis_microphones import capture_input
    clip = tmp_path / "clip.wav"
    clip.write_bytes(b"RIFF")
    monkeypatch.setenv("PROJECT_A_VOICE_TEST", "1")
    _, _, command = capture_input("testwav:" + str(clip))
    assert command[0] == "ffmpeg" and "-nostdin" in command


# ---- damaged worker output ------------------------------------------------------------------------

class FakeProc:
    def __init__(self, lines, alive=True):
        self.stdout = iter(lines)
        self.alive = alive

    def poll(self):
        return None if self.alive else 0


def reader(lines, alive=True):
    events = []
    v = VoiceLoop(node(events))
    v.sid = "s"
    proc = FakeProc(lines, alive)
    v.worker = proc
    holder = dict(proc=proc, events=__import__("queue").Queue(), spec=None, ready=False)
    v.read_worker(holder)
    queued = []
    while not holder["events"].empty():
        queued.append(holder["events"].get())
    return v, events, queued


def test_stray_worker_lines_are_logged_and_skipped():
    v, events, queued = reader([
        "2026-12-19 17:13:28 onnxruntime warning\n",   # json: 2026 then "Extra data"
        "1234\n", "true\n", "null\n", '"text"\n',        # valid JSON, but not an event
        '{"no_phase": 1}\n',
        '{"phase": "transcript", "text": "筆在哪裡"}\n',
    ], alive=True)
    assert [e["phase"] for e in queued] == ["transcript"]
    assert sum(e["kind"] == "worker_noise" for e in events) == 6
    assert v.failure in (None, EXITED)  # only "the worker exited" once its output ends


EXITED = "語音辨識程序已結束，請檢查終端日誌"


def test_a_failed_command_of_a_running_worker_is_not_fatal_but_a_dead_worker_is():
    v, events, queued = reader(['{"phase": "error", "error": "CUDA hiccup"}\n',
                                '{"phase": "warning", "error": "無法解析的音訊指令"}\n'], alive=True)
    assert v.failure in (None, EXITED) and [e["phase"] for e in queued] == ["error"]
    assert any(e["kind"] == "worker_warning" for e in events)
    v, _, _ = reader(['{"phase": "error", "error": "model crashed"}\n'], alive=False)
    assert v.failure == "model crashed"  # the process is gone: the loop stops and shows why


# ---- the whole loop recovers ----------------------------------------------------------------------

FAKE_ASR = textwrap.dedent('''
    import json, sys, time
    def emit(**f): print(json.dumps(f, ensure_ascii=False), flush=True)
    emit(phase="loading_asr"); emit(phase="ready", device="cpu")
    listens = 0
    for line in sys.stdin:
        cmd = json.loads(line)
        if cmd.get("op") == "wake" and cmd.get("enabled"):
            time.sleep(0.2); emit(phase="wake")
        elif cmd.get("op") == "listen":
            listens += 1
            if listens == 1:
                emit(phase="error", error="Extra data: line 1 column 5 (char 4)")
            else:
                print("2026-12-19 a stray log line", flush=True)
                emit(phase="empty", max_rms=0.0)
''')


def test_voice_loop_returns_to_wake_after_an_error_and_a_failing_announcement(tmp_path, monkeypatch):
    monkeypatch.setenv("PROJECT_A_WAKE_CHIME", "0")
    monkeypatch.setenv("PROJECT_A_VOICE_PRELOAD", "0")
    script = tmp_path / "fake_asr.py"
    script.write_text(FAKE_ASR, encoding="utf-8")
    events = []
    v = VoiceLoop(node(events))
    v.sid, v.spec, v.idle_seconds = "s", ("python",), 1.0
    v.tts = SimpleNamespace(warm_up=lambda: None, status=lambda: {})
    spoken = []

    def speak(text, phase, interruptible=False):
        spoken.append(text)
        if text == "會失敗的通知":
            raise RuntimeError("TTS exploded")
        return True
    v.speak = speak

    def spawn(spec):
        proc = subprocess.Popen([sys.executable, "-u", str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                text=True, start_new_session=True)
        holder = dict(proc=proc, events=__import__("queue").Queue(), spec=spec, ready=False)
        threading.Thread(target=v.read_worker, args=(holder,), daemon=True).start()
        return holder
    v.spawn_worker = spawn
    v.status["active"] = True
    thread = threading.Thread(target=v.run, args=("python", False, "", "", None), daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and sum(e["kind"] == "recovered" for e in events) < 1:
        time.sleep(0.05)
    v.pending_announcements.append("會失敗的通知")  # spoken right after the next wake
    while time.monotonic() < deadline and sum(e["kind"] == "recovered" for e in events) < 2:
        time.sleep(0.05)
    while time.monotonic() < deadline and sum(e["kind"] == "waiting_wake" for e in events) < 3:
        time.sleep(0.05)
    still_running = thread.is_alive() and v.status["phase"] != "error"
    v.stop_event.set()
    thread.join(timeout=10)
    kinds = [e["kind"] for e in events]
    assert still_running, kinds
    assert kinds.count("recovered") >= 2 and "error" not in kinds
    assert "會失敗的通知" in spoken and "worker_noise" in kinds


# ---- P1: the recogniser repeating its own prompt --------------------------------------------------

@pytest.mark.parametrize("text", [
    "工作台助理 Jarvis。使用者：員工A、員工B。物品：筆、橡皮擦、立可帶、筆芯盒。",
    "工作台助理Jarvis使用者員工A員工B",
    "使用者：員工A、員工B。物品：筆、橡皮擦、立可帶",
    "指令：清理桌面、放回原位、預設位置、拿到桌面",
    "物品筆橡皮擦立可帶筆芯盒借用借我可以不行同意",
])
def test_prompt_echo_is_dropped(text):
    assert worker.context_echo(text)


@pytest.mark.parametrize("text", [
    "清理桌面", "把筆拿到桌面", "員工A想借立可帶", "我要借員工B的立可帶可以嗎",
    "請幫我清理桌面然後把筆放回原位", "看一下桌上有什麼", "橡皮擦在哪裡", "以後筆就放在 A3",
])
def test_real_commands_are_kept(text):
    assert not worker.context_echo(text)


# ---- P3: push-to-talk in noise ----------------------------------------------------------------------

def noisy_capture(levels, ambient, forced):
    import numpy as np
    from project_a_llm.chat_audio_worker import AudioInput
    from project_a_llm.voice_capture import DEFAULTS
    mic = AudioInput.__new__(AudioInput)
    mic.np, mic.error, mic.noise_rms = np, None, 0.0006
    mic.condition = threading.Condition()
    mic.seq = mic.wake_seq = 0
    mic.wake_at = time.monotonic()
    mic.ambient_rms = ambient
    mic.frames = [(i, bytes(3200), rms) for i, rms in enumerate(levels, 1)]
    return mic.capture(timeout=0.05, settings=dict(DEFAULTS), forced=forced)


# Measured in the noisy run: speech peaks 0.014 against an adaptive threshold of 0.010-0.012.
SPEECH_IN_NOISE = [0.006] * 5 + [0.014, 0.009] * 8 + [0.006] * 25


def test_push_to_talk_is_not_discarded_by_the_noise_threshold():
    assert noisy_capture(SPEECH_IN_NOISE, ambient=0.005, forced=False)[0] is None  # what happened before
    samples, _, max_rms, _, timing = noisy_capture(SPEECH_IN_NOISE, ambient=0.005, forced=True)
    assert samples is not None and max_rms == 0.014


def test_push_to_talk_sends_the_audio_even_without_a_speech_start(monkeypatch):
    monkeypatch.setenv("PROJECT_A_PTT_THRESHOLD_FACTOR", "1.0")  # threshold not lowered at all
    quiet_words = [0.006] * 5 + [0.009] * 20 + [0.006] * 10
    samples, _, _, _, timing = noisy_capture(quiet_words, ambient=0.005, forced=True)
    assert samples is not None and timing.get("forced")
    assert noisy_capture([0.005] * 30, ambient=0.005, forced=True)[0] is None  # just the room: nothing
