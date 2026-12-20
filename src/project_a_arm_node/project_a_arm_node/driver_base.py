"""Pluggable hardware driver abstraction and safe dry-run driver for TM5/Arm API v1."""
import threading
import time

from project_a_arm_node.protocol import (
    DEFAULT_LOCATION_COORDS_M,
    DEMO_OBJECTS,
    HOME_TCP_M,
    INJECTABLE_FAULTS,
    WORKTOP,
    validate_world_positions,
)


class ArmDriverError(RuntimeError):
    """Operational fault raised by a hardware driver during task execution."""

    def __init__(self, code, message, **details):
        self.code = code
        self.details = details
        super().__init__(message)


class ArmInterrupted(RuntimeError):
    """Internal signal raised when an active task is aborted, stopped, canceled, or timed out."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class ExecutionContext:
    """Thread-safe pause/resume, cancellation, and deadline guard passed to driver steps."""

    def __init__(self, request, deadline_mono, clock=time.monotonic):
        self.request = request
        self.deadline_mono = float(deadline_mono)
        self.clock = clock
        self._cond = threading.Condition()
        self._reason = None
        self._paused = False
        self._paused_since = None

    def pause(self):
        """Freeze execution progress until resume() or interrupt() is called."""
        with self._cond:
            if self._reason is None and not self._paused:
                self._paused = True
                self._paused_since = self.clock()
                self._cond.notify_all()
                return True
            return False

    def resume(self):
        """Resume execution and shift deadline forward by paused duration."""
        with self._cond:
            if not self._paused:
                return 0.0
            paused_dt = max(0.0, self.clock() - (self._paused_since or self.clock()))
            self.deadline_mono += paused_dt
            self._paused = False
            self._paused_since = None
            self._cond.notify_all()
            return paused_dt

    @property
    def paused(self):
        with self._cond:
            return self._paused and self._reason is None

    def interrupt(self, reason):
        with self._cond:
            if self._reason is None:
                self._reason = reason
                self._paused = False
                self._paused_since = None
                self._cond.notify_all()

    @property
    def reason(self):
        with self._cond:
            return self._reason

    def check(self):
        with self._cond:
            while self._paused and self._reason is None:
                self._cond.wait(timeout=0.1)
            if self._reason is not None:
                raise ArmInterrupted(self._reason)
            now = self.clock()
            if now >= self.deadline_mono:
                self._reason = "TIMEOUT"
                self._cond.notify_all()
                raise ArmInterrupted("TIMEOUT")

    def sleep(self, seconds):
        """Sleep `seconds` of active motion time, freezing progress while paused."""
        target = max(0.0, float(seconds))
        elapsed = 0.0
        while True:
            self.check()
            remaining = target - elapsed
            if remaining <= 0:
                self.check()
                return
            with self._cond:
                if self._paused or self._reason is not None:
                    continue
                t0 = self.clock()
                until_deadline = self.deadline_mono - t0
                if until_deadline <= 0:
                    self._reason = "TIMEOUT"
                    raise ArmInterrupted("TIMEOUT")
                wait_dt = min(0.04, remaining, until_deadline)
                self._cond.wait(timeout=wait_dt)
                t1 = self.clock()
                if not self._paused and self._reason is None:
                    elapsed += max(0.0, t1 - t0)
                elif self._paused and self._paused_since is not None:
                    elapsed += max(0.0, self._paused_since - t0)


class ArmHardwareDriver:
    """Base interface for plugging real TM5 + camera control into ArmExecutor.

    Teammates implementing physical TM5 control can either:
    1. Subclass `ArmHardwareDriver` and pass `--ros-args -p driver_class:=pkg.mod:ClassName`
       to `robot_node`, letting `ArmExecutor` handle all JSON validation, zone guards,
       `store` inventory/home_location lookup, pause/resume/abort orchestration, heartbeats,
       and event ordering; OR
    2. Write a standalone ROS 2 node subscribing/publishing `/project_a/arm/v1/*` directly
       and run `lan_gateway` alongside it on the robot PC.
    """

    is_physical = True

    def current_tcp_m(self):
        return list(HOME_TCP_M)

    def on_stop(self):
        """Called immediately when `stop` (pause) arrives. Hold motion & keep gripper state."""

    def on_resume(self):
        """Called when `resume` arrives to continue paused motion."""

    def on_abort(self, request_id):
        """Called when `abort` cancels the paused/active task prior to safe put-back/home."""
        self.on_cancel(request_id)

    def on_emergency_stop(self):
        """Called immediately when hard `emergency_stop` arrives."""

    def on_cancel(self, request_id):
        """Called immediately when `cancel` arrives."""

    def scan_workspace(self, location, known_object_ids, ctx):
        """Use camera to inspect `location` (normally `Workbrench`) for `store`.

        Must return a dict:
          {
            "recognized_objects": ["P01", ...],
            "unknown_objects": [{"label": "unknown_1", ...}],
            "evidence": {...}
          }
        """
        raise NotImplementedError

    def slot_occupied(self, location, ctx, object_id=None):
        """Look whether a storage slot has no room for `object_id`: True / False, or None when that cannot be seen.

        Optional. ArmExecutor asks only when the inventory says the slot is taken, so that a wrong record
        cannot block a task; with None the record is believed.
        """
        return None

    def verify_source(self, object_id, source_location, ctx):
        """Use camera to confirm `object_id` exists at `source_location`.

        Raise `ArmDriverError("OBJECT_NOT_FOUND", ...)` if slot is empty,
        `ArmDriverError("WRONG_OBJECT_IN_SLOT", ..., observed_object_id=...)` if mismatched,
        or `ArmDriverError("CAMERA_TIMEOUT", ...)` on camera hardware/timeout failure.
        Return evidence dict when found.
        """
        raise NotImplementedError

    def approach_source(self, object_id, source_location, evidence, ctx):
        raise NotImplementedError

    def descend_pick(self, object_id, source_location, evidence, ctx):
        raise NotImplementedError

    def grasp(self, object_id, source_location, ctx):
        raise NotImplementedError

    def verify_grasp(self, object_id, source_location, ctx):
        raise NotImplementedError

    def lift(self, object_id, source_location, ctx):
        raise NotImplementedError

    def move_to_target(self, object_id, target_location, ctx):
        raise NotImplementedError

    def descend_place(self, object_id, target_location, ctx):
        raise NotImplementedError

    def release(self, object_id, target_location, ctx):
        raise NotImplementedError

    def verify_place(self, object_id, target_location, ctx):
        raise NotImplementedError

    def retreat(self, object_id, target_location, ctx):
        raise NotImplementedError

    def home(self, ctx):
        raise NotImplementedError


class DryRunDriver(ArmHardwareDriver):
    """Hardware-free standalone driver for cross-device API, vision, & SQLite sync testing."""

    is_physical = False

    def __init__(self, logger=None, strict_world=False):
        self._lock = threading.RLock()
        self._tcp = list(HOME_TCP_M)
        self._logger = logger or (lambda msg: None)
        self.strict_world = bool(strict_world)
        self.objects = dict(DEMO_OBJECTS)
        self.unknown_worktop_objects = []
        self.config = {
            "vision_sec": 0.6,
            "motion_sec": 0.8,
            "gripper_sec": 0.4,
            "fault": "none",
            "strict_world": self.strict_world,
        }

    def current_tcp_m(self):
        with self._lock:
            return list(self._tcp)

    def snapshot_extra(self):
        with self._lock:
            return {
                "driver": "dry_run",
                "config": dict(self.config),
                "objects": dict(self.objects),
                "unknown_worktop_objects": list(self.unknown_worktop_objects),
                "locations": DEFAULT_LOCATION_COORDS_M,
            }

    def configure(self, patch):
        with self._lock:
            updated = dict(self.config)
            for key in ("vision_sec", "motion_sec", "gripper_sec"):
                if key in patch:
                    val = float(patch[key])
                    if not 0.02 <= val <= 30.0:
                        raise ValueError(f"{key} must be 0.02..30.0")
                    updated[key] = val
            if "fault" in patch:
                if patch["fault"] not in INJECTABLE_FAULTS:
                    raise ValueError(f"Unsupported fault: {patch['fault']}")
                updated["fault"] = patch["fault"]
            if "strict_world" in patch:
                if not isinstance(patch["strict_world"], bool):
                    raise ValueError("strict_world must be boolean")
                updated["strict_world"] = patch["strict_world"]
                self.strict_world = patch["strict_world"]
            if "unknown_worktop_objects" in patch:
                raw_unknown = patch["unknown_worktop_objects"]
                if not isinstance(raw_unknown, list) or len(raw_unknown) > 20:
                    raise ValueError("unknown_worktop_objects must be a list (max 20)")
                cleaned = []
                for idx, entry in enumerate(raw_unknown):
                    if isinstance(entry, str) and entry.strip():
                        cleaned.append({"label": entry.strip(), "location": WORKTOP})
                    elif isinstance(entry, dict) and entry.get("label"):
                        cleaned.append({"label": str(entry["label"]), "location": WORKTOP})
                    else:
                        raise ValueError(f"Invalid unknown_worktop_objects[{idx}]")
                self.unknown_worktop_objects = cleaned
            self.config = updated
            return {
                **self.config,
                "unknown_worktop_objects": list(self.unknown_worktop_objects),
            }

    def reset_world(self, mapping=None, unknown_worktop_objects=None):
        with self._lock:
            positions = DEMO_OBJECTS if mapping is None else mapping
            validate_world_positions(positions)
            self.objects = dict(positions)
            if unknown_worktop_objects is not None:
                self.configure({"unknown_worktop_objects": unknown_worktop_objects})
            elif mapping is None:
                self.unknown_worktop_objects = []
            return dict(self.objects)

    def sync_world_from_inventory(self, objects_rows):
        """Sync non-gripper virtual locations when idle so DryRun matches SQLite state."""
        with self._lock:
            new_map = {}
            for row in objects_rows:
                oid = row.get("object_id")
                loc = row.get("location")
                if oid and loc:
                    new_map[oid] = loc
            if new_map:
                self.objects.update(new_map)

    def consume_task_config(self):
        with self._lock:
            cfg = dict(self.config)
            self.config["fault"] = "none"
            return cfg

    def _move_smooth(self, target, duration, fault, ctx):
        with self._lock:
            origin = list(self._tcp)
        steps = max(2, int(max(0.04, duration) / 0.04))
        step_dt = duration / steps
        for i in range(1, steps + 1):
            ctx.sleep(step_dt)
            ratio = i / steps
            if ratio >= 0.35 and fault in ("singularity", "control_deviation"):
                code = "SINGULARITY" if fault == "singularity" else "CONTROL_DEVIATION"
                raise ArmDriverError(code, f"Dry-run injected {fault}")
            smooth = ratio * ratio * (3.0 - 2.0 * ratio)
            with self._lock:
                self._tcp = [a + (b - a) * smooth for a, b in zip(origin, target)]

    @staticmethod
    def _above(location):
        pos = list(DEFAULT_LOCATION_COORDS_M[location])
        pos[2] = 0.30
        return pos

    def slot_occupied(self, location, ctx, object_id=None):
        with self._lock:
            return any(loc == location for oid, loc in self.objects.items() if oid != object_id)

    def scan_workspace(self, location, known_object_ids, ctx):
        cfg = ctx.task_cfg
        self._logger(f"[DryRun] Scanning workspace {location} with camera")
        self._move_smooth(self._above(location), cfg["motion_sec"] * 0.6, cfg["fault"], ctx)
        ctx.sleep(cfg["vision_sec"])
        if cfg["fault"] == "camera_timeout":
            raise ArmDriverError("CAMERA_TIMEOUT", f"Dry-run camera timed out at {location}")
        known_set = set(known_object_ids or ())
        recognized = []
        unknowns = []
        with self._lock:
            for oid, loc in sorted(self.objects.items()):
                if loc != location:
                    continue
                if (known_set and oid in known_set) or (not known_set and not oid.startswith("UNKNOWN")):
                    recognized.append(oid)
                else:
                    unknowns.append({
                        "label": oid,
                        "location": location,
                        "reason": "UNREGISTERED_OBJECT",
                    })
            if location == WORKTOP:
                for item in self.unknown_worktop_objects:
                    unknowns.append({
                        "label": item["label"],
                        "location": location,
                        "reason": "UNREGISTERED_OBJECT",
                    })
        if cfg["fault"] == "unknown_worktop_object":
            unknowns.append({
                "label": "UNKNOWN_OBJECT_1",
                "location": location,
                "reason": "UNREGISTERED_OBJECT",
            })
        return {
            "recognized_objects": recognized,
            "unknown_objects": unknowns,
            "evidence": {
                "method": "dry_run_vision",
                "confidence": 1.0,
                "frame_id": "workbench",
                "location": location,
                "position_m": list(DEFAULT_LOCATION_COORDS_M[location]),
            },
        }

    def verify_source(self, object_id, source_location, ctx):
        cfg = ctx.task_cfg
        self._logger(f"[DryRun] Verifying {object_id} at {source_location}")
        ctx.sleep(cfg["vision_sec"])
        if cfg["fault"] == "camera_timeout":
            raise ArmDriverError("CAMERA_TIMEOUT", "Dry-run camera timed out")
        if cfg["fault"] == "wrong_object_in_slot":
            raise ArmDriverError(
                "WRONG_OBJECT_IN_SLOT",
                f"Unexpected item observed in {source_location} instead of {object_id}",
                observed_object_id="UNKNOWN_ITEM",
            )
        with self._lock:
            known_loc = self.objects.get(object_id)
            occupants = [oid for oid, loc in self.objects.items() if loc == source_location and oid != object_id]
            strict = cfg["strict_world"]
        if cfg["fault"] == "object_not_found":
            raise ArmDriverError("OBJECT_NOT_FOUND", f"{object_id} not observed at {source_location}")
        if strict and known_loc != source_location:
            if occupants:
                raise ArmDriverError(
                    "WRONG_OBJECT_IN_SLOT",
                    f"Expected {object_id} at {source_location}, but observed {occupants[0]}",
                    observed_object_id=occupants[0],
                )
            raise ArmDriverError("OBJECT_NOT_FOUND", f"{object_id} not observed at {source_location}")
        return {
            "method": "dry_run_vision",
            "confidence": 1.0,
            "frame_id": "workbench",
            "position_m": list(DEFAULT_LOCATION_COORDS_M[source_location]),
        }

    def approach_source(self, object_id, source_location, evidence, ctx):
        cfg = ctx.task_cfg
        self._logger(f"[DryRun] Approaching above {source_location}")
        self._move_smooth(self._above(source_location), cfg["motion_sec"], cfg["fault"], ctx)

    def descend_pick(self, object_id, source_location, evidence, ctx):
        cfg = ctx.task_cfg
        self._logger(f"[DryRun] Descending to pick {object_id} at {source_location}")
        self._move_smooth(
            list(DEFAULT_LOCATION_COORDS_M[source_location]),
            cfg["motion_sec"] * 0.6,
            cfg["fault"],
            ctx,
        )

    def grasp(self, object_id, source_location, ctx):
        cfg = ctx.task_cfg
        self._logger(f"[DryRun] Closing gripper on {object_id}")
        ctx.sleep(cfg["gripper_sec"])
        if cfg["fault"] != "grasp_failed":
            with self._lock:
                self.objects[object_id] = "GRIPPER"

    def verify_grasp(self, object_id, source_location, ctx):
        cfg = ctx.task_cfg
        ctx.sleep(cfg["vision_sec"] * 0.5)
        if cfg["fault"] == "grasp_failed":
            raise ArmDriverError("GRASP_FAILED", "Dry-run grasp verification failed")
        with self._lock:
            self.objects[object_id] = "GRIPPER"

    def lift(self, object_id, source_location, ctx):
        cfg = ctx.task_cfg
        self._logger(f"[DryRun] Lifting {object_id} from {source_location}")
        self._move_smooth(self._above(source_location), cfg["motion_sec"] * 0.6, cfg["fault"], ctx)

    def move_to_target(self, object_id, target_location, ctx):
        cfg = ctx.task_cfg
        self._logger(f"[DryRun] Moving {object_id} above {target_location}")
        self._move_smooth(self._above(target_location), cfg["motion_sec"], cfg["fault"], ctx)

    def descend_place(self, object_id, target_location, ctx):
        cfg = ctx.task_cfg
        self._logger(f"[DryRun] Descending to place {object_id} at {target_location}")
        self._move_smooth(
            list(DEFAULT_LOCATION_COORDS_M[target_location]),
            cfg["motion_sec"] * 0.6,
            cfg["fault"],
            ctx,
        )

    def release(self, object_id, target_location, ctx):
        cfg = ctx.task_cfg
        self._logger(f"[DryRun] Releasing {object_id} at {target_location}")
        ctx.sleep(cfg["gripper_sec"])
        with self._lock:
            self.objects[object_id] = target_location

    def verify_place(self, object_id, target_location, ctx):
        cfg = ctx.task_cfg
        ctx.sleep(cfg["vision_sec"])
        if cfg["fault"] == "place_verification_failed":
            raise ArmDriverError(
                "PLACE_VERIFICATION_FAILED",
                "Released object; destination not confirmed by camera",
            )

    def retreat(self, object_id, target_location, ctx):
        cfg = ctx.task_cfg
        self._logger(f"[DryRun] Retreating above {target_location}")
        self._move_smooth(self._above(target_location), cfg["motion_sec"] * 0.6, cfg["fault"], ctx)

    def home(self, ctx):
        cfg = ctx.task_cfg
        self._logger("[DryRun] Moving to HOME standby pose")
        self._move_smooth(list(HOME_TCP_M), cfg["motion_sec"] * 1.2, cfg["fault"], ctx)

    def on_stop(self):
        self._logger("[DryRun] STOP (pause) triggered; holding pose and gripper")

    def on_resume(self):
        self._logger("[DryRun] RESUME triggered; continuing paused task")

    def on_abort(self, request_id):
        self._logger(f"[DryRun] ABORT triggered for {request_id}; preparing safe return")

    def on_emergency_stop(self):
        self._logger("[DryRun] EMERGENCY STOP triggered")

    def on_cancel(self, request_id):
        self._logger(f"[DryRun] CANCEL triggered for {request_id}")
