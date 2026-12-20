#!/usr/bin/env python3
"""Live ROS 2 smoke test of PERCEPTION: real robot_node + Tm5Driver against the fake tm_driver with a desk.

The fake driver (-p world:=...) grasps only what the gripper really reaches and publishes a rendered
camera picture on /techman_image for every Vision_DoJob, exactly the path the real TMflow vision job and
the TA's image_talker take.  Levels verify -> areas -> off are switched at runtime through the operator
topic, and failures are injected through /fake_tm/control.  Isolated domain only:

  ROS_DOMAIN_ID=92 TM5_SMOKE_PORT=8799 python3 test/tm5_perception_smoke.py
"""
import json
import os
import sys
import tempfile
import time
import urllib.error

import rclpy

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tm5_fake_stack_smoke import EXAMPLE, PORT, RESULTS, Harness, check, handover, spawn, stop  # noqa: E402

from project_a_arm_node import tm5_image  # noqa: E402
from project_a_arm_node import tm5_perception as tp  # noqa: E402
from project_a_arm_node.fake_tm_world import FakeWorld  # noqa: E402
from project_a_arm_node.protocol import build_command  # noqa: E402
from project_a_arm_node.remote_cli import RemoteArmClient  # noqa: E402

PHOTO_POSE = [340, 0, 400, 180, 0, 90]
CAL = {"pixels": [[0, 0], [640, 0], [640, 480], [0, 480]],
       "table_mm": [[620, -380], [620, 380], [60, 380], [60, -380]], "image_size": [640, 480], "pose": PHOTO_POSE}


def obj(x, y, z=158, length=40, width=16, yaw=0.0, color=(220, 50, 40)):
    return {"x": x, "y": y, "z": z, "length": length, "width": width, "yaw": yaw, "color": color}


OBJECTS = {"P01": obj(233, 240), "E01": obj(293, 300, color=(40, 90, 230)), "CT02": obj(173, 300, color=(40, 200, 80))}
BLOCK = {f"X{i}": obj(520 + dx, -300 + dy, z=170, length=30, width=30, color=(235, 235, 235))
         for i, (dx, dy) in enumerate([(-22, -22), (22, -22), (-22, 22), (22, 22), (0, 0)])}


def code(ev):
    return (ev.get("error") or {}).get("code"), (ev.get("error") or {}).get("reason")


