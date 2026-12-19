#!/usr/bin/env python3
"""Replay one scenario for the demo-simulation video and print a timeline (run inside WSL).

Used by scripts/make_demo_video.mjs: it starts the screen capture first, then runs this script
and timestamps every line it prints.  This is scripts/scenario_test.py's runner (same reset, same
steps, same checks) with two differences: it skips the extra "你好" backend probe (one Gemini call
fewer, and no stray turn on the audience screen), and it prints one JSON line per step:

  {"ev": "reset_done"}
  {"ev": "step_begin", "n": 3, "step": {...}}
  {"ev": "step_end", "n": 3, "turn": {"final": "...", "error": ""}, "events": ["arm_dispatch", ...]}
  {"ev": "result", "result": "PASS" | "FAIL", "detail": "...", "seconds": 116.2}

  python3 scripts/make_demo_video_replay.py scenarios/demo/full_script.json

Environment: the same as scenario_test.py (PROJECT_A_RUN_DIR selects the stack, e.g. the isolated
stack's run_iso directory).  The scenario's own checks decide PASS/FAIL; a FAIL take must not be
used for the video.
"""
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scenario_test as st  # noqa: E402


BREATHE = os.getenv("VIDEO_BREATHE", "1") != "0"


def emit(**data):
    print(json.dumps(data, ensure_ascii=False), flush=True)


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: make_demo_video_replay.py <scenario.json>")
    path = Path(sys.argv[1])
    if not path.is_absolute():
        path = st.ROOT / path
    scenario = json.loads(path.read_text(encoding="utf-8"))
    info = st.load_info()
    if info is None:
        emit(ev="result", result="FAIL", detail="stack not running (stack.json missing or dead pid)", seconds=0)
        sys.exit(1)
    stack = st.Stack(info)
    begin = time.monotonic()
    step_no = 0
    result, detail = "PASS", ""
    try:
        st.reset(stack)
        runner = st.Runner(stack, verbose=False)
        runner.new_session()
        emit(ev="reset_done", session_id=runner.sid)
        for step_no, step in enumerate(scenario["steps"], 1):
            emit(ev="step_begin", n=step_no, step=step)
            seq = runner.last_seq()
            # run_step() does the turn, the waits and the checks; recover the turn for the timeline.
            runner.run_step(step)
            state = stack.state(runner.sid)
            events = [e for e in state["events"] if e["seq"] > seq]
            turn = state["turns"][-1] if ("say" in step and state.get("turns")) else None
            announcements = [e.get("text") or "" for e in events if e["kind"] == "announcement"]
            final = "" if turn is None else (turn.get("final") or "")
            emit(ev="step_end", n=step_no,
                 turn=None if turn is None else {"final": final, "error": turn.get("error") or ""},
                 events=[e["kind"] for e in events], announcements=announcements)
            # In the real demo people talk between lines.  Leave the reply on the audience screen
            # long enough to read (and for Jarvis to say it) before the next line, so the stage is
            # recorded in real time instead of being frozen afterwards.
            if BREATHE and ("say" in step or "coordinator_reply" in step):
                chars = len(st.re.sub(r"^模擬執行結果[^：]*：", "", final)) + (len(announcements[-1]) if announcements else 0)
                pause = max(3.5, min(10.0, 1.5 + chars / 4.5))
                emit(ev="pause", n=step_no, seconds=round(pause, 1))
                time.sleep(pause)
    except (st.Failure, OSError, st.URLError, KeyError, ValueError) as error:
        result, detail = "FAIL", f"step {step_no}: {error}"
    finally:
        try:  # leave the stack clean and back on its real notifier, as scenario_test.py does
            stack.chat("POST", "/api/reset", {})
        except (OSError, st.URLError, ValueError):
            pass
    emit(ev="result", result=result, detail=detail, seconds=round(time.monotonic() - begin, 1),
         scenario=scenario.get("name", path.stem))
    sys.exit(0 if result == "PASS" else 1)


if __name__ == "__main__":
    main()
