"""Jarvis wake -> converse -> interruptible final playback -> standby."""
import json
import math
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
    TtsSynthesizer, clean_spoken_text, load_tts_settings, speech_segments, split_speech_segments,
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


SLOT_DIGITS = dict(zip("一二三四１２３４", "12341234"))
PAUSED_REPLY = "好，停下來了。說「繼續」或「放棄」。"
STOP_ONLY = re.compile(r"^(?:停下來|停止|暫停|等一下|等等|停|stop)(?:一下)?[。！!，,\s]*$", re.I)


def fix_transcript(text):
    """Repair recogniser spellings the command parser cannot read: 「A 三」→「A3」, 裏→裡."""
    text = re.sub(r"(?<![A-Za-z])([ABab])\s*([一二三四１２３４1-4])(?![0-9A-Za-z])",
                  lambda m: m.group(1).upper() + SLOT_DIGITS.get(m.group(2), m.group(2)), text)
    return text.replace("裏", "裡")


def task_finished(text):
    return bool(re.fullmatch(
        r"(?:好(?:的|了)?[,，、\s]*)?"
        r"(?:任務結束|任務完成(?:了)?|結束任務|結束工作|停止語音對話|結束語音對話|"
        r"(?:那)?就(?:先)?這樣(?:就好|好了|吧)?|今天(?:先)?到這裡|到此為止|回到待機)"
        r"(?:[,，、\s]*謝謝)?[。！!\s]*",
        traditional(text).strip(),
    ))


def unspoken_part(answer, spoken, wake_name=""):
    """What is left of the final answer after the sentences already streamed out loud.

    A turn with several model calls streams more text than its final answer holds, so the
    answer is compared sentence by sentence instead of as one prefix.
    """
    if answer.startswith(spoken):
        return answer[len(spoken):].strip()
    said = re.sub(r"[\s，,。！!？?]", "", clean_spoken_text(spoken, wake_name))
    left = [part for part in re.split(r"(?<=[。！!？?\n])", answer)
            if re.sub(r"[\s，,。！!？?]", "", clean_spoken_text(part, wake_name)) not in said]
    return "".join(left).strip()



