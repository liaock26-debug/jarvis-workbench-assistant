"""Drive the isolated voiceprint stack started by scripts/voiceprint_e2e.sh (do not run directly).

For each scenario the two-mic voiceprint node replays a recorded speaker ([left, right] WAVs)
while Jarvis' voice loop hears a recorded command (testwav hook). The voice turn's actor must
be the replayed speaker; an un-enrolled voice must get the unknown-speaker refusal.
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

PORT = os.environ["PROJECT_A_CHAT_PORT"]
BASE = f"http://127.0.0.1:{PORT}"
HEADERS = {"Host": f"localhost:{PORT}", "Content-Type": "application/json"}
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULTS = []


def call(path, body=None, timeout=20):
    request = urllib.request.Request(BASE + path, headers=HEADERS,
                                     data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        return {"http_error": error.code, "body": error.read().decode(errors="replace")[:300]}


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""), flush=True)
    return ok


def speaker_node(action, config=None):
    env = dict(os.environ)
    if config:
        env["PROJECT_A_VOICEPRINT_CONFIG"] = config
    result = subprocess.run(["bash", os.path.join(ROOT, "scripts/run_demo.sh"), "speaker-node", action],
                            env=env, capture_output=True, text=True, timeout=120)
    print("   " + " | ".join(line for line in result.stdout.splitlines() if line.strip()), flush=True)
    return result.returncode == 0


def wait_observation(sid, expect_user, expect_area, seconds=25):
    """GET /api/state.speaker_observation is what a dashboard shows live."""
    deadline, seen = time.time() + seconds, None
    while time.time() < deadline:
        seen = call("/api/state?session_id=" + sid).get("speaker_observation") or {}
        if expect_user and seen.get("user_id") == expect_user and seen.get("location") == expect_area:
            return True, seen
        if not expect_user and seen.get("status") == "unknown":
            return True, seen
        time.sleep(0.5)
    return False, seen


def voice_turn(sid, wav, seconds):
    started = call("/api/voice", {"session_id": sid, "action": "start", "microphone": "testwav:" + wav,
                                  "think": False})
    if "http_error" in started:
        return None, f"voice start failed: {started}"
    began, last, state = time.time(), None, {}
    while time.time() - began < seconds:
        time.sleep(0.5)
        state = call("/api/state?session_id=" + sid)
        voice = state.get("voice", {})
        phase = (voice.get("phase"), (voice.get("text") or "")[:40], (voice.get("error") or "")[:80])
        if phase != last:
            print(f"   [{time.time() - began:5.1f}s] voice {phase}", flush=True)
            last = phase
        turns = state.get("turns", [])
        if turns and (turns[-1].get("final") or turns[-1].get("error")) and not state.get("busy"):
            break
    call("/api/voice", {"session_id": sid, "action": "stop"})
    turns = state.get("turns", [])
    return (turns[-1], state) if turns else (None, "no voice turn within %ss" % seconds)


def scenario(label, config, wav, expect_user, expect_area):
    print(f"\n== {label}", flush=True)
    # Forget the previous scenario's coordinator requests: a queued announcement is spoken right
    # after the wake word and would cover the recorded command.
    deadline = time.time() + 120
    while "http_error" in call("/api/reset", {}) and time.time() < deadline:
        time.sleep(1)
    if not check(f"{label}: voiceprint node starts (run_demo.sh speaker-node restart)",
                 speaker_node("restart", config)):
        return
    sid = call("/api/session", {"user_id": ""})["session_id"]
    ok, seen = wait_observation(sid, expect_user, expect_area)
    check(f"{label}: /api/state speaker_observation shows {expect_user or 'unknown'} {expect_area or ''}".rstrip(),
          ok, json.dumps({k: seen.get(k) for k in ("user_id", "location", "delivery_location", "status")},
                         ensure_ascii=False))
    turn, state = voice_turn(sid, wav, 150)
    if turn is None:
        check(f"{label}: voice turn completed", False, state)
        speaker_node("stop")
        return
    context = turn.get("speaker_context") or {}
    reply = turn.get("final") or turn.get("content") or turn.get("error") or ""
    print(f"   heard {turn.get('user')!r} -> actor {turn.get('actor')!r}, "
          f"context {json.dumps({k: context.get(k) for k in ('user_id', 'profile_id', 'status', 'location', 'delivery_location')}, ensure_ascii=False)}",
          flush=True)
    print(f"   reply {reply[:120]!r}", flush=True)
    check(f"{label}: turn identity came from the voiceprint (identity_source=speaker)",
          turn.get("identity_source") == "speaker", turn.get("identity_source"))
    if expect_user:
        check(f"{label}: voice turn actor == {expect_user}", turn.get("actor") == expect_user, turn.get("actor"))
        check(f"{label}: voice turn work area == {expect_area}", context.get("location") == expect_area,
              context.get("location"))
        check(f"{label}: no identity refusal", "不認得你的聲音" not in reply and "尚未確認聲紋身分" not in reply)
    else:
        events = [event.get("kind") for event in state.get("events", [])]
        check(f"{label}: unknown voice has no actor", turn.get("actor") == "", turn.get("actor"))
        check(f"{label}: unknown voice is refused",
              ("不認得你的聲音" in reply or "尚未確認聲紋身分" in reply) and "identity_required" in events, reply[:60])
    speaker_node("stop")


def main():
    fixtures, wav = sys.argv[1], sys.argv[2]
    configs = json.load(open(fixtures, encoding="utf-8"))["configs"]
    scenario("speaker U_A in zone A", configs["ua_A"], wav, "U_A", "A")
    scenario("switch to speaker U_B in zone B", configs["ub_B"], wav, "U_B", "B")
    scenario("un-enrolled voice", configs["unk_A"], wav, "", "")
    failed = [name for name, ok in RESULTS if not ok]
    print(f"\n{'PASS' if not failed else 'FAIL'}: {len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed", flush=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
