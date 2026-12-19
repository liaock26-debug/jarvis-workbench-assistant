#!/usr/bin/env python3
"""Synthesise Jarvis's lines for the demo-simulation video (run inside WSL, ROS env sourced).

Uses the live system's own speech path: project_a_llm.jarvis_tts.clean_spoken_text() and
TtsSynthesizer.synthesize_to_file() with the saved TTS settings (Windows voice, speed, loudness).

  python3 scripts/make_demo_video_tts.py <jobs.json>

jobs.json: [{"text": "...", "out": "/mnt/c/.../tts_01.wav"}, ...].  Prints one JSON line per job.
"""
import json
import sys
from pathlib import Path

from project_a_llm.jarvis_tts import TtsSynthesizer, clean_spoken_text


def main():
    jobs = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    tts = TtsSynthesizer()
    try:
        for job in jobs:
            out = Path(job["out"])
            spoken = clean_spoken_text(job["text"])
            try:
                info = tts.synthesize_to_file(spoken, out)
                print(json.dumps({"out": str(out), "ok": out.is_file(), "spoken": spoken,
                                  "engine": info.get("engine_used")}, ensure_ascii=False), flush=True)
            except Exception as error:  # one failed line must not stop the rest
                print(json.dumps({"out": str(out), "ok": False, "error": str(error)[-200:]},
                                 ensure_ascii=False), flush=True)
    finally:
        tts.close()


if __name__ == "__main__":
    main()
