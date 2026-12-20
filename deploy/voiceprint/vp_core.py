#!/usr/bin/env python3
"""Two-microphone voiceprint and left/right detection for Jarvis on this Linux PC.

Run through voiceprint.sh. Uses the speech-recognition venv (numpy, scipy, sherpa_onnx); no ROS here.
  setup [A|B]   four guided recordings (each person at each delivery side), then an honest self-test
  test          live: prints who spoke and from which side
  worker        same, as JSON lines for vp_node.py
  levels        live level of both microphones
Audio is never written to disk: profile.json keeps only voice embeddings and level differences.
"""
import argparse
import collections
import json
import math
import os
import subprocess
import sys
import threading
import time
import urllib.request
import wave
from pathlib import Path

import numpy as np
import scipy.signal as sg
import sherpa_onnx

RATE, BLOCK = 16000, 512
BLOCK_S = BLOCK / RATE
HERE = Path(__file__).resolve().parent
MODEL = HERE / "models/campplus.onnx"
VAD = Path.home() / ".cache/project_a/vad/silero_vad.onnx"
PROFILE = Path(os.getenv("JARVIS_VP_PROFILE", HERE / "profile.json"))
STRICT = os.getenv("JARVIS_VP_STRICT") == "1"
REPLAY = os.getenv("JARVIS_VP_REPLAY")  # tests only: folder of stereo 16 kHz WAVs instead of microphones
USERS = {"U_A": "員工A", "U_B": "員工B"}
SIDES = {"A": ("左", "Place_L"), "B": ("右", "Place_R")}  # Jarvis's work areas and their delivery spots
MIN_SPEECH = 0.5     # s of speech before a first answer
WINDOW = 1.2         # s of latest speech used for the voiceprint: shorter = quicker, but less sure
SIDE_WINDOW = 1.5    # s of latest speech used for left/right
GAP = 0.4            # s of silence that ends an utterance
UPDATE = 0.2         # s of new speech between answers
THRESHOLD = 0.40     # lowest similarity accepted as that person
MARGIN = 0.08        # best voice must beat the other by this much
CONFIRM = 2          # answers for the other person needed before switching to them ...
CLEAR_GAP = 0.25     # ... unless one answer beats the current person by this much
HOLD = 5.0           # s an identity stays after its last sure answer; a new identity replaces it at once
REPEAT = 0.5         # s between repeats of a held identity while nobody speaks
LATENCY = 0.06       # s between sound and its arrival here
PROMPTS = {
    "A": "「Jarvis，我的筆在哪裡？請幫我把橡皮擦拿到桌面，用完以後再幫我收回去，謝謝你。」",
    "B": "「Jarvis，可以借我立可帶嗎？沒問題，請把筆芯盒放到交付區，今天的工作快要完成了。」",
}


def db(power):
    return 10 * math.log10(max(float(power), 1e-12))


# ---------------------------------------------------------------- microphones

def usb_mics():
    """USB microphones (not the webcam, which Jarvis itself listens to), keyed by USB port."""
    found = {}
    for source in json.loads(subprocess.run(["pactl", "-f", "json", "list", "sources"], capture_output=True,
                                            text=True, check=True, env=dict(os.environ, LC_ALL="C.UTF-8")).stdout):
        props = source["properties"]
        port = props.get("device.bus_path") or props.get("device.bus-path") or ""
        if "-usb-" not in port or source["name"].endswith(".monitor") or "webcam" in source["name"].lower():
            continue
        volume = [v["value"] for v in source["volume"].values()]
        found[port] = dict(name=source["name"], volume=max(volume), mute=source["mute"])
    return found


def choose_ports(profile=None):
    mics = usb_mics()
    if profile and profile.get("ports"):
        missing = [p for p in profile["ports"] if p not in mics]
        if missing:
            raise SystemExit("[FAIL] 校正時用的 USB 麥克風不在原來的孔：" + "、".join(map(port_name, missing))
                             + "\n       請插回原來的孔；如果換過孔，請重新校正（setup）。")
        return profile["ports"], mics
    ports = sorted(mics)
    if len(ports) != 2:
        raise SystemExit(f"[FAIL] 需要剛好 2 支 USB 麥克風（不含網路攝影機），現在找到 {len(ports)} 支。")
    return ports, mics


def port_name(port):
    return "USB 孔 1-" + port.split("-usb-0:")[-1].split(":")[0]


