"""Bounded sequential v1 arm execution (handover, pick, place, store, home & controls)."""
import json
import os
import threading
import time
import uuid

from rclpy.qos import DurabilityPolicy, QoSProfile
from std_msgs.msg import String

from project_a_arm_node.protocol import DEFAULT_ACTION_TIMEOUT_SEC, STORAGE_SLOTS, WORKTOP
from project_a_llm.chat_actions import clean_miss

NOT_THERE = ("OBJECT_NOT_FOUND", "ITEM_NOT_IN_AREA", "WRONG_OBJECT_IN_SLOT", "NOT_ON_WORKTOP")


def send_hints():
    """Optional v1 ``hints`` for registered objects; PROJECT_A_ARM_HINTS=0 for an arm that rejects them."""
    return os.getenv("PROJECT_A_ARM_HINTS", "1") != "0"


def split_store(request, homes=None):
    """One command per place the items lie in: the desk first, then each hand-over area, then other slots.

    ``homes``: object_id -> its own slot. An item that lies in another slot is carried there directly.
    """
    sources = request.get("source_locations") or {}
    if not sources:
        return [request]
    rest = {key: value for key, value in request.items() if key not in ("source_locations", "object_ids", "hints")}
    all_hints, areas = request.get("hints") or {}, {}
    for oid in request.get("object_ids") or []:
        areas.setdefault(sources.get(oid, ""), []).append(oid)
    out = []
    for area in sorted(areas, key=lambda place: (place in STORAGE_SLOTS, place)):
        if area in STORAGE_SLOTS:
            for oid in areas[area]:
                spec = dict(command="handover", object_id=oid, source_location=area, put_away=True,
                            target_location=(homes or {}).get(oid))
                out.append(dict(spec, hints=all_hints[oid]) if oid in all_hints else spec)
            continue
        spec = dict(rest, object_ids=areas[area])
        if area:
            spec["source_location"] = area
        hints = {oid: hint for oid, hint in all_hints.items() if oid in areas[area]}
        if hints:
            spec["hints"] = hints
        out.append(spec)
    return out


def merge_store_results(results):
    """The reports of several store commands as one (same shape as a single report).

    An item looked for in several places is reported once: put away, or the last reason why not.
    """
    if len(results) < 2:
        return results[0] if results else None
    merged = dict(results[0], is_empty=all(r.get("is_empty") for r in results))
    for key in ("recognized_objects", "stored_objects", "skipped_objects", "unknown_objects"):
        merged[key] = [entry for r in results for entry in r.get(key) or []]
    stored = {entry.get("object_id") for entry in merged["stored_objects"]}
    merged["skipped_objects"] = list({entry.get("object_id"): entry for entry in merged["skipped_objects"]
                                      if entry.get("object_id") not in stored}.values())
    return merged


def code_of(error):
    return (error.get("code") or "") if isinstance(error, dict) else str(error or "")


def not_there(receipt):
    """The arm looked at one place, did not find the item there, touched nothing and is free again."""
    error = receipt.get("error") if isinstance(receipt, dict) else None
    return clean_miss(receipt) and code_of(error) in NOT_THERE and error.get("reason") != "AREA_UNCLEAR"


class Looks:
    """Where else to look for each item of one request: the record is only the first guess."""

    def __init__(self, tasks):
        self.rest, self.tried = {}, {}
        for task in tasks or []:
            if task.get("sources"):
                self.rest[task["object_id"]] = list(task["sources"])

    def missed(self, oid, place):
        """Note a miss; returns the next place to look at, or None when there is none left."""
        tried = self.tried.setdefault(oid, [])
        if place not in tried:
            tried.append(place)
        return next((p for p in self.rest.get(oid, []) if p not in tried), None)


