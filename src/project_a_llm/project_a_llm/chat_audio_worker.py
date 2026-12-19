"""Persistent ASR + streaming keyword + bounded adaptive speech capture worker; stdin/stdout JSON protocol."""
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections import deque

OUTPUT = threading.Lock()
PROTOCOL_OUT = sys.stdout


# Domain vocabulary handed to the recogniser so item and slot names are not misheard
# (without it 立可帶 came out as 立刻袋 / 力可帶 and 筆芯盒 as 比心盒).
ASR_CONTEXT = os.getenv(
    "PROJECT_A_ASR_CONTEXT",
    "工作台助理 Jarvis。使用者：員工A、員工B。物品：筆、橡皮擦、立可帶、筆芯盒。"
    "借用：借我、可以、不行、同意、拒絕、還給、回覆、提醒。"
    "位置：A1、A2、A3、A4、B1、B2、B3、B4、桌面。指令：清理桌面、放回原位、預設位置、拿到桌面、"
    "看一下桌上有什麼、掃描桌面、拍照、登記、新的東西。")


def _letters(text):
    return re.sub(r"[\W_]+", "", text or "").lower()


def context_echo(text, context=None):
    """True when the recogniser returned (part of) its own context prompt instead of speech.

    Qwen3-ASR does this on long stretches of noise: 「工作台助理 Jarvis。使用者：員工A、員工B。物品：…」.
    Short commands are never treated as an echo even though they appear in the prompt
    (「清理桌面」); a longer transcript is one when most of it is copied from the prompt in runs of
    four or more characters.
    """
    import difflib

    context = ASR_CONTEXT if context is None else context
    said, prompt = _letters(text), _letters(context)
    if len(said) < 8 or not prompt:
        return False
    items = {_letters(item) for item in re.split(r"[、。：:，,]", context)}
    if said in items:
        return False  # one command of the prompt's list said on its own: 「看一下桌上有什麼」
    if said in prompt:
        return True
    blocks = difflib.SequenceMatcher(None, said, prompt, autojunk=False).get_matching_blocks()
    return sum(block.size for block in blocks if block.size >= 4) >= 0.7 * len(said)


# Short utterances that must stop the arm / Jarvis at once, also while Jarvis is speaking.
STOP_WORDS = re.compile(r"(停下來|停止|暫停|等一下|等等|停|stop)", re.I)
# Words the monitor reacts to while a turn runs: stop first (safety), then resume / abort a paused arm.
CONTROL_WORDS = (("stop", STOP_WORDS), ("resume", re.compile(r"(繼續|恢復)")),
                 ("abort", re.compile(r"(放棄|取消|不要了)")))
STOP_ONLY = re.compile(r"^(?:jarvis[，,\s]*)?(?:停下來|停止|暫停|等一下|等等|停|stop)(?:一下)?[。！!，,\s]*$", re.I)
QUESTION = re.compile(r"(在哪裡|在哪|在哪兒|嗎|呢|幾個|多少|什麼|有沒有)[？?。！!\s]*$")
SLOT = dict(zip("一二三四１２３４", "12341234"))


def load_parsers():
    """The command parsers of the chat node, used to tell when a sentence is already complete."""
    try:
        from project_a_llm.inventory import pickup_command, robot_control_command, storage_command
        from project_a_llm.coordinator import classify_reply
        parsers = [storage_command, pickup_command, robot_control_command]
        try:  # 「看一下桌上有什麼」「掃描桌面」: a desk scan request is complete as said
            from project_a_llm.desk_scan import desk_scan_command
            parsers.append(desk_scan_command)
        except Exception:
            pass
        return tuple(parsers), classify_reply
    except Exception as error:  # early endpointing is an optimisation; the silence timer still works
        print("early endpoint disabled: " + str(error), file=sys.stderr)
        return (), None


def normalise(text):
    text = re.sub(r"^\s*(?:(?:hey|嘿)[,，\s]*)?(?:jarvis|賈維斯)[,，。!！\s]*", "", text.strip(), flags=re.I)
    text = re.sub(r"(?<![A-Za-z])([ABab])\s*([一二三四１２３４1-4])(?![0-9A-Za-z])",
                  lambda m: m.group(1).upper() + SLOT.get(m.group(2), m.group(2)), text)
    return text.replace("裏", "裡")


