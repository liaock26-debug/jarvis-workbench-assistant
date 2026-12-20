"""Run voice-detect live worker while teeing raw direction/level telemetry to stderr for Main Console."""
import json
from pathlib import Path
import sys
import time


def main():
    if len(sys.argv) < 3:
        raise SystemExit("Usage: voice_worker_bridge.py <voice_detect_root> <live_config_json>")
    root = Path(sys.argv[1]).resolve()
    config = Path(sys.argv[2]).resolve()
    sys.path.insert(0, str(root))
    from src.live import run_live

    def emit(event):
        event = dict(event, emitted_at=time.time())  # Windows clock: the WSL node measures each observation's age
        line = json.dumps(event, ensure_ascii=False, allow_nan=False)
        print(line, flush=True)
        if event.get("kind") in ("features", "status", "error"):
            print("VOICE_DETECT_EVENT " + line, file=sys.stderr, flush=True)

    try:
        run_live(config, emit)
    except KeyboardInterrupt:
        return 0
    except Exception as error:
        emit(dict(kind="error", error=str(error)))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
