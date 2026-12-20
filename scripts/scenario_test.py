#!/usr/bin/env python3
"""Scenario regression runner for the Jarvis workbench demo (stdlib only, run inside WSL).

Drives the running stack (scripts/run_demo.sh) through scenarios/*.json and checks results that do
not depend on the language model: emitted events, coordinator requests and the SQLite inventory /
3D world.  Before every scenario the database, the arm simulator world and the chat node's
coordinator state are reset to the demo defaults.

  python3 scripts/scenario_test.py                 # all scenarios against a running stack
  python3 scripts/scenario_test.py --start --stop  # start the stack first, stop it afterwards
  python3 scripts/scenario_test.py -k permission   # only scenarios whose name contains "permission"
  python3 scripts/scenario_test.py --reset-only    # just reset DB + 3D world + coordinator
  python3 scripts/scenario_test.py -v              # print every turn's reply and events

Scenario file format (scenarios/<name>.json):
{
  "name": "own_item", "description": "…", "requires_llm": false,
  "steps": [
    {"say": "把我的筆拿到桌面", "speaker": "U_A", "location": "",          # one chat turn
     "expect": {
       "events": ["arm_dispatch", {"kind": "permission_denied", "asked_via": "voice"}],
       "no_events": ["permission_denied"],
       "reply": "regex", "reply_not": "regex",
       "objects": {"P01": {"location": "Workbrench", "home_location": "A1"}},   # SQLite
       "arm_objects": {"P01": "Workbrench"},                                    # 3D world
       "coordinator": [{"requester": "U_A", "object_ids": ["CT01"], "state": "pending"}],
       "allow_error": false}},
    {"coordinator_reply": "approve", "match": {"object_ids": ["CT01"]},       # mock remote answer
     "wait": {"event": {"kind": "announcement", "text": "re:拿好了"}, "timeout": 60}, "expect": {…}},
    {"presence": {"user_id": "U_B", "away": true}},
    {"vision_fixture": {"image": "scenarios/demo/vision_register/desk.png",          # desk scan, no
                        "detections": "…/desk_detect.json", "calibration": "…"}},   # network (null deletes)
    {"sleep": 2}
  ]
}
Event / request matchers are dicts; keys may be dotted paths ("result.execution"); string values
starting with "re:" are regular expressions; list values must be contained in the actual list.
"""
import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
WS = Path(os.getenv("PROJECT_A_WS", str(Path.home() / "project_a_build")))
INFO = Path(os.getenv("PROJECT_A_RUN_DIR", str(WS / "run"))) / "stack.json"  # same run dir as run_demo.sh
TEMPLATE = WS / "data" / "demo_template.sqlite3"
OPENER = build_opener(ProxyHandler({}))
TURN_TIMEOUT = 90.0


class Failure(AssertionError):
    pass


# ---------------------------------------------------------------------------------------------
# HTTP helpers
class Stack:
    def __init__(self, info):
        self.info = info
        self.chat_port, self.arm_port = info["chat_port"], info["arm_port"]
        self.db = Path(info["db"])
        self.template = Path(info.get("source_db") or TEMPLATE)

    def request(self, port, method, path, body=None, headers=None, timeout=15):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        req = Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                      headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with OPENER.open(req, timeout=timeout) as response:
                return response.status, json.loads(response.read() or b"null")
        except HTTPError as error:
            try:
                return error.code, json.loads(error.read() or b"null")
            except ValueError:
                return error.code, None

    def chat(self, method, path, body=None, timeout=15):
        return self.request(self.chat_port, method, path, body, timeout=timeout)

    def arm(self, method, path, body=None):
        return self.request(self.arm_port, method, path, body, headers={"X-Arm-Sim": "1"})

    def state(self, sid):
        status, data = self.chat("GET", "/api/state?session_id=" + sid)
        if status != 200:
            raise Failure(f"GET /api/state -> {status} {data}")
        return data

    def coordinator(self):
        return self.chat("GET", "/api/coordinator")[1] or {}

    def arm_state(self):
        return self.arm("GET", "/api/state")[1] or {}

    def objects(self):
        with sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=5) as db:
            db.row_factory = sqlite3.Row
            return {row["object_id"]: dict(row) for row in db.execute("SELECT * FROM objects")}


def load_info(path=INFO):
    try:
        info = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    try:
        os.kill(int(info["pid"]), 0)
    except (OSError, KeyError, ValueError):
        return None
    return info


def run_demo(command):
    return subprocess.run(["bash", str(ROOT / "scripts/run_demo.sh"), command]).returncode