class ChatArm:
    def __init__(self, node):
        self.condition = threading.Condition()
        self.state, self.seen = {}, 0
        self.pending = {}
        self.control_pending = {}
        self.command = node.create_publisher(String, "/project_a/arm/v1/command", 10)
        self.control = node.create_publisher(String, "/project_a/arm/v1/control", 10)
        node.create_subscription(
            String,
            "/project_a/arm/v1/state",
            self.on_state,
            QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL),
        )
        node.create_subscription(String, "/project_a/arm/v1/event", self.on_event, 100)
        node.create_subscription(String, "/project_a/workbench/arm_result", self.on_result, 100)

    def on_state(self, msg):
        with self.condition:
            self.state, self.seen = json.loads(msg.data), time.monotonic()
            self.condition.notify_all()

    def on_event(self, msg):
        data = json.loads(msg.data)
        with self.condition:
            rid = data.get("request_id")
            ctrl_item = self.control_pending.get(rid)
            if ctrl_item is not None and data.get("boot_id") == ctrl_item["boot"]:
                if data.get("event") in ("control_completed", "rejected") or data.get("terminal"):
                    ctrl_item["result"] = data
                    self.condition.notify_all()

            item = self.pending.get(rid)
            if item is not None and data.get("boot_id") == item["boot"]:
                item["events"].append(data)
                if data.get("event") == "rejected":
                    item["result"] = dict(
                        execution="rejected",
                        error=data.get("error"),
                        simulated=bool(data.get("simulated", False)),
                        physical_completion=False,
                        terminal=True,
                    )
                elif item.get("direct_event_completion") and data.get("event") == "task_completed":
                    outcome = data.get("outcome")
                    item["result"] = dict(
                        execution="completed" if outcome == "SUCCEEDED" else ("aborted" if outcome == "ABORTED" else "failed"),
                        outcome=outcome,
                        error=data.get("error"),
                        simulated=bool(data.get("simulated", False)),
                        physical_completion=bool(data.get("physical_completion", False)),
                        terminal=True,
                    )
                    for key in ("look", "perception"):  # look command: what each area holds
                        if data.get(key) is not None:
                            item["result"][key] = data[key]
                self.condition.notify_all()

    def on_result(self, msg):
        data = json.loads(msg.data)
        with self.condition:
            item = self.pending.get(data.get("request_id"))
            if item is not None and data.get("boot_id") == item["boot"] and data.get("terminal"):
                item["result"] = data
                self.condition.notify_all()

    def snapshot(self):
        with self.condition:
            return {**self.state, "online": time.monotonic() - self.seen < 3}

    def has_active_task(self):
        with self.condition:
            online = time.monotonic() - self.seen < 3
            return bool(self.pending) or (online and self.state.get("state") in ("BUSY", "PAUSED"))

    def execute_control(self, ctrl_cmd, actor, turn_id, emit):
        """Send stop / resume / abort / reset_fault / reset_stop directly to /project_a/arm/v1/control."""
        with self.condition:
            state = self.snapshot()
            if not state["online"] or not state.get("boot_id"):
                return dict(
                    execution="unavailable",
                    command=ctrl_cmd,
                    error="機械手臂目前離線，請確認手臂節點與跨機橋接是否已連線",
                    state=state,
                    physical_completion=False,
                )
            rid = str(uuid.uuid4())
            has_waiter = bool(self.pending)
            ctrl_item = dict(boot=state["boot_id"], result=None)
            self.control_pending[rid] = ctrl_item

        request = dict(
            schema_version="1.0",
            request_id=rid,
            command=ctrl_cmd,
            sent_at=time.time(),
        )
        try:
            emit("arm_dispatch", api="/project_a/arm/v1/control", command=request)
            self.control.publish(String(data=json.dumps(request, ensure_ascii=False)))
            deadline = time.monotonic() + 5.0
            while True:
                with self.condition:
                    res = ctrl_item["result"]
                    if res is not None or time.monotonic() >= deadline:
                        break
                    self.condition.wait(0.1)

            if res is None:
                return dict(
                    execution="incomplete",
                    command=ctrl_cmd,
                    error="控制指令等待手臂確認逾時",
                    physical_completion=False,
                )
            if res.get("event") == "rejected":
                return dict(
                    execution="incomplete",
                    command=ctrl_cmd,
                    error=res.get("error") or "控制指令遭手臂拒絕",
                    receipts=[dict(execution="rejected", error=res.get("error"))],
                    physical_completion=False,
                )

            # If abort was sent when no chat worker is waiting on the active task, wait for safe return to settle
            if ctrl_cmd == "abort" and not has_waiter:
                settle_end = time.monotonic() + 65.0
                while time.monotonic() < settle_end:
                    snap = self.snapshot()
                    if not snap["online"] or snap.get("state") in ("IDLE", "FAULT", "ESTOP"):
                        break
                    time.sleep(0.15)

            snap_after = self.snapshot()
            is_phys = bool(snap_after.get("physical_driver")) and not bool(snap_after.get("simulated", True))
            return dict(
                execution="completed" if is_phys else "simulated_completed",
                control_command=ctrl_cmd,
                arm_state=snap_after.get("state"),
                held_object=snap_after.get("held_object"),
                receipts=[dict(execution="completed", command=ctrl_cmd, state=snap_after.get("state"))],
                remaining=0,
                physical_completion=is_phys,
            )
        finally:
            with self.condition:
                self.control_pending.pop(rid, None)

    def photo(self, actor, turn_id, emit, location="Workbrench"):
        """Move to the taught photo pose and trigger the camera; the image arrives at /api/camera.

        Returns the usual execute() receipt plus ``photo_event`` (the arm's optional
        ``photo_captured`` event, or None when the arm does not report one).
        """
        seen = []

        def capture(kind, **fields):
            if kind == "arm_progress" and isinstance(fields.get("result"), dict):
                seen.append(fields["result"])
            emit(kind, **fields)

        receipt = self.execute([{"command": "photo", "location": location}], actor, turn_id, capture)
        receipt["photo_event"] = next((e for e in seen if e.get("event") == "photo_captured"), None)
        return receipt

    def look(self, actor, turn_id, emit, location="ALL", hints=None):
        """`look` (perception level areas): the arm photographs areas and reports detections per area.

        Returns the execute() receipt; ``receipt["look"]`` is the arm's {"areas": {name: {"occupied",
        "detections": [...]}}, "unassigned": [...]} when it supports the command (else rejected).
        """
        task = {"command": "look", "location": location}
        if hints:
            task["hints"] = hints
        receipt = self.execute([task], actor, turn_id, emit)
        last = (receipt.get("receipts") or [{}])[-1]
        receipt["look"] = last.get("look")
        return receipt

    def execute(self, tasks, actor, turn_id, emit, *, store_request=None):
        """Run the planned tasks one after the other and report what the arm did.

        A place where the arm does not find the item is not the end: it looks at the next one (task["sources"])
        and emits ``arm_next_place``. Each task leaves one receipt, with the places in ``tried_sources``.
        """
        receipts, reports, last_rid, index = [], [], None, -1
        deadline = time.monotonic() + 300
        looks = Looks(tasks)

        dispatch_items = []
        if store_request is not None:
            ids = store_request.get("object_ids") or []
            tasks, stored = [t for t in tasks if ids and t.get("object_id") not in ids], tasks
            dispatch_items = split_store(store_request, {t["object_id"]: t["target_location"] for t in stored})
        if tasks:
            planned = []
            for t in tasks:
                cmd_type = t.get("command", "handover")
                if cmd_type == "home":
                    planned.append({"command": "home"})
                elif cmd_type == "photo":
                    planned.append({"command": "photo", "location": t.get("location") or "Workbrench"})
                elif cmd_type == "look":
                    planned.append({"command": "look", "location": t.get("location") or "ALL"})
                    if t.get("hints"):
                        planned[-1]["hints"] = t["hints"]
                elif cmd_type == "pick":
                    planned.append({
                        "command": "pick",
                        "object_id": t["object_id"],
                        "source_location": t["source_location"],
                    })
                elif cmd_type == "place":
                    planned.append({
                        "command": "place",
                        "object_id": t["object_id"],
                        "target_location": t["target_location"],
                    })
                else:
                    planned.append({
                        "command": "handover",
                        "object_id": t["object_id"],
                        "source_location": t["source_location"],
                        "target_location": t["target_location"],
                    })
                if t.get("hints") and cmd_type in ("pick", "place", "handover"):
                    planned[-1]["hints"] = t["hints"]  # registered object: grasp hints for the arm
            dispatch_items = planned + dispatch_items  # what the gripper holds is put down first

        if not dispatch_items:
            return dict(
                execution="noop",
                receipts=[],
                remaining=0,
                physical_completion=False,
            )

        while dispatch_items:
            spec, index = dispatch_items.pop(0), index + 1
            rid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"arm-v1/{turn_id}/{index}/{spec}"))
            cmd_name = spec.get("command", "handover")
            request = dict(
                schema_version="1.0",
                request_id=rid,
                command=cmd_name,
                sent_at=time.time(),
                timeout_sec=min(DEFAULT_ACTION_TIMEOUT_SEC, max(1, deadline - time.monotonic())),
            )
            if actor:
                request["user_id"] = actor
            if cmd_name == "store":
                if spec.get("object_ids"):
                    request["object_ids"] = list(spec["object_ids"])
                if spec.get("source_location"):
                    request["source_location"] = spec["source_location"]
            elif cmd_name == "pick":
                request["object_id"] = spec["object_id"]
                request["source_location"] = spec["source_location"]
            elif cmd_name == "place":
                request["object_id"] = spec["object_id"]
                request["target_location"] = spec["target_location"]
            elif cmd_name == "handover":
                for k in ("object_id", "source_location", "target_location"):
                    request[k] = spec[k]
            elif cmd_name == "photo":
                request["location"] = spec.get("location") or "Workbrench"
            elif cmd_name == "look":
                request["location"] = spec.get("location") or "ALL"
            if spec.get("hints") and cmd_name in ("pick", "place", "handover", "store") and send_hints():
                request["hints"] = spec["hints"]

            with self.condition:
                settle = time.monotonic() + 2
                while last_rid and self.state.get("active_request_id") == last_rid and time.monotonic() < settle:
                    self.condition.wait(0.1)
                # A previous task (e.g. a hand-over run for an approved borrow just before this one)
                # may still be finishing: wait briefly for the arm to report IDLE instead of refusing.
                settle = time.monotonic() + float(os.getenv("PROJECT_A_ARM_BUSY_WAIT", "20"))
                while (time.monotonic() - self.seen < 3 and self.state.get("state") == "BUSY"
                       and time.monotonic() < settle):
                    self.condition.wait(0.2)
                state = self.snapshot()
                held = state.get("held_object")
                gripper_conflict = (
                    (held != spec.get("object_id")) if cmd_name == "place" else bool(held)
                )
                if not state["online"] or state.get("state") != "IDLE" or gripper_conflict:
                    if not state["online"]:
                        err_label = "機械手臂離線（請確認主控台已連線至手臂節點）"
                    elif state.get("state") == "PAUSED":
                        err_label = "手臂目前處於暫停狀態（PAUSED），請先說「繼續」或「放棄並放回」"
                    elif cmd_name == "place" and held != spec.get("object_id"):
                        err_label = f"夾爪目前持有 {held or '無物品'}，與要放置的 {spec.get('object_id')} 不符"
                    elif gripper_conflict:
                        err_label = f"夾爪目前正持有 {held}，請先將其放置到工作區／交付區或執行放棄放回"
                    else:
                        err_label = f"手臂目前為 {state.get('state')}，無法接受新任務"
                    rec = dict(execution="unavailable", error=err_label, state=state)
                    if spec.get("object_id"):
                        rec["object_id"] = spec["object_id"]
                    receipts.append(rec)
                    break
                item = dict(
                    boot=state["boot_id"],
                    events=[],
                    result=None,
                    direct_event_completion=(cmd_name in ("home", "photo", "look")),
                )
                self.pending[rid], last_rid = item, rid

            try:
                emit("arm_dispatch", api="/project_a/arm/v1/command", command=request)
                self.command.publish(String(data=json.dumps(request, ensure_ascii=False)))
                expires = min(deadline, time.monotonic() + request["timeout_sec"] + 5)
                last_loop_mono = time.monotonic()
                while True:
                    now = time.monotonic()
                    dt = max(0.0, now - last_loop_mono)
                    last_loop_mono = now
                    with self.condition:
                        if self.state.get("state") == "PAUSED":
                            expires = min(deadline, expires + dt)
                        events, item["events"] = item["events"], []
                        result = item["result"]
                        unavailable = (
                            time.monotonic() - self.seen > 3
                            or self.state.get("boot_id") != item["boot"]
                        )
                        if not result and not unavailable and time.monotonic() < expires:
                            self.condition.wait(0.2)
                    for event in events:
                        emit("arm_progress", result=event)
                    if result:
                        merged = dict(result)
                        if spec.get("object_id") and "object_id" not in merged:
                            merged["object_id"] = spec["object_id"]
                        receipts.append(merged)
                        break
                    if unavailable or time.monotonic() >= expires:
                        self.control.publish(
                            String(
                                data=json.dumps(
                                    dict(
                                        schema_version="1.0",
                                        request_id=str(uuid.uuid4()),
                                        command="cancel",
                                        target_request_id=rid,
                                        sent_at=time.time(),
                                    )
                                )
                            )
                        )
                        receipts.append(
                            dict(
                                execution="uncertain",
                                request_id=rid,
                                error="手臂或資料庫回報逾時；已要求取消，禁止自動重送，請查看主控台",
                            )
                        )
                        break
            finally:
                with self.condition:
                    self.pending.pop(rid, None)
            receipt = receipts[-1]
            if cmd_name in ("pick", "handover"):
                receipt["source_location"] = spec["source_location"]  # where it really looked or picked it up
            if cmd_name == "store" or spec.get("put_away"):
                if spec.get("put_away") and isinstance(receipt.get("error"), dict):
                    receipt["error"].setdefault("object_id", spec["object_id"])
                report = self._put_away_report(spec, receipt)
                if report:
                    reports.append(report)
                    if spec.get("put_away") and not_there(receipt):
                        receipts.pop()  # like a store that found nothing: reported, not a failed task
                    dispatch_items[:0] = self._look_again(report, looks, stored, store_request, emit)
            elif not_there(receipt):
                place = spec["source_location"]
                following = looks.missed(spec["object_id"], place)
                receipt["tried_sources"] = list(looks.tried[spec["object_id"]])
                if following:
                    receipts.pop()
                    emit("arm_next_place", object_id=spec["object_id"], looked=place, next=following)
                    dispatch_items.insert(0, dict(spec, source_location=following))
                    continue
            if receipt["execution"] != "completed" and not clean_miss(receipt):
                break  # a clean miss (item not seen, nothing held) does not stop the other items

        all_ok = not dispatch_items and all(r["execution"] == "completed" for r in receipts)
        any_aborted = any(r.get("execution") == "aborted" for r in receipts)
        all_physical = all_ok and all(
            bool(r.get("physical_completion")) and not bool(r.get("simulated", True))
            for r in receipts
        )
        if all_ok:
            exec_summary = "completed" if all_physical else "simulated_completed"
        elif any_aborted:
            exec_summary = "aborted"
        else:
            exec_summary = "incomplete"

        out = dict(
            execution=exec_summary,
            receipts=receipts,
            remaining=len(dispatch_items),
            physical_completion=all_physical,
        )
        if store_request is not None and reports:
            out["store_result"] = merge_store_results(reports)
        if looks.tried:
            out["tried_sources"] = looks.tried  # object_id -> places where the arm did not find it
        return out

    @staticmethod
    def _put_away_report(spec, receipt):
        """The arm's store report; a direct carry from another slot is put into the same words."""
        if receipt.get("store_result") or not spec.get("put_away"):
            return receipt.get("store_result")
        entry = dict(object_id=spec["object_id"], source_location=spec["source_location"],
                     target_location=spec["target_location"])
        done = receipt["execution"] == "completed"
        if not done and not not_there(receipt):
            return None  # a real failure: the receipt tells it
        miss = dict(object_id=spec["object_id"], area=spec["source_location"], reason="NOT_ON_WORKTOP")
        return dict(location=spec["source_location"], is_empty=False, recognized_objects=[], unknown_objects=[],
                    stored_objects=[entry] if done else [], skipped_objects=[] if done else [miss])

    @staticmethod
    def _look_again(report, looks, stored, store_request, emit):
        """The next commands for named items that were not where this one looked."""
        homes = {t["object_id"]: t["target_location"] for t in stored}
        hints, areas = store_request.get("hints") or {}, {}
        for entry in report.get("skipped_objects") or []:
            oid = entry.get("object_id")
            if entry.get("reason") not in NOT_THERE or oid not in homes:
                continue
            place = entry.get("area") or report.get("location") or WORKTOP
            following = looks.missed(oid, place)
            if following:
                areas[oid] = following
                emit("arm_next_place", object_id=oid, looked=place, next=following)
        if not areas:
            return []
        return split_store(dict(command="store", object_ids=list(areas), source_locations=areas,
                                hints={oid: hints[oid] for oid in areas if oid in hints}), homes)
