"""Deterministic, non-hardware arm protocol/state machine. Caller serializes access."""
import copy
import json
import math
import time
import uuid
from collections import OrderedDict, deque

from project_a_arm_node.protocol import (
    DEFAULT_ACTION_TIMEOUT_SEC,
    DEFAULT_INVENTORY,
    DEFAULT_LOCATION_COORDS_M,
    IMMEDIATE_STOP_CONTROLS,
    INJECTABLE_FAULTS,
    ProtocolError,
    STORAGE_SLOTS,
    WORKTOP,
    validate_message,
    validate_world_positions,
)
from project_a_llm.workbench_layout import DEMO_OBJECTS

PREFIX = "/project_a/arm/v1"
LOCATIONS = DEFAULT_LOCATION_COORDS_M
DEMO_WORLD = {oid: slot for oid, _, _, slot in DEMO_OBJECTS}
HOME = [0.0, 0.28, 0.42]
FAULTS = INJECTABLE_FAULTS
# GRASP_FAILED: like the real arm (camera-checked, arm_safe), the twin stays IDLE so 「再試一次」 works.
NON_FAULT_CODES = frozenset({"OBJECT_NOT_FOUND", "WRONG_OBJECT_IN_SLOT", "GRASP_FAILED"})
# Camera-level outcomes reported with arm_safe (the real arm went home first): IDLE as well.
SAFE_CODES = NON_FAULT_CODES | {"ITEM_LOST_IN_TRANSIT", "WORKTOP_FULL", "GRASP_REFUSED", "CAMERA_TIMEOUT",
                                "PERCEPTION_NOT_READY"}
# Same three camera levels as the real arm (tm5_driver / docs/ARM_BRINGUP.md 11.5) and the same failures,
# injected with configure({"vision_fault": ...}) for the next task.
PERCEPTION_LEVELS = ("off", "verify", "areas")
VISION_FAULTS = ("none", "item_missing", "grasp_missed", "grasp_missed_once", "lost_in_transit", "area_full",
                 "grasp_refused", "bad_photo")
VIEW_AREAS = tuple(LOCATIONS)


def finite(value, low, high, name):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not low <= value <= high
    ):
        raise ProtocolError("INVALID_REQUEST", f"{name} must be {low}..{high}")
    return float(value)


def validate(data, control=False):
    # The twin accepts the additive "photo" and "look" commands; "hints" only name items for look.
    return validate_message(data, control=control, allow_photo=True, allow_look=True)


# Taught photo pose above the desk (eye-in-hand camera looking down at Workbrench).
PHOTO_POSE = [LOCATIONS[WORKTOP][0], LOCATIONS[WORKTOP][1], 0.48]


