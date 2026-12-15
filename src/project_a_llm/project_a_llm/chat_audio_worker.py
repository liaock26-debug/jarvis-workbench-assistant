"""Persistent ASR + streaming keyword + bounded adaptive speech capture worker; stdin/stdout JSON protocol."""
import json
import os
import subprocess
import sys
import threading
import time
from collections import deque

OUTPUT = threading.Lock()
PROTOCOL_OUT = sys.stdout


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
        self.capture_settings = None
        source = os.getenv("PROJECT_A_VOICE_SOURCE", "RDPSource")
        self.source = os.getenv("PROJECT_A_VOICE_SOURCE_LABEL", source)
        command = json.loads(os.getenv("PROJECT_A_VOICE_CAPTURE_COMMAND", "null")) or [
            "parec", "--raw", "--latency-msec=100", "--format=s16le", "--channels=1", "--rate=16000", "--device", source
        ]
        self.proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=self.read, daemon=True).start()

    def effective_threshold(self) -> float:
        return round(max(self.floor_rms, min(0.0120, self.noise_rms * 3.5)), 6)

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
                            # Do not feed the wake word itself back into Chinese ASR.
                            self.wake_seq = self.seq
                            self.last_hit = time.time()
                            self.hit_count += 1
                            emit("wake", keyword=self.spotter.keyword)
                    if time.monotonic() - self.last_telemetry >= 0.35:
                        self.last_telemetry = time.monotonic()
                        emit(
                            "telemetry",
                            source=self.source,
                            keyword=self.spotter.keyword,
                            rms=round(rms, 6),
                            peak=round(peak, 6),
                            dbfs=round(20 * float(self.np.log10(max(rms, 1e-4))), 1),
                            voice_rms_threshold=self.effective_threshold(),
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

    def capture(self, timeout=15, *, use_wake_buffer=True, settings=None):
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
        max_speech_sec = settings["max_seconds"]
        with self.condition:
            cursor = self.wake_seq if use_wake_buffer and time.monotonic() - self.wake_at < 2 else self.seq
            self.wake_at = 0
        chunks, pre = [], deque(maxlen=3 + min_frames)
        voiced = silence = 0
        frames_seen = 0
        max_rms = 0.0
        started = time.monotonic()
        speech_started = None
        last_frame_at = started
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
                    return utt, ended_at, round(max_rms, 6), frames_seen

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
                loud = rms >= threshold
                if not chunks:
                    pre.append(raw)
                    voiced = voiced + 1 if loud else 0
                    if voiced >= min_frames:
                        chunks.extend(pre)
                        preroll = len(pre) - min_frames
                        silence = 0
                        speech_started = last_frame_at
                        emit("recording")
                else:
                    chunks.append(raw)
                    silence = 0 if loud else silence + 1
                    if silence >= end_silence or len(chunks) - preroll >= max_speech_sec * 10:
                        utt, ended_at = self._finalize_utterance(chunks, silence)
                        return utt, ended_at, round(max_rms, 6), frames_seen

        return None, None, round(max_rms, 6), frames_seen

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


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
    emit("ready", device=device, model=os.getenv("PROJECT_A_ASR_MODEL", "Qwen/Qwen3-ASR-0.6B"))
    try:
        for line in sys.stdin:
            try:
                command = json.loads(line)
                if command.get("op") in ("wake", "listen") and not command.get("wav") and audio_input is None:
                    from chat_kws import JarvisSpotter
                    audio_input = AudioInput(np, JarvisSpotter())
                    emit("wake_ready")
                if command.get("op") == "wake":
                    audio_input.enable_wake(bool(command.get("enabled")))
                    continue
                if command.get("op") != "listen":
                    raise ValueError("未知音訊指令")
                audio = command.get("wav")
                speech_ended_at = None
                if not audio:
                    audio_input.enable_wake(False)
                    samples, speech_ended_at, max_rms, frames_seen = audio_input.capture(
                        float(command.get("timeout", 15)),
                        use_wake_buffer=command.get("use_wake_buffer", True),
                        settings=command.get("capture"),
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
                emit("recognizing")
                before = time.monotonic()
                with redirect_stdout(sys.stderr):
                    text = model.transcribe(audio=audio, language="Chinese")[0].text.strip()
                text = subprocess.run(
                    ["uconv", "-f", "UTF-8", "-t", "UTF-8", "-x", "Simplified-Traditional"],
                    input=text,
                    text=True,
                    capture_output=True,
                    check=True,
                ).stdout
                emit(
                    "transcript" if text else "empty",
                    text=text,
                    speech_ended_at=speech_ended_at,
                    duration_ms=round((time.monotonic() - before) * 1000),
                )
            except Exception as error:
                emit("error", error=str(error))
    finally:
        if audio_input:
            audio_input.close()


if __name__ == "__main__":
    main()
