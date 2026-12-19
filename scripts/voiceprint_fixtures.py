"""Build replay fixtures for scripts/voiceprint_e2e.sh from voice-detect's archived recordings.

Runs with voice-detect's Windows Python (needs numpy only). For each scenario it writes a
[left, right] pair of mono 16 kHz WAVs: the archived speech with pauses shortened (so one
continuous speech turn covers the test), louder on the side of the requested zone
(voice-detect two-mic default: right louder -> A, left louder -> B), after optional silence.
No microphone or speaker is used.

    python voiceprint_fixtures.py OUT_DIR RECORDINGS_DIR [--lead 20] [--seconds 60]
"""
import argparse
import json
from pathlib import Path
import wave

import numpy as np

RATE = 16000
# scenario -> (archived clip, zone)
SCENARIOS = {
    "ua_A": ("query.wav", "A"),             # enrolled speaker 1, standing in zone A
    "ub_B": ("speaker_02_query.wav", "B"),  # enrolled speaker 2, standing in zone B
    "unk_A": ("unknown_query.wav", "A"),    # never-enrolled voice
}
ENROLL = {
    "U_A": ("enroll_1.wav", "enroll_2.wav"),
    "U_B": ("speaker_02_enroll_1.wav", "speaker_02_enroll_2.wav"),
}


def read(path):
    with wave.open(str(path)) as source:
        if source.getframerate() != RATE or source.getnchannels() != 1 or source.getsampwidth() != 2:
            raise ValueError(f"{path}: expected 16 kHz mono 16-bit")
        return np.frombuffer(source.readframes(source.getnframes()), np.int16).astype(np.float32) / 32768


def write(path, audio):
    with wave.open(str(path), "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(RATE)
        target.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())


def continuous_speech(audio, max_gap=0.25):
    """Drop pauses longer than max_gap so the voiceprint node sees one speech turn."""
    import webrtcvad  # same VAD as voice-detect's recognizer (installed in its venv)

    vad = webrtcvad.Vad(1)
    frame = RATE * 30 // 1000
    frames = audio[:len(audio) // frame * frame].reshape(-1, frame)
    pcm = (np.clip(frames, -1, 1) * 32767).astype(np.int16)
    voiced = np.array([vad.is_speech(row.tobytes(), RATE) for row in pcm])
    if not voiced.any():
        raise ValueError("no speech found")
    first = int(np.argmax(voiced))
    keep, gap = [], 0
    for index in range(max(0, first - 5), len(frames)):
        gap = 0 if voiced[index] else gap + 1
        if gap * frame <= max_gap * RATE:
            keep.append(frames[index])
    return np.concatenate(keep)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    parser.add_argument("recordings", type=Path)
    parser.add_argument("--lead", type=float, default=0, help="silence before the speech (s)")
    parser.add_argument("--seconds", type=float, default=60, help="speech length after the lead (s)")
    parser.add_argument("--side-db", type=float, default=10, help="level difference between the mics")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(7)
    made = {}
    for name, (clip, zone) in SCENARIOS.items():
        speech = continuous_speech(read(args.recordings / clip))
        speech = np.tile(speech, int(np.ceil(args.seconds * RATE / len(speech))))[:round(args.seconds * RATE)]
        audio = np.concatenate([np.zeros(round(args.lead * RATE), np.float32), speech])
        quiet = 10 ** (-args.side_db / 20)
        near, far = audio, audio * quiet
        left, right = (far, near) if zone == "A" else (near, far)
        files = []
        for side, track in (("left", left), ("right", right)):
            # A little independent noise keeps the level comparison realistic in the pauses.
            noisy = track + rng.normal(0, 2e-4, len(track)).astype(np.float32)
            path = args.out / f"{name}_{side}.wav"
            write(path, noisy)
            files.append(str(path))
        made[name] = dict(zone=zone, tracks=files, clip=clip)
    enroll = {user: [str(args.recordings / clip) for clip in clips] for user, clips in ENROLL.items()}
    print(json.dumps(dict(scenarios=made, enroll=enroll), ensure_ascii=False))


if __name__ == "__main__":
    main()
