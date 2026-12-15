"""Jarvis wake -> converse -> interruptible final playback -> standby."""
import json
from array import array
import wave
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import tempfile
import threading
import time

from project_a_llm.voice_capture import load_settings
from project_a_llm.jarvis_microphones import capture_input
from project_a_llm.chat_identity import DEFAULT_ASSISTANT_NAME, assistant_introduction
from project_a_llm.chat_core import END_VOICE_REPLY
from project_a_llm.inventory import traditional
from project_a_llm.jarvis_tts import (
    TtsSynthesizer, clean_spoken_text, load_tts_settings, split_speech_segments,
)

ASR_PYTHON = "/home/ktliu/MakeNTU/emotion_robot_controller/voice_stt_remote/windows_desktop_server_bundle/.venv/bin/python"


def speech_levels(path):
    """Return one peak per 40 ms of local PCM16 playback, without exposing audio."""
    levels = []
    try:
        with wave.open(str(path), "rb") as audio:
            if audio.getsampwidth() != 2:
                return []
            frames = max(1, round(audio.getframerate() * .04))
            while raw := audio.readframes(frames):
                samples = array("h", raw)
                levels.append(round(min(1, max(max(samples), -min(samples)) / 24000), 3))
    except (OSError, EOFError, ValueError, wave.Error):
        return []
    return levels


def normalize_utterance(text, keyword=DEFAULT_ASSISTANT_NAME):
    if keyword.lower() != "jarvis":
        return re.sub(r"^(?:hey[,，\s]*)?"+re.escape(keyword)+r"[,，。!！\s]*", "", text.strip(), flags=re.I)
    return re.sub(r"^(?:(?:hey|嘿)[,，\s]*)?(?:jarvis|賈維斯|賈維思)[,，。!！\s]*", "", text.strip(), flags=re.I)


def task_finished(text):
    return bool(re.fullmatch(
        r"(?:好(?:的|了)?[,，、\s]*)?"
        r"(?:任務結束|任務完成(?:了)?|結束任務|結束工作|停止語音對話|結束語音對話|"
        r"(?:那)?就(?:先)?這樣(?:就好|好了|吧)?|今天(?:先)?到這裡|到此為止|回到待機)"
        r"(?:[,，、\s]*謝謝)?[。！!\s]*",
        traditional(text).strip(),
    ))