class Mic(threading.Thread):
    def __init__(self, port):
        super().__init__(daemon=True)
        self.port, self.lock = port, threading.Lock()
        self.chunks, self.count, self.last, self.stopping, self.proc = collections.deque(), 0, time.monotonic(), False, None

    def run(self):
        while not self.stopping:
            try:
                name = usb_mics()[self.port]["name"]
                self.proc = subprocess.Popen(["parec", "-d", name, "--format=s16le", f"--rate={RATE}", "--channels=1",
                                              "--latency-msec=30", "--client-name=jarvis-voiceprint"],
                                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                while not self.stopping:
                    data = self.proc.stdout.read(BLOCK)  # 16 ms
                    if len(data) < BLOCK:
                        break
                    with self.lock:
                        self.chunks.append(np.frombuffer(data, np.int16).astype(np.float32) / 32768)
                        self.count += BLOCK // 2
                        self.last = time.monotonic()
            except (KeyError, OSError, subprocess.SubprocessError, ValueError):
                pass
            finally:
                self.kill()
            if not self.stopping:
                time.sleep(1)

    def kill(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()

    def take(self, n):
        with self.lock:
            data = np.concatenate(self.chunks) if self.chunks else np.zeros(0, np.float32)
            self.chunks = collections.deque([data[n:]] if len(data) > n else [])
            self.count = len(data) - len(data[:n])
            return data[:n]

    def stop(self):
        self.stopping = True
        self.kill()


class Pair:
    """Both microphones in step. read() -> (block1, block2, time of the sound on time.monotonic())."""
    def __init__(self, ports):
        self.mics = [Mic(p) for p in ports]
        for mic in self.mics:
            mic.start()
        self.warned = None

    def read(self):
        while True:
            counts = [m.count for m in self.mics]
            if min(counts) >= BLOCK:
                break
            silent = [m for m in self.mics if time.monotonic() - m.last > 2.5]
            if silent and (self.warned is None or time.monotonic() - self.warned > 10):
                self.warned = time.monotonic()
                print("[注意] 收不到聲音：" + "、".join(port_name(m.port) for m in silent), file=sys.stderr, flush=True)
            time.sleep(0.005)
        low = min(counts)
        # A late start, a stall or clock drift must not shift one microphone against the other.
        for mic, count in zip(self.mics, counts):
            extra = (count - low if count - low > RATE // 5 else 0) + (low - RATE // 2 if low > RATE else 0)
            if extra:
                mic.take(extra)
        waiting = min(m.count for m in self.mics)
        a, b = (m.take(BLOCK) for m in self.mics)
        return a, b, time.monotonic() - LATENCY - max(0, waiting - BLOCK) / RATE

    def close(self):
        for mic in self.mics:
            mic.stop()


class ReplayPair:
    def __init__(self, path, realtime):
        with wave.open(str(path)) as f:
            assert f.getframerate() == RATE and f.getnchannels() == 2
            self.x = np.frombuffer(f.readframes(f.getnframes()), np.int16).reshape(-1, 2).astype(np.float32) / 32768
        self.i, self.t0, self.realtime = 0, time.monotonic(), realtime

    def read(self):
        part = self.x[self.i:self.i + BLOCK]
        if len(part) < BLOCK:
            raise EOFError
        self.i += BLOCK
        now = self.t0 + self.i / RATE
        if self.realtime:
            time.sleep(max(0, now - time.monotonic()))
        return part[:, 0], part[:, 1], now

    def close(self):
        pass


# ---------------------------------------------------------------- signal analysis

class Analyzer:
    """Per 32 ms block: is someone speaking, and how loud is the voice band on each microphone."""
    def __init__(self, gain_db=14.0):
        self.gain = 10 ** (gain_db / 20)
        self.clean = [self.filter(sg.butter(4, 100, "hp", fs=RATE, output="sos")) for _ in range(2)]
        self.band = [self.filter(sg.butter(4, (250, 4000), "bp", fs=RATE, output="sos")) for _ in range(2)]
        self.vads = [self.vad() for _ in range(2)]
        self.quiet = [collections.deque(maxlen=300) for _ in range(2)]  # ~10 s of non-speech power

    @staticmethod
    def filter(sos):
        state = np.zeros((sos.shape[0], 2))

        def run(x):
            nonlocal state
            y, state = sg.sosfilt(sos, x, zi=state)
            return y.astype(np.float32)
        return run

    @staticmethod
    def vad():
        config = sherpa_onnx.VadModelConfig()
        config.silero_vad.model = str(VAD)
        config.silero_vad.threshold = 0.5
        config.silero_vad.min_silence_duration = 0.2
        config.silero_vad.min_speech_duration = 0.1
        config.silero_vad.window_size = BLOCK
        config.sample_rate = RATE
        return sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=60)

    def noise(self, i):
        return float(np.percentile(self.quiet[i], 30)) if len(self.quiet[i]) >= 10 else 10 ** (-58 / 10)

    def push(self, a, b):
        audio = [f(x) for f, x in zip(self.clean, (a, b))]
        power = [float(np.mean(f(x) ** 2)) for f, x in zip(self.band, (a, b))]
        voiced = False
        for vad, x in zip(self.vads, audio):
            vad.accept_waveform(np.clip(x * self.gain, -1, 1))
            while not vad.empty():
                vad.pop()
            voiced |= vad.is_speech_detected()
        if not voiced:
            for quiet, p in zip(self.quiet, power):
                quiet.append(p)
        return voiced, audio, power


class Embedder:
    def __init__(self, threads=2):
        self.extractor = sherpa_onnx.SpeakerEmbeddingExtractor(
            sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(MODEL), num_threads=threads))

    def __call__(self, audio):
        peak = float(np.abs(audio).max()) or 1.0
        stream = self.extractor.create_stream()
        stream.accept_waveform(RATE, (audio * (0.5 / peak)).astype(np.float32))
        stream.input_finished()
        v = np.array(self.extractor.compute(stream), np.float32)
        return v / (np.linalg.norm(v) + 1e-9)


def level_difference(blocks, noise):
    """Voice level on microphone 1 minus microphone 2 (dB), room noise removed. None if too quiet."""
    power = np.array([b["power"] for b in blocks])
    loud = power.max(axis=1) > 4 * max(noise)
    if loud.sum() < 5:
        return None
    total = np.maximum(power[loud].mean(axis=0) - np.array(noise), np.array(noise) * 0.1)
    return db(total[0]) - db(total[1])


def voice_audio(blocks, noise):
    """The speech as heard by the better microphone for it, with that microphone's index."""
    snr = [np.mean([b["power"][i] for b in blocks]) / noise[i] for i in range(2)]
    best = int(np.argmax(snr))
    return np.concatenate([b["audio"][best] for b in blocks]), best


# ---------------------------------------------------------------- profile

def unit(vectors):
    v = np.mean(np.asarray(vectors, np.float32), axis=0)
    return v / (np.linalg.norm(v) + 1e-9)


def load_profile():
    return json.loads(PROFILE.read_text()) if PROFILE.is_file() else {}


def save_profile(profile):
    tmp = PROFILE.with_suffix(".tmp")
    tmp.touch(mode=0o600)
    tmp.write_text(json.dumps(profile, ensure_ascii=False))
    tmp.replace(PROFILE)


def build(profile):
    """Everything the live recogniser needs, plus a self-test that never scores a recording against itself."""
    records = profile.get("records", {})
    people = {u: unit([unit(r["emb"]) for r in sides.values()]) for u, sides in records.items() if sides}
    model = dict(people=people, threshold=THRESHOLD, side=None, report={})
    own, other, right, total = [], [], 0, 0
    for user, sides in records.items():
        for side, rec in sides.items():
            rest = [unit(r["emb"]) for s, r in sides.items() if s != side]
            rivals = [c for u, c in people.items() if u != user]
            if not rest:
                continue
            for e in np.asarray(rec["emb"], np.float32):
                mine, theirs = float(e @ unit(rest)), max([float(e @ c) for c in rivals], default=-1.0)
                own.append(mine)
                total += 1
                right += mine - theirs >= MARGIN
                if rivals:
                    other.append(theirs)
    if own:
        model["report"]["voice"] = dict(correct=right, total=total, own=round(float(np.median(own)), 2),
                                        other=round(float(np.median(other)), 2) if other else None)
    diffs = {s: [d for sides in records.values() for d in sides.get(s, {}).get("diff", [])] for s in SIDES}
    if all(diffs.values()):
        a, b = (float(np.median(diffs[s])) for s in ("A", "B"))
        model["side"] = dict(A=a, B=b)
        hits = [classify_side(d, model["side"]) == s for s in SIDES for d in diffs[s]]
        model["report"]["side"] = dict(correct=sum(hits), total=len(hits), A=round(a, 1), B=round(b, 1))
    return model


def classify_side(diff, side):
    """"A", "B", or "" when the sound is too close to the middle."""
    if diff is None or not side:
        return ""
    middle, half = (side["A"] + side["B"]) / 2, (side["A"] - side["B"]) / 2
    if abs(half) < 1.0:
        return ""
    position = (diff - middle) / half  # +1 at A, -1 at B
    return "A" if position > 0.2 else "B" if position < -0.2 else ""


def classify_voice(embedding, model):
    scores = {u: float(embedding @ c) for u, c in model["people"].items()}
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    user, best = ranked[0]
    gap = best - ranked[1][1] if len(ranked) > 1 else None
    accepted = best >= model["threshold"] and (gap is None or gap >= MARGIN)
    return (user if accepted else ""), best, gap, scores


# ---------------------------------------------------------------- live recognition

class Steady:
    """Turns single answers, which flicker, into one steady identity."""
    def __init__(self):
        self.user, self.sure_at, self.rival, self.votes = "", 0.0, "", 0

    def update(self, user, gap, now):
        """One answer ("" = unsure) -> (identity to report, whether it is only carried over)."""
        if self.user and now - self.sure_at >= HOLD:
            self.user = ""
        if user and self.user and user != self.user:
            self.votes = self.votes + 1 if user == self.rival else 1
            self.rival = user
            if self.votes < CONFIRM and (gap or 0) < CLEAR_GAP:
                return self.user, True
        if user:
            self.user, self.sure_at, self.rival, self.votes = user, now, "", 0
            return user, False
        return self.user, bool(self.user)


class SteadySide:
    """The same for left/right: an unclear answer keeps the side, the other side needs CONFIRM answers in a row."""
    def __init__(self):
        self.user, self.side, self.votes = "", "", 0

    def update(self, side, user):
        if user != self.user or not self.side:  # somebody else, or nothing known yet: believe it at once
            self.user, self.side, self.votes = user, side, 0
        elif side in ("", self.side):
            self.votes = 0
        else:
            self.votes += 1
            if self.votes >= CONFIRM:
                self.side, self.votes = side, 0
        return self.side


class Recogniser:
    def __init__(self, pair, profile, emit):
        self.pair, self.emit, self.model = pair, emit, build(profile)
        self.analyzer, self.embed = Analyzer(profile.get("gain_db", 14.0)), Embedder()
        self.steady, self.steady_side = Steady(), SteadySide()
        self.known, self.sent = None, 0.0  # known: last result that named someone

    def run(self):
        speech, since, last, before = [], 0.0, None, collections.deque(maxlen=6)
        try:
            while True:
                a, b, now = self.pair.read()
                voiced, audio, power = self.analyzer.push(a, b)
                block = dict(audio=audio, power=power, time=now)
                if voiced:
                    if not speech:  # the detector needs ~0.1-0.2 s to notice the first sound
                        speech.extend(before)
                    before.clear()
                    speech.append(block)
                    del speech[:-int(WINDOW / BLOCK_S)]
                    since, last = since + BLOCK_S, now
                    if since >= UPDATE and len(speech) * BLOCK_S >= MIN_SPEECH:
                        self.answer(speech, False)
                        since = 0.0
                    continue
                before.append(block)
                if speech and now - last >= GAP:
                    if len(speech) * BLOCK_S >= MIN_SPEECH:
                        self.answer(speech, True)
                    elif not self.carry(last, final=True):
                        self.emit(dict(kind="short", user="", time=last, seconds=len(speech) * BLOCK_S, final=True))
                    speech, since = [], 0.0
                elif not speech and now - self.sent >= REPEAT:
                    self.carry(now)
        except EOFError:
            if len(speech) * BLOCK_S >= MIN_SPEECH:
                self.answer(speech, True)

    def answer(self, speech, final):
        noise = [self.analyzer.noise(i) for i in range(2)]
        audio, mic = voice_audio(speech, noise)
        user, score, gap, scores = classify_voice(self.embed(audio), self.model)
        diff = level_difference(speech[-int(SIDE_WINDOW / BLOCK_S):], noise)
        now = speech[-1]["time"]
        steady, held = self.steady.update(user, gap, now)
        self.report(dict(kind="answer", time=now, final=final, user=steady, held=held, heard=user, score=score, gap=gap,
                         scores=scores, threshold=self.model["threshold"], mic="AB"[mic], diff=diff,
                         side=self.steady_side.update(classify_side(diff, self.model["side"]), steady), seconds=len(speech) * BLOCK_S,
                         rms=db(np.mean(audio ** 2))))

    def carry(self, now, final=False):
        """Nothing new to judge (silence, or a word too short): repeat the held identity and its side, or end it."""
        if not self.known:
            return False
        user, _ = self.steady.update("", None, now)
        if not user:
            self.steady_side = SteadySide()
        self.report(dict(self.known, time=now, final=final, user=user, held=bool(user), heard="", repeat=True,
                         side=self.known["side"] if user else ""))
        return bool(user)

    def report(self, r):
        r["cleared"] = bool(self.known) and not r["user"]  # the moment a held identity runs out
        self.known = r if r["user"] else None
        self.sent = r["time"]
        self.emit(r)


def open_pair(profile, name=None):
    if REPLAY:
        return ReplayPair(Path(REPLAY) / f"{name or 'live'}.wav", realtime=name is None)
    ports, mics = choose_ports(profile)
    for port in ports:
        if mics[port]["mute"]:
            raise SystemExit(f"[FAIL] {port_name(port)} 被靜音了，請先打開。")
        saved = (profile.get("volumes") or {}).get(port)
        if saved and saved != mics[port]["volume"]:
            print(f"[注意] {port_name(port)} 的音量和校正時不同，左右判斷可能不準；請調回或重新校正。", file=sys.stderr, flush=True)
    return Pair(ports)


def need_profile():
    profile = load_profile()
    model = build(profile)
    if not model["people"]:
        raise SystemExit("[FAIL] 還沒有校正過。請先執行：bash ~/jarvis_voiceprint/voiceprint.sh setup")
    return profile, model


def worker():
    profile, model = need_profile()

    def send(topic, data):
        print(json.dumps(dict(topic=topic, data=data), ensure_ascii=False), flush=True)

    def emit(r):
        # Jarvis v3 accepts a spoken 「我是員工A」 only while there is no voiceprint message at all. So an unsure
        # answer stays silent: a recognised voice decides, otherwise what the person said does. The one exception is
        # the moment a held identity runs out, so that Jarvis drops it then. JARVIS_VP_STRICT=1 reports unsure
        # voices too; Jarvis then refuses them.
        if not STRICT and not r["user"] and not r.get("cleared"):
            return None
        stamp = dict(source="voice_detect", mono=round(r["time"], 3),
                     timestamp=round(time.time() - (time.monotonic() - r["time"]), 3))
        if r["kind"] == "short":
            return send("recognition", dict(stamp, status="insufficient_speech", user_id="",
                                            detected_speech_seconds=round(r["seconds"], 2),
                                            required_speech_seconds=MIN_SPEECH))
        status = "recognized" if r["user"] else "unknown"
        data = dict(stamp, status=status, user_id=r["user"], score=round(r["score"], 3), threshold=r["threshold"],
                    scores={u: round(s, 3) for u, s in r["scores"].items()}, microphone=r["mic"],
                    detected_speech_seconds=round(min(r["seconds"], 10), 2), required_speech_seconds=MIN_SPEECH,
                    input_rms_dbfs=round(r["rms"], 1), held=r["held"], repeat=r.get("repeat", False))
        if r["gap"] is not None:
            data["score_gap"] = round(r["gap"], 3)
        # Jarvis needs the direction to be at least as new as the voice, and the combined message last.
        send("recognition", data)
        send("direction", dict(stamp, repeat=r.get("repeat", False), status="ok" if r["side"] else "no_signal" if r["diff"] is None else "ambiguous",
                               location=r["side"] or "none", azimuth_deg=None))
        send("identity", dict(stamp, user_id=r["user"] or "none", location=r["side"] or "none"))

    pair = open_pair(profile)
    recogniser = Recogniser(pair, profile, emit)
    print(json.dumps(dict(topic="ready", data=dict(people=sorted(model["people"]), threshold=model["threshold"],
                                                   side=model["side"]))), flush=True)
    recogniser.run()


def describe(r):
    if r["kind"] == "short":
        return f"（只聽到 {r['seconds']:.1f} 秒，太短，無法判斷是誰）"
    who = USERS.get(r["user"], r["user"]) + ("（沿用）" if r["held"] else "") if r["user"] else "不確定是誰"
    side = "／".join(SIDES[r["side"]]) if r["side"] else "左右不確定"
    scores = "  ".join(f"{USERS.get(u, u)} {s:.2f}" for u, s in sorted(r["scores"].items()))
    diff = "-" if r["diff"] is None else f"{r['diff']:+.1f} dB"
    return f"{who}｜{side}      分數：{scores}（門檻 {r['threshold']:.2f}）  左右差 {diff}"


def test():
    profile, _ = need_profile()
    pair = open_pair(profile)
    print("請正常講話。身份一改變就印出（→），每講完一句再印一次：是誰｜在哪一側。按 Ctrl+C 結束。\n")
    shown = ""

    def show(r):
        nonlocal shown
        changed, shown = r["user"] != shown, r["user"]
        if changed or r["final"]:
            print(time.strftime("%H:%M:%S ") + ("→ " if changed else "  ") + describe(r), flush=True)

    try:
        Recogniser(pair, profile, show).run()
    except KeyboardInterrupt:
        print("\n結束。")
    finally:
        pair.close()


def levels():
    profile = load_profile()
    pair, analyzer = open_pair(profile), Analyzer()
    names = [port_name(m.port) for m in pair.mics]
    print("分別靠近兩支麥克風說話或輕敲，確認兩條都會動。按 Ctrl+C 結束。\n" + f"{names[0]:<34}{names[1]}")
    recent = collections.deque(maxlen=6)
    try:
        while True:
            a, b, _ = pair.read()
            _, _, power = analyzer.push(a, b)
            recent.append(power)
            bars = [max(0, min(24, int((db(max(p[i] for p in recent)) + 66) / 2))) for i in range(2)]
            print("\r" + "   ".join("█" * n + "·" * (24 - n) for n in bars), end="", flush=True)
    except KeyboardInterrupt:
        print("\n結束。")
    finally:
        pair.close()


# ---------------------------------------------------------------- guided calibration

def pause(text):
    if REPLAY:
        print(text)
    else:
        input(text)


def wait_until_jarvis_is_quiet():
    while not REPLAY:
        try:
            state = json.loads(urllib.request.urlopen("http://127.0.0.1:8767/api/active-session", timeout=3).read())
        except (OSError, ValueError):
            return
        if not state.get("voice_active"):
            return
        try:  # the V key only mutes: the voice stays "active" but no longer listens
            detail = json.loads(urllib.request.urlopen("http://127.0.0.1:8767/api/state?session_id="
                                                       + state["session_id"], timeout=3).read())
            if (detail.get("voice") or {}).get("muted"):
                return
        except (OSError, ValueError, KeyError):
            pass
        if input("Jarvis 現在正在聽，錄音內容會被當成指令。請到 /cue 按 V 關掉語音，再按 Enter：") == "skip":
            return


def record(profile, name, embed, seconds=6.0, limit=25.0):
    """Returns embeddings and level differences for one person at one side, or None with the reason printed."""
    pair, analyzer = open_pair(profile, name), Analyzer()
    speech, clipped, start = [], 0, None
    try:
        while len(speech) * BLOCK_S < seconds:
            a, b, now = pair.read()
            start = now if start is None else start
            voiced, audio, power = analyzer.push(a, b)
            if now - start < 1.0:  # learn the room noise first
                continue
            if voiced:
                speech.append(dict(audio=audio, power=power, time=now))
                clipped += max(np.abs(a).max(), np.abs(b).max()) > 0.98
            done = int(len(speech) * BLOCK_S / seconds * 30)
            print(f"\r  錄音中 {'█' * done}{'·' * (30 - done)} 請繼續唸 ", end="", flush=True)
            if now - start > limit:
                break
    except EOFError:
        pass
    finally:
        pair.close()
    print()
    heard, noise = len(speech) * BLOCK_S, [analyzer.noise(i) for i in range(2)]
    if heard < seconds * 0.7:
        print(f"  [重錄] 只聽到 {heard:.1f} 秒的講話。請大聲一點，連續唸完整段。")
        return None
    snr = [db(np.mean([s["power"][i] for s in speech])) - db(noise[i]) for i in range(2)]
    if max(snr) < 10:
        print(f"  [重錄] 聲音只比環境大 {max(snr):.0f} dB，太小聲。請靠近一點或大聲一點。")
        return None
    if clipped > len(speech) * 0.03:
        print("  [重錄] 聲音太大爆音了。請離麥克風遠一點。")
        return None
    size, hop = int(2.0 / BLOCK_S), int(0.8 / BLOCK_S)
    parts = [speech[i:i + size] for i in range(0, len(speech) - size + 1, hop)]
    diffs = [level_difference(p, noise) for p in parts]
    result = dict(emb=[embed(voice_audio(p, noise)[0]).round(5).tolist() for p in parts],
                  diff=[round(d, 2) for d in diffs if d is not None],
                  level=round(max(db(np.mean([s["power"][i] for s in speech])) for i in range(2)), 1),
                  when=time.strftime("%Y-%m-%d %H:%M:%S"))
    print(f"  [OK] {heard:.1f} 秒，比環境大 {max(snr):.0f} dB，左右差 {np.median(result['diff']):+.1f} dB")
    return result


def setup(only=None):
    profile = load_profile()
    if not only or not profile.get("records"):
        profile = dict(records={})
    ports, mics = (["replay-1", "replay-2"], {}) if REPLAY else choose_ports(profile)
    if mics:
        profile["ports"], profile["volumes"] = ports, {p: mics[p]["volume"] for p in ports}
        print("使用兩支 USB 麥克風：" + "、".join(map(port_name, ports)) + "（之後請不要換孔）")
    wait_until_jarvis_is_quiet()
    people = [only] if only else list(USERS)
    print(f"\n總共 {2 * len(people)} 段錄音，每段約 8 秒。講話的人用平常叫 Jarvis 的音量，其他人請安靜。")
    embed, step = Embedder(), 0
    for user in people:
        profile["records"][user] = {}
        for side, (word, spot) in SIDES.items():
            step += 1
            print(f"\n── 第 {step} 段：{USERS[user]}站在【{word}交付區 {spot}】旁邊 ──\n  唸：{PROMPTS[side]}\n  沒唸滿就重複唸，直到進度條滿。")
            for attempt in range(3):
                pause("  站好後按 Enter，等一秒再開始唸…")
                rec = record(profile, f"{user}_{side}", embed)
                if rec or REPLAY:
                    break
            if not rec:
                raise SystemExit("[FAIL] 這一段錄不起來，先不存檔。請檢查麥克風後重新執行 setup。")
            profile["records"][user][side] = rec
    found = [r["level"] for sides in profile["records"].values() for r in sides.values()]
    profile["gain_db"] = round(min(max(-22 - float(np.median(found)), 0), 30), 1)
    save_profile(profile)
    summary(build(profile))


def summary(model):
    print("\n══ 校正結果 ══")
    voice, side, good = model["report"].get("voice"), model["report"].get("side"), True
    if voice:
        rate = voice["correct"] / voice["total"]
        ok = rate >= 0.9 and len(model["people"]) > 1
        good &= ok
        print(f"[{'OK' if ok else '注意'}] 聲紋：用一側的錄音去認另一側的錄音，{voice['correct']}/{voice['total']} 段認對"
              f"（本人 {voice['own']}，對方 {voice['other']}，門檻 {model['threshold']}）")
        if len(model["people"]) < 2:
            print("       只有一位，還不能分辨兩個人。請另一位也錄：voiceprint.sh setup B（或 A）")
        elif not ok:
            print("       兩個人的聲音分得不夠開：請錄得靠近一點、環境安靜一點，再重錄。")
    if side:
        rate, spread = side["correct"] / side["total"], abs(side["A"] - side["B"])
        ok = rate >= 0.9 and spread >= 4
        good &= ok
        print(f"[{'OK' if ok else '注意'}] 左右：{side['correct']}/{side['total']} 段判斷正確（左 {side['A']:+.1f} dB，右 {side['B']:+.1f} dB）")
        if not ok:
            print("       左右差太小：請把兩支麥克風分得更開，各自靠近一側的站位，再重新校正。")
    print("下一步：bash ~/jarvis_voiceprint/voiceprint.sh " + ("test" if good else "setup") + "\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("setup", "test", "worker", "levels", "report"))
    parser.add_argument("who", nargs="?", choices=("A", "B"))
    args = parser.parse_args()
    for path in (MODEL, VAD):
        if not path.is_file():
            raise SystemExit(f"[FAIL] 缺少模型檔 {path}")
    if args.command == "setup":
        setup("U_" + args.who if args.who else None)
    elif args.command == "report":
        summary(need_profile()[1])
    else:
        dict(test=test, worker=worker, levels=levels)[args.command]()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已中斷，沒有存檔。")
        sys.exit(130)
