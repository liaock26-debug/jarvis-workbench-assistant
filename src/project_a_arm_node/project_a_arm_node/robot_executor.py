"""Thread-safe asynchronous Arm API v1 state machine for standalone robot ROS 2 node."""
import copy
import json
import threading
import time
import uuid
from collections import OrderedDict, deque

from project_a_arm_node.driver_base import (
    ArmDriverError,
    ArmInterrupted,
    DryRunDriver,
    ExecutionContext,
)
from project_a_arm_node.protocol import (
    DEFAULT_ACTION_TIMEOUT_SEC,
    DEFAULT_INVENTORY,
    IMMEDIATE_STOP_CONTROLS,
    LAN_HEADER,
    ProtocolError,
    SCHEMA_VERSION,
    STORAGE_SLOTS,
    VALID_LOCATIONS,
    WORKTOP,
    validate_message,
)

__all__ = ["ArmExecutor", "LAN_HEADER"]

NON_FAULT_DRIVER_CODES = frozenset({"OBJECT_NOT_FOUND", "WRONG_OBJECT_IN_SLOT"})
# Real-arm pre-checks that fail before anything moved (tm5_driver.PRECHECK_CODES): stay IDLE.
PRECHECK_DRIVER_CODES = frozenset({"NOT_ARMED", "ROBOT_NOT_READY", "NOT_AT_HOME", "WORKTOP_FULL",
                                   "LOCATION_NOT_TAUGHT", "PHOTO_DISABLED", "PERCEPTION_NOT_READY"})
# Camera-checked outcomes after which the real arm says it stands at a safe pose (error details arm_safe=True):
# report truthfully, stay IDLE so the next command works.
SAFE_DRIVER_CODES = frozenset({"OBJECT_NOT_FOUND", "WRONG_OBJECT_IN_SLOT", "GRASP_FAILED", "GRASP_REFUSED",
                               "ITEM_LOST_IN_TRANSIT", "WORKTOP_FULL", "CAMERA_TIMEOUT", "PERCEPTION_NOT_READY"})


def _default_catalog():
    return {
        oid: {
            "object_id": oid,
            "name": name,
            "owner": owner,
            "location": slot,
            "home_location": slot,
        }
        for oid, name, owner, slot in DEFAULT_INVENTORY
    }