class VoiceLoop:
    def __init__(self, node):
        self.node = node
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.thread = self.worker = None
        self.sid = None
        self.failure = None
        self.wake_name = DEFAULT_ASSISTANT_NAME
        self.always_listen = False
        self.idle_seconds = float(os.getenv("PROJECT_A_VOICE_IDLE_SECONDS", "60"))
        self.status = dict(active=False, phase="off", text="", error="")
        self.tts = TtsSynthesizer()
        self.playback = None

    def snapshot(self, sid):
        with self.lock:
            if sid != self.sid:
                return dict(active=False, phase="other_session" if self.status["active"] else "off",
                            text="", error="", tts=self.tts.status())
            result = dict(self.status, wake_name=self.wake_name, tts=self.tts.status())
            result["playing"] = self.playback is not None
            if self.playback is not None:
                started, levels = self.playback
                offset = int((time.monotonic() - started) / .04)
                result["speech_levels"] = levels[offset:offset + 12]
            if "diagnostics" in result:
                result["diagnostics"] = dict(result["diagnostics"],
                    age_seconds=round(time.monotonic()-self.telemetry_at, 1))
            return result

    def telemetry(self, event):
        with self.lock:
            self.telemetry_at = time.monotonic()
            self.status["diagnostics"] = {k: v for k, v in event.items() if k != "phase"}

    def update(self, phase, **fields):
        with self.lock:
            if phase == "transcript" and fields.get("text"):
                self.status["last_transcript"] = fields["text"]
                self.status["zero_signal"] = False
            elif phase in ("recording", "processing"):
                self.status["zero_signal"] = False
            self.status.update(phase=phase, **fields)
        self.node.voice_event(self.sid, phase, **fields)

    def on_wake(self):
        with self.lock:
            phase = self.status["phase"]
            accepted = phase == "waiting_wake" or (
                phase == "speaking_final" and self.status.get("interruptible", False))
        if accepted:
            self.wake_event.set()
            self.node.voice_event(self.sid, "wake", keyword=self.wake_name)
        return accepted

    def start(self, sid, think, threshold=None, keyword=DEFAULT_ASSISTANT_NAME, microphone='', always_listen=False):
        with self.lock:
            if not isinstance(keyword, str) or not re.fullmatch(r"[A-Za-z]+(?: [A-Za-z]+){0,3}", keyword) or not 3 <= len(keyword) <= 40:
                raise ValueError("目前使用英文喚醒模型：請輸入 3–40 字元、最多四個英文單字")
            threshold = float(os.getenv("PROJECT_A_WAKE_THRESHOLD", "0.25")) if threshold is None else threshold
            if isinstance(threshold, bool) or not isinstance(threshold, (float, int)) or not 0.01 <= threshold <= 0.99:
                raise ValueError("喚醒門檻須介於 0.01 與 0.99")
            if self.thread and self.thread.is_alive():
                raise ValueError("已有語音對話運行，請先停止")
            python = os.getenv("PROJECT_A_ASR_PYTHON", ASR_PYTHON)
            if not Path(python).is_file():
                raise ValueError("請設定 PROJECT_A_ASR_PYTHON 為含 qwen_asr 的 Python 路徑")
            try:
                source, label, capture_command = capture_input(microphone)
            except (OSError, subprocess.SubprocessError) as error:
                raise ValueError('無法開啟所選 Jarvis 麥克風，請重新掃描') from error
            self.sid, self.failure = sid, None
            self.wake_threshold = threshold
            self.wake_name = keyword
            self.always_listen = bool(always_listen)
            self.stop_event, self.wake_event = threading.Event(), threading.Event()
            self.status = dict(active=True, phase="loading_asr", text="", last_transcript="",
                               error="", zero_signal=False, always_listen=self.always_listen,
                               microphone=microphone, microphone_label=label)
            self.thread = threading.Thread(target=self.run, args=(python, think, source, label, capture_command), daemon=True)
            self.thread.start()

    def stop(self, sid):
        if sid != self.sid:
            raise ValueError("請在啟動語音的會話停止")
        self.stop_event.set()

    def manual_wake(self, sid):
        with self.lock:
            if sid != self.sid or not self.status["active"]:
                raise ValueError("請先啟用語音對話")
            phase = self.status["phase"]
            if phase in ("waiting_wake", "idle_timeout", "task_finished", "wake_ready"):
                self.wake_event.set()
                self.node.voice_event(self.sid, "wake", keyword=self.wake_name, manual=True)
                return
            if phase == "speaking_final" and self.status.get("interruptible", False):
                self.on_wake()
                return
            if phase in ("listening", "recording", "awakened", "empty"):
                # Already actively listening for speech!
                return
            raise ValueError("目前正在載入或處理中，請稍候")

    def command(self, **data):
        if self.worker and self.worker.poll() is None:
            self.worker.stdin.write(json.dumps(data)+"\n")
            self.worker.stdin.flush()

    def run_process(self, command, data=None, interruptible=False, timeout=90):
        proc = subprocess.Popen(command, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        start = time.monotonic()
        try:
            while not self.stop_event.is_set() and not (interruptible and self.wake_event.is_set()):
                try:
                    _, error = proc.communicate(input=data, timeout=0.1)
                    if proc.returncode:
                        raise RuntimeError("語音播放失敗："+error.decode(errors="replace")[-300:])
                    return True
                except subprocess.TimeoutExpired:
                    data = None
                    if time.monotonic()-start > timeout:
                        raise TimeoutError("語音播放逾時")
            return False
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def synthesize_segment(self, text, wav_path, interruptible=False):
        if self.stop_event.is_set() or (interruptible and self.wake_event.is_set()):
            return False
        self.tts.synthesize_to_file(text, wav_path)
        return not (self.stop_event.is_set() or (interruptible and self.wake_event.is_set()))

    def play_segment(self, playback, path, interruptible):
        levels = speech_levels(path)
        with self.lock:
            self.playback = (time.monotonic(), levels)
        try:
            return self.run_process(playback + [str(path)], interruptible=interruptible, timeout=180)
        finally:
            with self.lock:
                self.playback = None

    def speak(self, text, phase="notice", interruptible=False):
        if self.stop_event.is_set():
            return False
        introducing = text == assistant_introduction(self.wake_name)
        interruptible = interruptible and not introducing
        self.wake_event.clear()
        self.update(phase, spoken_text=text, interruptible=interruptible)
        self.command(op="wake", enabled=interruptible)
        # Avoid the synthesized voice saying its own wake word or UI prefixes/IDs into the mic.
        spoken = clean_spoken_text(text, self.wake_name, introducing=introducing)
        if not spoken:
            return True
        settings = load_tts_settings()
        segments = split_speech_segments(spoken, enabled=settings.get("split_clauses", True)) or [spoken]
        playback = ["paplay"]
        if os.getenv("PROJECT_A_TTS_SINK"):
            playback += ["--device", os.environ["PROJECT_A_TTS_SINK"]]
        try:
            with tempfile.TemporaryDirectory(prefix="jarvis-tts-") as directory:
                folder = Path(directory)
                if len(segments) == 1:
                    wav = folder / "seg_0.wav"
                    if not self.synthesize_segment(segments[0], wav, interruptible):
                        return False
                    return self.play_segment(playback, wav, interruptible)

                # Pipeline clause N+1 synthesis in background while playing clause N.
                first_wav = folder / "seg_0.wav"
                if not self.synthesize_segment(segments[0], first_wav, interruptible):
                    return False

                for idx, _ in enumerate(segments):
                    cur_wav = folder / f"seg_{idx}.wav"
                    next_error = []
                    next_thread = None
                    if idx + 1 < len(segments):
                        next_wav = folder / f"seg_{idx + 1}.wav"
                        next_text = segments[idx + 1]
                        def _prefetch(t=next_text, w=next_wav):
                            try:
                                self.synthesize_segment(t, w, interruptible)
                            except Exception as exc:
                                next_error.append(exc)
                        next_thread = threading.Thread(target=_prefetch, daemon=True)
                        next_thread.start()

                    ok = self.play_segment(playback, cur_wav, interruptible)
                    if next_thread is not None:
                        next_thread.join(timeout=60)
                    if not ok:
                        return False
                    if next_error:
                        raise next_error[0]
                return True
        finally:
            self.command(op="wake", enabled=False)

    def wait_for_wake(self):
        self.wake_event.clear()
        self.update("waiting_wake")
        self.command(op="wake", enabled=True)
        while not self.stop_event.wait(0.1):
            if self.failure:
                raise RuntimeError(self.failure)
            if self.wake_event.is_set():
                self.command(op="wake", enabled=False)
                self.update("awakened")
                return True
        return False

    def finish_conversation(self, text, source):
        self.always_listen = False
        self.update("task_finished", text=text, source=source, always_listen=False)
        self.speak(END_VOICE_REPLY, "notice")

    def wait_for_answer(self, tid, stream_tts=False):
        started, announced = time.monotonic(), False
        spoken_prefix = ""
        interrupted_early = False
        sentence_end = re.compile(r"^(.{6,}?[。！？!?\n])(.*)$", flags=re.S)
        while not self.stop_event.wait(0.06):
            with self.node.lock:
                session = self.node.sessions[self.sid]
                busy, state = session["busy"], session["phase"]
                turn = dict(session["turns"][-1])
            if stream_tts and busy and not interrupted_early:
                live = turn.get("content", "")
                if live.startswith(spoken_prefix):
                    unspoken = live[len(spoken_prefix):]
                    match = sentence_end.match(unspoken)
                    if match:
                        first_chunk = match.group(1).strip()
                        spoken_prefix += match.group(1)
                        announced = True
                        if not self.speak(first_chunk, "speaking_final", interruptible=True):
                            interrupted_early = True
            if not busy:
                if turn["turn_id"] != tid:
                    raise RuntimeError("語音輪次已變更")
                if stream_tts:
                    turn["_spoken_prefix"] = spoken_prefix
                    turn["_interrupted_early"] = interrupted_early
                return turn
            if not announced and time.monotonic()-started >= 4:
                self.speak("手臂正在搬運，我會等完成回報。" if "手臂" in state else
                           "我正在查詢資料，請稍等。" if "Inventory" in state else "我還在處理，請稍等一下。", "progress_speech")
                announced = True
                self.update("processing")
        return None

    def run(self, python, think, source, label, capture_command):
        try:
            threading.Thread(target=self.tts.warm_up, daemon=True).start()
            events = queue.Queue()
            self.worker = subprocess.Popen([python, "-u", str(Path(__file__).with_name("chat_audio_worker.py"))],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True,
                env=dict(os.environ, PROJECT_A_WAKE_THRESHOLD=str(self.wake_threshold), PROJECT_A_WAKE_NAME=self.wake_name,
                         PROJECT_A_VOICE_SOURCE=source, PROJECT_A_VOICE_SOURCE_LABEL=label,
                         PROJECT_A_VOICE_CAPTURE_COMMAND=json.dumps(capture_command)))
            def reader():
                for line in self.worker.stdout:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if event.get("phase") == "telemetry":
                        self.telemetry(event)
                    elif event.get("phase") == "wake_ready":
                        # Internal stream initialization event; never queue it to overwrite awakened/listening phase!
                        with self.lock:
                            self.status["mic_stream_ready"] = True
                    elif event.get("phase") == "wake":
                        self.on_wake()
                    elif event.get("phase") == "error":
                        self.failure = event.get("error", "ASR error")
                        events.put(event)
                    else:
                        events.put(event)
                if not self.failure:
                    self.failure = "語音辨識程序已結束，請檢查終端日誌"
            threading.Thread(target=reader, daemon=True).start()
            def drain_stale():
                while True:
                    try:
                        stale = events.get_nowait()
                    except queue.Empty:
                        break
                    if stale.get("phase") == "error":
                        events.put(stale)
                        break
            def receive(timeout=60):
                deadline = time.monotonic()+timeout
                while not self.stop_event.is_set():
                    if self.failure:
                        raise RuntimeError(self.failure)
                    if time.monotonic()>deadline:
                        raise TimeoutError("語音辨識等待逾時")
                    try:
                        event = events.get(timeout=0.2)
                    except queue.Empty:
                        continue
                    phase = event.pop("phase")
                    self.update(phase, **event)
                    if phase in ("ready", "transcript", "empty"):
                        return phase, event
                return "stopped", {}
            if receive(timeout=180)[0] != "ready":
                return
            # Start warming up audio capture stream while announcing startup notice.
            self.command(op="wake", enabled=False)
            if self.always_listen:
                self.speak("連續對話已開啟，請直接說話。", "notice")
            else:
                self.speak("語音喚醒已開啟。", "notice")
            while not self.stop_event.is_set():
                drain_stale()
                if not self.always_listen:
                    if not self.wait_for_wake():
                        break
                else:
                    self.update("awakened")
                last_input = time.monotonic()
                use_wake_buffer = not self.always_listen
                while not self.stop_event.is_set():
                    remaining = self.idle_seconds-(time.monotonic()-last_input)
                    if not self.always_listen and remaining <= 0:
                        self.update("idle_timeout")
                        break
                    listen_timeout = 12 if self.always_listen else min(12, max(2.0, remaining))
                    drain_stale()
                    capture = load_settings()
                    self.command(op="listen", timeout=listen_timeout, use_wake_buffer=use_wake_buffer,
                                 capture=capture)
                    use_wake_buffer = False
                    phase, event = receive(timeout=listen_timeout + capture["max_seconds"] + 45)
                    if phase in ("empty", "stopped"):
                        continue
                    text = normalize_utterance(event.get("text", ""), self.wake_name)
                    if not text:
                        continue
                    last_input = time.monotonic()
                    if task_finished(text):
                        self.finish_conversation(text, "phrase")
                        break
                    tid = self.node.submit(self.sid, text, think, from_voice=True,
                                           speech_ended_at=event.get("speech_ended_at"))
                    self.update("processing", text=text)
                    turn = self.wait_for_answer(tid, stream_tts=True)
                    if turn is None:
                        break
                    if turn.get("end_voice_conversation"):
                        self.finish_conversation(text, "model")
                        break
                    if turn.get("_interrupted_early"):
                        completed = False
                    else:
                        full_answer = "這次處理失敗，請看畫面的錯誤訊息。" if turn["error"] else turn.get("final", turn["content"])
                        already = turn.get("_spoken_prefix", "")
                        # Strip optional UI simulation prefix before matching streamed prefix
                        comparable = re.sub(r"^模擬執行結果（未搬動實體手臂）：\s*", "", full_answer)
                        remainder = comparable[len(already):].strip() if already and comparable.startswith(already) else (
                            "" if already and clean_spoken_text(comparable, self.wake_name) == clean_spoken_text(already, self.wake_name) else full_answer
                        )
                        completed = True if (already and not remainder) else self.speak(remainder or full_answer, "speaking_final", interruptible=True)
                    if self.stop_event.is_set():
                        break
                    if not completed:
                        self.update("interrupted")
                        if not self.speak("怎麼了？", "interruption_reply"):
                            break
                        # Start fresh after the prompt so ASR does not hear its playback.
                        use_wake_buffer = False
                    else:
                        self.stop_event.wait(0.12)
                    # User idle time excludes model inference and playback.
                    last_input = time.monotonic()
        except Exception as error:
            if not self.stop_event.is_set():
                self.update("error", error=str(error))
        finally:
            proc = self.worker
            if proc and proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
            with self.lock:
                failed = self.status["phase"] == "error"
                self.status["active"] = False
            if not failed:
                self.update("off")
