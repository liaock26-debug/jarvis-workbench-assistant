"""Real TM5 driver for ArmExecutor: maps each ARM_API step onto Techman ROS 2 driver calls.

Use with robot_node:
  ros2 run project_a_arm_node robot_node --ros-args -p driver_class:=tm5 -p driver_config:=/path/tm5_site.json

Motion goes through /send_script with TMscript `PTP("CPP",...)` (the interface hw3_team16 ran on the
lab PC); the gripper through /set_io.  Arrival is judged like hw3_team16 does it: the TCP pose from
/feedback_states stands still and is within motion.pose_tolerance_mm (6 mm) of the target -- the
velocity fields of FeedbackState are not relied on.

The core demo needs NO camera: every location is a pose taught with arm_teach and kept in the site
config (tm5_config.py).  Items put on the desk / hand-over spots are remembered per spot so `store` can
pick them up again.  Safety rules enforced here (verified against the fake driver only, NOT yet on the
real robot):
- nothing moves until an operator arms the driver (topic /project_a/tm5/operator, or arm_check arm);
- the first motion after arming requires the robot to stand still at the taught home pose;
- every commanded pose is checked against the configured workspace box (z min = table floor);
- a task that needs an untaught location is refused before anything moves (LOCATION_NOT_TAUGHT);
- stale feedback (> driver.feedback_stale_sec), e-stop, controller error, Listen node lost, or a pause
  made on the pendant stop the task with an explicit error (StopAndClearBuffer is sent first);
- `stop` (pause) halts the robot and nothing new is sent until `resume`; abort/cancel/e-stop stop at once;
- speeds start in first-run slow mode (motion.first_run: PTP 5 %).
"""
import collections
import json
import math
import threading
import time
from pathlib import Path

from project_a_arm_node.driver_base import ArmDriverError, ArmHardwareDriver, ArmInterrupted
from project_a_arm_node.protocol import HOME_TCP_M, STORAGE_SLOTS
from project_a_arm_node.tm5_config import (
    MODULES,
    MULTI_SPOT_LOCATIONS,
    effective_speeds,
    inside_limits,
    load_config,
    validate_config,
)
from project_a_arm_node.tm5_link import (
    EVENT_PAUSE,
    EVENT_RESUME,
    EVENT_STOP,
    SCRIPT_EVENTS,
    TYPE_DIGITAL_OUT,
    TmRosLink,
    pose_mmdeg_to_si,
    ptp_percent_to_velocity,
    script_line,
    script_ptp,
    script_stop,
)

OPERATOR_TOPIC = "/project_a/tm5/operator"
# Codes raised before this task moved anything: the executor stays IDLE instead of FAULT.
PRECHECK_CODES = frozenset({"NOT_ARMED", "ROBOT_NOT_READY", "NOT_AT_HOME", "WORKTOP_FULL", "LOCATION_NOT_TAUGHT",
                            "PHOTO_DISABLED", "PERCEPTION_NOT_READY"})
# Perception outcomes after which the arm stands at a safe pose (details arm_safe=True): executor stays IDLE.
SAFE_CODES = frozenset({"OBJECT_NOT_FOUND", "WRONG_OBJECT_IN_SLOT", "GRASP_FAILED", "GRASP_REFUSED",
                        "ITEM_LOST_IN_TRANSIT", "WORKTOP_FULL", "CAMERA_TIMEOUT", "PERCEPTION_NOT_READY"})


class _OperatorCtx:
    """Minimal stand-in for ExecutionContext used by arm_check's guided steps (no pause/abort)."""

    task_cfg = {}
    request = {}

    def __init__(self, deadline_sec=900.0):
        self._deadline = time.monotonic() + deadline_sec

    def check(self):
        if time.monotonic() > self._deadline:
            raise ArmInterrupted("TIMEOUT")

    def sleep(self, seconds):
        end = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < end:
            self.check()
            time.sleep(min(0.02, max(0.0, end - time.monotonic())))


def angle_diff(a, b):
    return abs((a - b + 180.0) % 360.0 - 180.0)