# 「把我的筆…」: an object with no action yet, or a sentence ending on a linking word.
UNFINISHED_TAIL = re.compile(r"(把|的|和|跟|還有|然後|再|到|給|拿|放|那個|就是|嗯|呃|欸|啊)$")
ACTION_AFTER_BA = re.compile(r"把.+?(拿|放|送|移|搬|收|歸|改|給|還|交|擺|夾|清|丟)")


def unfinished_sentence(text):
    """True when the speaker has clearly paused in the middle of a command."""
    core = re.sub(r"[。！!？?，,、\s]+$", "", normalise(text))
    if not core or STOP_ONLY.match(core):
        return False
    if UNFINISHED_TAIL.search(core):
        return True
    return "把" in core and not ACTION_AFTER_BA.search(core)


def complete_sentence(text, parsers, classify):
    """True when the words so far already form a full command, question or yes/no answer."""
    core = re.sub(r"[。！!？?，,\s]+$", "", normalise(text))
    if not core:
        return False
    if STOP_ONLY.match(core) or any(parse(core) for parse in parsers):
        return True
    if classify and classify(core):
        return True
    return len(core) >= 4 and bool(QUESTION.search(core))


def emit(phase, **fields):
    with OUTPUT:
        print(json.dumps(dict(phase=phase, **fields), ensure_ascii=False), file=PROTOCOL_OUT, flush=True)


