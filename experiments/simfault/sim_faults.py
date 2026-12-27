"""Simulated carries with injected faults: does Jarvis's statement match what really happened to the item?

The final arm program (executor + TM5 driver + detector, commit 3e68460) runs unchanged against the stand-in for the
Techman controller (fake_tm_core) and the simulated bench (fake_tm_world).  Taught poses, areas, look poses, camera
calibration and stored item looks are the ones recorded in the lab.  No robot is used.

  python3 sim_faults.py <arm package dir> <site dir> <shard> <shards> <carries per fault> <out.json>
"""
import json, math, random, shutil, sys, tempfile, time
from pathlib import Path

PKG, SITE, SHARD, SHARDS, N, OUT = sys.argv[1], Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]), sys.argv[6]
sys.path.insert(0, PKG)
import numpy as np
from project_a_arm_node import tm5_image, tm5_perception as tp
from project_a_arm_node.fake_tm_core import FakeLink, FakeTmCore
from project_a_arm_node.fake_tm_world import FakeWorld
from project_a_arm_node.protocol import build_command
from project_a_arm_node.robot_executor import ArmExecutor
from project_a_arm_node.tm5_config import load_config
from project_a_arm_node.tm5_driver import Tm5Driver

LEVELS = ("off", "verify", "areas")            # taught points only / camera checks / checks + free search (lab setting)
FAULTS = ("none", "nudged", "slip once", "slip twice", "dropped", "missing", "taken", "wrong item")
SCALE = 4                                      # photos are rendered at 648 x 486 instead of 2592 x 1944
HOME = {"P01": "A1", "E01": "A4", "CT01": "B1", "LEAD01": "B2"}
TARGETS = ("Workbrench", "Place_L", "Place_R")
PAPER = (205, 205, 205)


class World(FakeWorld):
    """FakeWorld whose slipping item also moves a little, as the USB stick did in the lab."""
    kick = None

    def _run(self, when, n):
        got = super()._run(when, n)
        if got == "slip" and self.kick:
            oid, dx, dy, dyaw = self.kick
            o = self.objects.get(oid)
            if o:
                o["x"] += dx; o["y"] += dy; o["yaw"] += dyaw
        return got