# ---------------------------------------------------------------------------------------------
# Reset
def wait_until(predicate, timeout, interval=0.5, what="condition"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise Failure(f"timeout ({timeout:.0f}s) waiting for {what}")


def arm_idle(stack):
    snap = stack.arm_state()
    if snap.get("state") in ("FAULT",) and not snap.get("active_request_id"):
        stack.arm("POST", "/api/control", dict(schema_version="1.0", request_id=f"reset-{time.time()}",
                                               command="reset_fault", sent_at=time.time()))
    return snap.get("state") == "IDLE" and not snap.get("held_object") and not snap.get("active_request_id")


def reset(stack):
    # 1) chat node: no turn may be running; forget coordinator requests, grants, presence, sessions.
    def chat_reset():
        status, data = stack.chat("POST", "/api/reset", {"mock_notifier": True})
        if status == 404:
            raise Failure("chat node has no /api/reset (restart the stack to load the new chat_node.py)")
        return status == 200
    wait_until(chat_reset, 120, 1.0, "chat node idle for reset")
    # 2) arm must be idle and empty-handed before the world can be reset; no injected fault left over.
    wait_until(lambda: arm_idle(stack), 120, 1.0, "arm simulator idle")
    stack.arm("POST", "/api/config", {"fault": "none"})
    # 3) database back to the pristine demo copy (state node republishes on data_version change).
    # Rows only, in place: the state node keeps its connection and its own tables (arm_receipts).
    def restore_db():
        try:
            src = sqlite3.connect(f"file:{stack.template}?mode=ro", uri=True)
            dest = sqlite3.connect(stack.db, timeout=5, isolation_level=None)
            try:
                dest.execute("BEGIN IMMEDIATE")
                for table in ("objects", "users", "locations"):
                    dest.execute(f"DELETE FROM {table}")
                # Items registered from a desk photo keep vision hints in a side table: forget them too.
                if dest.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='object_vision'").fetchone():
                    dest.execute("DELETE FROM object_vision")
                for table in ("locations", "users", "objects"):
                    cursor = src.execute(f"SELECT * FROM {table}")
                    columns = [c[0] for c in cursor.description]
                    dest.executemany(
                        f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' * len(columns))})",
                        cursor.fetchall())
                dest.execute("COMMIT")
            except Exception:
                dest.execute("ROLLBACK") if dest.in_transaction else None
                raise
            finally:
                src.close()
                dest.close()
            return True
        except sqlite3.OperationalError:
            return False
    wait_until(restore_db, 30, 0.5, "database restore")
    expected = {oid: row["location"] for oid, row in stack.objects().items()}
    # 4) 3D world from the state snapshot; retry until the simulator received the restored snapshot.
    def world_synced():
        stack.arm("POST", "/api/world", {"source": "snapshot"})
        objs = stack.arm_state().get("objects") or {}
        # A stale snapshot may still hold items registered in the previous run: require an exact world.
        return set(objs) <= set(expected) and all(location_of(objs.get(oid)) == loc for oid, loc in expected.items())
    wait_until(world_synced, 20, 1.0, "3D world reset to the database snapshot")


def location_of(value):
    if isinstance(value, dict):
        return value.get("location") or value.get("slot")
    return value


# ---------------------------------------------------------------------------------------------
# Matching
def lookup(data, dotted):
    for part in dotted.split("."):
        if isinstance(data, dict) and part in data:
            data = data[part]
        else:
            return None
    return data


def value_matches(actual, expected):
    if isinstance(expected, str) and expected.startswith("re:"):
        return actual is not None and re.search(expected[3:], str(actual)) is not None
    if isinstance(expected, list):
        return isinstance(actual, list) and all(any(value_matches(a, e) for a in actual) for e in expected)
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(value_matches(actual.get(k), v) for k, v in expected.items())
    return actual == expected


def matches(item, matcher):
    if isinstance(matcher, str):
        matcher = {"kind": matcher}
    return all(value_matches(lookup(item, key), value) for key, value in matcher.items())


def describe(matcher):
    return json.dumps(matcher, ensure_ascii=False)


# ---------------------------------------------------------------------------------------------
# Running scenarios
class Runner:
    def __init__(self, stack, verbose=False):
        self.stack = stack
        self.verbose = verbose
        self.sid = None
        self.backend = ""

    def log(self, *parts):
        if self.verbose:
            print("   ", *parts, flush=True)

    def new_session(self):
        status, data = self.stack.chat("POST", "/api/session", {"user_id": ""})
        if status != 200:
            raise Failure(f"POST /api/session -> {status} {data}")
        self.sid = data["session_id"]
        try:
            wait_until(lambda: self.stack.state(self.sid)["service_ready"], 10, 0.5, "Inventory Service")
        except Failure:
            raise Failure("Inventory Service 離線（資料庫狀態節點未運行？請 bash scripts/run_demo.sh restart）")

    def last_seq(self):
        events = self.stack.state(self.sid)["events"]
        return max((e["seq"] for e in events), default=0)

    def events_since(self, seq):
        return [e for e in self.stack.state(self.sid)["events"] if e["seq"] > seq]

    def say(self, step):
        body = dict(session_id=self.sid, text=step["say"], think=False,
                    speaker=step.get("speaker", ""), location=step.get("location", ""))
        def submit():
            status, data = self.stack.chat("POST", "/api/chat", body)
            if status == 202:
                return data["turn_id"]
            if status == 400 and "上一輪" in str(data):
                return None
            raise Failure(f"POST /api/chat -> {status} {data}")
        tid = wait_until(submit, 30, 0.5, "chat node to accept the turn")
        timeout = float(step.get("timeout", TURN_TIMEOUT))

        def finished():
            state = self.stack.state(self.sid)
            turn = next((t for t in state["turns"] if t["turn_id"] == tid), None)
            if turn and not state["busy"] and ("final" in turn or turn["error"]):
                return state, turn
            return None
        state, turn = wait_until(finished, timeout, 0.4, f"turn「{step['say']}」to finish")
        self.backend = state.get("backend") or self.backend
        return turn

    def run_step(self, step):
        seq = self.last_seq()
        turn = None
        if "say" in step:
            turn = self.say(step)
            self.log(f"[{step.get('speaker', '') or '未知'}] {step['say']}")
            self.log(f"  -> {turn.get('final') or ''}{(' ERROR ' + turn['error']) if turn['error'] else ''}")
        elif "coordinator_reply" in step:
            matcher = step.get("match", {"state": "pending"})
            requests = [r for r in self.stack.coordinator().get("requests", [])
                        if r["state"] == "pending" and matches(r, matcher)]
            if len(requests) != 1:
                raise Failure(f"coordinator_reply: expected exactly one pending request matching "
                              f"{describe(matcher)}, found {len(requests)}")
            status, data = self.stack.chat("POST", "/api/coordinator/reply", dict(
                request_id=requests[0]["id"], decision=step["coordinator_reply"], text=step.get("text", "")))
            if status != 200:
                raise Failure(f"/api/coordinator/reply -> {status} {data}")
            self.log(f"[mock 遠端] {requests[0]['owner']} 回覆 {step['coordinator_reply']}")
        elif "presence" in step:
            status, data = self.stack.chat("POST", "/api/coordinator/presence", step["presence"])
            if status != 200:
                raise Failure(f"/api/coordinator/presence -> {status} {data}")
        elif "sleep" in step:
            time.sleep(float(step["sleep"]))
        elif "vision_fixture" in step:
            self.vision_fixture(step["vision_fixture"])
        elif "desk" in step:
            # Twin desk camera (arm_sim_node): {"drop": "剪刀"} / {"scatter": ["P01"]} / {"clear": true}
            status, data = self.stack.arm("POST", "/api/desk", step["desk"])
            if status != 200 or not (data or {}).get("ok", True):
                raise Failure(f"/api/desk -> {status} {data}")
            self.log(f"[twin desk] {describe(step['desk'])} -> {describe(data)[:120]}")
        elif "arm_fault" in step:
            # Failure injection for the next arm request: grasp_failed, object_not_found, ... or none.
            status, data = self.stack.arm("POST", "/api/config", {"fault": step["arm_fault"]})
            if status != 200:
                raise Failure(f"/api/config -> {status} {data}")
            self.log(f"[arm fault] {step['arm_fault']}")
        else:
            raise Failure("unknown step type: " + describe(step))

        wait = step.get("wait")
        if wait:
            matcher = wait["event"]
            wait_until(lambda: any(matches(e, matcher) for e in self.events_since(seq)),
                       float(wait.get("timeout", 60)), 0.5, "event " + describe(matcher))
            # Robot-initiated work started by a remote approval: wait for the arm to settle too.
            wait_until(lambda: arm_idle(self.stack), 90, 0.5, "arm idle after async action")
        events = self.events_since(seq)
        for event in events:
            if event["kind"] in ("announcement",):
                self.log(f"  (通知) {event.get('text')}")
        self.log("  events: " + ", ".join(e["kind"] for e in events))
        self.check(step.get("expect", {}), turn, events)

    def vision_fixture(self, fixture):
        """Copy fixture files to where the running stack reads them (desk-scan scenarios, no network).

        Targets come from this process's environment, else from the chat node's GET /api/camera:
        PROJECT_A_SIM_CAMERA_IMAGE (picture the arm twin sends), PROJECT_A_VISION_FAKE (detections
        returned instead of calling Gemini) and PROJECT_A_VISION_CALIBRATION (planar calibration).
        """
        status = (self.stack.chat("GET", "/api/camera")[1] or {}).get("vision") or {}
        targets = dict(image=os.getenv("PROJECT_A_SIM_CAMERA_IMAGE") or status.get("sim_camera_image"),
                       detections=os.getenv("PROJECT_A_VISION_FAKE") or status.get("fake_path"),
                       calibration=os.getenv("PROJECT_A_VISION_CALIBRATION") or status.get("calibration_path"))
        env_names = dict(image="PROJECT_A_SIM_CAMERA_IMAGE", detections="PROJECT_A_VISION_FAKE",
                         calibration="PROJECT_A_VISION_CALIBRATION")
        for key, source in fixture.items():
            if key not in targets:
                raise Failure(f"vision_fixture: unknown key {key}")
            target = targets[key]
            if not target:
                raise Failure(f"vision_fixture: the stack was started without {env_names[key]} "
                              "(start it with the desk-scan fixture variables set)")
            target = Path(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            if source is None:
                target.unlink(missing_ok=True)  # e.g. scan without calibration
            else:
                target.write_bytes((ROOT / source).read_bytes())
            self.log(f"[fixture] {key}: {source} -> {target}")

    def check(self, expect, turn, events):
        if turn is not None and not expect.get("allow_error"):
            if turn["error"]:
                raise Failure("turn error: " + turn["error"])
            bad = [e for e in events if e["kind"] in ("turn_error", "tool_error")]
            if bad:
                raise Failure("unexpected " + bad[0]["kind"] + ": " + str(bad[0].get("error")))
        for matcher in expect.get("events", []):
            if not any(matches(e, matcher) for e in events):
                kinds = sorted({e["kind"] for e in events})
                raise Failure(f"missing event {describe(matcher)}; got {kinds}")
        for matcher in expect.get("no_events", []):
            hit = next((e for e in events if matches(e, matcher)), None)
            if hit:
                raise Failure(f"unexpected event {describe(matcher)}: {describe(hit)[:200]}")
        reply = (turn or {}).get("final") or ""
        if "reply" in expect and not re.search(expect["reply"], reply):
            raise Failure(f"reply /{expect['reply']}/ not found in「{reply}」")
        if "reply_not" in expect and re.search(expect["reply_not"], reply):
            raise Failure(f"reply must not match /{expect['reply_not']}/:「{reply}」")
        for matcher in expect.get("coordinator", []):
            requests = self.stack.coordinator().get("requests", [])
            if not any(matches(r, matcher) for r in requests):
                summary = [{k: r.get(k) for k in ("requester", "owner", "object_ids", "state", "channel")}
                           for r in requests]
                raise Failure(f"no coordinator request {describe(matcher)}; have {describe(summary)}")
        if expect.get("objects"):
            def db_ok():
                rows = self.stack.objects()
                return all(all(rows.get(oid, {}).get(k) == v for k, v in fields.items())
                           for oid, fields in expect["objects"].items())
            try:
                wait_until(db_ok, float(expect.get("settle", 8)), 0.5, "database state")
            except Failure:
                rows = self.stack.objects()
                actual = {oid: {k: rows.get(oid, {}).get(k) for k in fields}
                          for oid, fields in expect["objects"].items()}
                raise Failure(f"database {describe(actual)} != expected {describe(expect['objects'])}")
        if expect.get("arm_objects"):
            def world_ok():
                objs = self.stack.arm_state().get("objects") or {}
                return all(location_of(objs.get(oid)) == loc for oid, loc in expect["arm_objects"].items())
            try:
                wait_until(world_ok, float(expect.get("settle", 8)), 0.5, "3D world state")
            except Failure:
                objs = self.stack.arm_state().get("objects") or {}
                actual = {oid: location_of(objs.get(oid)) for oid in expect["arm_objects"]}
                raise Failure(f"3D world {describe(actual)} != expected {describe(expect['arm_objects'])}")


def probe_backend(stack):
    """Return the chat backend actually answering (``local-rules`` when no LLM is reachable)."""
    runner = Runner(stack)
    runner.new_session()
    runner.say({"say": "你好", "speaker": "", "timeout": 60})
    return runner.backend


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="*", type=Path, help="scenario files (default: scenarios/*.json)")
    parser.add_argument("-k", dest="keyword", default="", help="only scenarios whose name contains this")
    parser.add_argument("--start", action="store_true", help="start the stack with run_demo.sh if not running")
    parser.add_argument("--stop", action="store_true", help="stop the stack when finished")
    parser.add_argument("--restart-each", action="store_true",
                        help="restart the whole stack before every scenario (slow fallback to API reset)")
    parser.add_argument("--reset-only", action="store_true", help="reset DB, 3D world and coordinator, then exit")
    parser.add_argument("--include-llm", action="store_true",
                        help="run requires_llm scenarios even when the backend is local-rules")
    parser.add_argument("--json", type=Path, help="write the results as JSON")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    started = False
    info = load_info()
    if info is None and (args.start or args.restart_each):
        if run_demo("start") != 0:
            sys.exit("stack failed to start")
        started, info = True, load_info()
    if info is None:
        sys.exit("示範未運行：先執行 bash scripts/run_demo.sh start，或加上 --start")
    stack = Stack(info)

    if args.reset_only:
        reset(stack)
        stack.chat("POST", "/api/reset", {})  # back on the real notifier (reset() uses the mock one)
        print("已重設：資料庫、3D 世界、協調紀錄與對話（瀏覽器頁面請重新開始對話）。")
        return

    files = args.files or sorted((ROOT / "scenarios").glob("*.json"))
    scenarios = []
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        data.setdefault("name", path.stem)
        if args.keyword in data["name"]:
            scenarios.append(data)
    if not scenarios:
        sys.exit("沒有符合的情境")

    results = []
    try:
        reset(stack)
        backend = probe_backend(stack)
        print(f"chat backend: {backend}   chat=127.0.0.1:{stack.chat_port} arm=127.0.0.1:{stack.arm_port} db={stack.db}")
        llm = backend not in ("", "local-rules")
        for scenario in scenarios:
            name = scenario["name"]
            if scenario.get("requires_llm") and not llm and not args.include_llm:
                results.append(dict(name=name, result="SKIP", seconds=0.0, detail="requires_llm; backend is " + backend))
                print(f"-- {name}: SKIP (requires LLM)", flush=True)
                continue
            print(f"-- {name}: {scenario.get('description', '')}", flush=True)
            begin = time.monotonic()
            step_no = 0
            try:
                if args.restart_each:
                    run_demo("restart")
                    stack = Stack(load_info())
                reset(stack)
                runner = Runner(stack, args.verbose)
                runner.new_session()
                for step_no, step in enumerate(scenario["steps"], 1):
                    runner.run_step(step)
                results.append(dict(name=name, result="PASS", seconds=time.monotonic() - begin, detail=""))
            except (Failure, OSError, URLError, KeyError, ValueError) as error:
                detail = f"step {step_no}: {error}"
                results.append(dict(name=name, result="FAIL", seconds=time.monotonic() - begin, detail=detail))
                print("   FAIL " + detail, flush=True)
    finally:
        if not args.stop:
            try:  # leave the stack clean and back on its real notifier (the runs used the mock one)
                stack.chat("POST", "/api/reset", {})
            except (OSError, URLError, ValueError):
                pass
        if args.stop:
            run_demo("stop")
        elif started:
            print("（示範由本次啟動，仍在運行；停止：bash scripts/run_demo.sh stop）")

    width = max(len(r["name"]) for r in results)
    print("\n" + "=" * (width + 60))
    print(f"{'scenario':<{width}}  result  time   detail")
    print("-" * (width + 60))
    for r in results:
        print(f"{r['name']:<{width}}  {r['result']:<6} {r['seconds']:5.1f}s  {r['detail'][:160]}")
    counts = {k: sum(r["result"] == k for r in results) for k in ("PASS", "FAIL", "SKIP")}
    print("-" * (width + 60))
    print(f"PASS {counts['PASS']}  FAIL {counts['FAIL']}  SKIP {counts['SKIP']}")
    if args.json:
        args.json.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    sys.exit(1 if counts["FAIL"] else 0)


if __name__ == "__main__":
    main()