class AudioInput:
    def __init__(self, np, spotter):
        self.np, self.spotter = np, spotter
        self.condition = threading.Condition()
        self.kws_lock = threading.Lock()
        self.frames = deque(maxlen=400)
        self.seq = self.wake_seq = self.wake_at = 0
        self.enabled = False
        self.error = None
        self.last_telemetry = self.last_hit = 0
        self.hit_count = 0
        self.noise_rms = 0.0006
        self.floor_rms = 0.002
        self.recent_rms = deque(maxlen=60)  # last 6 s of frame levels
        self.ambient_rms = 0.0
        self.capture_settings = None
        source = os.getenv("PROJECT_A_VOICE_SOURCE", "RDPSource")
        self.source = os.getenv("PROJECT_A_VOICE_SOURCE_LABEL", source)
        command = json.loads(os.getenv("PROJECT_A_VOICE_CAPTURE_COMMAND", "null")) or [
            "parec", "--raw", "--latency-msec=100", "--format=s16le", "--channels=1", "--rate=16000", "--device", source
        ]
        # stdin=DEVNULL: the capture program must never read this worker's command pipe (ffmpeg
        # reads stdin for key presses by default and ate parts of JSON commands, 2026-12-19).
        self.proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE)
        threading.Thread(target=self.read, daemon=True).start()

    def effective_threshold(self) -> float:
        quiet_room = min(0.0120, self.noise_rms * 3.5)
        noisy_room = min(0.0600, getattr(self, "ambient_rms", 0.0) * 2.2)  # only matters above about -60 dBFS
        return round(max(self.floor_rms, quiet_room, noisy_room), 6)

    def enable_wake(self, enabled):
        with self.kws_lock:
            self.enabled = enabled
            self.spotter.reset()

    def read(self):
        try:
            while True:
                raw = self.proc.stdout.read(3200)
                if len(raw) != 3200:
                    message = ""
                    try:
                        self.proc.wait(timeout=1)
                        message = self.proc.stderr.read(1024).decode("utf-8", errors="replace").strip()
                    except subprocess.TimeoutExpired:
                        pass
                    raise RuntimeError("麥克風串流中斷（" + self.source + "）" + (": " + message if message else ""))
                samples = self.np.frombuffer(raw, dtype="<i2").astype(self.np.float32) / 32768.0
                rms = float(self.np.sqrt(self.np.mean(samples * samples)))
                peak = float(self.np.max(self.np.abs(samples)))
                # Calibrate ambient noise floor gently on quiet non-speech frames only.
                if rms < max(0.0022, self.noise_rms * 1.8):
                    self.noise_rms = 0.95 * self.noise_rms + 0.05 * max(rms, 1e-5)
                # Steady background (crowd, fan) never looks "quiet" to the rule above; the 15th
                # percentile of the last 6 s still finds it, because speech has gaps between words.
                self.recent_rms.append(rms)
                if len(self.recent_rms) >= 30 and self.seq % 5 == 0:
                    self.ambient_rms = float(self.np.percentile(self.np.array(self.recent_rms), 15))
                with self.condition:
                    self.seq += 1
                    self.frames.append((self.seq, raw, rms))
                    self.condition.notify_all()
                with self.kws_lock:
                    if self.enabled:
                        # Boost voice frames gently for KWS on quiet Bluetooth/laptop mics without boosting silence.
                        if rms >= max(0.0012, self.noise_rms * 2.2) and peak < 0.25:
                            kws_gain = min(12.0, 0.28 / max(peak, 1e-4))
                            kws_samples = self.np.clip(samples * kws_gain, -1.0, 1.0)
                        else:
                            kws_samples = samples
                        if self.spotter.accept(kws_samples):
                            self.enabled = False
                            self.wake_at = time.monotonic()
                            # The spotter fires about 0.42 s (0.35-0.8 s) after "Jarvis" ends (measured
                            # 2026-12-19), so the command may already have begun: start 0.3 s earlier,
                            # which is still after the wake word in nearly every case.
                            self.wake_seq = max(0, self.seq - int(os.getenv("PROJECT_A_WAKE_REWIND_FRAMES", "3")))
                            self.last_hit = time.time()
                            self.hit_count += 1
                            emit("wake", keyword=self.spotter.keyword)
                    if time.monotonic() - self.last_telemetry >= 0.15:
                        self.last_telemetry = time.monotonic()
                        emit(
                            "telemetry",
                            source=self.source,
                            keyword=self.spotter.keyword,
                            rms=round(rms, 6),
                            peak=round(peak, 6),
                            dbfs=round(20 * float(self.np.log10(max(rms, 1e-4))), 1),
                            voice_rms_threshold=self.effective_threshold(),
                            ambient_dbfs=round(20 * float(self.np.log10(max(getattr(self, "ambient_rms", 0.0), 1e-4))), 1),
                            capture_settings=self.capture_settings,
                            wake_threshold=self.spotter.threshold,
                            keyword_boost=1.5,
                            confidence=None,
                            kws_enabled=self.enabled,
                            audio_frames=self.seq,
                            decode_steps=self.spotter.decode_steps,
                            hit_count=self.hit_count,
                            last_hit=self.last_hit,
                            last_tokens=self.spotter.last_tokens,
                        )
        except Exception as error:
            self.error = str(error)
            emit("error", error=self.error)
            with self.condition:
                self.condition.notify_all()

    def _finalize_utterance(self, chunks, silence):
        np = self.np
        utterance = np.frombuffer(b"".join(chunks), dtype="<i2").astype(np.float32) / 32768.0
        peak = float(np.max(np.abs(utterance)))
        if 0.0005 <= peak < 0.35:
            gain = min(45.0, 0.48 / peak)
            utterance = np.clip(utterance * gain, -1.0, 1.0)
        return utterance, time.time() - silence * 0.1

    def capture(self, timeout=15, *, use_wake_buffer=True, settings=None, on_partial=None, on_endpoint=None,
                forced=False):
        """Record one utterance. ``forced`` (push-to-talk): the person has said they are talking, so
        the noise-adapted threshold is lowered and, if no speech start is found before the timeout,
        the last few seconds go to the recogniser anyway instead of being dropped as "empty"."""
        if settings is None:
            if __package__:
                from .voice_capture import load_settings
            else:
                from voice_capture import load_settings
            settings = load_settings()
        self.capture_settings = settings
        self.floor_rms = 10 ** (settings["floor_dbfs"] / 20)
        min_frames = round(settings["start_seconds"] * 10)
        end_silence = round(settings["pause_seconds"] * 10)
        base_silence = end_silence
        max_speech_sec = settings["max_seconds"]
        with self.condition:
            cursor = self.wake_seq if use_wake_buffer and time.monotonic() - self.wake_at < 2 else self.seq
            self.wake_at = 0
        chunks, pre = [], deque(maxlen=3 + min_frames)
        heard = deque(maxlen=round(float(os.getenv("PROJECT_A_PTT_KEEP_SECONDS", "6")) * 10))
        forced_factor = float(os.getenv("PROJECT_A_PTT_THRESHOLD_FACTOR", "0.6")) if forced else 1.0
        voiced = silence = 0
        frames_seen = 0
        max_rms = 0.0
        started = time.monotonic()
        speech_started = None
        last_frame_at = started
        last_partial = 0.0
        partial_every = float(os.getenv("PROJECT_A_ASR_PARTIAL_SECONDS", "0.8"))
        # Pause after which a sentence that already parses as complete ends the recording early;
        # the full pause_seconds silence timer stays as the backstop for everything else.
        early_frames = max(2, round(float(os.getenv("PROJECT_A_EARLY_ENDPOINT_SECONDS", "0.4")) * 10))
        early_checked, last_loud_at = False, None
        hold_wanted = hold_used = False
        hold_frames = round(float(os.getenv("PROJECT_A_UNFINISHED_HOLD_SECONDS", "1.2")) * 10)
        stable_text, stable_since = None, None
        stable_seconds = float(os.getenv("PROJECT_A_STABLE_CAPTION_SECONDS", "2.4"))

        def info(early_text=None, early_ms=None):
            now = time.monotonic()
            return dict(endpoint_ms=round((now - (last_loud_at or now)) * 1000),
                        speech_ms=round((now - (speech_started or now)) * 1000),
                        early_text=early_text, early_asr_ms=early_ms)
        emit("listening")

        while True:
            now = time.monotonic()
            if not chunks:
                if now - started >= timeout:
                    break
                if frames_seen == 0 and now - started >= 8.5:
                    raise RuntimeError(
                        f"所選麥克風（{self.source}）超過 8 秒無音訊串流輸入，請改選「目前預設 · RDPSource（推薦）」或先執行麥克風測試"
                    )
            else:
                # Hard wall-clock bounds guarantee we NEVER hang forever once recording starts.
                if (speech_started and now - speech_started >= max_speech_sec) or (now - last_frame_at >= 2.0):
                    utt, ended_at = self._finalize_utterance(chunks, silence)
                    return utt, ended_at, round(max_rms, 6), frames_seen, info()

            with self.condition:
                if self.error:
                    raise RuntimeError(self.error)
                frames = [(seq, raw, rms) for seq, raw, rms in self.frames if seq > cursor]
                if not frames:
                    self.condition.wait(0.12)
                    continue

            for seq, raw, rms in frames:
                cursor = seq
                frames_seen += 1
                last_frame_at = time.monotonic()
                if rms > max_rms:
                    max_rms = rms
                threshold = self.effective_threshold()
                if forced:
                    threshold = max(self.floor_rms, threshold * forced_factor)
                    heard.append(raw)
                loud = rms >= threshold
                if not chunks:
                    pre.append(raw)
                    voiced = voiced + 1 if loud else 0
                    if voiced >= min_frames:
                        chunks.extend(pre)
                        preroll = len(pre) - min_frames
                        silence = 0
                        speech_started = last_loud_at = last_frame_at
                        emit("recording")
                else:
                    chunks.append(raw)
                    if loud:
                        silence, last_loud_at, early_checked = 0, last_frame_at, False
                        end_silence, hold_wanted = base_silence, False  # the extra time was for that pause only
                    else:
                        silence += 1
                    if silence == end_silence and hold_wanted and not hold_used:
                        hold_used = True  # 「把我的筆…」: give the speaker a little more time
                        end_silence += hold_frames
                    if silence >= end_silence or len(chunks) - preroll >= max_speech_sec * 10:
                        utt, ended_at = self._finalize_utterance(chunks, silence)
                        return utt, ended_at, round(max_rms, 6), frames_seen, info()
                    if on_endpoint and not early_checked and silence >= early_frames:
                        early_checked = True
                        started_check = time.monotonic()
                        text = on_endpoint(self._finalize_utterance(chunks, 0)[0])
                        if isinstance(text, dict):
                            hold_wanted = bool(text.get("hold"))
                            text = text.get("complete")
                        if text:
                            utt, ended_at = self._finalize_utterance(chunks, silence)
                            return utt, ended_at, round(max_rms, 6), frames_seen, info(
                                text, round((time.monotonic() - started_check) * 1000))
            if (on_partial and partial_every > 0 and chunks and silence < 3 and len(chunks) >= 8
                    and time.monotonic() - last_partial >= partial_every):
                # Live captions: recognise what has been said so far. Frames keep buffering meanwhile.
                caption = on_partial(self._finalize_utterance(chunks, 0)[0])
                last_partial = time.monotonic()
                # In steady noise the level never drops, but the words stop changing: end there.
                if caption and caption == stable_text:
                    if last_partial - stable_since >= stable_seconds:
                        utt, ended_at = self._finalize_utterance(chunks, 0)
                        return utt, ended_at, round(max_rms, 6), frames_seen, info(caption, 0)
                elif caption:
                    stable_text, stable_since = caption, last_partial

        if forced and heard and max_rms >= max(self.floor_rms, getattr(self, "ambient_rms", 0.0) * 1.5):
            # Push-to-talk in noise: the words may never rise above the room's level. Let the
            # recogniser decide (a prompt echo from pure noise is dropped after it).
            utt, ended_at = self._finalize_utterance(list(heard), 0)
            return utt, ended_at, round(max_rms, 6), frames_seen, dict(info(), forced=True)
        return None, None, round(max_rms, 6), frames_seen, {}

    def barge_monitor(self, commands, spoken, transcribe, echo_seconds=None):
        """While Jarvis talks or the arm moves, listen only for stop words.

        Every ~0.45 s the last 1.2 s of sound is transcribed; a stop word that is not part of what
        Jarvis itself is saying emits ``barge_stop``. Returns as soon as another command arrives.
        """
        np = self.np
        own = normalise(spoken or "")
        # While Jarvis speaks its own words are excluded; after it stops, only for a short echo tail.
        own_until = time.monotonic() + echo_seconds if echo_seconds is not None else None
        with self.condition:
            start = self.seq
        last_check, last_fire = 0.0, {}
        while commands.empty():
            with self.condition:
                if self.error:
                    raise RuntimeError(self.error)
                self.condition.wait(0.1)
                recent = [(seq, raw, rms) for seq, raw, rms in self.frames if seq > start][-12:]
            if len(recent) < 4 or time.monotonic() - last_check < 0.45:
                continue
            last_check = time.monotonic()
            if max(rms for _, _, rms in recent[-6:]) < self.effective_threshold() * 1.5:
                continue
            samples = np.frombuffer(b"".join(raw for _, raw, _ in recent), dtype="<i2").astype(np.float32) / 32768.0
            peak = float(np.max(np.abs(samples)))
            if 0.0005 <= peak < 0.35:
                samples = np.clip(samples * min(45.0, 0.48 / peak), -1.0, 1.0)
            text = normalise(transcribe(samples))
            emit("barge_heard", text=text)
            if own_until is not None and time.monotonic() > own_until:
                own = ""
            for kind, pattern in CONTROL_WORDS:
                match = pattern.search(text)
                # Words Jarvis itself is saying (echo from the speaker) never count.
                if match and match.group(1) not in own and time.monotonic() - last_fire.get(kind, 0) > 3:
                    last_fire[kind] = time.monotonic()
                    emit("barge_word", command=kind, word=match.group(1), text=text)
                    with self.condition:
                        start = self.seq  # do not hear the same words twice
                    break

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