def site_folder(tmp, level):
    raw = json.loads((SITE / "tm5_site.taught_20261220.json").read_text(encoding="utf-8"))
    raw["state_file"] = None
    raw["perception"].update(level=level, save_dir=None, settle_sec=0.0)
    raw["photo"].update(enabled=False, save_dir=None, capture_wait_sec=0.0, image_timeout_sec=5)
    raw["gripper"].update(close_wait_sec=0.1, open_wait_sec=0.1)     # waiting times only, motion rules unchanged
    raw["motion"].update(settle_sec=0.08, move_timeout_sec=20)
    (tmp / "vision").mkdir()
    (tmp / "site.json").write_text(json.dumps(raw), encoding="utf-8")
    cal = json.loads((SITE / "main_calibration.json").read_text(encoding="utf-8"))
    m = np.array(cal["matrix"]) @ np.diag([SCALE, SCALE, 1.0])
    cal.update(matrix=m.tolist(), pixels=[[u / SCALE, v / SCALE] for u, v in cal["pixels"]],
               image_size=[cal["image_size"][0] // SCALE, cal["image_size"][1] // SCALE])
    (tmp / "vision" / "main_calibration.json").write_text(json.dumps(cal), encoding="utf-8")
    shutil.copy(SITE / "item_looks.json", tmp / "vision" / "item_looks.json")
    return load_config(tmp / "site.json"), cal, np.array(tp.Homography.load(cal).H)


def shape(rng, look):
    lo, hi = look["length_mm"]; a, b = look["width_mm"]
    return {"length": rng.uniform(lo, hi), "width": rng.uniform(a, b), "color": tuple(look["rgb"])}


def carry(level, fault, seed):
    rng = random.Random(f"{fault}-{seed}")     # the same scene and fault for all three levels
    looks = json.loads((SITE / "item_looks.json").read_text(encoding="utf-8"))["items"]
    obj = rng.choice(list(HOME)); src = HOME[obj]; dst = rng.choice(TARGETS)
    tmp = Path(tempfile.mkdtemp(prefix="simf_"))
    core = None
    try:
        cfg, cal, H = site_folder(tmp, level)
        yaw_off = cfg["perception"]["grasp"]["yaw_offset_deg"]
        ref = cfg["locations"][src]["poses"][0]
        world = World(H, cal["pose"], {}, size=tuple(cal["image_size"]), yaw_offset_deg=yaw_off, opening_mm=30.0, background=PAPER)
        for name in cfg["perception"]["looks"]:
            spec = cfg["perception"]["looks"][name]["pose"]
            pose = cfg["photo_pose"] if spec == "photo" else spec
            c = tp.Homography(tp.planar_motion(H, cal["pose"], pose), world.size)
            img = tp.render(c, [], size=world.size, background=PAPER, seed=999)
            (tmp / "vision" / f"{name}_reference.png").write_bytes(tm5_image.rgb_array_to_png(img))
        long_axis = ref[5] - yaw_off + 90.0
        big = fault == "nudged"
        if big:
            r, a = rng.uniform(8, 18), rng.uniform(0, 2 * math.pi)
            dx, dy, dyaw = r * math.cos(a), r * math.sin(a), rng.uniform(-45, 45)
        else:
            dx, dy, dyaw = rng.uniform(-3, 3), rng.uniform(-3, 3), rng.uniform(-8, 8)
        def put(oid):
            world.add(oid, x=ref[0] + dx, y=ref[1] + dy, z=ref[2], yaw=long_axis + dyaw, **shape(rng, looks[oid]))
        world.kick = (obj, rng.uniform(-6, 6), rng.uniform(-6, 6), rng.uniform(-35, 35))
        if fault == "wrong item":
            put(rng.choice([o for o in HOME if o != obj]))
        elif fault != "missing":
            put(obj)
        if fault in ("slip once", "slip twice"):
            world.schedule("grasp", 1, "slip")
            if fault == "slip twice":
                world.schedule("grasp", 2, "slip")
        core = FakeTmCore(start_pose_mmdeg=cfg["home"], limits_mm=cfg["workspace_limits_mm"], speed_scale=80.0,
                          gripper={"module": 1, "pin": 0, "close_state": 1, "sensor_pin": 2})
        core.world = world
        events = []

        def publish(ev):
            events.append(ev)
            if ev.get("event") == "phase_changed":
                if fault == "taken" and ev.get("phase") == "DESCENDING_PICK":
                    world.objects.pop(obj, None)
                if fault == "dropped" and ev.get("phase") == "MOVING_TO_TARGET" and world.held:
                    world._drop_armed = True

        drv = Tm5Driver(config=cfg, link=FakeLink(core), armed=True, allow_unverified=True)
        ex = ArmExecutor(driver=drv, publish_event=publish, allow_look=True)
        cmd = build_command("handover", object_id=obj, source_location=src, target_location=dst)
        t0 = time.monotonic(); ex.submit(cmd); end = None
        while time.monotonic() - t0 < 60 and end is None:
            end = next((e for e in list(events) if e.get("request_id") == cmd["request_id"] and e.get("terminal")), None)
            time.sleep(0.01)
        if end is None:
            return dict(level=level, fault=fault, seed=seed, item=obj, dst=dst, code="TIMEOUT")
        w = world.where(obj)
        areas = cfg["areas"]
        truth = ("gone" if w is None else "gripper" if w == "GRIPPER" else
                 "target" if tp.in_polygon(w, areas[dst]["polygon"]) else
                 "source" if tp.in_polygon(w, areas[src]["polygon"]) else "elsewhere")
        err = end.get("error") or {}
        code = "DONE" if end["outcome"] == "SUCCEEDED" else err.get("code")
        right = {"DONE": truth == "target", "GRASP_FAILED": truth == "source", "GRASP_REFUSED": truth == "source",
                 "OBJECT_NOT_FOUND": truth != "source", "WRONG_OBJECT_IN_SLOT": truth != "source",
                 "ITEM_LOST_IN_TRANSIT": truth in ("gone", "elsewhere")}.get(code)
        return dict(level=level, fault=fault, seed=seed, item=obj, dst=dst, code=code, reason=err.get("reason"), truth=truth,
                    right=right, idle=ex.mode == "IDLE", violations=len(core.violations), sec=round(time.monotonic() - t0, 2),
                    retries=(end.get("perception") or {}).get("retries", 0))
    finally:
        if core:
            core.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


jobs = [(l, f, s) for s in range(N) for f in FAULTS for l in LEVELS]
rows = []
for i, job in enumerate(jobs):
    if (i // 3) % SHARDS == SHARD:
        try:
            rows.append(carry(*job))
        except Exception as e:
            rows.append(dict(level=job[0], fault=job[1], seed=job[2], code="SCRIPT_ERROR", why=f"{type(e).__name__}: {e}"[:300]))
json.dump(rows, open(OUT, "w"), indent=0)
