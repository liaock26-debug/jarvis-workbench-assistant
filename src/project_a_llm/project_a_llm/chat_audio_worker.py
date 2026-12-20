"""Persistent ASR + streaming keyword + bounded adaptive speech capture worker; stdin/stdout JSON protocol."""
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque


_NATIVE_SEEN = {}


def native_linux():
    """(Same rule as jarvis_microphones.native_linux.) True on a plain Linux PC (no Windows interop): PROJECT_A_PLATFORM=native|wsl forces it,
    otherwise it is native exactly when powershell.exe is not on PATH. On WSL nothing changes."""
    forced = os.getenv("PROJECT_A_PLATFORM", "").strip().lower()
    if forced in ("native", "linux"):
        return True
    if forced == "wsl":
        return False
    key = (os.environ.get("PATH", ""), shutil.which)  # one PATH scan per process (38 ms on WSL)
    if key not in _NATIVE_SEEN:
        _NATIVE_SEEN[key] = shutil.which("powershell.exe") is None
    return _NATIVE_SEEN[key]


def default_source_name():
    """The capture device used when none is chosen: WSLg's RDPSource on WSL, the system default
    (PulseAudio or PipeWire) on a native Linux PC."""
    return "@DEFAULT_SOURCE@" if native_linux() else "RDPSource"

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
    # The wake word is in the prompt too: 「Jarvis，清理桌面」 must not count as copied from it.
    wake = re.compile(r"jarvis|賈維斯", re.I)
    said, prompt = _letters(wake.sub("", text or "")), _letters(wake.sub("", context))
    if len(said) < 8 or not prompt:
        return False
    items = {_letters(wake.sub("", item)) for item in re.split(r"[、。：:，,]", context)}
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
# The name as the recogniser writes it (it hears it far more reliably than the small wake spotter).
WAKE_NAME = r"(jarvis|jervis|[賈贾加佳假家嘉甲架駕驾][維维]斯)"
WAKE_TEXT = re.compile(WAKE_NAME, re.I)
# The name used as a call: at the start, or right after punctuation or 「嘿／hey」 (「Jarvis，…」「嘿 Jarvis」),
# not inside a sentence (「让 Jarvis 爬去爬山吧」, a misrecognition of chatter, 2026-12-19 corpus).
WAKE_CALL = re.compile(r"(?:^|[，,。.！!？?、：:；;]|嘿|hey|hi|喂)\s*" + WAKE_NAME, re.I)


def echo_share(text, own):
    """Share of the letters of ``text`` that are Jarvis's own words picked up by the microphone."""
    import difflib
    said, mine = _letters(text or ""), _letters(own or "")
    if not said or not mine:
        return 0.0
    blocks = difflib.SequenceMatcher(None, said, mine, autojunk=False).get_matching_blocks()
    return sum(block.size for block in blocks if block.size >= 2) / len(said)


def strip_own_echo(text, own, min_letters=6, share=0.75):
    """Drop the longer clauses of a transcript that repeat what Jarvis itself just said (its
    loudspeaker heard by the microphone). Short clauses stay: a person may answer with Jarvis's
    own words (「找找看」「拿到桌面」)."""
    parts = [part for part in re.split(r"(?<=[，,。！!？?、：:；;\s])", text or "") if part]
    return "".join(part for part in parts
                   if not (len(_letters(part)) >= min_letters and echo_share(part, own) >= share)).strip()


def strip_echo(text, own):
    """Drop the clauses of a transcript that are Jarvis's own (notice) words heard back."""
    parts = [part for part in re.split(r"(?<=[，,。！!？?、：:；;\s])", text or "") if part]
    return "".join(part for part in parts if echo_share(part, own) < 0.6).strip()