def to_traditional(text):
    return subprocess.run(["uconv", "-f", "UTF-8", "-t", "UTF-8", "-x", "Simplified-Traditional"],
                          input=text, text=True, capture_output=True, check=True).stdout


def main():
    from contextlib import redirect_stdout
    emit("loading_asr")
    with redirect_stdout(sys.stderr):
        import numpy as np
        import torch
        from qwen_asr import Qwen3ASRModel
        device = os.getenv("PROJECT_A_ASR_DEVICE", "cuda:0" if torch.cuda.is_available() else "cpu")
        torch.set_num_threads(int(os.getenv("PROJECT_A_ASR_THREADS", "6")))
        model = Qwen3ASRModel.from_pretrained(
            os.getenv("PROJECT_A_ASR_MODEL", "Qwen/Qwen3-ASR-0.6B"),
            device_map=device,
            dtype=torch.bfloat16 if device.startswith("cuda") else torch.float32,
            max_new_tokens=256,
        )
        # Pay lazy CUDA initialization before announcing readiness.
        model.transcribe(audio=(np.zeros(16000, dtype=np.float32), 16000), language="Chinese")
    audio_input = None
    parsers, classify = load_parsers()
    commands = queue.Queue()

    def read_commands():
        for raw in sys.stdin:
            commands.put(raw)
        commands.put(None)
    threading.Thread(target=read_commands, daemon=True).start()

    def recognise(samples):
        with redirect_stdout(sys.stderr):
            text = model.transcribe(audio=(samples, 16000), context=ASR_CONTEXT, language="Chinese")[0].text.strip()
        text = to_traditional(text) if text else ""
        return "" if context_echo(text) else text
    emit("ready", device=device, model=os.getenv("PROJECT_A_ASR_MODEL", "Qwen/Qwen3-ASR-0.6B"))
    try:
        while True:
            line = commands.get()
            if line is None:
                break
            try:
                command = json.loads(line)
                if not isinstance(command, dict):
                    raise ValueError("not an object")
            except ValueError as error:
                # A damaged command line is reported and skipped; it must not stop the voice loop.
                emit("warning", error="無法解析的音訊指令：" + str(error)[:80], line=line[:80])
                continue
            try:
                if command.get("op") == "barge" and (audio_input is None or not command.get("enabled")):
                    continue  # nothing to monitor yet / monitor already off
                if command.get("op") in ("wake", "listen") and not command.get("wav") and audio_input is None:
                    from chat_kws import JarvisSpotter
                    audio_input = AudioInput(np, JarvisSpotter())
                    emit("wake_ready")
                if command.get("op") == "wake":
                    audio_input.enable_wake(bool(command.get("enabled")))
                    continue
                if command.get("op") == "barge":
                    if command.get("enabled"):
                        audio_input.barge_monitor(commands, command.get("spoken", ""), recognise,
                                                  command.get("echo_seconds"))
                    continue
                if command.get("op") != "listen":
                    raise ValueError("未知音訊指令")
                audio = command.get("wav")
                speech_ended_at = None
                if not audio:
                    audio_input.enable_wake(False)
                    def partial(samples):
                        try:
                            with redirect_stdout(sys.stderr):
                                text = model.transcribe(audio=(samples, 16000), context=ASR_CONTEXT,
                                                        language="Chinese")[0].text.strip()
                            if text:
                                text = to_traditional(text)
                                if context_echo(text):
                                    return None
                                emit("partial", text=text)
                            return text
                        except Exception:  # captions are best effort; the final pass still runs
                            return None
                    def endpoint(samples):
                        try:
                            text = recognise(samples)
                        except Exception:
                            return None
                        if text:
                            emit("partial", text=text)
                        if text and complete_sentence(text, parsers, classify):
                            return text
                        return dict(complete=None, hold=bool(text) and unfinished_sentence(text))
                    samples, speech_ended_at, max_rms, frames_seen, timing = audio_input.capture(
                        float(command.get("timeout", 15)),
                        use_wake_buffer=command.get("use_wake_buffer", True),
                        settings=command.get("capture"),
                        on_partial=partial if command.get("partial", True) else None,
                        on_endpoint=endpoint if command.get("early_endpoint", True) else None,
                        forced=bool(command.get("forced")),
                    )
                    if samples is None:
                        emit(
                            "empty",
                            max_rms=max_rms,
                            threshold=audio_input.effective_threshold(),
                            frames_seen=frames_seen,
                            zero_signal=bool(frames_seen > 0 and max_rms < 0.000003),
                        )
                        continue
                    audio = (samples, 16000)
                else:
                    timing = {}
                if timing.get("early_text"):
                    # The early-endpoint pass already transcribed the whole utterance.
                    text, asr_ms = timing["early_text"], timing["early_asr_ms"]
                else:
                    emit("recognizing")
                    before = time.monotonic()
                    with redirect_stdout(sys.stderr):
                        text = model.transcribe(audio=audio, context=ASR_CONTEXT, language="Chinese")[0].text.strip()
                    text = to_traditional(text)
                    asr_ms = round((time.monotonic() - before) * 1000)
                if text and context_echo(text):
                    # The recogniser repeated its own prompt (noise, no speech): nothing was said.
                    emit("empty", max_rms=None, reason="context_echo", dropped=text[:60],
                         threshold=audio_input.effective_threshold() if audio_input else None)
                    continue
                emit(
                    "transcript" if text else "empty",
                    text=text,
                    speech_ended_at=speech_ended_at,
                    duration_ms=asr_ms,
                    asr_ms=asr_ms,
                    endpoint_ms=timing.get("endpoint_ms"),
                    speech_ms=timing.get("speech_ms"),
                    early_endpoint=bool(timing.get("early_text")),
                )
            except Exception as error:
                emit("error", error=str(error))
    finally:
        if audio_input:
            audio_input.close()


if __name__ == "__main__":
    main()