def run():
    work = tempfile.mkdtemp(prefix="tm5_vision_")
    with open(os.path.join(work, "cal.json"), "w") as fh:
        json.dump(CAL, fh)
    world = FakeWorld(tp.Homography.load(CAL).H, PHOTO_POSE)
    with open(os.path.join(work, "ref.png"), "wb") as fh:
        fh.write(tm5_image.rgb_array_to_png(world.reference()))
    with open(os.path.join(work, "world.json"), "w") as fh:
        json.dump({"calibration": CAL, "objects": OBJECTS}, fh)
    cfg = json.load(open(EXAMPLE, encoding="utf-8"))
    cfg["motion"]["move_timeout_sec"] = 8
    cfg["state_file"] = None
    cfg["photo_pose"] = PHOTO_POSE
    cfg["photo"] = {"enabled": False, "method": "vision_job", "vision_job": "job1", "image_timeout_sec": 5,
                    "capture_wait_sec": 0.0, "save_dir": None}
    cfg["perception"] = {"level": "verify", "settle_sec": 0.1, "save_dir": os.path.join(work, "shots"),
                         "looks": {"main": {"pose": "photo", "calibration": "cal.json",
                                            "reference_image": "ref.png"}}}
    path = os.path.join(work, "tm5_site.json")
    json.dump(cfg, open(path, "w"), indent=1)
    fake = spawn("fake_tm_driver", "-p", f"config:={path}", "-p", "speed_scale:=15.0",
                 "-p", f"world:={os.path.join(work, 'world.json')}")
    robot = spawn("robot_node", "-p", "driver_class:=tm5", "-p", f"driver_config:={path}",
                  "-p", "tm5_allow_unverified:=true", "-p", "allow_look:=true",
                  "-p", "lan_host:=127.0.0.1", "-p", f"lan_port:={PORT}")
    rclpy.init()
    node = rclpy.create_node("tm5_vision_smoke")
    try:
        client = RemoteArmClient(f"http://127.0.0.1:{PORT}", timeout=3.0)
        end = time.monotonic() + 40
        while time.monotonic() < end:
            if robot.poll() is not None:
                raise RuntimeError("robot_node exited; see /tmp/tm5_smoke_robot_node.log")
            try:
                if client.health().get("executor_online"):
                    break
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(0.3)
        else:
            raise RuntimeError("robot_node LAN API did not come online")
        h = Harness(client, node)
        time.sleep(1.5)
        h.pub(h.op, {"action": "arm"})
        time.sleep(0.5)
        check("level verify reported in heartbeat", (h.state().get("tm5") or {}).get("perception", {}).get("level")
              == "verify")

        cmd = {"schema_version": "1.0", "request_id": f"look-{time.time():.0f}", "command": "look",
               "sent_at": time.time(), "location": "ALL"}
        _s, ev = h.send(cmd)
        areas = (ev.get("look") or {}).get("areas") or {}
        check("look ALL: A1/A4/B4 occupied, A2 empty, picture came over /techman_image",
              ev.get("outcome") == "SUCCEEDED" and areas.get("A1", {}).get("occupied")
              and areas.get("A4", {}).get("occupied") and areas.get("B4", {}).get("occupied")
              and not areas.get("A2", {}).get("occupied"), str(ev.get("error") or list(areas)[:4]))

        _s, ev = h.send(handover("P01", "A1", "Place_L"))
        per = ev.get("perception") or {}
        check("verify handover P01 A1->Place_L: 3 looks, all verified", ev.get("outcome") == "SUCCEEDED"
              and per.get("verified") == ["source_present", "grasp", "placed"], str(ev.get("error") or per))

        _s, ev = h.send(handover("CT01", "B1", "Workbrench"))
        check("verify: item missing at B1 -> OBJECT_NOT_FOUND / ITEM_NOT_IN_AREA, IDLE",
              code(ev) == ("OBJECT_NOT_FOUND", "ITEM_NOT_IN_AREA") and h.state()["state"] == "IDLE", str(code(ev)))

        h.pub(h.fake, {"world_schedule": [["grasp", "+1", "slip"], ["grasp", "+2", "slip"]]}, times=1)
        time.sleep(0.3)
        _s, ev = h.send(handover("E01", "A4", "Place_R"))
        check("verify: two missed grasps -> GRASP_FAILED / GRASP_MISSED, item still at A4, IDLE",
              code(ev) == ("GRASP_FAILED", "GRASP_MISSED") and ev.get("object_location") == "A4"
              and h.state()["state"] == "IDLE", str(code(ev)))

        h.pub(h.op, {"action": "perception", "level": "areas"})
        time.sleep(0.5)
        check("runtime switch to areas", (h.state().get("tm5") or {}).get("perception", {}).get("level") == "areas")
        nudge = {"object_id": "E01", "dx": 8, "dy": -9, "dyaw": 40}
        h.pub(h.fake, {"world_schedule": [["before", "+1", "shift", nudge]]}, times=1)
        time.sleep(0.3)
        _s, ev = h.send(handover("E01", "A4", "Place_R"))
        src = ((ev.get("perception") or {}).get("detections_used") or {}).get("source") or {}
        check("areas: nudged + rotated E01 found and grasped at its detected centre", ev.get("outcome") == "SUCCEEDED"
              and abs(src.get("center_mm", [0, 0])[0] - 301) < 4, str(ev.get("error") or src))

        h.pub(h.fake, {"world_schedule": [["after", "+2", "drop_in_transit"]]}, times=1)
        time.sleep(0.3)
        _s, ev = h.send(handover("CT02", "B4", "Workbrench"))
        check("areas: dropped in transit -> ITEM_LOST_IN_TRANSIT, location UNKNOWN, IDLE",
              code(ev)[0] == "ITEM_LOST_IN_TRANSIT" and ev.get("object_location") == "UNKNOWN"
              and h.state()["state"] == "IDLE", str(code(ev)))

        objs = {"P02": obj(233, 240)}
        objs.update(BLOCK)
        h.pub(h.fake, {"world_objects": objs}, times=1)
        time.sleep(0.3)
        _s, ev = h.send(handover("P02", "A1", "Place_R"))
        check("areas: full target area -> WORKTOP_FULL / AREA_FULL before grasping, IDLE",
              code(ev) == ("WORKTOP_FULL", "AREA_FULL") and h.state()["state"] == "IDLE", str(code(ev)))

        h.pub(h.op, {"action": "perception", "level": "off"})
        time.sleep(0.5)
        n_jobs = len([e for e in h.fake_report()["log"] if e[0] == "vision_job"])
        _s, ev = h.send(handover("P02", "A1", "Workbrench"))
        rep = h.fake_report()
        check("off again: handover works with no camera at all", ev.get("outcome") == "SUCCEEDED"
              and len([e for e in rep["log"] if e[0] == "vision_job"]) == n_jobs
              and (ev.get("perception") or {}).get("verified") == [],
              str(ev.get("error")))
        check("fake driver saw no unit / limit / pin violations", not rep["violations"], str(rep["violations"][:3]))
        shots = os.listdir(os.path.join(work, "shots")) if os.path.isdir(os.path.join(work, "shots")) else []
        check("every look picture saved for debugging", len(shots) >= 8, f"{len(shots)} files")
        _s, ev = h.send(build_command("home"))
    finally:
        node.destroy_node()
        rclpy.shutdown()
        stop(robot)
        stop(fake)
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} perception smoke checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run())