class ArmExecutor:
    """Executes pick/place/handover/store/home on a worker thread with responsive stop/resume/abort."""

    def __init__(
        self,
        driver=None,
        publish_event=None,
        simulated=False,
        max_past_skew_sec=10.0,
        max_future_skew_sec=2.0,
        valid_locations=VALID_LOCATIONS,
        inventory_provider=None,
        clock=time.monotonic,
        wall=time.time,
        allow_photo=False,
        allow_look=False,
    ):
        self.lock = threading.RLock()
        self.driver = driver or DryRunDriver()
        self._publish_cb = publish_event or (lambda event: None)
        self.simulated = bool(simulated)
        self.max_past_skew_sec = float(max_past_skew_sec)
        self.max_future_skew_sec = float(max_future_skew_sec)
        self.valid_locations = set(valid_locations)
        self.inventory_provider = inventory_provider
        self.clock = clock
        self.wall = wall
        # `photo` (desk-scan bonus act) only when the driver can take a picture and the node opts in.
        self.allow_photo = bool(allow_photo) and hasattr(self.driver, "take_photo")
        # `look` (camera reports what lies in each area) only for a driver that can see and a node that opts in.
        self.allow_look = bool(allow_look) and hasattr(self.driver, "look_areas")

        self.boot_id = str(uuid.uuid4())
        self.seq = 0
        self.events = deque(maxlen=300)
        self.requests = OrderedDict()

        self.mode = "IDLE"
        self.phase = "IDLE"
        self.progress = None
        self.active = None
        self.active_ctx = None
        self._aborting = False
        self.held_object = None
        self.inventory_catalog = _default_catalog()
        self.known_locations = {
            oid: row["location"] for oid, row in self.inventory_catalog.items()
        }
        self.gripper = "OPEN"
        self.error = None
        self.last_request = None

    def update_inventory(self, objects_rows, *, sync_driver_world=False):
        """Update registered item metadata (especially dynamic `home_location`) from SQLite."""
        if not isinstance(objects_rows, list):
            raise ValueError("objects_rows must be a list of object dicts")
        with self.lock:
            new_catalog = {}
            for row in objects_rows:
                if not isinstance(row, dict):
                    continue
                oid = str(row.get("object_id", "")).strip()
                if not oid:
                    continue
                loc = row.get("location") or self.known_locations.get(oid) or "UNKNOWN"
                if self.held_object == oid:
                    loc = "GRIPPER"
                new_catalog[oid] = {
                    "object_id": oid,
                    "name": str(row.get("name") or oid),
                    "owner": str(row.get("owner") or ""),
                    "location": loc,
                    "home_location": row.get("home_location"),
                }
                if self.held_object != oid:
                    self.known_locations[oid] = loc
            if new_catalog:
                self.inventory_catalog = new_catalog
                if (
                    sync_driver_world
                    and self.mode == "IDLE"
                    and self.held_object is None
                    and hasattr(self.driver, "sync_world_from_inventory")
                ):
                    self.driver.sync_world_from_inventory(list(new_catalog.values()))
            return self.get_inventory_rows()

    def get_inventory_rows(self, object_id=""):
        with self.lock:
            rows = []
            for oid, meta in sorted(self.inventory_catalog.items()):
                if object_id and oid != object_id:
                    continue
                item = dict(meta)
                if self.held_object == oid:
                    item["location"] = "GRIPPER"
                elif oid in self.known_locations:
                    item["location"] = self.known_locations[oid]
                rows.append(item)
            return rows

    def _refresh_catalog_from_provider(self):
        if self.inventory_provider is None:
            return
        try:
            rows = self.inventory_provider()
            if rows:
                self.update_inventory(rows, sync_driver_world=False)
        except Exception:
            pass

    def _slot_occupant_locked(self, slot, exclude_obj=None, ignore_on_worktop=()):
        """Check if `slot` is occupied according to driver world or synced SQLite catalog."""
        if slot not in STORAGE_SLOTS:
            return None
        worktop_set = set(ignore_on_worktop)
        if hasattr(self.driver, "snapshot_extra"):
            drv_objs = self.driver.snapshot_extra().get("objects") or {}
            for oid, loc in drv_objs.items():
                if oid != exclude_obj and oid not in worktop_set and loc == slot:
                    return oid
        for oid, meta in self.inventory_catalog.items():
            if oid == exclude_obj or oid in worktop_set or self.held_object == oid:
                continue
            loc = self.known_locations.get(oid, meta.get("location"))
            if loc == slot:
                return oid
        return None

    def _note_location_locked(self, obj, location):
        """The arm put or saw the item there; another item recorded in that slot cannot be there any more."""
        if location in STORAGE_SLOTS:
            for oid, meta in self.inventory_catalog.items():
                if oid != obj and self.known_locations.get(oid, meta.get("location")) == location:
                    self.known_locations[oid] = meta["location"] = "UNKNOWN"
        self.known_locations[obj] = location
        if obj in self.inventory_catalog:
            self.inventory_catalog[obj]["location"] = location

    def _slot_taken(self, slot, obj, ctx, ignore_on_worktop=()):
        """The item in the way at `slot`, or None when the arm may put `obj` there.

        The camera decides. The records only say whether a look is worth its time, and decide alone when the
        driver cannot see (level "off"/"verify"): putting something down blindly on another item is not safe.
        """
        with self.lock:
            occupant = self._slot_occupant_locked(slot, exclude_obj=obj, ignore_on_worktop=ignore_on_worktop)
        if occupant is None:
            return None  # the place itself still looks for a free spot
        look = getattr(self.driver, "slot_occupied", None)
        return None if callable(look) and look(slot, ctx, object_id=obj) is False else occupant

    def _choose_safe_return_location_locked(self, obj_id, source_location=None):
        meta = self.inventory_catalog.get(obj_id) or {}
        home_loc = meta.get("home_location")
        if home_loc in STORAGE_SLOTS and self._slot_occupant_locked(home_loc, exclude_obj=obj_id) is None:
            return home_loc
        if source_location in STORAGE_SLOTS and self._slot_occupant_locked(source_location, exclude_obj=obj_id) is None:
            return source_location
        return WORKTOP

    def _emit(self, kind, request_id, **fields):
        """Emit an event while holding self.lock, then invoke publish callback."""
        self.seq += 1
        payload = {
            "schema_version": SCHEMA_VERSION,
            "boot_id": self.boot_id,
            "seq": self.seq,
            "timestamp": self.wall(),
            "simulated": self.simulated,
            "request_id": request_id,
            "event": kind,
            "state": self.mode,
            "phase": self.phase,
            **fields,
        }
        self.events.append(payload)
        if request_id in self.requests:
            self.requests[request_id]["last_event"] = payload
        out = copy.deepcopy(payload)
        self._publish_cb(out)
        return out

    def reject(self, request_id, code, message):
        with self.lock:
            return self._emit(
                "rejected",
                request_id,
                error={"code": code, "message": message},
                terminal=True,
            )

    def submit(self, raw, control=False):
        with self.lock:
            rid = raw.get("request_id", "") if isinstance(raw, dict) else ""
            if not isinstance(rid, str):
                rid = ""
            original = self.requests.get(rid, {}).get("last_event")
            try:
                if not control and not self.allow_photo and isinstance(raw, dict) and raw.get("command") == "photo":
                    raise ProtocolError("INVALID_COMMAND", "This arm does not support photo (desk scan disabled)")
                if not control and not self.allow_look and isinstance(raw, dict) and raw.get("command") == "look":
                    raise ProtocolError("INVALID_COMMAND", "This arm does not support look (camera areas disabled)")
                data = validate_message(raw, control=control, allow_photo=self.allow_photo,
                                        allow_look=self.allow_look)
                fingerprint = json.dumps([control, data], sort_keys=True, ensure_ascii=False)
                if rid in self.requests:
                    record = self.requests[rid]
                    if record["fingerprint"] != fingerprint:
                        prev = record.get("last_event")
                        ans = self._emit(
                            "rejected",
                            rid,
                            error={
                                "code": "ID_CONFLICT",
                                "message": "ID already used with different content",
                            },
                            terminal=True,
                        )
                        record["last_event"] = prev
                        return ans
                    replay = copy.deepcopy(record["last_event"])
                    replay["replayed"] = True
                    self._publish_cb(copy.deepcopy(replay))
                    return replay

                if data["command"] not in IMMEDIATE_STOP_CONTROLS:
                    skew = self.wall() - data["sent_at"]
                    if not (-self.max_future_skew_sec <= skew <= self.max_past_skew_sec):
                        raise ProtocolError(
                            "STALE_REQUEST",
                            f"sent_at skew {skew:.2f}s outside "
                            f"{-self.max_future_skew_sec}..{self.max_past_skew_sec}s window",
                        )

                if len(self.requests) >= 1024:
                    active_id = self.active["request_id"] if self.active else None
                    victim = next((k for k in self.requests if k != active_id), None)
                    if victim is not None:
                        del self.requests[victim]
                self.requests[rid] = {"fingerprint": fingerprint}
                if control:
                    return self._handle_control(data)
                return self._start_action(data)
            except ProtocolError as err:
                ans = self._emit(
                    "rejected",
                    rid,
                    error={"code": err.code, "message": str(err)},
                    terminal=True,
                )
                if original is not None and rid in self.requests:
                    self.requests[rid]["last_event"] = original
                return ans

    def _handle_control(self, data):
        rid, cmd = data["request_id"], data["command"]
        if cmd == "stop":
            if self.mode in ("ESTOP", "FAULT"):
                raise ProtocolError("INVALID_STATE", f"Arm is {self.mode}")
            if self._aborting:
                raise ProtocolError("INVALID_STATE", "Abort return in progress; use emergency_stop for hard stop")
            if self.active_ctx is not None:
                self.active_ctx.pause()
            self.driver.on_stop()
            self.mode = "PAUSED"
            if self.active is None:
                self.phase = "PAUSED"
            return self._emit(
                "control_completed",
                rid,
                command=cmd,
                paused_request_id=self.active["request_id"] if self.active else None,
                held_object=self.held_object,
                terminal=True,
            )

        if cmd == "resume":
            if self.mode != "PAUSED":
                raise ProtocolError("INVALID_STATE", "Arm is not PAUSED")
            self.driver.on_resume()
            self.error = None
            resumed_id = None
            if self.active is not None and self.active_ctx is not None:
                self.active_ctx.resume()
                self.mode = "BUSY"
                resumed_id = self.active["request_id"]
                self._emit(
                    "phase_changed",
                    resumed_id,
                    progress=self.progress,
                    resumed=True,
                    terminal=False,
                )
            else:
                self.mode = "IDLE"
                self.phase = "IDLE"
            return self._emit(
                "control_completed",
                rid,
                command=cmd,
                resumed_request_id=resumed_id,
                held_object=self.held_object,
                terminal=True,
            )

        if cmd == "abort":
            if self.mode in ("ESTOP", "FAULT"):
                raise ProtocolError("INVALID_STATE", f"Cannot abort while {self.mode}")
            if self._aborting:
                raise ProtocolError("BUSY", "Abort return already in progress")
            if self.active is not None and self.active_ctx is not None:
                target_id = self.active["request_id"]
                self._aborting = True
                self.error = None
                self.mode = "BUSY"
                self.phase = "ABORT_RETURNING"
                self.driver.on_abort(target_id)
                self.active_ctx.interrupt("ABORTED")
                return self._emit(
                    "control_completed",
                    rid,
                    command=cmd,
                    target_request_id=target_id,
                    held_object=self.held_object,
                    terminal=True,
                )
            if self.held_object is not None:
                # Standalone held-object recovery: put held item back safely and home.
                ctrl_ack = self._emit(
                    "control_completed",
                    rid,
                    command=cmd,
                    target_request_id=None,
                    held_object=self.held_object,
                    terminal=True,
                )
                self._start_standalone_abort_return_locked(rid)
                return ctrl_ack
            if self.mode == "PAUSED":
                self.mode = "IDLE"
                self.phase = "IDLE"
                self.error = None
                return self._emit(
                    "control_completed",
                    rid,
                    command=cmd,
                    target_request_id=None,
                    held_object=None,
                    terminal=True,
                )
            raise ProtocolError("INVALID_STATE", "No active or paused task to abort")

        if cmd == "emergency_stop":
            self.mode = "ESTOP"
            self._aborting = False
            self.error = {"code": "EMERGENCY_STOP", "message": "Software emergency stop latched"}
            if self.active_ctx is not None:
                self.active_ctx.interrupt("EMERGENCY_STOP")
            self.driver.on_emergency_stop()
            if self.active is not None:
                self._finish_locked("STOPPED", self.error, physical=False)
            self.phase = "ESTOP"
            self.progress = None
        elif cmd == "reset_stop":
            if self.mode not in ("ESTOP", "PAUSED"):
                raise ProtocolError("INVALID_STATE", "Arm is not in ESTOP or PAUSED")
            if self.mode == "PAUSED" and self.active is not None:
                if self.active_ctx is not None:
                    self.active_ctx.interrupt("STOPPED")
                self._finish_locked(
                    "STOPPED",
                    {"code": "STOP_RESET", "message": "Paused task cleared via reset_stop"},
                    physical=False,
                )
            self._aborting = False
            self.mode, self.phase, self.error, self.progress = "IDLE", "IDLE", None, None
        elif cmd == "reset_fault":
            if self.mode != "FAULT":
                raise ProtocolError("INVALID_STATE", "Arm is not in FAULT")
            self._aborting = False
            self.mode, self.phase, self.error, self.progress = "IDLE", "IDLE", None, None
        elif cmd == "cancel":
            target_id = data["target_request_id"]
            if self.active is None or self.active["request_id"] != target_id:
                raise ProtocolError("NOT_ACTIVE", "Target is not the active request")
            self._aborting = False
            if self.active_ctx is not None:
                self.active_ctx.interrupt("CANCELED")
            self.driver.on_cancel(target_id)
            self.mode = "IDLE"
            self._finish_locked(
                "CANCELED",
                {"code": "CANCELED", "message": "Canceled by operator"},
                physical=False,
            )
            self.phase = "IDLE"
            self.progress = None
        return self._emit(
            "control_completed",
            rid,
            command=cmd,
            held_object=self.held_object,
            terminal=True,
        )

    def _start_standalone_abort_return_locked(self, control_rid):
        rec_id = f"{control_rid}-return"
        synthetic = {
            "schema_version": SCHEMA_VERSION,
            "request_id": rec_id,
            "command": "abort_return",
            "object_id": self.held_object,
            "sent_at": self.wall(),
            "timeout_sec": 60.0,
        }
        ctx = ExecutionContext(synthetic, self.clock() + 60.0, clock=self.clock)
        ctx.task_cfg = (
            self.driver.consume_task_config()
            if hasattr(self.driver, "consume_task_config")
            else {}
        )
        self.active = synthetic
        self.active_ctx = ctx
        self._aborting = True
        self.mode = "BUSY"
        self.phase = "ABORT_RETURNING"
        self.progress = 0.0
        self._emit("accepted", rec_id, command="abort_return", request=copy.deepcopy(synthetic), terminal=False)
        threading.Thread(
            target=self._run_abort_recovery_only,
            args=(ctx,),
            name=f"arm-abort-{rec_id[:12]}",
            daemon=True,
        ).start()

    def _start_action(self, data):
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
            raise ProtocolError(code, f"Arm is {self.mode}")
        cmd = data["command"]
        obj = data.get("object_id")
        for key in ("source_location", "target_location"):
            if key in data and data[key] not in self.valid_locations:
                raise ProtocolError("UNKNOWN_LOCATION", data[key])
        if cmd in ("pick", "handover", "store", "home", "photo", "look") and self.held_object:
            raise ProtocolError("GRIPPER_OCCUPIED", "Place or abort held object before this command")
        if cmd == "place" and self.held_object != obj:
            raise ProtocolError("NOT_HOLDING_OBJECT", "Requested object is not held")
        if cmd == "handover" and data["source_location"] == data["target_location"]:
            raise ProtocolError("INVALID_REQUEST", "Source and target must differ")

        phases = []
        if cmd in ("pick", "handover"):
            phases.extend([
                "VERIFYING_SOURCE",
                "APPROACHING_SOURCE",
                "DESCENDING_PICK",
                "GRASPING",
                "VERIFYING_GRASP",
                "LIFTING",
            ])
        if cmd in ("place", "handover"):
            phases.extend([
                "MOVING_TO_TARGET",
                "DESCENDING_PLACE",
                "RELEASING",
                "VERIFYING_PLACE",
                "RETREATING",
            ])
        if cmd == "store":
            phases.append("SCANNING_WORKTOP")
        if cmd == "home":
            phases.append("HOMING")
        if cmd == "photo":
            phases.extend(["MOVING_TO_PHOTO_POSE", "CAPTURING", "RETURNING_HOME"])
        if cmd == "look":
            phases.extend(["LOOKING", "RETURNING_HOME"])

        timeout_sec = float(data.get("timeout_sec", DEFAULT_ACTION_TIMEOUT_SEC))
        ctx = ExecutionContext(data, self.clock() + timeout_sec, clock=self.clock)
        if hasattr(self.driver, "consume_task_config"):
            ctx.task_cfg = self.driver.consume_task_config()
        else:
            ctx.task_cfg = {}

        if obj and "source_location" in data and obj not in self.known_locations:
            self.known_locations[obj] = data["source_location"]

        self.active = copy.deepcopy(data)
        self.active_ctx = ctx
        self._aborting = False
        self.error = None
        self.mode = "BUSY"
        self.phase = phases[0]
        self.progress = 0.0

        accepted = self._emit(
            "accepted",
            data["request_id"],
            command=cmd,
            request=copy.deepcopy(data),
            terminal=False,
        )
        self._emit("phase_changed", data["request_id"], progress=0.0, terminal=False)
        target_fn = self._run_store_worker if cmd == "store" else self._run_worker
        worker = threading.Thread(
            target=target_fn,
            args=(ctx, phases) if cmd != "store" else (ctx,),
            name=f"arm-task-{data['request_id'][:12]}",
            daemon=True,
        )
        worker.start()
        return accepted

    def _enter_phase(self, ctx, phase, index, total, **extra):
        with self.lock:
            if self.active_ctx is not ctx:
                raise ArmInterrupted("SUPERSEDED")
            ctx.check()
            with self.lock:
                if self.active_ctx is not ctx:
                    raise ArmInterrupted("SUPERSEDED")
                self.phase = phase
                self.progress = round(index / max(1, total), 3)
                self._emit(
                    "phase_changed",
                    ctx.request["request_id"],
                    progress=self.progress,
                    terminal=False,
                    **extra,
                )

    def _execute_pick_sequence(self, ctx, rid, obj, source, start_idx, total_steps):
        self._enter_phase(ctx, "VERIFYING_SOURCE", start_idx, total_steps, object_id=obj)
        evidence = self.driver.verify_source(obj, source, ctx)
        with self.lock:
            if self.active_ctx is not ctx:
                raise ArmInterrupted("SUPERSEDED")
            self._note_location_locked(obj, source)
            self._emit(
                "object_found",
                rid,
                object_id=obj,
                location=source,
                evidence=evidence,
                terminal=False,
            )

        self._enter_phase(ctx, "APPROACHING_SOURCE", start_idx + 1, total_steps, object_id=obj)
        self.driver.approach_source(obj, source, evidence, ctx)

        self._enter_phase(ctx, "DESCENDING_PICK", start_idx + 2, total_steps, object_id=obj)
        self.driver.descend_pick(obj, source, evidence, ctx)

        self._enter_phase(ctx, "GRASPING", start_idx + 3, total_steps, object_id=obj)
        self.driver.grasp(obj, source, ctx)
        with self.lock:
            if self.active_ctx is not ctx:
                raise ArmInterrupted("SUPERSEDED")
            self.gripper = "CLOSED"
            if ctx.task_cfg.get("fault") != "grasp_failed":
                self.held_object = obj
                self.known_locations[obj] = "GRIPPER"

        self._enter_phase(ctx, "VERIFYING_GRASP", start_idx + 4, total_steps, object_id=obj)
        try:
            self.driver.verify_grasp(obj, source, ctx)
        except ArmDriverError:
            with self.lock:
                if self.active_ctx is ctx:
                    self.gripper = "OPEN"
                    self.held_object = None
                    self.known_locations[obj] = source
            raise
        with self.lock:
            if self.active_ctx is not ctx:
                raise ArmInterrupted("SUPERSEDED")
            self.held_object = obj
            self.known_locations[obj] = "GRIPPER"

        self._enter_phase(ctx, "LIFTING", start_idx + 5, total_steps, object_id=obj)
        self.driver.lift(obj, source, ctx)
        with self.lock:
            if self.active_ctx is not ctx:
                raise ArmInterrupted("SUPERSEDED")
            if obj in self.inventory_catalog:
                self.inventory_catalog[obj]["location"] = "GRIPPER"
            self._emit(
                "pick_completed",
                rid,
                object_id=obj,
                source_location=source,
                held_object=obj,
                terminal=False,
            )

    def _execute_place_sequence(
        self, ctx, rid, obj, target, start_idx, total_steps, *, abort_return=False
    ):
        self._enter_phase(ctx, "MOVING_TO_TARGET", start_idx, total_steps, object_id=obj, target_location=target)
        self.driver.move_to_target(obj, target, ctx)

        self._enter_phase(ctx, "DESCENDING_PLACE", start_idx + 1, total_steps, object_id=obj, target_location=target)
        self.driver.descend_place(obj, target, ctx)

        self._enter_phase(ctx, "RELEASING", start_idx + 2, total_steps, object_id=obj, target_location=target)
        self.driver.release(obj, target, ctx)
        with self.lock:
            if self.active_ctx is not ctx:
                raise ArmInterrupted("SUPERSEDED")
            self.held_object = None
            self.gripper = "OPEN"
            self.known_locations[obj] = target

        self._enter_phase(ctx, "VERIFYING_PLACE", start_idx + 3, total_steps, object_id=obj, target_location=target)
        self.driver.verify_place(obj, target, ctx)
        with self.lock:
            if self.active_ctx is not ctx:
                raise ArmInterrupted("SUPERSEDED")
            self._note_location_locked(obj, target)
            self._emit(
                "place_completed",
                rid,
                object_id=obj,
                target_location=target,
                verified=True,
                abort_return=bool(abort_return),
                terminal=False,
            )

        self._enter_phase(ctx, "RETREATING", start_idx + 4, total_steps, object_id=obj, target_location=target)
        self.driver.retreat(obj, target, ctx)

    def _run_store_worker(self, ctx):
        req = ctx.request
        rid = req["request_id"]
        requested_ids = req.get("object_ids")
        area = req.get("source_location") or WORKTOP  # the desk, or a hand-over area with named items
        stored_objects = []
        skipped_objects = []
        recognized = []
        unknowns = []
        try:
            self._refresh_catalog_from_provider()
            ctx.check()
            with self.lock:
                known_ids = list(self.inventory_catalog.keys())
            scan = self.driver.scan_workspace(area, known_ids, ctx)
            recognized = [str(x) for x in (scan.get("recognized_objects") or [])]
            unknowns = list(scan.get("unknown_objects") or [])
            evidence = scan.get("evidence")
            is_empty = not recognized and not unknowns

            with self.lock:
                if self.active_ctx is not ctx:
                    return
                for oid in recognized:
                    self.known_locations[oid] = area
                    if oid in self.inventory_catalog:
                        self.inventory_catalog[oid]["location"] = area
                self._emit(
                    "workspace_scanned",
                    rid,
                    location=area,
                    is_empty=is_empty,
                    recognized_objects=list(recognized),
                    unknown_objects=copy.deepcopy(unknowns),
                    evidence=evidence,
                    terminal=False,
                )

            if requested_ids:
                candidates = []
                rec_set = set(recognized)
                for oid in requested_ids:
                    if oid in rec_set:
                        candidates.append(oid)
                    else:
                        skipped_objects.append({"object_id": oid, "reason": "NOT_ON_WORKTOP", "area": area})
            else:
                candidates = list(recognized)

            # Plan home slots from the synced catalog; whether a slot is really taken, the camera says.
            plan_pairs = []
            for oid in candidates:
                with self.lock:
                    home_loc = (self.inventory_catalog.get(oid) or {}).get("home_location")
                if not home_loc or home_loc not in STORAGE_SLOTS:
                    skipped_objects.append({
                        "object_id": oid,
                        "home_location": home_loc,
                        "reason": "NO_HOME_LOCATION",
                    })
                    continue
                taught = getattr(self.driver, "location_taught", None)
                if callable(taught) and not taught(home_loc):
                    # real arm with a partially taught site: never pick up what cannot be put away
                    skipped_objects.append({
                        "object_id": oid,
                        "home_location": home_loc,
                        "reason": "LOCATION_NOT_TAUGHT",
                    })
                    continue
                planned = any(dst == home_loc for _, dst in plan_pairs)
                occupant = None if planned else self._slot_taken(home_loc, oid, ctx, ignore_on_worktop=recognized)
                if planned or occupant is not None:
                    skipped_objects.append({
                        "object_id": oid,
                        "home_location": home_loc,
                        "reason": "HOME_OCCUPIED",
                        "occupied_by": occupant,
                    })
                    continue
                plan_pairs.append((oid, home_loc))

            total_steps = 1 + len(plan_pairs) * 11 + (1 if plan_pairs else 0)
            step_cursor = 1
            for oid, home_loc in plan_pairs:
                self._execute_pick_sequence(ctx, rid, oid, area, step_cursor, total_steps)
                step_cursor += 6
                self._execute_place_sequence(ctx, rid, oid, home_loc, step_cursor, total_steps)
                step_cursor += 5
                stored_objects.append({
                    "object_id": oid,
                    "source_location": area,
                    "target_location": home_loc,
                })

            if plan_pairs:
                self._enter_phase(ctx, "HOMING", step_cursor, total_steps)
                self.driver.home(ctx)

            store_result = {
                "location": area,
                "is_empty": is_empty,
                "recognized_objects": list(recognized),
                "stored_objects": stored_objects,
                "skipped_objects": skipped_objects,
                "unknown_objects": copy.deepcopy(unknowns),
            }
            with self.lock:
                if self.active_ctx is not ctx:
                    return
                self._aborting = False
                self.mode = "IDLE"
                self._finish_locked(
                    "SUCCEEDED",
                    error=None,
                    physical=bool(self.driver.is_physical) and not self.simulated,
                    store_result=store_result,
                )
                self.phase = "IDLE"
                self.progress = None
        except ArmInterrupted as interrupted:
            if interrupted.reason == "ABORTED":
                store_partial = {
                    "location": area,
                    "recognized_objects": list(recognized),
                    "stored_objects": stored_objects,
                    "skipped_objects": skipped_objects,
                    "unknown_objects": copy.deepcopy(unknowns),
                }
                self._handle_abort_recovery(ctx, store_result=store_partial)
                return
            self._handle_interrupted(ctx, interrupted)
        except ArmDriverError as drv_err:
            self._handle_driver_error(ctx, drv_err)
        except Exception as unexpected:  # pragma: no cover
            self._handle_unexpected_error(ctx, unexpected)

    def _run_worker(self, ctx, phases):
        req = ctx.request
        rid = req["request_id"]
        cmd = req["command"]
        obj = req.get("object_id")
        source = req.get("source_location")
        target = req.get("target_location")
        total = len(phases)
        try:
            level = getattr(self.driver, "perception_level", None)
            if target in STORAGE_SLOTS and not (callable(level) and level() == "areas"):
                # at level "areas" the driver itself looks for a free spot before it picks anything up
                occupant = self._slot_taken(target, obj, ctx)
                if occupant is not None:
                    raise ArmDriverError("WORKTOP_FULL", f"{target} already holds {occupant}", reason="AREA_FULL",
                                         area=target, object_id=obj, occupied_by=occupant, arm_safe=True,
                                         **({"holding": obj} if cmd == "place" else {}))
            if cmd == "pick":
                self._execute_pick_sequence(ctx, rid, obj, source, 0, total)
            elif cmd == "place":
                self._execute_place_sequence(ctx, rid, obj, target, 0, total)
            elif cmd == "handover":
                self._execute_pick_sequence(ctx, rid, obj, source, 0, total)
                self._execute_place_sequence(ctx, rid, obj, target, 6, total)
            elif cmd == "home":
                ctx.check()
                self.driver.home(ctx)
            elif cmd == "photo":
                self._enter_phase(ctx, "MOVING_TO_PHOTO_POSE", 0, total)
                captured = self.driver.take_photo(req.get("location"), ctx)
                if isinstance(captured, dict):
                    with self.lock:
                        if self.active_ctx is ctx:
                            self._emit("photo_captured", rid, location=req.get("location"), terminal=False, **captured)
            elif cmd == "look":
                self._enter_phase(ctx, "LOOKING", 0, total)
                seen = self.driver.look_areas(req.get("location", "ALL"), ctx,
                                              forward_photo=bool(req.get("forward_photo")))
                with self.lock:
                    if self.active_ctx is ctx:
                        self._look_result = seen
                        self._emit("look_result", rid, location=req.get("location", "ALL"), terminal=False,
                                   look=copy.deepcopy(seen))

            with self.lock:
                if self.active_ctx is not ctx:
                    return
                self._aborting = False
                self.mode = "IDLE"
                self._finish_locked(
                    "SUCCEEDED",
                    error=None,
                    physical=bool(self.driver.is_physical) and not self.simulated,
                )
                self.phase = "IDLE"
                self.progress = None
        except ArmInterrupted as interrupted:
            if interrupted.reason == "ABORTED":
                self._handle_abort_recovery(ctx)
                return
            self._handle_interrupted(ctx, interrupted)
        except ArmDriverError as drv_err:
            self._handle_driver_error(ctx, drv_err)
        except Exception as unexpected:  # pragma: no cover
            self._handle_unexpected_error(ctx, unexpected)

    def _run_abort_recovery_only(self, ctx):
        self._handle_abort_recovery(ctx)

    def _handle_abort_recovery(self, old_ctx, store_result=None):
        """Safely put any held object back to home/origin/Workbrench and return arm to HOME."""
        self._refresh_catalog_from_provider()
        with self.lock:
            if self.active_ctx is not old_ctx or self.active is None:
                return
            req = copy.deepcopy(self.active)
            rid = req["request_id"]
            held = self.held_object
            return_loc = (
                self._choose_safe_return_location_locked(held, req.get("source_location"))
                if held is not None
                else None
            )
            abort_ctx = ExecutionContext(req, self.clock() + 60.0, clock=self.clock)
            abort_ctx.task_cfg = dict(getattr(old_ctx, "task_cfg", {}) or {})
            abort_ctx.task_cfg["fault"] = "none"
            self.active_ctx = abort_ctx
            self.mode = "BUSY"
            self.phase = "ABORT_RETURNING"

        try:
            if held is not None and return_loc is not None:
                self._execute_place_sequence(
                    abort_ctx, rid, held, return_loc, 0, 6, abort_return=True
                )
                self._enter_phase(abort_ctx, "HOMING", 5, 6)
            else:
                self._enter_phase(abort_ctx, "HOMING", 0, 1)
            self.driver.home(abort_ctx)
            with self.lock:
                if self.active_ctx is not abort_ctx:
                    return
                self._aborting = False
                self.mode = "IDLE"
                self._finish_locked(
                    "ABORTED",
                    error={"code": "ABORTED", "message": "Task aborted; safely returned to standby"},
                    physical=bool(self.driver.is_physical) and not self.simulated,
                    returned_to=return_loc,
                    returned_object=held,
                    store_result=store_result,
                )
                self.phase = "IDLE"
                self.progress = None
        except ArmInterrupted as interrupted:
            self._handle_interrupted(abort_ctx, interrupted)
        except ArmDriverError as drv_err:
            self._handle_driver_error(abort_ctx, drv_err)
        except Exception as unexpected:  # pragma: no cover
            self._handle_unexpected_error(abort_ctx, unexpected)

    def _handle_interrupted(self, ctx, interrupted):
        with self.lock:
            if self.active_ctx is not ctx:
                return
            self._aborting = False
            if interrupted.reason == "TIMEOUT":
                err = {"code": "TIMEOUT", "message": "Execution deadline exceeded"}
                self.error = err
                self.mode = "FAULT"
                self._finish_locked("FAILED", err, physical=False)
                self.phase = "FAULT"
                self.progress = None

    def _handle_driver_error(self, ctx, drv_err):
        with self.lock:
            if self.active_ctx is not ctx:
                return
            self._aborting = False
            err = {"code": drv_err.code, "message": str(drv_err)}
            if getattr(drv_err, "details", None):
                err.update(drv_err.details)
            details = getattr(drv_err, "details", None) or {}
            obj = (self.active.get("object_id") if self.active else None) or details.get("object_id")
            safe = bool(details.get("arm_safe")) and drv_err.code in SAFE_DRIVER_CODES
            looked = (self.active or {}).get("source_location") or details.get("area")
            if drv_err.code == "OBJECT_NOT_FOUND" and obj and self.held_object != obj and (
                    looked is None or self.known_locations.get(obj, looked) == looked):
                self.known_locations[obj] = "UNKNOWN"
                if obj in self.inventory_catalog:
                    self.inventory_catalog[obj]["location"] = "UNKNOWN"
            lost = details.get("object_id") or obj or self.held_object
            if drv_err.code == "ITEM_LOST_IN_TRANSIT" and lost:
                # released or dropped somewhere: never claim it is held or at the target
                if self.held_object == lost:
                    self.held_object = None
                self.gripper = "OPEN"
                self.known_locations[lost] = "UNKNOWN"
                if lost in self.inventory_catalog:
                    self.inventory_catalog[lost]["location"] = "UNKNOWN"
            if safe and drv_err.code == "GRASP_FAILED" and obj and self.held_object == obj:
                self.held_object = None
                self.gripper = "OPEN"
                self.known_locations[obj] = (self.active or {}).get("source_location") or self.known_locations.get(obj)
            if safe and drv_err.code == "WORKTOP_FULL" and details.get("returned_to") and obj:
                # target full after the pick: the driver put the item back at its source
                if self.held_object == obj:
                    self.held_object = None
                self.gripper = "OPEN"
                self.known_locations[obj] = details["returned_to"]
                if obj in self.inventory_catalog:
                    self.inventory_catalog[obj]["location"] = details["returned_to"]
            if safe and (self.held_object is None or drv_err.code == "WORKTOP_FULL"):
                # perception outcome, arm at a safe pose (WORKTOP_FULL during place: still holding the item)
                self.error = err
                self.mode = "IDLE"
                self._finish_locked("FAILED", err, physical=False)
                self.phase = "IDLE"
                self.progress = None
            elif drv_err.code in (NON_FAULT_DRIVER_CODES | PRECHECK_DRIVER_CODES) and self.held_object is None:
                # Vision reported slot empty / wrong object without hardware fault; stay IDLE.
                self.error = err
                self.mode = "IDLE"
                self._finish_locked("FAILED", err, physical=False)
                self.phase = "IDLE"
                self.progress = None
            else:
                self.error = err
                self.mode = "FAULT"
                self._finish_locked("FAILED", err, physical=False)
                self.phase = "FAULT"
                self.progress = None

    def _handle_unexpected_error(self, ctx, unexpected):
        with self.lock:
            if self.active_ctx is not ctx:
                return
            self._aborting = False
            err = {"code": "CONTROL_DEVIATION", "message": f"Driver exception: {unexpected}"}
            self.error = err
            self.mode = "FAULT"
            self._finish_locked("FAILED", err, physical=False)
            self.phase = "FAULT"
            self.progress = None

    def _finish_locked(
        self,
        outcome,
        error=None,
        physical=False,
        returned_to=None,
        returned_object=None,
        store_result=None,
    ):
        data = self.active
        obj = data.get("object_id") or returned_object
        obj_loc = None
        if obj is not None:
            if self.held_object == obj:
                obj_loc = "GRIPPER"
            else:
                obj_loc = self.known_locations.get(obj)
        extra = {}
        report = getattr(self.driver, "task_report", None)
        if callable(report):
            rep = report(data["request_id"])
            if rep:
                extra["perception"] = rep
        if data.get("command") == "look" and getattr(self, "_look_result", None) is not None:
            extra["look"] = self._look_result
            self._look_result = None
        if returned_to is not None:
            extra["returned_to"] = returned_to
        if store_result is not None:
            extra["store_result"] = store_result
        self._emit(
            "task_completed",
            data["request_id"],
            outcome=outcome,
            command=data["command"],
            object_id=obj,
            object_location=obj_loc,
            held_object=self.held_object,
            error=error,
            physical_completion=bool(physical),
            terminal=True,
            **extra,
        )
        self.last_request = {
            "request_id": data["request_id"],
            "command": data["command"],
            "outcome": outcome,
            "error": error,
        }
        if store_result is not None:
            self.last_request["store_result"] = store_result
        if returned_to is not None:
            self.last_request["returned_to"] = returned_to
        self.active = None
        self.active_ctx = None

    def snapshot(self):
        with self.lock:
            snap = {
                "schema_version": SCHEMA_VERSION,
                "boot_id": self.boot_id,
                "timestamp": self.wall(),
                "simulated": self.simulated,
                "physical_driver": bool(self.driver.is_physical),
                "state": self.mode,
                "phase": self.phase,
                "seq": self.seq,
                "active_request_id": self.active["request_id"] if self.active else None,
                "active_request": copy.deepcopy(self.active),
                "command": self.active["command"] if self.active else None,
                "held_object": self.held_object,
                "gripper": self.gripper,
                "tcp_position_m": self.driver.current_tcp_m(),
                "frame_id": "workbench",
                "error": copy.deepcopy(self.error),
                "last_request": copy.deepcopy(self.last_request),
                "progress": self.progress,
                "inventory": self.get_inventory_rows(),
            }
            if hasattr(self.driver, "snapshot_extra"):
                snap.update(self.driver.snapshot_extra())
            return snap