class ArmSimulator:
    def __init__(self, publish=None, clock=time.monotonic, wall=time.time, camera=None):
        self.clock, self.wall = clock, wall
        self.publish = publish or (lambda event: None)
        # camera(request) -> dict, or a Future-like object with done()/result() (delivery in progress).
        self.camera = camera or (lambda request: dict(delivered=False, reason="no simulated camera image"))
        self.photo_job = None
        self.photo_started = None
        self.boot_id = str(uuid.uuid4())
        self.seq = 0
        self.events = deque(maxlen=300)
        self.requests = OrderedDict()
        self.mode, self.phase = "IDLE", "IDLE"
        self.active = None
        self.paused_at = None
        self.aborting = False
        self.abort_return_to = None
        self.abort_return_obj = None
        self.store_state = None
        self.held_object = None
        self.tcp = HOME.copy()
        self.gripper = "OPEN"
        self.error = None
        self.plan = []
        self.step_index = 0
        self.config = dict(vision_sec=1.5, motion_sec=1.8, gripper_sec=0.7, fault="none", perception="off",
                           vision_fault="none")
        self.report = None
        self.look_result = None
        self.objects = DEMO_WORLD.copy()
        self.unknown_worktop_objects = []
        self.catalog = {
            oid: {
                "object_id": oid,
                "name": name,
                "owner": owner,
                "home_location": slot,
            }
            for oid, name, owner, slot in DEFAULT_INVENTORY
        }
        self.world_source = "demo"
        self.world_used = False
        self.last_request = None

    def update_catalog(self, objects_rows):
        """Sync dynamic `home_location` metadata from `/project_a/workbench/state`."""
        for row in objects_rows or ():
            if not isinstance(row, dict):
                continue
            oid = row.get("object_id")
            if oid:
                self.catalog[oid] = {
                    "object_id": oid,
                    "name": row.get("name", oid),
                    "owner": row.get("owner", ""),
                    "home_location": row.get("home_location"),
                }

    def adopt_objects(self, objects_rows):
        """Add database objects the world has never seen (e.g. items registered from a desk photo).

        Known objects are never moved here, so a snapshot cannot teleport anything; reset_world
        forgets adopted objects again.
        """
        added = []
        for row in objects_rows or ():
            if not isinstance(row, dict):
                continue
            oid, location = row.get("object_id"), row.get("location")
            if (not isinstance(oid, str) or not oid.strip() or len(oid) > 128 or oid in self.objects
                    or location not in LOCATIONS
                    or (location in STORAGE_SLOTS and self._slot_occupant(location) is not None)):
                continue
            self.objects[oid] = location
            added.append(oid)
        return added

    def _slot_occupant(self, slot, exclude_obj=None):
        if slot not in STORAGE_SLOTS:
            return None
        for oid, loc in self.objects.items():
            if oid != exclude_obj and loc == slot:
                return oid
        return None

    def _choose_safe_return_location(self, obj_id, source_location=None):
        home_loc = (self.catalog.get(obj_id) or {}).get("home_location")
        if home_loc in STORAGE_SLOTS and self._slot_occupant(home_loc, exclude_obj=obj_id) is None:
            return home_loc
        if source_location in STORAGE_SLOTS and self._slot_occupant(source_location, exclude_obj=obj_id) is None:
            return source_location
        return WORKTOP

    def event(self, kind, request_id, **fields):
        self.seq += 1
        value = dict(
            schema_version="1.0",
            boot_id=self.boot_id,
            seq=self.seq,
            timestamp=self.wall(),
            simulated=True,
            request_id=request_id,
            event=kind,
            state=self.mode,
            phase=self.phase,
            **fields,
        )
        self.events.append(value)
        if request_id in self.requests:
            self.requests[request_id]["last_event"] = value
        self.publish(copy.deepcopy(value))
        return value

    def reject(self, request_id, code, message):
        return self.event("rejected", request_id, error=dict(code=code, message=message), terminal=True)

    def submit(self, raw, control=False):
        rid = raw.get("request_id", "") if isinstance(raw, dict) else ""
        if not isinstance(rid, str):
            rid = ""
        original = self.requests.get(rid, {}).get("last_event")
        try:
            data = validate(raw, control)
            fingerprint = json.dumps([control, data], sort_keys=True, ensure_ascii=False)
            if rid in self.requests:
                record = self.requests[rid]
                if record["fingerprint"] != fingerprint:
                    previous = record.get("last_event")
                    answer = self.reject(rid, "ID_CONFLICT", "ID already used with different content")
                    record["last_event"] = previous
                    return answer
                replay = copy.deepcopy(record["last_event"])
                replay["replayed"] = True
                self.publish(replay)
                return replay
            if data["command"] not in IMMEDIATE_STOP_CONTROLS and not -2 <= self.wall() - data["sent_at"] <= 10:
                raise ProtocolError("STALE_REQUEST", "sent_at outside -2..10 second window")
            if len(self.requests) >= 1024:
                victim = next(
                    (key for key in self.requests if not self.active or key != self.active["request_id"]),
                    None,
                )
                if victim:
                    del self.requests[victim]
            self.requests[rid] = dict(fingerprint=fingerprint)
            if control:
                return self.control(data)
            return self.start(data)
        except ProtocolError as error:
            answer = self.reject(rid, error.code, str(error))
            if original is not None:
                self.requests[rid]["last_event"] = original
            return answer

    @staticmethod
    def _above(location):
        p = LOCATIONS[location].copy()
        p[2] = 0.30
        return p

    def _append_pick_steps(self, obj, source, v, m, g):
        ctx = {"object_id": obj, "source_location": source}
        self.plan.extend([
            ("VERIFYING_SOURCE", v, None, ctx),
            ("APPROACHING_SOURCE", m, self._above(source), ctx),
            ("DESCENDING_PICK", m * 0.6, LOCATIONS[source], ctx),
            ("GRASPING", g, None, ctx),
            ("VERIFYING_GRASP", v * 0.5, None, ctx),
            ("LIFTING", m * 0.6, self._above(source), ctx),
        ])

    def _append_place_steps(self, obj, target, v, m, g):
        ctx = {"object_id": obj, "target_location": target}
        self.plan.extend([
            ("MOVING_TO_TARGET", m, self._above(target), ctx),
            ("DESCENDING_PLACE", m * 0.6, LOCATIONS[target], ctx),
            ("RELEASING", g, None, ctx),
            ("VERIFYING_PLACE", v, None, ctx),
            ("RETREATING", m * 0.6, self._above(target), ctx),
        ])

    def control(self, data):
        rid, cmd = data["request_id"], data["command"]
        if cmd == "stop":
            if self.mode in ("ESTOP", "FAULT"):
                raise ProtocolError("INVALID_STATE", f"Arm is {self.mode}")
            if self.aborting:
                raise ProtocolError("INVALID_STATE", "Abort return already in progress")
            if self.mode != "PAUSED":
                self.paused_at = self.clock()
                self.mode = "PAUSED"
                if not self.active:
                    self.phase = "PAUSED"
            return self.event(
                "control_completed",
                rid,
                command=cmd,
                paused_request_id=self.active["request_id"] if self.active else None,
                terminal=True,
                held_object=self.held_object,
            )

        if cmd == "resume":
            if self.mode != "PAUSED":
                raise ProtocolError("INVALID_STATE", "Arm is not PAUSED")
            paused_dt = max(0.0, self.clock() - (self.paused_at if self.paused_at is not None else self.clock()))
            self.paused_at = None
            self.error = None
            resumed_id = None
            if self.active:
                self.started_at += paused_dt
                self.step_started += paused_dt
                self.mode = "BUSY"
                resumed_id = self.active["request_id"]
                self.event(
                    "phase_changed",
                    resumed_id,
                    resumed=True,
                    terminal=False,
                    progress=round(self.step_index / max(1, len(self.plan)), 3),
                )
            else:
                self.mode, self.phase = "IDLE", "IDLE"
            return self.event(
                "control_completed",
                rid,
                command=cmd,
                resumed_request_id=resumed_id,
                terminal=True,
                held_object=self.held_object,
            )

        if cmd == "abort":
            if self.mode in ("ESTOP", "FAULT"):
                raise ProtocolError("INVALID_STATE", f"Cannot abort while {self.mode}")
            if self.aborting:
                raise ProtocolError("BUSY", "Abort return already in progress")
            if self.active or self.held_object:
                target_id = self.active["request_id"] if self.active else None
                if not self.active:
                    self.active = dict(
                        schema_version="1.0",
                        request_id=f"{rid}-return",
                        command="abort_return",
                        object_id=self.held_object,
                        sent_at=self.wall(),
                        timeout_sec=60,
                    )
                    self.event("accepted", self.active["request_id"], command="abort_return", request=dict(self.active), terminal=False)
                self.paused_at = None
                self.aborting = True
                self.error = None
                self.mode = "BUSY"
                self.started_at = self.clock()
                self.task_config = dict(self.config, fault="none")
                v, m, g = (self.task_config[k] for k in ("vision_sec", "motion_sec", "gripper_sec"))
                self.plan = []
                self.abort_return_obj = self.held_object
                if self.held_object:
                    ret_loc = self._choose_safe_return_location(
                        self.held_object, self.active.get("source_location")
                    )
                    self.abort_return_to = ret_loc
                    self._append_place_steps(self.held_object, ret_loc, v, m, g)
                else:
                    self.abort_return_to = None
                self.plan.append(("HOMING", m * 1.2, HOME, {}))
                self.step_index = 0
                ack = self.event(
                    "control_completed",
                    rid,
                    command=cmd,
                    target_request_id=target_id,
                    terminal=True,
                    held_object=self.held_object,
                )
                self.begin_step()
                return ack
            if self.mode == "PAUSED":
                self.paused_at = None
                self.mode, self.phase, self.error = "IDLE", "IDLE", None
                return self.event("control_completed", rid, command=cmd, terminal=True, held_object=None)
            raise ProtocolError("INVALID_STATE", "No active or paused task to abort")

        if cmd == "emergency_stop":
            self.mode = "ESTOP"
            self.paused_at = None
            self.aborting = False
            self.error = dict(code="EMERGENCY_STOP", message="Software stop latched")
            if self.active:
                self.finish("STOPPED", self.error)
            self.phase = "ESTOP"
        elif cmd == "reset_stop":
            if self.mode not in ("ESTOP", "PAUSED"):
                raise ProtocolError("INVALID_STATE", "Arm is not stopped or paused")
            if self.mode == "PAUSED" and self.active:
                self.finish("STOPPED", dict(code="STOP_RESET", message="Paused task cleared"))
            self.paused_at = None
            self.aborting = False
            self.mode, self.phase, self.error = "IDLE", "IDLE", None
        elif cmd == "reset_fault":
            if self.mode != "FAULT":
                raise ProtocolError("INVALID_STATE", "Arm is not faulted")
            self.paused_at = None
            self.aborting = False
            self.mode, self.phase, self.error = "IDLE", "IDLE", None
        elif cmd == "cancel":
            if not self.active or data["target_request_id"] != self.active["request_id"]:
                raise ProtocolError("NOT_ACTIVE", "Target is not the active request")
            self.paused_at = None
            self.aborting = False
            self.mode = "IDLE"
            self.finish("CANCELED", dict(code="CANCELED", message="Canceled by operator"))
            self.phase = "IDLE"
        return self.event("control_completed", rid, command=cmd, terminal=True, held_object=self.held_object)

    def start(self, data):
        if self.mode != "IDLE":
            code = (
                "BUSY"
                if self.mode == "BUSY"
                else "PAUSED"
                if self.mode == "PAUSED"
                else "STOP_LATCHED"
                if self.mode == "ESTOP"
                else "FAULT_LATCHED"
            )
            raise ProtocolError(code, "Arm is not ready")
        cmd, obj = data["command"], data.get("object_id")
        for key in ("source_location", "target_location"):
            if key in data and data[key] not in LOCATIONS:
                raise ProtocolError("UNKNOWN_LOCATION", data[key])
        if cmd in ("pick", "handover", "store", "home", "photo", "look") and self.held_object:
            raise ProtocolError("GRIPPER_OCCUPIED", "Place held object before this command")
        if cmd == "place" and self.held_object != obj:
            raise ProtocolError("NOT_HOLDING_OBJECT", "Requested object is not held")
        if cmd == "handover" and data["source_location"] == data["target_location"]:
            raise ProtocolError("INVALID_REQUEST", "Source and target must differ")

        self.active = data
        self.world_used = True
        self.paused_at = None
        self.aborting = False
        self.abort_return_to = None
        self.abort_return_obj = None
        self.store_state = None
        self.error = None
        self.mode = "BUSY"
        self.started_at = self.clock()
        self.task_config = self.config.copy()
        self.config["fault"] = "none"
        self.config["vision_fault"] = "none"
        level = self.task_config["perception"]
        self.report = {"level": level, "looks": 0, "verified": [],
                       "skipped": ["camera_off"] if level == "off" else [], "detections_used": {}}
        self.look_result = None
        self.plan = []
        v, m, g = (self.task_config[key] for key in ("vision_sec", "motion_sec", "gripper_sec"))

        if cmd in ("pick", "handover"):
            self._append_pick_steps(obj, data["source_location"], v, m, g)
        if cmd in ("place", "handover"):
            self._append_place_steps(obj, data["target_location"], v, m, g)
        if cmd == "store":
            area = data.get("source_location") or WORKTOP
            self.store_state = {
                "location": area,
                "is_empty": True,
                "recognized_objects": [],
                "stored_objects": [],
                "skipped_objects": [],
                "unknown_objects": [],
            }
            self.plan.append(("SCANNING_WORKTOP", v + m * 0.4, self._above(area), {}))
        if cmd == "home":
            self.plan.append(("HOMING", m * 1.5, HOME, {}))
        if cmd == "look":
            self.plan.extend([
                ("LOOKING", m + v, PHOTO_POSE, {}),
                ("RETURNING_HOME", m, HOME, {}),
            ])
        if cmd == "photo":
            self.photo_job = None
            self.plan.extend([
                ("MOVING_TO_PHOTO_POSE", m, PHOTO_POSE, {}),
                ("CAPTURING", max(0.3, v * 0.5), None, {}),
                ("RETURNING_HOME", m, HOME, {}),
            ])

        self.step_index = 0
        accepted = self.event("accepted", data["request_id"], command=cmd, request=dict(data), terminal=False)
        self.begin_step()
        return accepted

    def begin_step(self):
        self.phase = self.plan[self.step_index][0]
        self.step_started = self.clock()
        self.step_origin = self.tcp.copy()
        self.event(
            "phase_changed",
            self.active["request_id"],
            terminal=False,
            progress=round(self.step_index / max(1, len(self.plan)), 3),
        )

    def _seen(self, what):
        """A camera check at level verify/areas (counted like the real arm's looks)."""
        self.report["looks"] += 1
        self.report["verified"].append(what)

    def _vfail(self, code, message, reason, obj=None, **details):
        """Perception outcome: the real arm returns home first, so the twin does too (IDLE afterwards)."""
        self.tcp = HOME.copy()
        self.fail(code, message, reason=reason, arm_safe=True, object_id=obj, perception=copy.deepcopy(self.report),
                  **details)

    def _slot_blocked(self, obj, dst, held=False):
        """Never two items in one slot: the twin sees who lies there and reports the target as full."""
        occupant = self._slot_occupant(dst, exclude_obj=obj)
        if occupant is None:
            return False
        self._vfail("WORKTOP_FULL", f"{dst}裡已經有 {occupant}，放不下 {obj}（模擬）", "AREA_FULL", obj, area=dst,
                    occupied_by=occupant, **({"holding": obj} if held else {}))
        return True

    def _look_areas(self, data):
        hints = data.get("hints") if isinstance(data.get("hints"), dict) else {}
        where = data.get("location", "ALL")
        areas = {}
        for loc in (VIEW_AREAS if where in (None, "ALL") else (where,)):
            rows = []
            for oid, place in sorted(self.objects.items()):
                if place != loc:
                    continue
                xyz = LOCATIONS[loc]
                rows.append({"center_mm": [round(xyz[0] * 1000, 1), round(xyz[1] * 1000, 1)], "yaw_deg": 90.0,
                             "length_mm": 40.0, "width_mm": 16.0, "signature": None, "signature_version": "twin",
                             "confidence": 1.0, "object_id": oid if oid in hints else None,
                             "match_distance": 0.0 if oid in hints else None})
            if loc == WORKTOP:
                rows += [{"center_mm": None, "object_id": None, "label": u.get("label"), "confidence": 1.0}
                         for u in self.unknown_worktop_objects]
            areas[loc] = {"occupied": bool(rows), "detections": rows}
        return {"areas": areas, "unassigned": [], "looks": [{"name": "twin", "detections": sum(
            len(a["detections"]) for a in areas.values()), "saved": None}]}

    def fail(self, code, message, **details):
        err = dict(code=code, message=message, **details)
        self.error = err
        if code in ("ITEM_LOST_IN_TRANSIT",):
            obj = details.get("object_id")
            if obj:
                self.objects[obj] = "UNKNOWN"
            self.held_object = None
            self.gripper = "OPEN"
        if (code in NON_FAULT_CODES and self.held_object is None) or (code in SAFE_CODES and details.get("arm_safe")):
            obj = self.active.get("object_id") if self.active else None
            if code == "OBJECT_NOT_FOUND" and obj and self.objects.get(obj) == self.active.get("source_location"):
                self.objects[obj] = "UNKNOWN"
            self.mode = "IDLE"
            self.finish("FAILED", err)
            self.phase = "IDLE"
        else:
            self.mode = "FAULT"
            self.finish("FAILED", err)
            self.phase = "FAULT"

    def tick(self):
        if not self.active or self.mode == "PAUSED":
            return
        default_timeout = DEFAULT_ACTION_TIMEOUT_SEC
        if self.clock() - self.started_at >= self.active.get("timeout_sec", default_timeout):
            self.fail("TIMEOUT", "Execution deadline exceeded")
            return
        phase, duration, target, step_ctx = self.plan[self.step_index]
        t = min(1.0, (self.clock() - self.step_started) / max(0.001, duration))
        fault = self.task_config["fault"]
        if target and t >= 0.35 and fault in ("singularity", "control_deviation"):
            self.fail(
                "SINGULARITY" if fault == "singularity" else "CONTROL_DEVIATION",
                "Injected motion fault; trajectory frozen",
            )
            return
        if target:
            smooth = t * t * (3 - 2 * t)
            self.tcp = [a + (b - a) * smooth for a, b in zip(self.step_origin, target)]
        if t < 1:
            return

        data = self.active
        rid = data["request_id"]
        obj = step_ctx.get("object_id") or data.get("object_id")
        source = step_ctx.get("source_location") or data.get("source_location")
        dst = step_ctx.get("target_location") or data.get("target_location")

        level = self.task_config.get("perception", "off")
        vfault = self.task_config.get("vision_fault", "none") if level != "off" else "none"
        if phase == "LOOKING":
            if level == "off":
                self.report["skipped"] = ["camera_off"]
            self.report["looks"] += 1
            self.look_result = self._look_areas(data)
            if data.get("forward_photo"):
                try:
                    info = self.camera(dict(data, command="photo"))
                    self.look_result["forwarded"] = bool(info.get("delivered")) if isinstance(info, dict) else True
                except Exception:  # a broken hook must not wedge the state machine
                    self.look_result["forwarded"] = False
            self.event("look_result", rid, location=data.get("location", "ALL"), look=copy.deepcopy(self.look_result),
                       terminal=False)

        if phase == "CAPTURING":
            if fault == "camera_timeout":
                self.fail("CAMERA_TIMEOUT", "Simulated camera timed out at the photo pose")
                return
            if self.photo_job is None:
                self.photo_started = self.clock()
                try:
                    self.photo_job = self.camera(dict(data))
                except Exception as error:  # a broken hook must not wedge the state machine
                    self.photo_job = dict(delivered=False, reason=str(error))
            job = self.photo_job
            if hasattr(job, "done"):
                if not job.done() and self.clock() - self.photo_started < 5.0:
                    return  # delivery to the chat node still in progress
                try:
                    info = job.result() if job.done() else dict(delivered=False, reason="image delivery timed out")
                except Exception as error:
                    info = dict(delivered=False, reason=str(error))
            else:
                info = job if isinstance(job, dict) else {}
            self.photo_job = None
            self.event(
                "photo_captured",
                rid,
                location=WORKTOP,
                delivered=bool(info.get("delivered")),
                image_bytes=info.get("size"),
                reason=info.get("reason"),
                evidence=dict(method="simulated_camera", frame_id="workbench", position_m=PHOTO_POSE),
                terminal=False,
            )

        if phase == "SCANNING_WORKTOP":
            area = data.get("source_location") or WORKTOP
            if fault == "camera_timeout":
                self.fail("CAMERA_TIMEOUT", "Simulated camera timed out scanning " + area)
                return
            known_set = set(self.catalog.keys())
            recognized = []
            unknowns = [dict(x) for x in self.unknown_worktop_objects] if area == WORKTOP else []
            for oid, loc in sorted(self.objects.items()):
                if loc != area:
                    continue
                if oid in known_set and not oid.startswith("UNKNOWN"):
                    recognized.append(oid)
                else:
                    unknowns.append({"label": oid, "location": area, "reason": "UNREGISTERED_OBJECT"})
            if fault == "unknown_worktop_object":
                unknowns.append({"label": "UNKNOWN_OBJECT_1", "location": area, "reason": "UNREGISTERED_OBJECT"})
            is_empty = not recognized and not unknowns
            self.store_state["is_empty"] = is_empty
            self.store_state["recognized_objects"] = list(recognized)
            self.store_state["unknown_objects"] = copy.deepcopy(unknowns)
            self.event(
                "workspace_scanned",
                rid,
                location=area,
                is_empty=is_empty,
                recognized_objects=list(recognized),
                unknown_objects=copy.deepcopy(unknowns),
                evidence=dict(method="simulated_camera", confidence=1.0, frame_id="workbench", location=area),
                terminal=False,
            )
            requested_ids = data.get("object_ids")
            if requested_ids:
                candidates = []
                for req_oid in requested_ids:
                    if req_oid in recognized:
                        candidates.append(req_oid)
                    else:
                        self.store_state["skipped_objects"].append(
                            {"object_id": req_oid, "reason": "NOT_ON_WORKTOP", "area": area}
                        )
            else:
                candidates = list(recognized)

            v, m, g = (self.task_config[k] for k in ("vision_sec", "motion_sec", "gripper_sec"))
            planned_targets = set()
            any_planned = False
            for cand in candidates:
                home_loc = (self.catalog.get(cand) or {}).get("home_location")
                if not home_loc or home_loc not in STORAGE_SLOTS:
                    self.store_state["skipped_objects"].append(
                        {"object_id": cand, "home_location": home_loc, "reason": "NO_HOME_LOCATION"}
                    )
                    continue
                occ = self._slot_occupant(home_loc, exclude_obj=cand)
                if occ is not None or home_loc in planned_targets:
                    self.store_state["skipped_objects"].append(
                        {"object_id": cand, "home_location": home_loc, "reason": "HOME_OCCUPIED", "occupied_by": occ}
                    )
                    continue
                planned_targets.add(home_loc)
                self._append_pick_steps(cand, area, v, m, g)
                self._append_place_steps(cand, home_loc, v, m, g)
                any_planned = True
            if any_planned:
                self.plan.append(("HOMING", m * 1.2, HOME, {}))

        elif phase == "VERIFYING_SOURCE":
            if level != "off":
                if vfault == "bad_photo":
                    self._vfail("CAMERA_TIMEOUT", "相機照片無法判讀（模擬）", "BAD_PHOTO", obj)
                    return
                if vfault == "item_missing" or (self.objects.get(obj) != source and fault != "wrong_object_in_slot"
                                                and not [o for o, loc in self.objects.items() if loc == source]):
                    if self.objects.get(obj) == source:
                        self.objects[obj] = "UNKNOWN"
                    self._vfail("OBJECT_NOT_FOUND", f"相機在{source}沒有看到 {obj}，沒有去夾（模擬）",
                                "ITEM_NOT_IN_AREA", obj, area=source)
                    return
                if vfault == "grasp_refused" and level == "areas":
                    self._vfail("GRASP_REFUSED", "旁邊的東西離太近，夾爪張開會碰到，不夾（模擬）", "GEOMETRY", obj,
                                area=source)
                    return
                if vfault == "area_full" and data.get("command") == "handover":
                    self._vfail("WORKTOP_FULL", f"{dst}區域裡沒有放得下 {obj} 的空位，沒有去夾（模擬）", "AREA_FULL",
                                obj, area=dst)
                    return
            if fault == "camera_timeout":
                self.fail("CAMERA_TIMEOUT", "Simulated camera timed out")
                return
            if fault == "wrong_object_in_slot":
                self.fail("WRONG_OBJECT_IN_SLOT", f"Unexpected item in {source}", observed_object_id="UNKNOWN_ITEM",
                          arm_safe=True)
                return
            if fault == "object_not_found" or self.objects.get(obj) != source:
                occupants = [o for o, loc in self.objects.items() if loc == source and o != obj]
                if fault != "object_not_found" and occupants:
                    self.fail(
                        "WRONG_OBJECT_IN_SLOT",
                        f"Expected {obj} at {source}, observed {occupants[0]}",
                        observed_object_id=occupants[0],
                        arm_safe=True,
                    )
                else:
                    self.fail("OBJECT_NOT_FOUND", "Object not observed at requested source", arm_safe=True)
                return
            if data["command"] == "handover" and self._slot_blocked(obj, data["target_location"]):
                return
            if level != "off":
                self._seen("source_present")
            self.event(
                "object_found",
                rid,
                object_id=obj,
                location=source,
                evidence=dict(
                    method="simulated_camera",
                    confidence=1.0,
                    frame_id="workbench",
                    position_m=LOCATIONS[source],
                ),
                terminal=False,
            )
        elif phase == "GRASPING":
            self.gripper = "CLOSED"
            if fault != "grasp_failed":
                self.held_object = obj
                self.objects[obj] = "GRIPPER"
        elif phase == "VERIFYING_GRASP":
            if vfault == "grasp_missed_once":
                self.report["looks"] += 1
                self.report["retries"] = 1
            if vfault == "grasp_missed":
                self.report["looks"] += 2
                self.held_object = None
                self.gripper = "OPEN"
                self.objects[obj] = source
                self._vfail("GRASP_FAILED", f"夾取後相機看到 {obj} 還在原位：沒有夾起來（已重試 1 次）（模擬）",
                            "GRASP_MISSED", obj, area=source, attempts=2)
                return
            if fault == "grasp_failed":
                self.gripper = "OPEN"
                self.fail("GRASP_FAILED", "Simulated grasp sensor reports empty")
                return
            self.held_object = obj
            self.objects[obj] = "GRIPPER"
            if level != "off":
                self._seen("grasp")
        elif phase == "LIFTING":
            self.event(
                "pick_completed",
                rid,
                object_id=obj,
                source_location=source,
                held_object=obj,
                terminal=False,
            )
        elif phase == "MOVING_TO_TARGET" and data["command"] == "place" and self._slot_blocked(obj, dst, held=True):
            return
        elif phase == "RELEASING":
            self.objects[obj] = dst
            self.held_object = None
            self.gripper = "OPEN"
        elif phase == "VERIFYING_PLACE":
            if vfault == "lost_in_transit":
                self.report["looks"] += 1
                self._vfail("ITEM_LOST_IN_TRANSIT", f"放下後相機在{dst}沒有看到 {obj}，物品位置不明（模擬）",
                            "NOT_SEEN_AT_TARGET", obj, area=dst)
                return
            if level != "off":
                self._seen("placed")
            if fault == "place_verification_failed":
                self.fail("PLACE_VERIFICATION_FAILED", "Released object; destination not confirmed by camera")
                return
            self.event(
                "place_completed",
                rid,
                object_id=obj,
                target_location=dst,
                verified=True,
                abort_return=bool(self.aborting),
                terminal=False,
            )
            if self.store_state is not None and not self.aborting:
                self.store_state["stored_objects"].append(
                    {"object_id": obj, "source_location": self.store_state["location"], "target_location": dst}
                )

        self.step_index += 1
        if self.step_index >= len(self.plan):
            was_aborting = self.aborting
            self.aborting = False
            self.mode = "IDLE"
            if was_aborting:
                self.finish(
                    "ABORTED",
                    dict(code="ABORTED", message="Task aborted; safely returned to standby"),
                )
            else:
                self.finish("SUCCEEDED")
            self.phase = "IDLE"
        else:
            self.begin_step()

    def finish(self, outcome, error=None):
        data = self.active
        obj = data.get("object_id") or self.abort_return_obj or (error or {}).get("object_id")
        extra = {}
        if self.report is not None:
            extra["perception"] = copy.deepcopy(self.report)
        if self.look_result is not None and data.get("command") == "look":
            extra["look"] = copy.deepcopy(self.look_result)
        if self.store_state is not None:
            extra["store_result"] = copy.deepcopy(self.store_state)
        if self.abort_return_to is not None:
            extra["returned_to"] = self.abort_return_to
        self.event(
            "task_completed",
            data["request_id"],
            outcome=outcome,
            terminal=True,
            command=data["command"],
            object_id=obj,
            object_location=self.objects.get(obj) if obj else None,
            held_object=self.held_object,
            error=error,
            physical_completion=False,
            **extra,
        )
        self.last_request = dict(
            request_id=data["request_id"],
            command=data["command"],
            outcome=outcome,
            error=error,
            **extra,
        )
        self.active = None
        self.plan = []
        self.store_state = None
        self.abort_return_to = None
        self.abort_return_obj = None

    def configure(self, data):
        if self.active:
            raise ProtocolError("BUSY", "Change delays only while idle")
        allowed_keys = set(self.config) | {"unknown_worktop_objects"}
        if "perception" in data and data["perception"] not in PERCEPTION_LEVELS:
            raise ProtocolError("INVALID_REQUEST", "perception must be off, verify or areas")
        if "vision_fault" in data and data["vision_fault"] not in VISION_FAULTS:
            raise ProtocolError("INVALID_REQUEST", f"vision_fault must be one of {VISION_FAULTS}")
        if not isinstance(data, dict) or set(data) - allowed_keys:
            raise ProtocolError("INVALID_REQUEST", "Unknown simulation configuration")
        values = self.config.copy()
        for key in ("vision_sec", "motion_sec", "gripper_sec"):
            if key in data:
                values[key] = finite(data[key], 0.1, 10, key)
        for key in ("perception", "vision_fault"):
            if key in data:
                values[key] = data[key]
        if "fault" in data:
            if data["fault"] not in FAULTS:
                raise ProtocolError("INVALID_REQUEST", "Unknown injected fault")
            values["fault"] = data["fault"]
        if "unknown_worktop_objects" in data:
            raw_u = data["unknown_worktop_objects"]
            if not isinstance(raw_u, list) or len(raw_u) > 20:
                raise ProtocolError("INVALID_REQUEST", "unknown_worktop_objects must be a list")
            self.unknown_worktop_objects = [
                {"label": str(item["label"] if isinstance(item, dict) else item), "location": WORKTOP}
                for item in raw_u
                if (isinstance(item, dict) and item.get("label")) or (isinstance(item, str) and item.strip())
            ]
        self.config = values
        return copy.deepcopy(values)

    def reset_world(self, objects=None):
        if self.active or self.mode != "IDLE" or self.held_object:
            raise ProtocolError("INVALID_STATE", "Reset requires idle, unlatched arm and empty gripper")
        values = objects if objects is not None else DEMO_WORLD
        try:
            validate_world_positions(values)
        except ValueError as error:
            raise ProtocolError("INVALID_REQUEST", str(error)) from error
        self.objects = dict(values)
        if objects is None:
            self.unknown_worktop_objects = []
        self.world_source = "snapshot" if objects is not None else "demo"
        self.world_used = True

    def snapshot(self):
        return copy.deepcopy(
            dict(
                schema_version="1.0",
                boot_id=self.boot_id,
                timestamp=self.wall(),
                simulated=True,
                state=self.mode,
                phase=self.phase,
                seq=self.seq,
                active_request_id=self.active["request_id"] if self.active else None,
                active_request=self.active,
                command=self.active["command"] if self.active else None,
                held_object=self.held_object,
                gripper=self.gripper,
                tcp_position_m=self.tcp,
                frame_id="workbench",
                error=self.error,
                last_request=self.last_request,
                objects=self.objects,
                # Diagnostic: name/owner of objects that are not demo seeds (drawn as generic boxes).
                object_info={
                    oid: {key: (self.catalog.get(oid) or {}).get(key, oid if key == "name" else "")
                          for key in ("name", "owner")}
                    for oid in self.objects if oid not in DEMO_WORLD
                },
                unknown_worktop_objects=self.unknown_worktop_objects,
                locations=LOCATIONS,
                config=self.config,
                perception=dict(level=self.config.get("perception", "off"), ready=True),
                world_source=self.world_source,
                progress=round(self.step_index / len(self.plan), 3) if self.plan else None,
            )
        )