class Tm5Driver(ArmHardwareDriver):
    is_physical = True

    def __init__(self, config_path=None, config=None, link=None, logger=None, armed=None, allow_unverified=False):
        if config is None:
            if not config_path:
                raise ValueError("Tm5Driver needs driver_config:=<site json> (see docs/ARM_BRINGUP.md)")
            config = load_config(config_path)
        else:
            config = validate_config(config)
        if not config["operator_verified"] and not allow_unverified:
            raise ValueError(
                "TM5 config has operator_verified=false: finish scripts/arm_check.sh on site first, "
                "then set it to true (or pass tm5_allow_unverified:=true for a supervised dry run)"
            )
        self.cfg = config
        self._log = logger or (lambda msg: None)
        if link is None:
            link = TmRosLink(config["driver"], config["driver"]["service_timeout_sec"])
        self.link = link
        self.interface = config["driver"]["interface"]
        self.speeds = effective_speeds(config)
        safety = config["safety"]
        self._armed = (not safety["require_operator_arm"]) if armed is None else bool(armed)
        self._need_home_check = safety["require_home_at_start"]
        self._lock = threading.RLock()
        self._hist = collections.deque(maxlen=400)  # (t, pose mm/deg) from /feedback_states
        self._motion_pending = False
        self._reissue = False
        self._tm_paused = False
        self._estop_latched = False
        self._last_tcp_m = list(HOME_TCP_M)
        self._spots = {}  # object_id -> [location, spot_index] for desk / hand-over spots
        self._reserved = {}  # request_id -> (location, spot_index)
        self._placed = {}  # object_id -> {"loc", "center_mm", "yaw_deg", "length_mm", "width_mm"} put there by this arm
        self._rest = None  # {"joints_deg", "pose"}: where this driver last stopped the arm, up at transit height
        self._load_state()
        self._looks = self._load_looks()  # object_id -> size / colour range learned when it was picked from its slot
        self.trace = []  # (t, kind, detail) for tests and arm_check printouts
        self._vision = None
        self._plevel = config["perception"]["level"]
        self._carry = {}    # (request_id, object_id) -> {"pose", "det", "source", "lifted", ...}
        self._plans = {}    # request_id -> {"target", "pose"} planned place (areas level)
        self._reports = {}  # request_id -> perception report for task_completed
        self._above = None  # request_id whose retreat already happened (arm went up to look)
        self._cur_obj = None  # object of the step in progress (named in failure details)
        self._picked_from = {}  # object_id -> (source location, grasp pose) of its last pick (put-back target)
        self._images_on = False
        if (config["photo"]["enabled"] and config["photo"]["method"] == "vision_job") or self._plevel != "off":
            self._enable_images()
        if self._plevel != "off":
            try:
                self.vision()
            except ArmDriverError as err:
                self._log(f"[TM5] perception level {self._plevel} but {err}; tasks will be refused")

    # ------------------------------------------------------------------ operator / state
    def set_armed(self, armed, reason=""):
        with self._lock:
            self._armed = bool(armed)
            if armed:
                self._need_home_check = self.cfg["safety"]["require_home_at_start"]
                self._estop_latched = False
        self._log(f"[TM5] operator {'ARMED' if armed else 'DISARMED'} the arm {reason}".rstrip())

    @property
    def armed(self):
        return self._armed

    def on_operator_message(self, text):
        try:
            data = json.loads(text)
            action = data.get("action")
        except (ValueError, AttributeError):
            action = str(text).strip()
        if action == "arm":
            self.set_armed(True, "(operator topic)")
        elif action == "disarm":
            self.set_armed(False, "(operator topic)")
            self.stop_motion()
        elif action == "perception":
            level = data.get("level") if isinstance(data, dict) else None
            try:
                self.set_perception(level)
            except (ValueError, ArmDriverError) as err:
                self._log(f"[TM5] perception switch refused: {err}")

    # ------------------------------------------------------------------ perception plumbing
    def _enable_images(self):
        if self._images_on:
            return
        enable = getattr(self.link, "enable_images", None)
        if enable:
            enable(self.cfg["photo"]["image_topic"])
            self._images_on = True

    def vision(self):
        if self._vision is None:
            try:
                from project_a_arm_node.tm5_look import Perception
            except ImportError as err:  # numpy missing on this PC
                raise ArmDriverError("PERCEPTION_NOT_READY", f"視覺需要 numpy：{err}（sudo apt install python3-numpy）")
            self._vision = Perception(self.cfg, self._log)
            self._vision.set_level(self._plevel)
        return self._vision

    def set_perception(self, level):
        if level not in ("off", "verify", "areas"):
            raise ValueError("perception level must be off, verify or areas")
        with self._lock:
            if level != "off":
                self._enable_images()
                self.vision().set_level(level)
            elif self._vision is not None:
                self._vision.set_level(level)
            self._plevel = level
        self._log(f"[TM5] perception level -> {level}")
        self._record("perception", level)

    def perception_level(self):
        return self._plevel

    def _report(self, ctx, reset=False):
        rid = self._rid(ctx)
        if reset or rid not in self._reports:
            self._reports = {k: v for k, v in self._reports.items() if k == rid}
            self._reports[rid] = {"level": self._plevel, "looks": 0, "verified": [], "skipped": [],
                                  "detections_used": {}}
        return self._reports[rid]

    def task_report(self, request_id):
        rep = self._reports.get(request_id)
        if not rep or rep["level"] == "off":
            # one rule for the chat side: no "verified" entry -> nothing was checked by the camera
            return {"level": "off", "looks": 0, "verified": [], "skipped": ["camera_off"], "detections_used": {}}
        return json.loads(json.dumps(rep))

    def _safe_fail(self, ctx, code, message, reason=None, go_home=True, **details):
        """Raise a perception outcome after putting the arm at a safe pose (home, or where it stands high)."""
        if go_home:
            try:
                self._transit(list(self.cfg["home"]), ctx, "待命點")
            except ArmDriverError as err:
                self._log(f"[TM5] could not return home after {code}: {err}")
                raise
        extra = {"arm_safe": True, "perception": self.task_report(self._rid(ctx)), "object_id": self._cur_obj}
        if reason:
            extra["reason"] = reason
        extra.update(details)
        raise ArmDriverError(code, message, **extra)

    def _hint(self, obj, ctx):
        hints = (getattr(ctx, "request", None) or {}).get("hints")
        if not isinstance(hints, dict):
            return {}
        if obj in hints and isinstance(hints[obj], dict):
            return hints[obj]
        return hints if "signature" in hints or "xy_mm" in hints or "size_mm" in hints else {}

    def _look(self, loc_or_name, ctx, label=None):
        """Move to the look pose of an area (or a look by name), take a picture, detect.  LookResult."""
        vis = self.vision()
        name = self.cfg["areas"][loc_or_name]["look"] if loc_or_name in self.cfg["areas"] else loc_or_name
        try:
            pose = vis.look_pose(name)
        except Exception as err:
            raise ArmDriverError("PERCEPTION_NOT_READY", str(err)) from err
        self._transit(pose, ctx, label or f"視角 {name}")
        ctx.sleep(self.cfg["perception"]["settle_sec"])
        frame = self._grab_frame(ctx)
        from project_a_arm_node import tm5_perception as tp
        try:
            image = tp.ros_image_to_rgb(frame)
            actual = self.current_pose_mmdeg() or pose
            dets, matrix = vis.detect(name, image, actual)
            if self.gripper_closed():
                dets = vis.without_held(dets, matrix, image.shape)
        except ValueError as err:
            self._safe_fail(ctx, "CAMERA_TIMEOUT", f"相機照片無法判讀：{err}", reason="BAD_PHOTO")
        except Exception as err:
            if type(err).__name__ == "PerceptionNotReady":
                raise ArmDriverError("PERCEPTION_NOT_READY", str(err)) from err
            raise
        saved = self._save_look(name, frame)
        from project_a_arm_node.tm5_look import LookResult
        look = LookResult(name, actual, image, dets, matrix, saved)
        rep = self._report(ctx)
        rep["looks"] += 1
        self._record("look", (name, len(dets)))
        return look

    def _grab_frame(self, ctx):
        photo = self.cfg["photo"]
        latest = getattr(self.link, "latest_image", None)
        if latest is None:
            raise ArmDriverError("CAMERA_TIMEOUT", "這個連線不支援接收相機影像")
        started = time.monotonic()
        ok = self.link.script(f"Vision_DoJob({photo['vision_job']})")
        self._record("vision_job", (photo["vision_job"], ok))
        if not ok:
            self._safe_fail(ctx, "CAMERA_TIMEOUT",
                            f"TMflow 拒絕執行視覺工作 {photo['vision_job']}（Listen 節點/工作名稱？）", go_home=False)
        while time.monotonic() - started < photo["image_timeout_sec"]:
            entry = latest()
            if entry is not None and entry[0] > started:
                return entry[1]
            ctx.sleep(0.05)
        self._safe_fail(ctx, "CAMERA_TIMEOUT",
                        f"{photo['image_timeout_sec']:.0f} 秒內沒收到相機影像（{photo['image_topic']}）："
                        "請確認 TA 的相機節點（image_talker）有在跑", go_home=False)

    def _save_look(self, name, frame):
        folder = self.vision().path(self.cfg["perception"]["save_dir"])
        if folder is None:
            return None
        try:
            from project_a_arm_node import tm5_image
            return tm5_image.save_png(tm5_image.ros_image_to_png(frame), str(folder), prefix=f"look_{name}")
        except Exception as err:  # debugging aid only
            self._log(f"[TM5] could not save look picture: {err}")
            return None

    def _ref_pose(self, obj, loc, idx=0):
        pose = list(self.cfg["locations"][loc]["poses"][idx])
        pose[2] += self._zoff(obj, loc)
        return pose

    def _item_size(self, obj, ctx, det=None):
        hint = self._hint(obj, ctx)
        if isinstance(hint.get("size_mm"), list) and len(hint["size_mm"]) == 2:
            return [float(v) for v in hint["size_mm"]]
        sig = hint.get("signature")
        version = hint.get("signature_version") or "rgb8"
        if isinstance(sig, list) and version == "rgb8" and len(sig) >= 8:
            return [float(sig[6]), float(sig[7])]
        if isinstance(sig, list) and version.startswith("hue") and len(sig) >= 2:
            return [float(sig[0]), float(sig[1])]  # desk_vision vectors start with long, short (mm)
        if det:
            return [det["length_mm"], det["width_mm"]]
        return [60.0, 20.0]

    def _carried(self, ctx, obj):
        return self._carry.get((self._rid(ctx), obj))

    def _grasp_target(self, obj, loc, ctx):
        carry = self._carried(ctx, obj)
        if carry and carry["source"] == loc:
            return list(carry["pose"])
        return self._pick_pose(obj, loc, ctx)

    def _plan_place(self, obj, target, ctx, look=None, det=None):
        """areas level: pick a free spot inside the target area (WORKTOP_FULL / AREA_FULL if none)."""
        vis = self.vision()
        rid = self._rid(ctx)
        if target in MULTI_SPOT_LOCATIONS and not self.cfg["perception"]["check_target_full"]:
            return self._plan_place_unseen(obj, target, ctx, det)
        if look is None or look.name != self.cfg["areas"][target]["look"]:
            look = self._look(target, ctx)
        size = self._item_size(obj, ctx, det)
        others = [d for d in look.detections if det is None or d is not det]
        ref = self._ref_pose(obj, target)
        pose = vis.place_pose(target, others, size, ref, prefer_xy=ref[:2])
        if pose is None:
            return None
        pose[2] += self.cfg["place_release_offset_mm"]
        self._check_target(pose, f"{target} 的空位")
        self._plans[rid] = {"target": target, "object": obj, "pose": pose}
        self._report(ctx)["detections_used"]["place_spot"] = pose[:2] + [pose[5]]
        return pose

    def _plan_place_unseen(self, obj, target, ctx, det=None):
        """check_target_full = false: no trip to the target, no picture; keep clear of what this arm put there."""
        ref, size = self._ref_pose(obj, target), self._item_size(obj, ctx, det)
        pose = self.vision().place_pose_unseen(target, self._remembered(target, obj), size, ref)
        if pose is None:
            return None
        pose[2] += self.cfg["place_release_offset_mm"]
        self._check_target(pose, f"{target} 的放置點")
        self._plans[self._rid(ctx)] = {"target": target, "object": obj, "pose": pose, "size": size}
        rep = self._report(ctx)
        if "target_free" not in rep["skipped"]:
            rep["skipped"].append("target_free")
        rep["detections_used"]["place_spot"] = pose[:2] + [pose[5]]
        return pose

    def _remembered(self, loc, skip=None):
        """Items known to lie on a desk / hand-over area, in the shape of camera detections."""
        from project_a_arm_node import tm5_perception as tp
        with self._lock:
            items = {o: dict(p) for o, p in self._placed.items() if p["loc"] == loc and o != skip}
            for o, (where, idx) in self._spots.items():  # recorded there, not by a camera-level place
                if where == loc and o != skip and o not in items:
                    pose = self.cfg["locations"][loc]["poses"][idx]
                    items[o] = {"center_mm": pose[:2], "yaw_deg": self.vision().closing_from_rz(pose[5]),
                                "length_mm": 60.0, "width_mm": 20.0}
        for p in items.values():  # yaw_deg is the closing direction, i.e. along the short side
            p["polygon_mm"] = tp._rect(*p["center_mm"], p["yaw_deg"], p["width_mm"], p["length_mm"])
        return list(items.values())

    def location_taught(self, loc):
        return loc in self.cfg["locations"]

    def _need_location(self, loc):
        if loc not in self.cfg["locations"]:
            raise ArmDriverError(
                "LOCATION_NOT_TAUGHT",
                f"{loc} 這個位置還沒有教點位，手臂不會過去；請現場用 arm_teach 教好 {loc} 再試",
            )

    def _n_spots(self, loc):
        entry = self.cfg["locations"].get(loc)
        return len(entry["poses"]) if entry else 0

    def _state_path(self):
        path = self.cfg.get("state_file")
        return Path(path).expanduser() if path else None

    def _load_state(self):
        path = self._state_path()
        if path is None or not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for oid, (loc, idx) in (data.get("spots") or {}).items():
                if loc in MULTI_SPOT_LOCATIONS and 0 <= int(idx) < self._n_spots(loc):
                    self._spots[oid] = [loc, int(idx)]
            for oid, p in (data.get("placed") or {}).items():
                if p["loc"] in MULTI_SPOT_LOCATIONS:
                    self._placed[oid] = {"loc": p["loc"], "center_mm": [float(v) for v in p["center_mm"]],
                                         **{k: float(p[k]) for k in ("yaw_deg", "length_mm", "width_mm")}}
            rest = data.get("rest")
            if rest and len(rest["joints_deg"]) == 6 and len(rest["pose"]) == 6:
                self._rest = {k: [float(v) for v in rest[k]] for k in ("joints_deg", "pose")}
        except (ValueError, TypeError, KeyError, AttributeError, OSError) as err:
            self._log(f"[TM5] ignoring unreadable state file {path}: {err}")

    def _save_state(self):
        path = self._state_path()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            text = json.dumps({"spots": self._spots, "placed": self._placed, "rest": self._rest}, indent=1)
            part = path.with_name(path.name + ".part")
            part.write_text(text, encoding="utf-8")
            part.replace(path)  # never leaves half a file behind
        except OSError as err:
            self._log(f"[TM5] could not save state file {path}: {err}")

    # ------------------------------------------------------------------ first motion after a restart (2026-12-20)
    @staticmethod
    def _joints_deg(msg):
        joints = list(getattr(msg, "joint_pos", None) or [])
        return [math.degrees(v) for v in joints] if len(joints) == 6 and all(map(math.isfinite, joints)) else None

    def _note_rest(self, msg):
        """Remember where the arm stands after a motion that ended up high; tasks may end there, not at home."""
        pose, joints = self._pose_mmdeg(msg), self._joints_deg(msg)
        if pose is None or joints is None or pose[2] < self.cfg["transit_z_mm"] - self.cfg["motion"]["pose_tolerance_mm"]:
            return
        with self._lock:
            self._rest = {"joints_deg": [round(v, 3) for v in joints], "pose": [round(v, 2) for v in pose]}
            self._save_state()

    def _at_own_rest(self, msg):
        """True when nobody moved the arm since this driver stopped it there: every joint is where it was left, it
        is up at transit height and the fingers are open.  Then a restart changes nothing for the first motion."""
        rest, joints = self._rest, self._joints_deg(msg)
        return bool(rest and joints and all(abs(a - b) <= 0.5 for a, b in zip(joints, rest["joints_deg"]))
                    and self._at_pose(msg, rest["pose"])
                    and rest["pose"][2] >= self.cfg["transit_z_mm"] - self.cfg["motion"]["pose_tolerance_mm"]
                    and inside_limits(rest["pose"], self.cfg["workspace_limits_mm"])
                    and not self.gripper_closed())

    # ------------------------------------------------------------------ which item is which (lab patch 2026-12-20)
    def _looks_path(self):
        path = self.cfg.get("_path")
        return Path(path).parent / "vision" / "item_looks.json" if path else None

    def _load_looks(self):
        path = self._looks_path()
        if path is None or not path.is_file():
            return {}
        try:
            return {oid: {"length_mm": [float(v) for v in p["length_mm"]], "width_mm": [float(v) for v in p["width_mm"]],
                          "rgb": [float(v) for v in p["rgb"]]}
                    for oid, p in json.loads(path.read_text(encoding="utf-8"))["items"].items()}
        except (ValueError, TypeError, KeyError, AttributeError, OSError) as err:
            self._log(f"[TM5] ignoring unreadable item looks {path}: {err}")
            return {}

    @staticmethod
    def _look_cost(look, det):
        """0 = exactly like the item, about 1 = at the edge of plausible: size range and mean colour."""
        def off(value, span, tolerance):
            return max(span[0] - value, value - span[1], 0.0) / tolerance
        colour = math.dist(look["rgb"], det["signature"][:3]) / 60.0
        return math.sqrt(off(det["length_mm"], look["length_mm"], 25.0) ** 2
                         + off(det["width_mm"], look["width_mm"], 5.0) ** 2 + (0.8 * colour) ** 2)

    def _learn_look(self, obj, source, det):
        """Remember what an item looks like; only from its storage slot, where nothing else is expected."""
        path = self._looks_path()
        if not det or source not in STORAGE_SLOTS or path is None or not det.get("signature"):
            return
        with self._lock:
            old = self._looks.get(obj)
            if old and self._look_cost(old, det) > 1.0:
                return  # something else lay there: keep what is known
            size = {k: [float(min(old[k][0], det[k])), float(max(old[k][1], det[k]))] if old else [float(det[k])] * 2
                    for k in ("length_mm", "width_mm")}
            rgb = [float(v) for v in det["signature"][:3]]
            if old:
                rgb = [round(0.8 * a + 0.2 * b, 1) for a, b in zip(old["rgb"], rgb)]
            self._looks[obj] = dict(size, rgb=rgb)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({"items": self._looks}, indent=1), encoding="utf-8")
            except OSError as err:
                self._log(f"[TM5] could not save item looks {path}: {err}")

    def _identify(self, dets, loc, skip=(), wanted=()):
        """{object_id: detection} for items without an appearance hint: by learned size and colour, helped by the
        place where this arm put them.  Two items that look equally likely are left out rather than guessed.
        `wanted` limits the answer to these items and those put here by this arm; the others still count as rivals."""
        with self._lock:
            looks = {o: p for o, p in self._looks.items() if o not in skip}
            placed = {o: p for o, p in self._placed.items() if p["loc"] == loc}
        cost = {}
        for oid, look in looks.items():
            for i, d in enumerate(dets):
                c = self._look_cost(look, d)
                if oid in placed and math.dist(placed[oid]["center_mm"], d["center_mm"]) < 40.0:
                    c -= 0.2
                cost[(oid, i)] = c
        out, used = {}, set()
        for c, oid, i in sorted((c, oid, i) for (oid, i), c in cost.items()):
            if c > 1.2 or oid in out or i in used or (wanted and oid not in wanted and oid not in placed):
                continue
            rivals = [v for (o, j), v in cost.items() if j == i and o != oid and o not in out]
            if rivals and min(rivals) - c < 0.15:
                used.add(i)
                continue
            out[oid] = dets[i]
            used.add(i)
        return out

    def _by_hint_position(self, dets, loc, hints):
        """{object_id: detection} for items registered from a photo: the arm has never seen them, Jarvis only sends
        where they lay.  What the arm knows itself (look, own placement) wins; a contested detection is skipped."""
        with self._lock:
            known = set(self._looks) | {o for o, p in self._placed.items() if p["loc"] == loc}
        near = {}
        for oid, hint in hints.items():
            if oid in known or not isinstance(hint, dict) or not hint.get("xy_mm") or hint.get("signature"):
                continue
            gaps = sorted((math.dist(hint["xy_mm"], d["center_mm"]), i) for i, d in enumerate(dets))
            if gaps and gaps[0][0] <= 40.0:
                near[oid] = gaps[0][1]
        taken = list(near.values())
        return {oid: dets[i] for oid, i in near.items() if taken.count(i) == 1}

    def _looks_like_another(self, obj, det):
        """The known item this clearly is instead of `obj`, or None.  Only a positive match with another item counts:
        an item that is partly seen, or whose look was never learned, is not refused."""
        with self._lock:
            looks = dict(self._looks)
        if obj not in looks or not det.get("signature"):
            return None
        own = self._look_cost(looks[obj], det)
        cost, other = min(((self._look_cost(p, det), o) for o, p in looks.items() if o != obj), default=(None, None))
        return other if other and cost <= 1.0 and own > 1.2 and own - cost >= 0.3 else None

    def slot_occupied(self, location, ctx, object_id=None):
        """Is there no room left for the item in this storage slot?  A camera look at level "areas"; None when the
        driver cannot tell.  Same view and free-spot test as the place itself, so a neighbour's item that reaches
        into the slot counts too."""
        if self._plevel != "areas" or location not in STORAGE_SLOTS or location not in self.cfg["areas"]:
            return None
        vis = self.vision()
        try:
            vis.require_ready([location])
        except Exception as err:
            self._log(f"[TM5] cannot look whether {location} is free: {err}")
            return None
        look = self._look(location, ctx, f"看{location}有沒有空位")
        known = self._looks.get(object_id)
        size = [known["length_mm"][1], known["width_mm"][1]] if known else [60.0, 20.0]
        ref = self._ref_pose(object_id, location)
        return vis.place_pose(location, look.detections, size, ref, prefer_xy=ref[:2]) is None

    def _unclear(self, detections, loc):
        """Something wide reaches into this area without belonging to any area: not empty, only not separable."""
        from project_a_arm_node import tm5_perception as tp
        areas = self.cfg["areas"]
        look = areas[loc]["look"]
        return any(min(d["length_mm"], d["width_mm"]) > 12.0 and d.get("polygon_mm")
                   and tp.polygons_overlap(d["polygon_mm"], areas[loc]["polygon"])
                   and not any(a["look"] == look and tp.in_polygon(d["center_mm"], a["polygon"]) for a in areas.values())
                   for d in detections)

    def _find_on_desk(self, obj, dets, loc, hint):
        """(detection, why not) of one item on a desk / hand-over area where other items may lie beside it."""
        known = self._identify(dets, loc, wanted=(obj,))
        if obj in known:
            return known[obj], None
        left = [d for d in dets if not any(d is k for k in known.values())]
        found = self._by_hint_position(left, loc, {obj: hint}).get(obj)
        own = self._placed.get(obj)
        if own and own["loc"] == loc and left:
            best = min(left, key=lambda d: math.dist(d["center_mm"], own["center_mm"]))
            if math.dist(best["center_mm"], own["center_mm"]) <= 40.0:
                found = best  # this arm put it there (perhaps only a part of it stands out from the paper)
        if found is not None:
            return found, None
        if not dets:
            return None, "這個區域裡什麼都沒看到"
        return None, f"看到 {len(dets)} 樣東西，但都不像 {obj}"

    def sync_world_from_inventory(self, rows):
        """Learn which items already sit on the desk / hand-over spots (DB is authoritative)."""
        with self._lock:
            located = {r.get("object_id"): r.get("location") for r in rows if r.get("object_id")}
            for oid in list(self._spots):
                if located.get(oid) != self._spots[oid][0]:
                    del self._spots[oid]
            self._placed = {o: p for o, p in self._placed.items() if located.get(o) == p["loc"]}
            for oid, loc in sorted(located.items()):
                if loc in MULTI_SPOT_LOCATIONS and oid not in self._spots:
                    idx = self._free_spot(loc)
                    if idx is None:
                        self._log(f"[TM5] no free taught spot for {oid} on {loc}; it cannot be picked blind")
                        continue
                    self._spots[oid] = [loc, idx]
                    self._log(f"[TM5] assuming {oid} sits on {loc} spot #{idx} (no camera)")
            self._save_state()

    def _free_spot(self, loc, exclude_rid=None):
        used = {idx for l2, idx in self._spots.values() if l2 == loc}
        used |= {idx for rid, (l2, idx) in self._reserved.items() if l2 == loc and rid != exclude_rid}
        for idx in range(self._n_spots(loc)):
            if idx not in used:
                return idx
        return None

    # ------------------------------------------------------------------ feedback & guards
    def _fb(self):
        entry = self.link.feedback()
        self._note(entry)
        return entry

    def _note(self, entry):
        if entry is None:
            return
        pose = self._pose_mmdeg(entry[1])
        if pose is None:
            return
        with self._lock:
            if self._hist and self._hist[-1][0] >= entry[0]:
                return
            self._hist.append((entry[0], pose))

    def _still(self):
        """True when the TCP stood still (motion.still_mm) for motion.settle_sec (hw3_team16 style)."""
        mot = self.cfg["motion"]
        with self._lock:
            hist = list(self._hist)
        if len(hist) < 3:
            return False
        t_last, p_last = hist[-1]
        if time.monotonic() - t_last > self.cfg["driver"]["feedback_stale_sec"]:
            return False
        if hist[0][0] > t_last - mot["settle_sec"]:
            return False  # not enough history yet
        for t, p in reversed(hist):
            if t < t_last - mot["settle_sec"]:
                break
            if math.dist(p[:3], p_last[:3]) > mot["still_mm"]:
                return False
            if any(angle_diff(a, b) > 0.5 for a, b in zip(p[3:], p_last[3:])):
                return False
        return True

    def feedback_status(self):
        """(ok, message, feedback) without raising: used by arm_check and snapshot."""
        entry = self._fb()
        if entry is None:
            return False, "還沒收到任何 /feedback_states（TM driver 沒啟動、ROS domain 不同，或沒 source 驅動工作區）", None
        age = time.monotonic() - entry[0]
        msg = entry[1]
        if age > self.cfg["driver"]["feedback_stale_sec"]:
            return False, f"TM 回饋已經 {age:.1f} 秒沒有更新", msg
        if not msg.is_sct_connected:
            return False, "TM driver 沒連上 Listen 節點（TMflow 專案要按 Play 並停在 Listen 節點）", msg
        if msg.e_stop:
            return False, "手臂急停按鈕被按下", msg
        if msg.robot_error:
            return False, f"手臂控制器回報錯誤 code={msg.error_code} {msg.error_content}".strip(), msg
        if self.cfg["safety"]["require_project_run"] and not msg.project_run:
            return False, "TMflow 專案沒有在執行", msg
        if msg.project_pause and not self._tm_paused:
            return False, "TMflow 專案處於暫停", msg
        return True, f"回饋正常（{age * 1000:.0f} ms 前）", msg

    def _guard(self, during_task=True):
        entry = self._fb()
        stale_limit = self.cfg["driver"]["feedback_stale_sec"]
        if entry is None or time.monotonic() - entry[0] > stale_limit:
            age = "從未收到" if entry is None else f"{time.monotonic() - entry[0]:.1f} 秒沒更新"
            raise ArmDriverError("FEEDBACK_STALE", f"手臂狀態回饋中斷（{age}），已停止動作，請檢查 TM driver 與網路")
        msg = entry[1]
        if not msg.is_sct_connected:
            raise ArmDriverError("ROBOT_OFFLINE", "TM driver 和手臂 Listen 節點的連線中斷，已停止動作")
        if msg.e_stop:
            raise ArmDriverError("ROBOT_ESTOP", "手臂急停按鈕被按下，動作已中止；解除急停後由操作員確認")
        if msg.robot_error:
            raise ArmDriverError(
                "ROBOT_ERROR", f"手臂控制器回報錯誤（code {msg.error_code}），動作已中止", tm_error_code=int(msg.error_code)
            )
        if self.cfg["safety"]["require_project_run"] and not msg.project_run:
            raise ArmDriverError("TM_PROJECT_STOPPED", "TMflow 專案已停止執行，手臂無法接收動作")
        if msg.project_pause and not self._tm_paused and during_task:
            raise ArmDriverError("TM_PROJECT_PAUSED", "TMflow 專案在控制器上被暫停（不是我們下的暫停），動作已中止")
        if len(msg.tool_pose) >= 3:
            self._last_tcp_m = [float(v) for v in msg.tool_pose[:3]]
        return msg

    def _pose_mmdeg(self, msg):
        pose = list(getattr(msg, "tool_pose", []) or [])
        if len(pose) != 6 or not all(math.isfinite(v) for v in pose):
            return None
        return [v * 1000.0 for v in pose[:3]] + [math.degrees(v) for v in pose[3:]]

    def current_pose_mmdeg(self):
        entry = self._fb()
        return None if entry is None else self._pose_mmdeg(entry[1])

    def _at_pose(self, msg, pose):
        cur = self._pose_mmdeg(msg)
        if cur is None:
            return False
        mot = self.cfg["motion"]
        if math.dist(cur[:3], pose[:3]) >= mot["pose_tolerance_mm"]:
            return False
        if mot["check_orientation"]:
            return all(angle_diff(a, b) < mot["pose_tolerance_deg"] for a, b in zip(cur[3:], pose[3:]))
        return True

    def _wait_still(self, timeout):
        end = time.monotonic() + timeout
        while True:
            msg = self._guard(during_task=False)
            if self._still():
                return msg
            if time.monotonic() > end:
                return None
            time.sleep(0.02)

    def _precheck(self, ctx):
        """Run before the first motion of every task. Failures here never moved the robot."""
        if not self._armed:
            raise ArmDriverError(
                "NOT_ARMED", "手臂尚未由操作員解鎖：請現場操作員確認安全後執行 arm_check 的 arm 步驟"
            )
        if self._estop_latched:
            raise ArmDriverError("NOT_ARMED", "上次軟體急停後尚未重新解鎖手臂")
        ok, why, msg = self.feedback_status()
        if not ok:
            raise ArmDriverError("ROBOT_NOT_READY", f"手臂還沒準備好：{why}")
        missing = self.link.missing_services()
        if missing:
            raise ArmDriverError("ROBOT_NOT_READY", f"找不到 TM driver 的服務 {', '.join(missing)}（tm_driver 有啟動嗎？）")
        if self._need_home_check:
            try:
                msg = self._wait_still(1.5)
            except ArmDriverError as err:
                raise ArmDriverError("ROBOT_NOT_READY", f"手臂還沒準備好：{err}") from err
            if msg is None or not (self._at_pose(msg, self.cfg["home"]) or self._at_own_rest(msg)):
                raise ArmDriverError(
                    "NOT_AT_HOME", "重新啟動後的第一個動作前，手臂必須停在待命點（home），或停在它自己上次停下的地方："
                                   "請操作員先把手臂移回 home（bash lab.sh arm goto home）"
                )
            self._need_home_check = False

    # ------------------------------------------------------------------ low-level commands
    def _record(self, kind, detail):
        self.trace.append((time.monotonic(), kind, detail))
        if len(self.trace) > 2000:
            del self.trace[:500]

    def _event(self, func, arg0=0):
        if self.interface == "send_script":
            text = script_stop(arg0) if func == EVENT_STOP else SCRIPT_EVENTS[func]
            return self.link.script(text)
        return self.link.event(func, arg0, 0)

    def stop_motion(self):
        """StopAndClearBuffer; best effort, never raises."""
        try:
            ok = self._event(EVENT_STOP, self.cfg["driver"]["stop_level"])
            self._record("stop", ok)
            return ok
        except Exception as err:  # pragma: no cover
            self._log(f"[TM5] stop request failed: {err}")
            return False

    def _check_target(self, pose, label):
        if len(pose) != 6 or not all(math.isfinite(v) for v in pose):
            raise ArmDriverError("POSE_INVALID", f"{label} 的座標不合法：{pose}")
        if not inside_limits(pose, self.cfg["workspace_limits_mm"]):
            raise ArmDriverError(
                "POSE_OUT_OF_LIMITS", f"{label} 的目標 {[round(v) for v in pose[:3]]} mm 超出設定的安全範圍，拒絕下達"
            )

    def _send_motion(self, pose, kind):
        mot = self.cfg["motion"]
        if self.interface == "send_script":
            acc_ms = mot["acc_time_sec"] * 1000.0
            if kind == "LINE_T":
                text = script_line(pose, self.speeds["line_mps"] * 1000.0, acc_ms, mot["blend_percent"])
            else:
                text = script_ptp(pose, self.speeds["ptp_percent"], acc_ms, mot["blend_percent"])
            ok = self.link.script(text)
            self._record("move", (kind, [round(v, 2) for v in pose], ok))
            service = "/send_script"
        else:
            vel = self.speeds["line_mps"] if kind == "LINE_T" else ptp_percent_to_velocity(self.speeds["ptp_percent"])
            ok = self.link.positions(kind, pose_mmdeg_to_si(pose), vel, mot["acc_time_sec"], mot["blend_percent"], True)
            self._record("move", (kind, [round(v, 2) for v in pose], ok))
            service = "/set_positions"
        if ok is None:
            raise ArmDriverError("TM_SERVICE_TIMEOUT", f"TM driver 的 {service} 沒有回應，已停止動作")
        if not ok:
            raise ArmDriverError("TM_COMMAND_REJECTED", "TM driver 拒絕了移動指令（TMflow 專案沒停在 Listen 節點？）")

    def _dispatch(self, pose, kind, ctx):
        """Send a motion unless a pause already arrived; on_stop holds the same lock (no race)."""
        with self._lock:
            if getattr(ctx, "paused", False):
                self._reissue = True  # sent after resume by the wait loop
                return
            self._send_motion(pose, kind)

    def _wait_rest(self, ctx, timeout=6.0):
        """Before sending anything: wait until the arm stands still (after a stop it may coast)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            msg = self._guard()
            if self._still():
                return msg
            time.sleep(0.02)
        raise ArmDriverError("STOP_UNCONFIRMED", "手臂仍在移動、沒有停穩，請現場確認並按急停")

    def _move(self, pose, kind, ctx, label):
        self._check_target(pose, label)
        if not self._armed:
            raise ArmDriverError("NOT_ARMED", "手臂已被操作員鎖定，動作中止")
        ctx.check()
        mot = self.cfg["motion"]
        with self._lock:
            self._motion_pending = True
            self._reissue = False
        try:
            msg = self._wait_rest(ctx)
            cur = self._pose_mmdeg(msg)
            if cur is not None and math.dist(cur[:3], pose[:3]) > self.cfg["safety"]["max_pose_jump_mm"]:
                raise ArmDriverError("POSE_JUMP_TOO_LARGE", f"{label} 一次移動超過安全距離，拒絕下達")
            self._dispatch(pose, kind, ctx)
            sent_at = time.monotonic()
            active = 0.0
            while True:
                t0 = time.monotonic()
                ctx.sleep(0.02)  # freezes while paused; raises ArmInterrupted on abort / timeout
                if self._reissue:
                    with self._lock:
                        self._reissue = False
                    self._wait_rest(ctx)
                    self._dispatch(pose, kind, ctx)
                    sent_at = time.monotonic()
                    continue
                active += time.monotonic() - t0
                msg = self._guard()
                # the window must start after the command was sent, so a still-before-moving arm
                # that happens to be near the target cannot be mistaken for "arrived"
                if self._still() and self._at_pose(msg, pose) and time.monotonic() - sent_at >= mot["settle_sec"]:
                    self._note_rest(msg)
                    return
                if active > mot["move_timeout_sec"]:
                    raise ArmDriverError(
                        "MOTION_TIMEOUT", f"手臂在 {mot['move_timeout_sec']:.0f} 秒內沒有到達{label}，已停止動作"
                    )
        except (ArmDriverError, ArmInterrupted):
            self.stop_motion()
            raise
        finally:
            with self._lock:
                self._motion_pending = False

    def _transit(self, pose, ctx, label):
        """Rise to transit height where needed, then travel above the target."""
        entry = self._fb()
        cur = self._pose_mmdeg(entry[1]) if entry else None
        tz = self.cfg["transit_z_mm"]
        if cur is not None and cur[2] < tz - self.cfg["motion"]["pose_tolerance_mm"]:
            self._move([cur[0], cur[1], tz, *cur[3:]], self.cfg["motion"]["vertical_type"], ctx, f"{label}前的上升點")
        self._move(pose, self.cfg["motion"]["transit_type"], ctx, label)

    def _vertical(self, pose, ctx, label):
        self._move(pose, self.cfg["motion"]["vertical_type"], ctx, label)

    def _gripper(self, close, ctx):
        grip = self.cfg["gripper"]
        state = grip["close_state"] if close else 1 - grip["close_state"]
        if not self._armed:
            raise ArmDriverError("NOT_ARMED", "手臂已被操作員鎖定，夾爪動作中止")
        while True:
            ctx.check()  # blocks while paused
            with self._lock:
                if not getattr(ctx, "paused", False):
                    ok = self.link.io(MODULES[grip["module"]], TYPE_DIGITAL_OUT, grip["pin"], float(state))
                    break
        self._record("gripper", ("close" if close else "open", grip["pin"], state, ok))
        word = "夾緊" if close else "張開"
        if ok is None:
            raise ArmDriverError("GRIPPER_IO_TIMEOUT", f"夾爪{word}指令沒有回應（/set_io 逾時）")
        if not ok:
            raise ArmDriverError("GRIPPER_IO_REJECTED", f"TM driver 拒絕夾爪{word}指令")
        if grip["check_output_feedback"]:
            end = time.monotonic() + 1.0
            while True:
                msg = self._guard()
                outs = msg.ee_digital_output if grip["module"] == "end_effector" else msg.cb_digital_output
                if grip["pin"] >= len(outs):
                    self._log("[TM5] feedback has no DO array for the gripper pin; skipping the output check")
                    break
                if int(outs[grip["pin"]]) == state:
                    break
                if time.monotonic() > end:
                    raise ArmDriverError("GRIPPER_IO_FAILED", f"夾爪輸出 DO{grip['pin']} 沒有變成 {state}，夾爪可能沒動作")
                time.sleep(0.02)
        ctx.sleep(grip["close_wait_sec"] if close else grip["open_wait_sec"])

    def _sensor_wait(self, expect_held, timeout=1.5):
        """True / False from the grasp sensor, or None when the check is switched off."""
        grip = self.cfg["gripper"]
        sensor = grip["grasp_sensor"]
        if not grip["use_grasp_sensor"] or sensor is None:
            return None
        end = time.monotonic() + timeout
        while True:
            msg = self._guard()
            ins = msg.ee_digital_input if sensor["module"] == "end_effector" else msg.cb_digital_input
            if sensor["pin"] >= len(ins):
                self._log("[TM5] feedback has no DI array for the grasp sensor; check skipped")
                return None
            if (int(ins[sensor["pin"]]) == sensor["active"]) == expect_held:
                return True
            if time.monotonic() > end:
                return False
            time.sleep(0.02)

    # ------------------------------------------------------------------ pose resolution
    def _item(self, obj):
        return self.cfg["items"].get(obj or "", {})

    def _approach(self, obj, loc):
        return self._item(obj).get("approach_height_mm", self.cfg["locations"][loc]["approach_height_mm"])

    def _zoff(self, obj, loc):
        return self._item(obj).get("grasp_z_offset_mm", self.cfg["locations"][loc]["grasp_z_offset_mm"])

    def _hover(self, pose, loc, obj=None):
        approach = self._approach(obj, loc) if loc in self.cfg["locations"] else self.cfg["approach_height_mm"]
        return [pose[0], pose[1], max(pose[2] + approach, self.cfg["transit_z_mm"]), *pose[3:]]

    def _pick_pose(self, obj, loc, ctx):
        self._need_location(loc)
        if loc in STORAGE_SLOTS:
            pose = list(self.cfg["locations"][loc]["poses"][0])
        else:
            entry = self._spots.get(obj)
            if entry and entry[0] == loc:
                pose = list(self.cfg["locations"][loc]["poses"][entry[1]])
            else:
                hint = self._hint_pose(obj, ctx)
                if hint is not None:
                    return hint
                raise ArmDriverError(
                    "OBJECT_NOT_FOUND", f"不知道 {obj} 放在{loc}的哪一個位置（沒有相機），請人工放回或登記位置"
                )
        pose[2] += self._zoff(obj, loc)
        return pose

    def _hint_pose(self, obj, ctx):
        hints_cfg = self.cfg["vision_hints"]
        hints = (getattr(ctx, "request", None) or {}).get("hints")
        if not hints_cfg["enabled"] or not hints:
            return None
        hint = hints.get(obj) if isinstance(hints, dict) and obj in hints else hints
        if not isinstance(hint, dict) or not hint.get("xy_mm"):
            return None
        yaw = float(hint.get("yaw_deg", self.cfg["home"][5]))
        pose = [float(hint["xy_mm"][0]), float(hint["xy_mm"][1]), hints_cfg["desk_z_mm"],
                *hints_cfg["default_rx_ry"], yaw]
        self._check_target(pose, f"{obj} 的視覺提示位置")
        return pose

    def _place_pose(self, obj, loc, rid):
        self._need_location(loc)
        if loc in STORAGE_SLOTS:
            pose = list(self.cfg["locations"][loc]["poses"][0])
        else:
            with self._lock:
                # Only one task runs at a time: drop spots reserved by earlier (failed) requests.
                self._reserved = {k: v for k, v in self._reserved.items() if k == rid}
                reserved = self._reserved.get(rid)
                if reserved and reserved[0] == loc:
                    idx = reserved[1]
                else:
                    idx = self._free_spot(loc, exclude_rid=rid)
                    if idx is None:
                        raise ArmDriverError("WORKTOP_FULL", f"{loc}教好的放置點都已經有東西了")
                    self._reserved[rid] = (loc, idx)
            pose = list(self.cfg["locations"][loc]["poses"][idx])
        pose[2] += self._zoff(obj, loc) + self.cfg["place_release_offset_mm"]
        return pose

    @staticmethod
    def _rid(ctx):
        return (getattr(ctx, "request", None) or {}).get("request_id", "operator")

    # ------------------------------------------------------------------ ArmHardwareDriver steps
    def verify_source(self, object_id, source_location, ctx):
        self._cur_obj = object_id
        req = getattr(ctx, "request", None) or {}
        target = req.get("target_location")
        self._need_location(source_location)
        if target and req.get("command") == "handover":
            self._need_location(target)
        self._precheck(ctx)
        self._report(ctx, reset=req.get("command") != "store")
        if self._plevel != "off":
            return self._verify_source_seen(object_id, source_location, target, req, ctx)
        pose = self._pick_pose(object_id, source_location, ctx)
        if req.get("command") == "handover" and target in MULTI_SPOT_LOCATIONS:
            self._place_pose(object_id, target, self._rid(ctx))  # reserve now; fails before any motion
        return {"method": "taught_pose", "camera": False, "pose_mm_deg": pose, "frame_id": "robot_base"}

    def _verify_source_seen(self, obj, source, target, req, ctx):
        level = self._plevel
        vis = self.vision()
        handover_target = target if req.get("command") == "handover" else None
        try:
            vis.require_ready([source] + ([handover_target] if handover_target else []))
        except Exception as err:
            raise ArmDriverError("PERCEPTION_NOT_READY", str(err)) from err
        rep = self._report(ctx)
        rid = self._rid(ctx)
        hint = self._hint(obj, ctx)
        from project_a_arm_node.tm5_look import usable_signature
        hint = dict(hint, signature=usable_signature(hint))
        if level == "verify" and self.cfg["perception"]["after_pick_only"]:
            pose = self._pick_pose(obj, source, ctx)
            rep["skipped"].append("source_present")
            self._carry[(rid, obj)] = {"pose": pose, "det": None, "source": source}
            if handover_target in MULTI_SPOT_LOCATIONS:
                self._place_pose(obj, handover_target, rid)
            return {"method": "taught_pose", "camera": False, "pose_mm_deg": pose, "frame_id": "robot_base",
                    "perception": "verify_after_pick_only"}
        look = self._look(source, ctx, f"看{source}的視角")
        dets = vis.area_dets(look.detections, source)
        if level == "verify":
            pose = self._pick_pose(obj, source, ctx)
            det = vis.present(dets, pose[:2])
            if det is None:
                self._safe_fail(ctx, "OBJECT_NOT_FOUND", f"相機在{source}的教點附近沒有看到 {obj}，沒有去夾",
                                reason="ITEM_NOT_IN_AREA", area=source)
            if hint.get("signature"):
                same = vis.present([det], pose[:2], hint["signature"])
                if same is None:
                    self._safe_fail(ctx, "WRONG_OBJECT_IN_SLOT", f"{source}上的東西外觀不像 {obj}，沒有去夾",
                                    reason="APPEARANCE_MISMATCH", area=source)
        else:
            ref = self._ref_pose(obj, source)
            if source in MULTI_SPOT_LOCATIONS and not hint.get("signature") and (
                    obj in self._looks or obj in self._placed or hint.get("xy_mm")):
                det, why = self._find_on_desk(obj, dets, source, hint)  # others may lie here: take the right one
            else:
                det, why = vis.choose(dets, hint.get("signature"), ref[:2])
            if det is None and not dets and self._unclear(look.detections, source):
                self._safe_fail(ctx, "OBJECT_NOT_FOUND", f"{source}那裡看得到東西，但和旁邊連在一起分不清楚，沒有去夾 {obj}",
                                reason="AREA_UNCLEAR", area=source)
            if det is None:
                self._safe_fail(ctx, "OBJECT_NOT_FOUND", f"{source}區域裡找不到 {obj}：{why}",
                                reason="ITEM_NOT_IN_AREA", area=source)
            other = self._looks_like_another(obj, det) if source in STORAGE_SLOTS and not hint.get("signature") else None
            if other:
                self._safe_fail(ctx, "WRONG_OBJECT_IN_SLOT", f"{source}裡的東西看起來是 {other}，不是 {obj}，沒有去夾",
                                reason="APPEARANCE_MISMATCH", area=source, looks_like=other)
            from project_a_arm_node.tm5_look import GraspRefused
            try:
                pose = vis.grasp_pose(det, source, ref, [d for d in look.detections if d is not det])
            except GraspRefused as err:
                self._safe_fail(ctx, "GRASP_REFUSED", str(err), reason="GEOMETRY", area=source)
            self._check_target(pose, f"{obj} 的夾取點")
        from project_a_arm_node.tm5_look import summary
        rep["verified"].append("source_present")
        rep["detections_used"]["source"] = summary(det)
        self._carry[(rid, obj)] = {"pose": pose, "det": det, "source": source}
        if handover_target:
            if level == "areas":
                if self._plan_place(obj, handover_target, ctx, look, det) is None:
                    self._safe_fail(ctx, "WORKTOP_FULL", f"{handover_target}區域裡沒有放得下 {obj} 的空位，沒有去夾",
                                    reason="AREA_FULL", area=handover_target)
            elif handover_target in MULTI_SPOT_LOCATIONS:
                self._place_pose(obj, handover_target, rid)
        return {"method": f"camera_{level}", "camera": True, "pose_mm_deg": pose, "frame_id": "robot_base",
                "detection": summary(det), "look": look.name}

    def approach_source(self, object_id, source_location, evidence, ctx):
        pose = evidence.get("pose_mm_deg") or self._pick_pose(object_id, source_location, ctx)
        self._transit(self._hover(pose, source_location, object_id), ctx, f"{source_location}上方")
        self._gripper(False, ctx)

    def descend_pick(self, object_id, source_location, evidence, ctx):
        pose = evidence.get("pose_mm_deg") or self._pick_pose(object_id, source_location, ctx)
        self._vertical(pose, ctx, f"{source_location}夾取點")

    def grasp(self, object_id, source_location, ctx):
        self._gripper(True, ctx)

    def verify_grasp(self, object_id, source_location, ctx):
        result = self._sensor_wait(True)
        if self._plevel != "off":
            return self._verify_grasp_seen(object_id, source_location, ctx, result)
        if result is False:
            pose = self._pick_pose(object_id, source_location, ctx)
            self._gripper(False, ctx)
            self._vertical(self._hover(pose, source_location, object_id), ctx, f"{source_location}上方")
            raise ArmDriverError("GRASP_FAILED", f"夾爪感測器顯示沒有夾到 {object_id}，已張開並抬起")

    def _verify_grasp_seen(self, obj, source, ctx, sensor):
        self._cur_obj = obj
        vis = self.vision()
        rep = self._report(ctx)
        carry = self._carried(ctx, obj)
        if carry is None:  # store through a path that skipped verify_source: behave like level off
            return None
        retries = self.cfg["perception"]["retry_grasp"]
        attempt = 0
        while True:
            pose = carry["pose"]
            hover = self._hover(pose, source, obj)
            if sensor is False:
                self._gripper(False, ctx)
                self._vertical(hover, ctx, f"{source}上方")
                still = carry["det"] or {"center_mm": pose[:2]}
                why = "夾爪感測器顯示沒有夾到"
            else:
                self._vertical(hover, ctx, f"{source}上方")
                carry["lifted"] = True
                look = self._look(source, ctx, f"夾取後看{source}")
                ref_xy = carry["det"]["center_mm"] if carry.get("det") else pose[:2]
                sig = (carry.get("det") or {}).get("signature")
                still = vis.present(vis.area_dets(look.detections, source), ref_xy, sig)
                if still is None:
                    self._learn_look(obj, source, carry.get("det"))
                    rep["verified"].append("grasp" if sensor is None else "grasp+sensor")
                    return None
                why = "夾取後相機看到物品還在原位"
            if attempt >= retries:
                if self.gripper_closed():
                    self._gripper(False, ctx)
                self._safe_fail(ctx, "GRASP_FAILED", f"{why}：{obj} 沒有夾起來（已重試 {attempt} 次），物品應該還在{source}",
                                reason="GRASP_MISSED", area=source, attempts=attempt + 1)
            attempt += 1
            rep.setdefault("retries", 0)
            rep["retries"] += 1
            self._gripper(False, ctx)
            if self._plevel == "areas" and still.get("polygon_mm"):
                from project_a_arm_node.tm5_look import GraspRefused
                try:
                    carry["pose"] = vis.grasp_pose(still, source, self._ref_pose(obj, source))
                    carry["det"] = still
                except GraspRefused as err:
                    self._safe_fail(ctx, "GRASP_REFUSED", f"重試時：{err}", reason="GEOMETRY", area=source)
            pose = carry["pose"]
            self._check_target(pose, f"{obj} 的夾取點（重試）")
            self._transit(self._hover(pose, source, obj), ctx, f"{source}上方（重試）")
            self._vertical(pose, ctx, f"{source}夾取點（重試）")
            self._gripper(True, ctx)
            carry["lifted"] = False
            sensor = self._sensor_wait(True)

    def gripper_closed(self):
        grip = self.cfg["gripper"]
        entry = self._fb()
        if entry is None:
            return True
        outs = entry[1].ee_digital_output if grip["module"] == "end_effector" else entry[1].cb_digital_output
        if grip["pin"] >= len(outs):
            return True
        return int(outs[grip["pin"]]) == grip["close_state"]

    def lift(self, object_id, source_location, ctx):
        carry = self._carried(ctx, object_id) if self._plevel != "off" else None
        pose = self._grasp_target(object_id, source_location, ctx) if carry else self._pick_pose(
            object_id, source_location, ctx)
        if not (carry and carry.get("lifted")):
            self._vertical(self._hover(pose, source_location, object_id), ctx, f"{source_location}上方")
        with self._lock:
            if self._spots.get(object_id, [None])[0] == source_location:
                del self._spots[object_id]
                self._save_state()
            if self._placed.pop(object_id, None):
                self._save_state()
        self._picked_from[object_id] = (source_location, list(pose))

    def _target_pose(self, obj, loc, ctx):
        if self._plevel == "areas":
            plan = self._plans.get(self._rid(ctx))
            if plan and plan["target"] == loc and plan["object"] == obj:
                return list(plan["pose"])
        return self._place_pose(obj, loc, self._rid(ctx))

    def move_to_target(self, object_id, target_location, ctx):
        self._cur_obj = object_id
        if not self._armed:
            raise ArmDriverError("NOT_ARMED", "手臂已被操作員鎖定，動作中止")
        if self._plevel != "off":
            self._need_location(target_location)
            req = getattr(ctx, "request", None) or {}
            if req.get("command") == "place":  # holding already: the place starts here
                self._report(ctx, reset=True)
            if self._plevel == "areas":
                plan = self._plans.get(self._rid(ctx))
                if not (plan and plan["target"] == target_location and plan["object"] == object_id):
                    try:
                        self.vision().require_ready([target_location])
                    except Exception as err:
                        raise ArmDriverError("PERCEPTION_NOT_READY", str(err)) from err
                    carry = self._carried(ctx, object_id) or {}
                    if self._plan_place(object_id, target_location, ctx, None, carry.get("det")) is None:
                        self._target_full_after_pick(object_id, target_location, ctx)
        pose = self._target_pose(object_id, target_location, ctx)
        self._transit(self._hover(pose, target_location, object_id), ctx, f"{target_location}上方")
        if self._plevel != "off" and self._sensor_wait(True, 0.3) is False:
            self._gripper(False, ctx)
            self._report(ctx)["verified"].append("carry_sensor_lost")
            self._safe_fail(ctx, "ITEM_LOST_IN_TRANSIT", f"搬運途中夾爪感測器顯示 {object_id} 掉了，位置不明",
                            reason="DROPPED_IN_TRANSIT", area=target_location)

    def _target_full_after_pick(self, obj, target, ctx):
        """The target turned out full while holding the item: put it back where it came from (bounded, so the arm is
        never left holding something on stage), or keep holding if that is switched off / unknown."""
        back = self._picked_from.get(obj)
        if self.cfg["perception"]["return_if_target_full"] and back:
            source, pose = back
            self._transit(self._hover(pose, source, obj), ctx, f"放回{source}上方")
            self._vertical([*pose[:2], pose[2] + self.cfg["place_release_offset_mm"], *pose[3:]], ctx, f"放回{source}")
            self._gripper(False, ctx)
            self._vertical(self._hover(pose, source, obj), ctx, f"{source}上方")
            self._picked_from.pop(obj, None)
            self._safe_fail(ctx, "WORKTOP_FULL", f"{target}區域裡沒有放得下 {obj} 的空位，已經把它放回{source}",
                            reason="AREA_FULL", area=target, returned_to=source)
        self._safe_fail(ctx, "WORKTOP_FULL", f"{target}區域裡沒有放得下 {obj} 的空位，東西還在夾爪上",
                        reason="AREA_FULL", area=target, holding=obj)

    def descend_place(self, object_id, target_location, ctx):
        pose = self._target_pose(object_id, target_location, ctx)
        self._vertical(pose, ctx, f"{target_location}放置點")

    def release(self, object_id, target_location, ctx):
        rid = self._rid(ctx)
        self._gripper(False, ctx)
        if self._plevel == "areas" and self._plans.get(rid, {}).get("target") == target_location:
            with self._lock:  # areas level: no taught spot bookkeeping, the camera finds it next time
                self._reserved.pop(rid, None)
                self._spots.pop(object_id, None)
                plan = self._plans[rid]
                if plan.get("size"):  # unseen place: remember it, so the next item goes beside it
                    self._placed[object_id] = {
                        "loc": target_location, "center_mm": plan["pose"][:2],
                        "yaw_deg": self.vision().closing_from_rz(plan["pose"][5]),
                        "length_mm": max(plan["size"]), "width_mm": min(plan["size"])}
                self._save_state()
            return
        with self._lock:
            reserved = self._reserved.pop(rid, None)
            if target_location in MULTI_SPOT_LOCATIONS and reserved:
                self._spots[object_id] = [target_location, reserved[1]]
            else:
                self._spots.pop(object_id, None)
            self._save_state()

    def verify_place(self, object_id, target_location, ctx):
        self._cur_obj = object_id
        self._picked_from.pop(object_id, None)
        if self._sensor_wait(False) is False:
            raise ArmDriverError("PLACE_VERIFICATION_FAILED", "夾爪已張開，但感測器仍顯示有夾著物品")
        if self._plevel == "off":
            return
        rep = self._report(ctx)
        if self._plevel == "verify" and self.cfg["perception"]["after_pick_only"]:
            rep["skipped"].append("placed")
            return
        rid = self._rid(ctx)
        pose = self._placed_pose(object_id, target_location, ctx)
        self._vertical(self._hover(pose, target_location, object_id), ctx, f"{target_location}上方")
        self._above = (rid, object_id)
        try:
            self.vision().require_ready([target_location])
        except Exception as err:
            rep["skipped"].append(f"placed ({err})")
            return
        look = self._look(target_location, ctx, f"放下後看{target_location}")
        carry = self._carried(ctx, object_id) or {}
        from project_a_arm_node.tm5_look import usable_signature
        from project_a_arm_node import tm5_perception as tp
        sig = tp.sig_of_det(carry["det"]) if carry.get("det") else usable_signature(self._hint(object_id, ctx))
        det = self.vision().present(self.vision().area_dets(look.detections, target_location), pose[:2], sig)
        if det is None:
            self._safe_fail(ctx, "ITEM_LOST_IN_TRANSIT",
                            f"放下後相機在{target_location}沒有看到 {object_id}，物品位置不明",
                            reason="NOT_SEEN_AT_TARGET", area=target_location)
        from project_a_arm_node.tm5_look import summary
        rep["verified"].append("placed")
        rep["detections_used"]["placed"] = summary(det)

    def _placed_pose(self, obj, loc, ctx):
        plan = self._plans.get(self._rid(ctx))
        if self._plevel == "areas" and plan and plan["target"] == loc:
            return list(plan["pose"])
        poses = self.cfg["locations"][loc]["poses"]
        entry = self._spots.get(obj)
        pose = list(poses[entry[1]] if entry and entry[0] == loc else poses[0])
        pose[2] += self._zoff(obj, loc)
        return pose

    def retreat(self, object_id, target_location, ctx):
        if self._plevel != "off" and self._above == (self._rid(ctx), object_id):
            self._above = None
            return  # already up: the arm went to the look pose after releasing
        if self._plevel == "areas":
            pose = self._placed_pose(object_id, target_location, ctx)
            self._vertical(self._hover(pose, target_location, object_id), ctx, f"{target_location}上方")
            return
        poses = self.cfg["locations"][target_location]["poses"]
        entry = self._spots.get(object_id)
        pose = list(poses[entry[1]] if entry and entry[0] == target_location else poses[0])
        pose[2] += self._zoff(object_id, target_location)
        self._vertical(self._hover(pose, target_location, object_id), ctx, f"{target_location}上方")

    def home(self, ctx):
        if getattr(ctx, "request", {}).get("command") == "home":
            self._precheck(ctx)
        self._transit(list(self.cfg["home"]), ctx, "待命點")

    def scan_workspace(self, location, known_object_ids, ctx):
        self._need_location(location)
        self._precheck(ctx)
        if self._plevel != "off":
            return self._scan_seen(location, known_object_ids, ctx)
        known = set(known_object_ids or ())
        with self._lock:
            on_desk = sorted(o for o, (loc, _i) in self._spots.items() if loc == location)
        recognized = [o for o in on_desk if not known or o in known]
        unknown = [{"label": o, "location": location, "reason": "UNREGISTERED_OBJECT"}
                   for o in on_desk if known and o not in known]
        return {
            "recognized_objects": recognized,
            "unknown_objects": unknown,
            "evidence": {"method": "spot_memory_no_camera", "camera": False, "location": location},
        }

    def _scan_seen(self, location, known_object_ids, ctx):
        """Which known items lie in the area: matched by appearance signature (store hints), the rest unknown."""
        from project_a_arm_node import tm5_perception as tp
        from project_a_arm_node.tm5_look import summary
        vis = self.vision()
        try:
            vis.require_ready([location])
        except Exception as err:
            raise ArmDriverError("PERCEPTION_NOT_READY", str(err)) from err
        self._report(ctx, reset=True)
        look = self._look(location, ctx, f"看{location}的視角")
        dets = list(vis.area_dets(look.detections, location))
        hints = (getattr(ctx, "request", None) or {}).get("hints") or {}
        known = list(known_object_ids or ())
        from project_a_arm_node.tm5_look import usable_signature
        sigs = {oid: usable_signature(h) for oid, h in hints.items() if isinstance(h, dict) and usable_signature(h)}
        rgb_max = self.cfg["perception"]["match_max_distance"]
        pairs = sorted((tp.sig_distance(d, sig, rgb_max), oid, i)
                       for oid, sig in sigs.items() for i, d in enumerate(dets))
        recognized, used = [], set()
        for dist, oid, i in pairs:
            if dist > 1.0 or oid in recognized or i in used:
                continue
            recognized.append(oid)
            used.add(i)
        # items without a signature: learned size and colour
        left = [i for i in range(len(dets)) if i not in used]
        asked = (getattr(ctx, "request", None) or {}).get("object_ids") or ()
        for oid, d in self._identify([dets[i] for i in left], location, sigs, asked).items():
            recognized.append(oid)
            used.update(i for i in left if dets[i] is d)
        # items registered from a photo (position only), then items this arm put here without knowing their look.
        # Jarvis saw the photo moments ago; the arm's memory may be old (people move things), so the photo wins,
        # in the same order as the pick itself (_find_on_desk).  2026-12-21: a USB stick near the spot where the
        # arm had once put the eraser was taken for the eraser and "not on the desk".
        with self._lock:
            mine = {o: {"xy_mm": p["center_mm"]} for o, p in self._placed.items()
                    if p["loc"] == location and o not in recognized and o not in sigs}
        for given, own in ((hints, False), (mine, True)):
            left = [i for i in range(len(dets)) if i not in used]
            rows = [dets[i] for i in left]
            if own:
                found = {}
                for o, h in mine.items():
                    best = min(rows, key=lambda d: math.dist(d["center_mm"], h["xy_mm"]), default=None)
                    if best is not None and math.dist(best["center_mm"], h["xy_mm"]) <= 40.0 \
                            and not any(best is f for f in found.values()):
                        found[o] = best
            else:
                found = self._by_hint_position(rows, location, given)
            for oid, d in found.items():
                if oid not in recognized:
                    recognized.append(oid)
                    used.update(i for i in left if dets[i] is d)
        # then the spot memory, confirmed by something seen near the spot
        with self._lock:
            remembered = [(o, idx) for o, (loc, idx) in self._spots.items()
                          if loc == location and o not in sigs and o not in recognized]
        for oid, idx in remembered:
            xy = self.cfg["locations"][location]["poses"][idx][:2]
            for i, d in enumerate(dets):
                if i not in used and math.dist(d["center_mm"], xy) <= self.cfg["perception"]["present_radius_mm"]:
                    recognized.append(oid)
                    used.add(i)
                    break
        if known:
            recognized = [o for o in recognized if o in known]
        unknown = [dict(summary(d), label="unknown_object", location=location, reason="UNREGISTERED_OBJECT")
                   for i, d in enumerate(dets) if i not in used]
        self._transit(list(self.cfg["home"]), ctx, "待命點")
        return {
            "recognized_objects": recognized,
            "unknown_objects": unknown,
            "evidence": {"method": f"camera_{self._plevel}", "camera": True, "location": location,
                         "look": look.name, "detections": len(dets)},
        }

    def look_areas(self, location, ctx, forward_photo=False):
        """`look` command: detections per area (one area or "ALL"), optional photo to the camera inbox."""
        from project_a_arm_node.tm5_look import summary
        self._precheck(ctx)
        vis = self.vision()
        areas = sorted(self.cfg["areas"]) if location in (None, "", "ALL") else [location]
        for loc in areas:
            if loc not in self.cfg["areas"]:
                raise ArmDriverError("LOCATION_NOT_TAUGHT", f"{loc} 還沒有區域（先教點位）")
        try:
            vis.require_ready(areas)
        except Exception as err:
            raise ArmDriverError("PERCEPTION_NOT_READY", str(err)) from err
        self._report(ctx, reset=True)
        result = {"areas": {}, "unassigned": [], "looks": []}
        for name in vis.look_names_for(areas):
            look = self._look(name, ctx)
            result["looks"].append({"name": name, "detections": len(look.detections), "saved": look.saved})
            seen = set()
            named = self._name_detections(look.detections, ctx)
            for loc in areas:
                if self.cfg["areas"][loc]["look"] != name:
                    continue
                dets = vis.area_dets(look.detections, loc)
                seen.update(id(d) for d in dets)
                rows = []
                for d in dets:
                    row = summary(d)
                    row["object_id"], row["match_distance"] = named.get(id(d), (None, None))
                    rows.append(row)
                result["areas"][loc] = {"occupied": bool(dets), "detections": rows}
            result["unassigned"] += [summary(d) for d in look.detections if id(d) not in seen]
            if forward_photo and self.cfg["photo"]["inbox_url"]:
                from project_a_arm_node import tm5_image
                try:
                    png = tm5_image.rgb_array_to_png(look.image)
                    result["forwarded"] = bool(tm5_image.post_png(self.cfg["photo"]["inbox_url"], png))
                except Exception as err:
                    self._log(f"[TM5] look photo POST failed: {err}")
                    result["forwarded"] = False
        self._transit(list(self.cfg["home"]), ctx, "待命點")
        return result

    def _name_detections(self, detections, ctx):
        """{id(det): (object_id, distance)} by appearance against the look command's hints {object_id: hint}."""
        from project_a_arm_node import tm5_perception as tp
        from project_a_arm_node.tm5_look import usable_signature
        hints = (getattr(ctx, "request", None) or {}).get("hints") or {}
        sigs = {oid: usable_signature(h) for oid, h in hints.items() if isinstance(h, dict) and usable_signature(h)}
        rgb_max = self.cfg["perception"]["match_max_distance"]
        pairs = sorted((tp.sig_distance(d, sig, rgb_max), oid, id(d))
                       for oid, sig in sigs.items() for d in detections)
        out, used = {}, set()
        for dist, oid, did in pairs:
            if dist <= 1.0 and did not in out and oid not in used:
                out[did] = (oid, round(dist, 2))  # normalised: <= 1 means "same item"
                used.add(oid)
        return out

    # ------------------------------------------------------------------ photo (vision bonus act)
    def take_photo(self, location, ctx):
        photo = self.cfg["photo"]
        if not photo["enabled"]:
            raise ArmDriverError("PHOTO_DISABLED", "實體手臂沒有啟用拍照（設定 photo.enabled）")
        self._precheck(ctx)
        self._transit(list(self.cfg["photo_pose"]), ctx, "拍照姿態")
        result = None
        if photo["method"] == "vision_job":
            result = self._vision_job_photo(photo, ctx)
        else:
            trig = photo["trigger"]
            ok = self.link.io(MODULES[trig["module"]], TYPE_DIGITAL_OUT, trig["pin"], float(trig["state"]))
            ctx.sleep(trig["pulse_sec"])
            self.link.io(MODULES[trig["module"]], TYPE_DIGITAL_OUT, trig["pin"], float(1 - trig["state"]))
            if not ok:
                raise ArmDriverError("CAMERA_TIMEOUT", "相機觸發輸出沒有成功")
            ctx.sleep(photo["capture_wait_sec"])
        self._transit(list(self.cfg["home"]), ctx, "待命點")
        return result

    def _vision_job_photo(self, photo, ctx):
        from project_a_arm_node import tm5_image

        latest = getattr(self.link, "latest_image", None)
        if latest is None:
            raise ArmDriverError("CAMERA_TIMEOUT", "這個連線不支援接收相機影像")
        ctx.sleep(photo["capture_wait_sec"])  # let the arm settle before the shot
        started = time.monotonic()
        ok = self.link.script(f"Vision_DoJob({photo['vision_job']})")
        self._record("photo", (photo["vision_job"], ok))
        if not ok:
            raise ArmDriverError("CAMERA_TIMEOUT", f"TMflow 拒絕執行視覺工作 {photo['vision_job']}（Listen 節點/工作名稱？）")
        frame = None
        while time.monotonic() - started < photo["image_timeout_sec"]:
            entry = latest()
            if entry is not None and entry[0] > started:
                frame = entry[1]
                break
            ctx.sleep(0.05)
        if frame is None:
            raise ArmDriverError(
                "CAMERA_TIMEOUT",
                f"{photo['image_timeout_sec']:.0f} 秒內沒收到相機影像（{photo['image_topic']}）："
                "請確認實驗室電腦上 TA 的相機節點（image_talker）有在跑、TMflow 視覺工作 "
                f"{photo['vision_job']} 指向這台電腦",
            )
        try:
            png = tm5_image.ros_image_to_png(frame)
        except ValueError as err:
            raise ArmDriverError("CAMERA_TIMEOUT", f"相機影像格式無法處理：{err}") from err
        saved = None
        if photo["save_dir"]:
            try:
                saved = tm5_image.save_png(png, photo["save_dir"])
            except OSError as err:
                self._log(f"[TM5] could not save photo: {err}")
        delivered = False
        if photo["inbox_url"]:
            try:
                delivered = tm5_image.post_png(photo["inbox_url"], png)
            except Exception as err:  # network: report, never crash the task
                self._log(f"[TM5] photo POST to {photo['inbox_url']} failed: {err}")
        return {"width": int(frame.width), "height": int(frame.height), "png_bytes": len(png),
                "delivered": bool(delivered), "saved_path": saved}

    # ------------------------------------------------------------------ control hooks
    def on_stop(self):
        if self.cfg["motion"]["pause_method"] == "tm_pause":
            self._tm_paused = True
            ok = self._event(EVENT_PAUSE)
            self._record("pause", ok)
            if ok:
                return
            self._tm_paused = False
        with self._lock:
            self._reissue = self._motion_pending
            self.stop_motion()

    def on_resume(self):
        if self._tm_paused:
            ok = self._event(EVENT_RESUME)
            self._record("resume", ok)
            self._tm_paused = False

    def on_abort(self, request_id):
        self._tm_paused = False
        self.stop_motion()
        with self._lock:
            self._reserved.pop(request_id, None)

    def on_cancel(self, request_id):
        self.on_abort(request_id)

    def on_emergency_stop(self):
        self._estop_latched = True
        self._tm_paused = False
        self.stop_motion()

    # ------------------------------------------------------------------ reporting
    def current_tcp_m(self):
        entry = self._fb()
        if entry and len(entry[1].tool_pose) >= 3:
            return [float(v) for v in entry[1].tool_pose[:3]]
        return list(self._last_tcp_m)

    def snapshot_extra(self):
        ok, why, _msg = self.feedback_status()
        entry = self._fb()
        with self._lock:
            return {
                "perception": {"level": self._plevel,
                               "ready": None if self._vision is None else not self._vision.problems()},
                "driver": "tm5",
                "tm5": {
                    "armed": self._armed,
                    "robot_ready": ok,
                    "robot_status": why,
                    "feedback_age_sec": None if entry is None else round(time.monotonic() - entry[0], 2),
                    "interface": self.interface,
                    "first_run": self.cfg["motion"]["first_run"],
                    "speeds": self.speeds,
                    "robot_ip": self.cfg["robot_ip"],
                    "config": self.cfg.get("_path"),
                    "untaught": list(self.cfg["untaught"]),
                    "desk_spots": {k: list(v) for k, v in self._spots.items()},
                    "camera": bool(self.cfg["photo"]["enabled"]),
                    "perception": {"level": self._plevel,
                                   "after_pick_only": self.cfg["perception"]["after_pick_only"],
                                   "ready": None if self._vision is None else not self._vision.problems()},
                },
            }

    def close(self):
        close = getattr(self.link, "close", None)
        if close:
            close()