class VoiceCommandError(RuntimeError):
    """One command of a still-running speech worker failed; the voice loop can carry on."""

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
        # Follow-up window without the wake word, counted from the end of Jarvis's last reply.
        # Kept short: in a noisy hall, chatter heard after a long window was taken as a command.
        self.idle_seconds = float(os.getenv("PROJECT_A_VOICE_IDLE_SECONDS", "15"))
        self.status = dict(active=False, phase="off", text="", error="")
        self.tts = TtsSynthesizer()
        self.pending_announcements = []
        self.playback = None
        self.barge_word = ""        # stop word heard while Jarvis spoke or the arm moved
        self.barge_hold = False     # keep the stop-word monitor on while a turn is running
        self.barge_notices = queue.Queue()  # sentences to say while waiting (paused / resumed / aborted)
        self.barged_in_turn = False
        self.preloaded = None       # dict(proc, events, spec, ready) of a worker loaded ahead of time
        self.preload_state = dict(state="off", error="")
        if os.getenv("PROJECT_A_VOICE_PRELOAD", "1") != "0" and getattr(node, "preload_voice", False):
            self.later(float(os.getenv("PROJECT_A_VOICE_PRELOAD_DELAY", "3")), self.preload)
            # Voice engine warm-up; with the online voice this also pre-makes every fixed sentence.
            self.later(5.0, self.tts.warm_up)

    def announce(self, text):
        """Queue a robot-initiated sentence; the voice loop speaks it between listening cycles."""
        with self.lock:
            if self.status.get("active"):
                self.pending_announcements.append(text)

    def speak_announcements(self):
        with self.lock:
            queued, self.pending_announcements = self.pending_announcements, []
        for text in queued:
            if self.stop_event.is_set():
                break
            self.speak(text, "notice")
        return bool(queued)

    def snapshot(self, sid):
        with self.lock:
            if sid != self.sid:
                return dict(active=False, phase="other_session" if self.status["active"] else "off",
                            text="", error="", tts=self.tts.status(), preload=dict(self.preload_state))
            result = dict(self.status, wake_name=self.wake_name, tts=self.tts.status(),
                          preload=dict(self.preload_state))
            result["playing"] = self.playback is not None
            if self.playback is not None:
                started, levels = self.playback
                offset = int((time.monotonic() - started) / .04)
                result["speech_levels"] = levels[offset:offset + 12]
            if "diagnostics" in result:
                result["diagnostics"] = dict(result["diagnostics"],
                    age_seconds=round(time.monotonic()-self.telemetry_at, 1))
            return result

    def room_is_noisy(self):
        """Steady background above PROJECT_A_FOLLOWUP_NOISE_DBFS (default -45 dBFS, people talking nearby)."""
        with self.lock:
            ambient = (self.status.get("diagnostics") or {}).get("ambient_dbfs")
        return ambient is not None and ambient > float(os.getenv("PROJECT_A_FOLLOWUP_NOISE_DBFS", "-45"))

    def telemetry(self, event):
        with self.lock:
            self.telemetry_at = time.monotonic()
            self.status["diagnostics"] = {k: v for k, v in event.items() if k != "phase"}

    def update(self, phase, **fields):
        with self.lock:
            if phase in ("listening", "recording", "waiting_wake", "awakened"):
                self.status["partial"] = ""
            if phase == "transcript" and fields.get("text"):
                self.status["last_transcript"] = fields["text"]
                self.status["zero_signal"] = False
            elif phase in ("recording", "processing"):
                self.status["zero_signal"] = False
            self.status.update(phase=phase, **fields)
        self.node.voice_event(self.sid, phase, **fields)

    def on_wake(self):
        with self.lock:
            # Every detection is counted, also ones ignored mid-answer, so the screen shows the word was heard.
            self.status["wake_count"] = self.status.get("wake_count", 0) + 1
            self.status["last_wake_at"] = time.time()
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
            self.spec = (python, source, label, capture_command, threshold, keyword)
            self.barge_word, self.barge_hold = "", False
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
            self.manual_wake_at = time.monotonic()  # the next listen is a push-to-talk one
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

    @staticmethod
    def later(seconds, function):
        timer = threading.Timer(seconds, function)
        timer.daemon = True
        timer.start()

    @staticmethod
    def worker_env(spec):
        python, source, label, capture_command, threshold, keyword = spec
        return dict(os.environ, PROJECT_A_WAKE_THRESHOLD=str(threshold), PROJECT_A_WAKE_NAME=keyword,
                    PROJECT_A_VOICE_SOURCE=source, PROJECT_A_VOICE_SOURCE_LABEL=label,
                    PROJECT_A_VOICE_CAPTURE_COMMAND=json.dumps(capture_command))

    def spawn_worker(self, spec):
        """Start an ASR worker; a reader thread turns its JSON lines into ``events``."""
        proc = subprocess.Popen([spec[0], "-u", str(Path(__file__).with_name("chat_audio_worker.py"))],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True,
                                env=self.worker_env(spec))
        holder = dict(proc=proc, events=queue.Queue(), spec=spec, ready=False)
        threading.Thread(target=self.read_worker, args=(holder,), daemon=True).start()
        return holder

    def read_worker(self, holder):
        proc, events = holder["proc"], holder["events"]
        for line in proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                event = None
            if not isinstance(event, dict) or not isinstance(event.get("phase"), str):
                # Stray output (a library log line, a bare number) is noted and skipped.
                if line.strip() and proc is self.worker:
                    self.node.voice_event(self.sid, "worker_noise", text=line.strip()[:80])
                continue
            try:
                self.handle_worker_event(holder, event)
            except Exception as error:  # one odd event must not stop reading the worker
                self.node.voice_event(self.sid, "worker_event_error", error=str(error)[:200])
        if proc is self.worker and not self.failure:
            self.failure = "語音辨識程序已結束，請檢查終端日誌"
        if self.preloaded is holder:
            self.preloaded = None
            self.preload_state = dict(state="failed", error="語音模型預載程序已結束")

    def handle_worker_event(self, holder, event):
        proc, events = holder["proc"], holder["events"]
        phase = event.get("phase")
        if phase == "ready":
            holder["ready"] = True
            if self.preloaded is holder:
                self.preload_state = dict(state="ready", error="")
        if proc is not self.worker:  # a preloaded worker: keep its start-up events for later
            events.put(event)
            return
        if phase == "telemetry":
            self.telemetry(event)
        elif phase == "wake_ready":
            # Internal stream initialization event; never queue it to overwrite awakened/listening phase!
            with self.lock:
                self.status["mic_stream_ready"] = True
        elif phase == "wake":
            self.on_wake()
        elif phase == "partial":
            with self.lock:
                self.status["partial"] = event.get("text", "")
        elif phase == "barge_heard":
            with self.lock:
                self.status["barge_heard"] = event.get("text", "")
        elif phase == "barge_word":
            self.on_barge_word(event.get("command", ""), event.get("word", ""), event.get("text", ""))
        elif phase == "warning":
            self.node.voice_event(self.sid, "worker_warning", error=event.get("error", ""))
        elif phase == "error" and proc.poll() is not None:
            self.failure = event.get("error", "ASR error")
            events.put(event)
        else:
            # A failed command of a worker that is still running is recoverable: the loop
            # reports it and goes back to waiting for the wake word (see run()).
            events.put(event)

    def default_spec(self):
        python = os.getenv("PROJECT_A_ASR_PYTHON", ASR_PYTHON)
        source, label, capture_command = capture_input("")
        return (python, source, label, capture_command,
                float(os.getenv("PROJECT_A_WAKE_THRESHOLD", "0.25")), DEFAULT_ASSISTANT_NAME)

    def preload(self, spec=None):
        """Load the ASR/KWS model ahead of time so 「開始語音」 is ready at once (the mic stays closed)."""
        try:
            spec = spec or self.default_spec()
            if not Path(spec[0]).is_file():
                self.preload_state = dict(state="off", error="找不到語音辨識 Python")
                return
            with self.lock:
                if self.preloaded or (self.thread and self.thread.is_alive()):
                    return
                self.preload_state = dict(state="loading", error="")
                self.preloaded = self.spawn_worker(spec)
        except Exception as error:  # preloading is best effort; start() still loads on demand
            self.preload_state = dict(state="failed", error=str(error)[:200])

    def take_preloaded(self, spec):
        with self.lock:
            holder, self.preloaded = self.preloaded, None
        if holder and holder["spec"] == spec and holder["proc"].poll() is None:
            return holder
        if holder:
            self.kill_worker(holder["proc"])
        return None

    @staticmethod
    def kill_worker(proc):
        if proc and proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()

    def on_barge_word(self, command, word, text):
        """A control word heard while Jarvis spoke or a turn ran (reader thread: no speaking here)."""
        with self.lock:
            phase = self.status.get("phase", "")
            if not (self.barge_hold or self.status.get("interruptible")):
                return
            self.status["barge_heard"] = text
        if command == "stop":
            with self.lock:
                self.barge_word = word
                self.barged_in_turn = self.barge_hold
            self.wake_event.set()  # cuts the current playback
            self.node.voice_event(self.sid, "barge_stop", word=word, text=text, during=phase)
            if self.stop_arm_now():
                self.barge_notices.put(PAUSED_REPLY)
            return
        arm = getattr(self.node, "arm_v1", None)
        if not (self.barge_hold and arm is not None and arm.snapshot().get("state") == "PAUSED"):
            return  # 繼續／放棄 only mean something while the arm is paused
        try:
            self.node.direct_arm_control(self.sid, command)
            self.node.voice_event(self.sid, "barge_" + command, word=word, text=text)
            self.barge_notices.put("好，繼續。" if command == "resume" else "好，放棄這次搬運，把東西放回去。")
        except Exception as error:
            self.node.voice_event(self.sid, "barge_stop_error", error=str(error)[:200])

    def stop_arm_now(self):
        arm = getattr(self.node, "arm_v1", None)
        try:
            if arm is not None and arm.has_active_task():
                self.node.direct_arm_control(self.sid, "stop")
                return True
        except Exception as error:  # report, never crash the voice loop over a safety call
            self.node.voice_event(self.sid, "barge_stop_error", error=str(error)[:200])
        return False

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
        info = self.tts.synthesize_to_file(text, wav_path) or {}
        if info.get("fallback"):
            # The online voice was too slow or unreachable: this sentence used the Windows voice.
            with self.lock:
                self.status["tts_fallbacks"] = self.status.get("tts_fallbacks", 0) + 1
            if self.sid:
                self.node.voice_event(self.sid, "tts_fallback", text=text[:40], reason=info.get("reason", ""),
                                      ms=info.get("ms"))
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
        if interruptible or self.barge_hold:
            # Only stop words interrupt: noise and back-channels no longer cut Jarvis off.
            self.command(op="barge", enabled=True, spoken=text)
        # Avoid the synthesized voice saying its own wake word or UI prefixes/IDs into the mic.
        spoken = clean_spoken_text(text, self.wake_name, introducing=introducing)
        if not spoken:
            return True
        settings = load_tts_settings()
        segments = speech_segments(spoken, settings) or [spoken]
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
            with self.lock:
                self.status["interruptible"] = False
            # Keep this sentence excluded for a moment: its echo may still reach the microphone.
            self.command(op="barge", enabled=self.barge_hold, spoken=text, echo_seconds=1.5)

    def submit_when_free(self, text, think, speech_ended_at, wait_seconds=120):
        """Hand an utterance to the chat node; if it is busy (e.g. the arm is carrying out an
        approved borrow in the background), wait for it instead of ending the voice conversation."""
        started, told = time.monotonic(), False
        while not self.stop_event.is_set():
            try:
                return self.node.submit(self.sid, text, think, from_voice=True, speech_ended_at=speech_ended_at)
            except ValueError as error:
                busy = "上一輪" in str(error)
                if not busy or time.monotonic() - started > wait_seconds:
                    self.update("rejected", text=text, error_hint=str(error))
                    self.speak("這句我沒辦法處理：" + str(error) if not busy else "我還在忙，請等一下再說一次。",
                               "notice")
                    return None
                if not told:
                    told = True
                    self.update("waiting_busy", text=text)
                    self.speak("手臂正在動作，完成後我馬上處理你剛剛說的。", "progress_speech")
                self.stop_event.wait(0.5)
        return None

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
                self.chime()
                return True
        return False

    def chime(self):
        """A short rising two-note tone right after the wake word: "I'm listening".

        0.15 s is under the 0.3 s of sound that starts a recording, so it never counts as speech.
        Set PROJECT_A_WAKE_CHIME=0 to turn it off.
        """
        if os.getenv("PROJECT_A_WAKE_CHIME", "1") == "0":
            return
        try:
            path = Path(tempfile.gettempdir()) / "jarvis-wake-chime.wav"
            if not path.exists():
                rate, notes = 16000, ((880, 0.07), (1320, 0.08))
                frames = bytearray()
                for freq, seconds in notes:
                    count = int(rate * seconds)
                    for i in range(count):
                        fade = min(1.0, i / 160, (count - i) / 400)  # no clicks
                        value = int(9000 * fade * math.sin(2 * math.pi * freq * i / rate))
                        frames += value.to_bytes(2, "little", signed=True)
                with wave.open(str(path), "wb") as out:
                    out.setnchannels(1); out.setsampwidth(2); out.setframerate(rate); out.writeframes(bytes(frames))
            command = ["paplay"] + (["--device", os.environ["PROJECT_A_TTS_SINK"]]
                                    if os.getenv("PROJECT_A_TTS_SINK") else []) + [str(path)]
            subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # do not wait
        except Exception:  # a missing beep must never stop the conversation
            pass

    def finish_conversation(self, text, source):
        self.always_listen = False
        self.update("task_finished", text=text, source=source, always_listen=False)
        self.speak(END_VOICE_REPLY, "notice")

    def wait_for_answer(self, tid, stream_tts=False):
        self.barge_hold, self.barged_in_turn = True, False
        while not self.barge_notices.empty():
            self.barge_notices.get_nowait()
        self.command(op="barge", enabled=True, spoken="")
        try:
            turn = self._wait_for_answer(tid, stream_tts)
            if turn is not None and self.barged_in_turn:
                turn["_barged"] = True
            return turn
        finally:
            self.barge_hold = False
            self.command(op="barge", enabled=False)

    def speak_barge_notices(self):
        """Say what happened after a stop / resume / abort word; returns True if anything was said."""
        said = False
        while not self.barge_notices.empty():
            text = self.barge_notices.get_nowait()
            with self.lock:
                self.barge_word = ""  # this notice replaces the generic one after the turn
            self.speak(text, "notice")
            said = True
        return said

    def _wait_for_answer(self, tid, stream_tts=False):
        started, announced = time.monotonic(), False
        spoken_prefix = ""
        interrupted_early = False
        sentence_end = re.compile(r"^(.{6,}?[。！？!?\n])(.*)$", flags=re.S)
        while not self.stop_event.wait(0.06):
            if self.speak_barge_notices():
                announced = True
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
            holder = self.take_preloaded(self.spec)
            if holder:
                self.worker = holder["proc"]
                self.preload_state = dict(state="in_use", error="")
            else:
                holder = self.spawn_worker(self.spec)
                self.worker = holder["proc"]
            events = holder["events"]
            def drain_stale():
                while True:
                    try:
                        stale = events.get_nowait()
                    except queue.Empty:
                        break
                    if stale.get("phase") == "error" and self.worker and self.worker.poll() is not None:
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
                    if phase == "error":
                        raise VoiceCommandError(event.get("error", "語音辨識失敗"))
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
            recoveries = []
            while not self.stop_event.is_set():
                try:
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
                        if not self.always_listen and not use_wake_buffer and self.room_is_noisy():
                            # Chatter nearby would be taken as a command: ask for the wake word again.
                            self.update("noisy_wake_only")
                            break
                        listen_timeout = 12 if self.always_listen else min(12, max(2.0, remaining))
                        # Right after the wake word the person is about to talk: queued notices wait
                        # until this command has been answered, so nothing said now is lost.
                        if self.pending_announcements and not use_wake_buffer:
                            listen_timeout = min(listen_timeout, 4)
                        if not use_wake_buffer and self.speak_announcements():
                            last_input = time.monotonic()
                        drain_stale()
                        capture = load_settings()
                        # Push-to-talk: the person said they are talking, so noise must not discard it.
                        forced = time.monotonic() - getattr(self, "manual_wake_at", -99.0) < 15
                        self.manual_wake_at = -99.0
                        self.command(op="listen", timeout=listen_timeout, use_wake_buffer=use_wake_buffer,
                                     capture=capture, forced=forced)
                        use_wake_buffer = False
                        phase, event = receive(timeout=listen_timeout + capture["max_seconds"] + 45)
                        if phase in ("empty", "stopped"):
                            continue
                        text = fix_transcript(normalize_utterance(event.get("text", ""), self.wake_name))
                        if not text:
                            continue
                        last_input = time.monotonic()
                        timing = {key: event.get(key) for key in ("endpoint_ms", "asr_ms", "speech_ms", "early_endpoint")}
                        with self.lock:
                            self.status["last_timing"] = timing
                        if STOP_ONLY.match(text):
                            # Safety first: a bare 「停」 stops the arm without waiting for the model.
                            stopped = self.stop_arm_now()
                            self.update("barge_stop", text=text, word=text)
                            self.speak(PAUSED_REPLY if stopped
                                       else "好，我停下來了。", "notice")
                            continue
                        if task_finished(text):
                            self.finish_conversation(text, "phrase")
                            break
                        tid = self.submit_when_free(text, think, event.get("speech_ended_at"))
                        if tid is None:
                            continue
                        with self.lock:
                            timings = self.status.setdefault("timings", {})
                            timings[tid] = timing
                            for old in list(timings)[:-30]:
                                del timings[old]
                        self.update("processing", text=text)
                        turn = self.wait_for_answer(tid, stream_tts=True)
                        if turn is None:
                            break
                        if turn.get("end_voice_conversation"):
                            self.finish_conversation(text, "model")
                            break
                        self.speak_barge_notices()
                        if turn.get("_interrupted_early") and not turn.get("_barged"):
                            completed = False
                        else:
                            full_answer = "這次處理失敗，請看畫面的錯誤訊息。" if turn["error"] else turn.get("final", turn["content"])
                            already = turn.get("_spoken_prefix", "")
                            # Strip optional UI simulation prefix before matching streamed prefix
                            comparable = re.sub(r"^模擬執行結果（未搬動實體手臂）：\s*", "", full_answer)
                            remainder = unspoken_part(comparable, already, self.wake_name) if already else full_answer
                            completed = True if (already and not remainder) else self.speak(remainder or full_answer, "speaking_final", interruptible=True)
                        if self.stop_event.is_set():
                            break
                        if self.barge_word:
                            word, self.barge_word = self.barge_word, ""
                            self.update("barge_stop", word=word)
                            arm = getattr(self.node, "arm_v1", None)
                            paused = bool(arm and arm.snapshot().get("state") == "PAUSED")
                            if not self.speak(PAUSED_REPLY if paused
                                              else "好，我停下來了。", "notice"):
                                break
                            use_wake_buffer = False
                        elif not completed:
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
                    if self.stop_event.is_set():
                        break
                    worker_alive = bool(self.worker and self.worker.poll() is None)
                    recoveries = [t for t in recoveries if time.monotonic() - t < 120] + [time.monotonic()]
                    if self.failure or not worker_alive or len(recoveries) > 5:
                        raise  # the worker is gone or something keeps failing: stop and show the error
                    # One failed sentence/command: report it and wait for the wake word again.
                    self.barge_word = ""
                    with self.lock:
                        self.status["last_error"] = str(error)[:200]
                    self.node.voice_event(self.sid, "recovered", error=str(error)[:200])
                    try:
                        self.command(op="barge", enabled=False)
                    except Exception:
                        pass
                    self.stop_event.wait(0.3)
        except Exception as error:
            if not self.stop_event.is_set():
                self.update("error", error=str(error))
        finally:
            self.kill_worker(self.worker)
            self.worker = None
            if os.getenv("PROJECT_A_VOICE_PRELOAD", "1") != "0" and getattr(self.node, "preload_voice", False):
                self.later(1.0, self.preload)  # ready again for the next 「開始語音」
            with self.lock:
                failed = self.status["phase"] == "error"
                self.status["active"] = False
            if not failed:
                self.update("off")