STOP_ONLY = re.compile(r"^(?:jarvis[，,\s]*)?(?:停下來|停止|暫停|等一下|等等|停|stop)(?:一下)?[。！!，,\s]*$", re.I)
QUESTION = re.compile(r"(在哪裡|在哪|在哪兒|哪裡|嗎|呢|幾個|多少|什麼|甚麼|什么|啥|有沒有|是不是|對不對|好不好|怎麼樣|誰)[？?。！!\s]*$")
# The recogniser's own sentence-final punctuation: it hears the falling intonation of a finished sentence.
SENTENCE_FINAL = re.compile(r"[。？?！!]\s*$")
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


class SpeechEnd(float):
    """Wall-clock time the speech ended (as before) that also carries the same instant on WSL's
    monotonic clock, which voiceprint matching uses: WSL's wall clock can be stepped mid-turn.
    ``started_mono``: when the recorded words began, on that same clock."""
    def __new__(cls, wall, mono, started_mono=None):
        value = super().__new__(cls, wall)
        value.mono, value.started_mono = mono, started_mono
        return value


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
        self.force_flag = threading.Event()  # push-to-talk pressed during a capture already running
        source = os.getenv("PROJECT_A_VOICE_SOURCE", default_source_name())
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

    def set_wake_threshold(self, value):
        with self.kws_lock:
            self.spotter.set_threshold(value)

    def note_own(self, spoken, ended):
        """Remember what Jarvis says (and when it stopped), to keep its echo out of the next capture."""
        if not hasattr(self, "own_log"):
            self.own_log = deque(maxlen=16)
        self.own_log.append((time.monotonic(), spoken))
        if ended:
            self.own_ended = time.monotonic()

    def recent_own(self, seconds):
        now = time.monotonic()
        return "".join(text for at, text in getattr(self, "own_log", ()) if now - at < seconds)

    def enable_wake(self, enabled):
        with self.kws_lock:
            self.enabled = enabled
            self.spotter.reset()

    def read(self):
        # PROJECT_A_AUDIO_LAG_LOG=<file>: one line per second (and per stall) with how far the audio
        # read so far is behind the wall clock, and how long wake-word decoding and emit() took.
        lag_log = os.getenv("PROJECT_A_AUDIO_LAG_LOG", "").strip()
        lag_file = open(lag_log, "a", buffering=1, encoding="utf-8") if lag_log else None
        first_at = last_read = None
        kws_max = emit_max = gap_max = 0.0
        self.first_frame_wall = None
        self.stream_behind = 0.0
        try:
            while True:
                wait_started = time.monotonic()
                raw = self.proc.stdout.read(3200)
                # How far the audio is behind real time. A live microphone delivers at the true rate,
                # so this should stay near 0; it grows if audio is queued anywhere (a stalled reader, a
                # slow clock in the audio server). Wall clock on purpose: WSL keeps it synced to Windows.
                wall = time.time()
                self.first_frame_wall = self.first_frame_wall or wall
                self.stream_behind = (wall - self.first_frame_wall) - self.seq * 0.1
                if lag_file is not None:
                    now = time.monotonic()
                    first_at = first_at or now
                    gap = now - (last_read or now)
                    gap_max = max(gap_max, gap)
                    if gap > 0.4 or self.seq % 10 == 0:
                        lag_file.write(json.dumps(dict(
                            t=round(wall, 2), frames=self.seq + 1,
                            behind=round(self.stream_behind, 2),  # >0: audio arrives late
                            gap=round(gap, 2), blocked_in_read=round(now - wait_started, 2),
                            kws_ms=round(kws_max * 1000), emit_ms=round(emit_max * 1000),
                            kws_on=self.enabled)) + "\n")
                        kws_max = emit_max = 0.0
                    last_read = now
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
                kws_started = time.monotonic()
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
                    kws_max = max(kws_max, time.monotonic() - kws_started)
                    if time.monotonic() - self.last_telemetry >= 0.15:
                        self.last_telemetry = time.monotonic()
                        emit_started = time.monotonic()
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
                            stream_behind_s=round(self.stream_behind, 1),
                            decode_steps=self.spotter.decode_steps,
                            hit_count=self.hit_count,
                            last_hit=self.last_hit,
                            last_tokens=self.spotter.last_tokens,
                        )
                        emit_max = max(emit_max, time.monotonic() - emit_started)
        except Exception as error:
            self.error = str(error)
            emit("error", error=self.error)
            with self.condition:
                self.condition.notify_all()

    def _speech_waiting(self, cursor, threshold):
        """Speech arrived after `cursor` and is not processed yet (it came in during an ASR pass)."""
        with self.condition:
            return any(rms >= threshold for seq, _, rms in self.frames if seq > cursor)

    def _finalize_utterance(self, chunks, silence):
        np = self.np
        utterance = np.frombuffer(b"".join(chunks), dtype="<i2").astype(np.float32) / 32768.0
        peak = float(np.max(np.abs(utterance)))
        if 0.0005 <= peak < 0.35:
            gain = min(45.0, 0.48 / peak)
            utterance = np.clip(utterance * gain, -1.0, 1.0)
        now = time.monotonic()
        began = getattr(self, "speech_began", None)  # earlier than the length says when this pass ran late
        started = now - len(chunks) * 0.1
        return utterance, SpeechEnd(time.time() - silence * 0.1, now - silence * 0.1,
                                    started if began is None else min(started, began))

    def capture(self, timeout=15, *, use_wake_buffer=True, settings=None, on_partial=None, on_endpoint=None,
                forced=False, pressed_at=None):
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
        # A key press means the person's words start at the press: audio from before it (a command
        # said once before pressing, then repeated) must not be prepended, or the sentence arrives
        # twice. Keep only a short pre-roll so the first syllable is not clipped. pressed_at is the
        # press on WSL's monotonic clock (same clock in the voice loop and here).
        press_preroll = round(float(os.getenv("PROJECT_A_PTT_PREROLL_SECONDS", "0.3")) * 10)

        def press_cursor(at):
            behind = round(max(0.0, time.monotonic() - at) * 10)
            return max(0, self.seq - behind - press_preroll)
        with self.condition:
            cursor = self.wake_seq if use_wake_buffer and time.monotonic() - self.wake_at < 2 else self.seq
            self.wake_at = 0
            # Someone began talking during Jarvis's notice: start there (their first words are not lost).
            noticed, self.notice_speech = getattr(self, "notice_speech", None), None
            self.capture_echo = getattr(self, "wake_echo", "") if cursor != self.seq else ""
            self.wake_echo = ""
            if (noticed and not use_wake_buffer and time.monotonic() - noticed[1] < 30  # a notice lasts <= ~20 s
                    and os.getenv("PROJECT_A_NOTICE_BUFFER", "0") != "0"):
                cursor, self.capture_echo = min(cursor, noticed[0]), noticed[2]
            fresh = cursor == self.seq  # starts now: not from a wake word, a notice or a key press
            if forced and pressed_at is not None and 0 <= time.monotonic() - pressed_at <= 3:
                cursor, fresh = press_cursor(pressed_at), False
        # Jarvis just stopped talking: the loudspeaker's tail (player and room latency) would be
        # recorded as the start of this utterance (laptop speakers, 2026-12-20). Start a moment later.
        own_ended = getattr(self, "own_ended", 0.0)
        if fresh and not forced and own_ended and time.monotonic() - own_ended < 6:
            echo_wait = own_ended + float(os.getenv("PROJECT_A_ECHO_TAIL_SECONDS", "1.0")) - time.monotonic()
            if echo_wait > 0:
                time.sleep(echo_wait)
            # ...and then until the microphone is actually quiet (the loudspeaker really stopped; the
            # player's latency varies), for at most PROJECT_A_ECHO_QUIET_MAX_SECONDS more.
            deadline = time.monotonic() + float(os.getenv("PROJECT_A_ECHO_QUIET_MAX_SECONDS", "2.0"))
            while time.monotonic() < deadline:
                with self.condition:
                    last = [rms for _, _, rms in list(self.frames)[-3:]]
                if len(last) == 3 and max(last) < self.effective_threshold():
                    break
                time.sleep(0.1)
            with self.condition:
                cursor = self.seq
        chunks, pre = [], deque(maxlen=3 + min_frames)
        heard = deque(maxlen=round(float(os.getenv("PROJECT_A_PTT_KEEP_SECONDS", "6")) * 10))
        factor = float(os.getenv("PROJECT_A_PTT_THRESHOLD_FACTOR", "0.6"))
        window = float(os.getenv("PROJECT_A_PTT_WINDOW_SECONDS", "5"))
        force_flag = getattr(self, "force_flag", None)
        forced_since = time.monotonic() if forced else None
        if forced and force_flag is not None:
            force_flag.clear()  # this capture already is the push-to-talk one
        voiced = silence = 0
        frames_seen = 0
        max_rms = 0.0
        started = time.monotonic()
        speech_started = self.speech_began = None
        last_frame_at = started
        last_partial = 0.0
        partial_every = float(os.getenv("PROJECT_A_ASR_PARTIAL_SECONDS", "0.8"))
        partial_gap = partial_every  # grows when a caption pass is slow, so captions don't hog the ASR
        # Pause after which a sentence that already parses as complete ends the recording early;
        # the full pause_seconds silence timer stays as the backstop for everything else.
        early_frames = max(2, round(float(os.getenv("PROJECT_A_EARLY_ENDPOINT_SECONDS", "0.4")) * 10))
        early_checked, last_loud_at = False, None
        hold_wanted = hold_used = False
        hold_frames = round(float(os.getenv("PROJECT_A_UNFINISHED_HOLD_SECONDS", "1.2")) * 10)
        # A sentence the recogniser closed with 。？！ and that does not sound unfinished ends after
        # this pause instead of the full pause_seconds (0 = off). The final pass still transcribes it all.
        likely_frames = round(float(os.getenv("PROJECT_A_LIKELY_ENDPOINT_SECONDS", "1.0")) * 10)
        likely_end = False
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
            if forced_since is None and force_flag is not None and force_flag.is_set():
                force_flag.clear()  # one press counts for one capture
                forced, forced_since = True, now  # pressed while this capture was already listening
                # Start this capture over from just before the press: what was heard earlier (often
                # the same command, said before the person reached for the key) is dropped.
                at = getattr(self, "force_pressed_at", None)
                self.force_pressed_at = None
                if at is None or not 0 <= now - at <= 3:
                    at = now
                with self.condition:
                    cursor = press_cursor(at)
                chunks, pre = [], deque(maxlen=3 + min_frames)
                heard.clear()
                voiced = silence = 0
                max_rms = 0.0
                speech_started = last_loud_at = self.speech_began = None
                early_checked = hold_wanted = hold_used = likely_end = False
                end_silence = base_silence
                stable_text = stable_since = None
                emit("listening")
                continue
            if not chunks:
                if now - started >= timeout or (forced_since is not None and now - forced_since >= window):
                    break
                if frames_seen == 0 and now - started >= 8.5:
                    raise RuntimeError(
                        f"所選麥克風（{self.source}）超過 8 秒無音訊串流輸入，請改選「目前預設 · " + default_source_name() + "（推薦）」或先執行麥克風測試"
                    )
            elif speech_started and now - speech_started >= max_speech_sec:
                # Hard wall-clock bound: a recording never runs past max_seconds.
                utt, ended_at = self._finalize_utterance(chunks, silence)
                return utt, ended_at, round(max_rms, 6), frames_seen, info()

            with self.condition:
                if self.error:
                    raise RuntimeError(self.error)
                frames = [(seq, raw, rms) for seq, raw, rms in self.frames if seq > cursor]
                # The audio stream itself stalled (no new frame for 2 s): end the recording rather
                # than hang. Only when nothing is waiting: time spent in a slow live-caption pass is
                # not a stall, and ending then dropped the sentence's last syllables (2026-12-19
                # take 3: 「我的筆在哪裡」 -> 「我的筆。」 with 2 s ASR passes).
                stalled = not frames and chunks and time.monotonic() - last_frame_at >= 2.0
                if not frames and not stalled:
                    self.condition.wait(0.12)
                    continue
            if stalled:
                utt, ended_at = self._finalize_utterance(chunks, silence)
                return utt, ended_at, round(max_rms, 6), frames_seen, info()

            for seq, raw, rms in frames:
                cursor = seq
                frames_seen += 1
                last_frame_at = time.monotonic()
                if rms > max_rms:
                    max_rms = rms
                threshold = self.effective_threshold()
                heard.append(raw)
                if forced:
                    threshold = max(self.floor_rms, threshold * factor)
                loud = rms >= threshold
                if not chunks:
                    pre.append(raw)
                    voiced = voiced + 1 if loud else 0
                    if voiced >= min_frames:
                        chunks.extend(pre)
                        preroll = len(pre) - min_frames
                        silence = 0
                        speech_started = last_loud_at = last_frame_at
                        self.speech_began = speech_started - min_frames * 0.1
                        emit("recording")
                else:
                    chunks.append(raw)
                    if loud:
                        silence, last_loud_at, early_checked, likely_end = 0, last_frame_at, False, False
                        end_silence, hold_wanted = base_silence, False  # the extra time was for that pause only
                    else:
                        silence += 1
                    if silence == end_silence and hold_wanted and not hold_used:
                        hold_used = True  # 「把我的筆…」: give the speaker a little more time
                        end_silence += hold_frames
                    if silence >= end_silence or len(chunks) - preroll >= max_speech_sec * 10:
                        utt, ended_at = self._finalize_utterance(chunks, silence)
                        return utt, ended_at, round(max_rms, 6), frames_seen, info()
                    if (likely_end and likely_frames and silence >= likely_frames
                            and not self._speech_waiting(cursor, threshold)):
                        utt, ended_at = self._finalize_utterance(chunks, silence)
                        return utt, ended_at, round(max_rms, 6), frames_seen, info()
                    if on_endpoint and not early_checked and silence >= early_frames:
                        early_checked = True
                        started_check = time.monotonic()
                        text = on_endpoint(self._finalize_utterance(chunks, 0)[0])
                        if isinstance(text, dict):
                            hold_wanted = bool(text.get("hold"))
                            likely_end = bool(text.get("likely")) and not hold_wanted
                            text = text.get("complete")
                        if text and not self._speech_waiting(cursor, threshold):
                            # (if the person went on talking during the check, keep recording)
                            utt, ended_at = self._finalize_utterance(chunks, silence)
                            return utt, ended_at, round(max_rms, 6), frames_seen, info(
                                text, round((time.monotonic() - started_check) * 1000))
            if (on_partial and partial_every > 0 and chunks and silence < 3 and len(chunks) >= 8
                    and time.monotonic() - last_partial >= partial_gap):
                # Live captions: recognise what has been said so far. Frames keep buffering meanwhile.
                caption_started = time.monotonic()
                caption = on_partial(self._finalize_utterance(chunks, 0)[0])
                last_partial = time.monotonic()
                partial_gap = max(partial_every, 1.5 * (last_partial - caption_started))
                # In steady noise the level never drops, but the words stop changing: end there.
                if caption and caption == stable_text:
                    if last_partial - stable_since >= stable_seconds and not self._speech_waiting(
                            cursor, self.effective_threshold()):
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

    def wake_monitor(self, commands, transcribe, window=1.6, step=0.45, rearm_seconds=2.5):
        """Listen for the name (see _wake_checks). After a wake (by the spotter or the recogniser) the
        voice loop answers at once with its next command; if it does not (the wake was ignored),
        listening for the name is switched on again here instead of staying deaf until a key press."""
        while commands.empty():
            self._wake_checks(commands, transcribe, window, step)
            deadline = time.monotonic() + rearm_seconds
            while commands.empty() and time.monotonic() < deadline:
                time.sleep(0.05)
            if not commands.empty():
                return
            with self.kws_lock:
                self.enabled = True
                self.spotter.reset()
            emit("warning", error="喚醒沒有被接手，重新開始聽喚醒詞")

    def _wake_checks(self, commands, transcribe, window=1.6, step=0.45):
        """While waiting for the wake word: the recogniser checks the last ``window`` s of voiced sound
        every ``step`` s for the name (it hears 「Jarvis」 far more reliably than the small spotter,
        which keeps running too). On a hit the capture starts just before that window, so a command
        said in the same breath is kept. Returns when a command arrives or the wake word was heard."""
        np = self.np
        frames = round(window * 10)
        last_check = last_found = 0.0
        # call (default): the name used as a call, or heard in two consecutive checks; 2: two consecutive
        # checks only; 1: any check that hears it. 2026-12-19 corpus, clean / babble / false wakes in
        # 6 min babble: call 89/89, 68/89, 0; 2: 87/89, 46/89, 0; 1: 89/89, 75/89, 1.
        mode = os.getenv("PROJECT_A_ASR_WAKE_CONFIRM", "call")
        debug = os.getenv("PROJECT_A_WAKE_DEBUG", "").strip()  # <file>: one line per check (off by default)
        while commands.empty():
            with self.condition:
                if self.error:
                    raise RuntimeError(self.error)
                self.condition.wait(0.1)
                recent = list(self.frames)[-frames:]
            if not self.enabled:
                return  # the spotter woke first (or wake was switched off)
            if len(recent) < 6 or time.monotonic() - last_check < step:
                continue
            # Same level that starts a recording (the stop-word monitor's 1.5x margin is for Jarvis's
            # own echo; nothing plays while waiting for the name, and in a noisy room 1.5x hid it).
            if max(rms for _, _, rms in recent[-6:]) < self.effective_threshold():
                continue
            last_check = time.monotonic()
            samples = np.frombuffer(b"".join(raw for _, raw, _ in recent), dtype="<i2").astype(np.float32) / 32768.0
            peak = float(np.max(np.abs(samples)))
            if 0.0005 <= peak < 0.35:
                samples = np.clip(samples * min(45.0, 0.48 / peak), -1.0, 1.0)
            asked = time.monotonic()
            text = transcribe(samples)
            name = WAKE_TEXT.search(text or "")
            if debug:
                with open(debug, "a", encoding="utf-8") as log:
                    log.write(json.dumps(dict(mono=round(asked, 2), ms=round((time.monotonic() - asked) * 1000),
                                              seq=recent[-1][0], text=text), ensure_ascii=False) + "\n")
            twice = bool(name) and bool(last_found) and last_check - last_found <= step * 1.8
            called = bool(name) and bool(WAKE_CALL.search((text or "").strip()))
            if name and not (mode == "1" or twice or (mode != "2" and called)):
                last_found = last_check  # heard once, not as a call: wait for the next check
                continue
            last_found = last_check if name else 0.0
            if name:
                with self.kws_lock:
                    if not self.enabled:
                        return  # the spotter already woke for this
                    self.enabled = False
                with self.condition:
                    self.wake_seq = max(0, recent[0][0] - 1 - 3)  # 0.3 s before the window: the whole name
                    self.wake_at = time.monotonic()
                self.last_hit = time.time()
                self.hit_count += 1
                emit("wake", keyword=self.spotter.keyword, source="asr", text=text[:40])
                return

    def barge_monitor(self, commands, spoken, transcribe, echo_seconds=None, notice=False):
        """While Jarvis talks or the arm moves, listen only for stop words.

        Every ~0.45 s the last 1.2 s of sound is transcribed; a stop word that is not part of what
        Jarvis itself is saying emits ``barge_stop``. Returns as soon as another command arrives.
        During a notice (``notice``) the name also counts (``barge_word`` command "wake", the next
        capture starts where it was said), and other speech that is not Jarvis's own echo is
        remembered so the next capture starts there instead of losing it.
        """
        np = self.np
        own = normalise(spoken or "")
        # While Jarvis speaks its own words are excluded; after it stops, only for a short echo tail.
        own_until = time.monotonic() + echo_seconds if echo_seconds is not None else None
        with self.condition:
            start = self.seq
        last_check, last_fire = 0.0, {}
        keep = 16 if notice else 12  # during a notice: 1.6 s, so the whole name fits in one window
        while commands.empty():
            with self.condition:
                if self.error:
                    raise RuntimeError(self.error)
                self.condition.wait(0.1)
                recent = [(seq, raw, rms) for seq, raw, rms in self.frames if seq > start][-keep:]
            if len(recent) < 4 or time.monotonic() - last_check < 0.45:
                continue
            last_check = time.monotonic()
            if max(rms for _, _, rms in recent[-6:]) < self.effective_threshold() * 1.5:
                continue
            samples = np.frombuffer(b"".join(raw for _, raw, _ in recent), dtype="<i2").astype(np.float32) / 32768.0
            peak = float(np.max(np.abs(samples)))
            if 0.0005 <= peak < 0.35:
                samples = np.clip(samples * min(45.0, 0.48 / peak), -1.0, 1.0)
            raw_text = transcribe(samples)
            text = normalise(raw_text)
            emit("barge_heard", text=text)
            if notice and raw_text:
                name = WAKE_CALL.search(raw_text.strip())  # the name used as a call, not inside a sentence
                if name and name.group(1).lower() not in own.lower() and time.monotonic() - last_fire.get("wake", 0) > 3:
                    last_fire["wake"] = time.monotonic()
                    with self.condition:
                        self.wake_seq, self.wake_at = recent[0][0] - 1, time.monotonic()
                        start = self.seq
                    self.notice_speech, self.wake_echo = None, own  # the capture drops the notice's echo
                    emit("barge_word", command="wake", word=name.group(1), text=text)
                    continue
                letters = len(_letters(text))
                if getattr(self, "notice_speech", None) is None and letters * (1 - echo_share(text, own)) >= 3:
                    # (at least three characters that are not the notice itself; 0.8 s earlier than
                    # this window, so the first syllables are kept)
                    self.notice_speech = (max(0, recent[0][0] - 1 - 8), time.monotonic(), own)
                    emit("notice_speech", text=text)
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
            if '"op": "force"' in raw:  # push-to-talk during a capture: handled at once, not queued
                if audio_input is not None:
                    try:
                        pressed = json.loads(raw).get("pressed_at")
                    except (ValueError, AttributeError):
                        pressed = None
                    audio_input.force_pressed_at = (float(pressed) if isinstance(pressed, (int, float))
                                                    and not isinstance(pressed, bool) else None)
                    audio_input.force_flag.set()
                continue
            if '"op": "threshold"' in raw:  # new wake threshold, applied at once (also before the mic opens)
                try:
                    value = float(json.loads(raw)["value"])
                    if not 0.01 <= value <= 0.99:
                        raise ValueError(value)
                    os.environ["PROJECT_A_WAKE_THRESHOLD"] = str(value)
                    if audio_input is not None:
                        audio_input.set_wake_threshold(value)
                except Exception as error:
                    emit("warning", error="喚醒門檻設定失敗：" + str(error)[:80])
                continue
            commands.put(raw)
        commands.put(None)
    threading.Thread(target=read_commands, daemon=True).start()

    def recognise(samples):
        with redirect_stdout(sys.stderr):
            text = model.transcribe(audio=(samples, 16000), context=ASR_CONTEXT, language="Chinese")[0].text.strip()
        text = to_traditional(text) if text else ""
        return "" if context_echo(text) else text

    def recognise_short(samples):
        """For the 1.2-1.6 s wake and stop-word checks: at most 40 tokens, so noise the recogniser
        turns into a long made-up text costs 0.3 s instead of 3 s (seen in the 2026-12-20 dry run)."""
        limit = getattr(model, "max_new_tokens", None)
        try:
            if limit is not None:
                model.max_new_tokens = 40
            return recognise(samples)
        finally:
            if limit is not None:
                model.max_new_tokens = limit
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
                    # On a CPU-only PC one check takes ~2 s (Ryzen 9, 8 threads, 2026-12-20): wake would lag
                    # and the recogniser would run flat out whenever people talk, so there it is off unless
                    # PROJECT_A_ASR_WAKE=1; the small spotter and the key still wake Jarvis.
                    if command.get("enabled") and os.getenv(
                            "PROJECT_A_ASR_WAKE", "1" if str(device).startswith("cuda") else "0") != "0":
                        audio_input.wake_monitor(commands, recognise_short)
                    continue
                if command.get("op") == "barge":
                    if command.get("spoken"):
                        audio_input.note_own(command["spoken"], command.get("echo_seconds") is not None)
                    if command.get("enabled"):
                        audio_input.barge_monitor(commands, command.get("spoken", ""), recognise_short,
                                                  command.get("echo_seconds"), bool(command.get("notice")))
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
                        unfinished = bool(text) and unfinished_sentence(text)
                        core = re.sub(r"\s+", "", normalise(text or ""))
                        return dict(complete=None, hold=unfinished,
                                    likely=not unfinished and len(core) >= 7 and bool(SENTENCE_FINAL.search(core)))
                    samples, speech_ended_at, max_rms, frames_seen, timing = audio_input.capture(
                        float(command.get("timeout", 15)),
                        use_wake_buffer=command.get("use_wake_buffer", True),
                        settings=command.get("capture"),
                        on_partial=partial if command.get("partial", True) else None,
                        on_endpoint=endpoint if command.get("early_endpoint", True) else None,
                        forced=bool(command.get("forced")),
                        pressed_at=command.get("pressed_at") if isinstance(command.get("pressed_at"), (int, float))
                        else None,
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
                own_echo = getattr(audio_input, "capture_echo", "") if audio_input is not None else ""
                if text and own_echo:  # started during a notice: drop Jarvis's own words heard back
                    text = strip_echo(text, own_echo)
                if text and audio_input is not None and os.getenv("PROJECT_A_OWN_ECHO_FILTER", "1") != "0":
                    # Jarvis's own last sentences heard back through the loudspeaker are not a request.
                    recent_own = audio_input.recent_own(float(os.getenv("PROJECT_A_OWN_ECHO_SECONDS", "20")))
                    kept = strip_own_echo(text, recent_own) if recent_own else text
                    if kept != text:
                        print(f"[own_echo] dropped {text[:60]!r} kept {kept[:60]!r}", file=sys.stderr, flush=True)
                        text = kept
                if text and context_echo(text):
                    # The recogniser repeated its own prompt (noise, no speech): nothing was said.
                    emit("empty", max_rms=None, reason="context_echo", dropped=text[:60],
                         threshold=audio_input.effective_threshold() if audio_input else None)
                    continue
                emit(
                    "transcript" if text else "empty",
                    text=text,
                    speech_ended_at=speech_ended_at,
                    speech_ended_mono=getattr(speech_ended_at, "mono", None),
                    speech_started_mono=getattr(speech_ended_at, "started_mono", None),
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
