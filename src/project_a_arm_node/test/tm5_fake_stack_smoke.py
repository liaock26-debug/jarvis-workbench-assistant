#!/usr/bin/env python3
"""Live ROS 2 smoke test: REAL robot_node + Tm5Driver against the FAKE tm_driver node.

Runs the demo-script movement sequence, pause/resume and abort in mid-motion, and every failure
mode of the fake controller, through the robot's LAN API (the same path lan_client/the chat stack
uses).  Needs tm_msgs on the path (real Techman workspace or the test copy) and an isolated domain:

  ROS_DOMAIN_ID=91 TM5_SMOKE_PORT=8799 python3 test/tm5_fake_stack_smoke.py
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error

import rclpy
from std_msgs.msg import String

from project_a_arm_node.protocol import build_command, build_control
from project_a_arm_node.remote_cli import RemoteArmClient

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLE = os.path.join(HERE, "..", "config", "tm5_site.example.json")
DOMAIN = os.environ.get("ROS_DOMAIN_ID", "91")
PORT = int(os.environ.get("TM5_SMOKE_PORT", "8799"))
RESULTS = []


def spawn(executable, *args):
    env = dict(os.environ, ROS_DOMAIN_ID=DOMAIN, PYTHONUNBUFFERED="1")
    log = open(os.path.join(tempfile.gettempdir(), f"tm5_smoke_{executable}.log"), "w")
    return subprocess.Popen(["ros2", "run", "project_a_arm_node", executable, "--ros-args", *args],
                            env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)


def stop(proc):
    if proc and proc.poll() is None:
        os.killpg(proc.pid, signal.SIGINT)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)


class Harness:
    def __init__(self, client, node):
        self.c = client
        self.node = node
        self.op = node.create_publisher(String, "/project_a/tm5/operator", 10)
        self.fake = node.create_publisher(String, "/fake_tm/control", 10)
        self.report = None
        node.create_subscription(String, "/fake_tm/report", self._on_report, 10)

    def _on_report(self, msg):
        self.report = json.loads(msg.data)

    def pub(self, publisher, data, times=5):
        for _ in range(times):
            publisher.publish(String(data=json.dumps(data)))
            rclpy.spin_once(self.node, timeout_sec=0.05)

    def fake_report(self):
        self.report = None
        end = time.monotonic() + 5
        while self.report is None and time.monotonic() < end:
            self.fake.publish(String(data=json.dumps({"report": True})))
            rclpy.spin_once(self.node, timeout_sec=0.2)
        return self.report

    def cursor(self):
        return self.c.events().get("latest_stream_id", 0)

    def send(self, payload, control=False, wait=True, timeout=120):
        cur = self.cursor()
        status, ev = self.c.post("/api/arm/v1/control" if control else "/api/arm/v1/command", payload)
        if not wait or ev.get("terminal"):
            return status, ev
        return status, self.c.wait_for_request(payload["request_id"], after_stream_id=cur, timeout_sec=timeout)

    def wait_phase(self, request_id, phases, timeout=60):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            snap = self.c.state()["state_snapshot"] or {}
            if snap.get("active_request_id") == request_id and snap.get("phase") in phases:
                return snap
            time.sleep(0.05)
        evs = [w.get("event", w) for w in self.c.events().get("events", [])]
        mine = [(e.get("event"), e.get("phase"), (e.get("error") or {}).get("code")) for e in evs
                if e.get("request_id") == request_id]
        raise TimeoutError(f"{request_id} never reached {phases}; events {mine}; state {self.state(False)['state']}")

    def state(self, settle=True):
        """Heartbeat snapshot; by default wait until it no longer shows the finished task as BUSY."""
        end = time.monotonic() + 3
        while True:
            snap = self.c.state()["state_snapshot"]
            if not settle or snap.get("state") != "BUSY" or time.monotonic() > end:
                return snap
            time.sleep(0.1)


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(("[PASS] " if ok else "[FAIL] ") + name + (f" — {detail}" if detail else ""), flush=True)


def handover(obj, src, dst, **kw):
    return build_command("handover", object_id=obj, source_location=src, target_location=dst, **kw)


def stored_to(ev):
    items = (ev.get("store_result") or {}).get("stored_objects") or [{}]
    return items[0].get("target_location")


def store(ids=None):
    return build_command("store", object_ids=ids) if ids else build_command("store")


def run():
    cfg = json.load(open(EXAMPLE, encoding="utf-8"))
    cfg["motion"]["move_timeout_sec"] = 8
    cfg["state_file"] = None
    cfg["gripper"]["use_grasp_sensor"] = True
    cfg["driver"]["service_timeout_sec"] = 2.0  # the fake hangs 4 s on service_timeout
    cfg["locations"].pop("B3")  # deliberately untaught
    cfg["photo_pose"] = [230, 230, 400, -180, 0, 135]
    cfg["photo"] = {"enabled": True, "method": "vision_job", "vision_job": "job1", "image_timeout_sec": 5,
                    "capture_wait_sec": 0.2, "save_dir": os.path.join(tempfile.gettempdir(), "tm5_smoke_photos")}
    path = os.path.join(tempfile.gettempdir(), "tm5_smoke_site.json")
    json.dump(cfg, open(path, "w"), indent=1)
    fake = spawn("fake_tm_driver", "-p", f"config:={path}", "-p", "speed_scale:=12.0", "-p", "hang_sec:=4.0")
    robot = spawn("robot_node", "-p", "driver_class:=tm5", "-p", f"driver_config:={path}",
                  "-p", "tm5_allow_unverified:=true", "-p", "allow_photo:=true",
                  "-p", "lan_host:=127.0.0.1", "-p", f"lan_port:={PORT}")
    rclpy.init()
    node = rclpy.create_node("tm5_smoke")
    try:
        client = RemoteArmClient(f"http://127.0.0.1:{PORT}", timeout=3.0)
        end = time.monotonic() + 40
        while time.monotonic() < end:
            if robot.poll() is not None:
                raise RuntimeError("robot_node exited; see /tmp/tm5_smoke_robot_node.log")
            try:
                health = client.health()
                if health.get("executor_online"):
                    break
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(0.3)
        else:
            raise RuntimeError("robot_node LAN API did not come online")
        h = Harness(client, node)
        check("mode label is robot_node:tm5", health.get("mode") == "robot_node:tm5", health.get("mode"))
        time.sleep(2.0)
        tm5 = h.state().get("tm5") or {}
        check("startup: driver disarmed, robot did not move", tm5.get("armed") is False
              and not [e for e in (h.fake_report() or {}).get("log", []) if e[0] == "move"], tm5.get("robot_status"))

        _s, ev = h.send(handover("P01", "A1", "Workbrench"))
        check("command before operator arm -> FAILED NOT_ARMED, stays IDLE",
              ev.get("outcome") == "FAILED" and (ev.get("error") or {}).get("code") == "NOT_ARMED"
              and h.state()["state"] == "IDLE", (ev.get("error") or {}).get("message", ""))
        h.pub(h.op, {"action": "arm"})
        time.sleep(0.5)

        # ---- demo script movement sequence (docs/DEMO_SCRIPT.md, arm side) ----
        seq = [
            ("1 P01 A1->Workbrench", lambda: handover("P01", "A1", "Workbrench")),
            ("2 CT01 B1->Workbrench", lambda: handover("CT01", "B1", "Workbrench")),
        ]
        for name, make in seq:
            _s, ev = h.send(make())
            check(f"demo {name}", ev.get("outcome") == "SUCCEEDED" and ev.get("physical_completion") is True,
                  str(ev.get("error")))
        rows = client.inventory()["objects"]
        for r in rows:
            if r["object_id"] == "P01":
                r["home_location"] = "A3"
        h.c.post("/api/arm/v1/inventory", {"objects": rows, "sync_world": False})
        _s, ev = h.send(store(["P01"]))
        sr = ev.get("store_result") or {}
        check("demo 3 store own P01 -> new home A3", ev.get("outcome") == "SUCCEEDED"
              and stored_to(ev) == "A3", json.dumps(sr)[:200])
        _s, ev = h.send(store(["CT01"]))
        check("demo 4 store CT01 -> B1", ev.get("outcome") == "SUCCEEDED"
              and stored_to(ev) == "B1", json.dumps(ev.get("store_result"))[:200])
        _s, ev = h.send(handover("CT01", "B1", "Workbrench"))
        check("demo 5 CT01 B1->Workbrench (borrow)", ev.get("outcome") == "SUCCEEDED")
        _s, ev = h.send(store(["CT01"]))
        check("demo 6 return CT01 -> B1", ev.get("outcome") == "SUCCEEDED" and stored_to(ev) == "B1")
        _s, ev = h.send(store())
        check("demo 7 tidy empty desk -> is_empty", ev.get("outcome") == "SUCCEEDED"
              and (ev.get("store_result") or {}).get("is_empty") is True)
        rep = h.fake_report()
        check("fake driver saw no unit / limit / pin violations", not rep["violations"], str(rep["violations"][:3]))
        scripts = [e[1] for e in rep["log"] if e[0] == "script"]
        check("motion went through /send_script as PTP(\"CPP\",...) like hw3_team16",
              scripts and all(x.startswith(("PTP(\"CPP\",", "StopAndClearBuffer")) for x in scripts), str(scripts[:2]))

        # ---- untaught location: refused politely, nothing moves ----
        n_moves = len([e for e in rep["log"] if e[0] == "move"])
        _s, ev = h.send(handover("CT02", "B3", "Workbrench"))
        rep = h.fake_report()
        check("untaught B3 -> FAILED LOCATION_NOT_TAUGHT, IDLE, no motion",
              (ev.get("error") or {}).get("code") == "LOCATION_NOT_TAUGHT" and h.state()["state"] == "IDLE"
              and len([e for e in rep["log"] if e[0] == "move"]) == n_moves, (ev.get("error") or {}).get("message", ""))

        # ---- photo: Vision_DoJob(job1) -> /techman_image -> PNG ----
        cmd = {"schema_version": "1.0", "request_id": f"photo-{time.time():.0f}", "command": "photo",
               "sent_at": time.time(), "location": "Workbrench"}
        _s, ev = h.send(cmd)
        check("photo: vision job ran, image received over ROS, back home", ev.get("outcome") == "SUCCEEDED"
              and any(e[:2] == ["vision_job", "job1"] for e in h.fake_report()["log"]), str(ev.get("error")))

        # ---- pause / resume mid-motion ----
        cmd = handover("P01", "A3", "Place_L")
        h.send(cmd, wait=False)
        h.wait_phase(cmd["request_id"], ("MOVING_TO_TARGET",))
        time.sleep(0.4)
        h.send(build_control("stop"), control=True)
        rep0 = h.fake_report()
        p1, n_log = rep0["pose_mmdeg"], len(rep0["log"])
        time.sleep(1.5)
        rep = h.fake_report()
        moved = max(abs(a - b) for a, b in zip(p1[:3], rep["pose_mmdeg"][:3]))
        last_moves_after_stop = [e for e in rep["log"][n_log:] if e[0] in ("move", "io")]
        stop_seen = any(e[:2] == ["event", "stop"] for e in rep0["log"][-6:])
        check("stop: robot halts and no new motion is sent while PAUSED",
              h.state()["state"] == "PAUSED" and moved < 1.0 and not last_moves_after_stop and stop_seen,
              f"drift {moved:.2f} mm, commands after stop {last_moves_after_stop}")
        _s, ev_resume = h.send(build_control("resume"), control=True)
        ev = h.c.wait_for_request(cmd["request_id"], timeout_sec=120)
        check("resume: task finishes at Place_L", ev.get("outcome") == "SUCCEEDED"
              and ev.get("object_location") == "Place_L", str(ev.get("error")))

        # ---- abort mid-motion: item goes back ----
        cmd = handover("E01", "A4", "Place_R")
        h.send(cmd, wait=False)
        h.wait_phase(cmd["request_id"], ("MOVING_TO_TARGET",))
        h.send(build_control("abort"), control=True)
        ev = h.c.wait_for_request(cmd["request_id"], timeout_sec=120)
        check("abort while carrying: put back to A4 and homed", ev.get("outcome") == "ABORTED"
              and ev.get("returned_to") == "A4" and ev.get("held_object") is None, str(ev.get("error")))

        # ---- failure modes ----
        def failure(fault, obj, src, expect_code, phase=("APPROACHING_SOURCE",), before=False):
            cmd = handover(obj, src, "Workbrench")
            if before:
                h.pub(h.fake, {"fault": fault})
                _s, ev = h.send(cmd, timeout=60)
            else:
                h.send(cmd, wait=False)
                h.wait_phase(cmd["request_id"], phase)
                h.pub(h.fake, {"fault": fault}, times=3)
                ev = h.c.wait_for_request(cmd["request_id"], timeout_sec=60)
            code = (ev.get("error") or {}).get("code")
            st = h.state()
            check(f"fault {fault} -> FAILED {expect_code}, clear message, no false success",
                  ev.get("outcome") == "FAILED" and code in ((expect_code,) if isinstance(expect_code, str) else expect_code)
                  and ev.get("physical_completion") is False,
                  f"code={code} state={st['state']} msg={(ev.get('error') or {}).get('message', '')}")
            h.pub(h.fake, {"fault": "none"})
            time.sleep(0.5)
            if st["state"] == "FAULT":
                h.send(build_control("reset_fault"), control=True)
            return ev

        failure("project_stop", "LEAD01", "B2", "ROBOT_NOT_READY", before=True)
        check("pre-check failure leaves the arm IDLE (nothing moved)", h.state()["state"] == "IDLE")
        failure("motion_error", "LEAD01", "B2", "ROBOT_ERROR")
        failure("never_arrive", "LEAD01", "B2", "MOTION_TIMEOUT")
        failure("feedback_stop", "LEAD01", "B2", "FEEDBACK_STALE")
        failure("estop", "LEAD01", "B2", "ROBOT_ESTOP")
        failure("service_timeout", "LEAD01", "B2", ("TM_SERVICE_TIMEOUT", "GRIPPER_IO_TIMEOUT"),
                phase=("VERIFYING_SOURCE", "APPROACHING_SOURCE"))
        failure("drop_object", "LEAD01", "B2", "GRASP_FAILED", before=True)
        _s, ev = h.send(handover("LEAD01", "B2", "Workbrench"))
        check("after clearing faults the arm works again", ev.get("outcome") == "SUCCEEDED", str(ev.get("error")))
    finally:
        node.destroy_node()
        rclpy.try_shutdown()
        stop(robot)
        stop(fake)
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run())
