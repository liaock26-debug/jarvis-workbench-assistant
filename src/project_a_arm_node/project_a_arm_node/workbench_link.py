"""Robot-side inventory mirror and request authorization for standalone LAN & teammate nodes."""

import copy
import json
import threading
import time
from collections import OrderedDict

from project_a_arm_node.protocol import (
    DEFAULT_ACTION_TIMEOUT_SEC,
    DEFAULT_INVENTORY,
    PICK_ALLOWED_LOCATIONS,
    PLACE_ALLOWED_LOCATIONS,
    STORAGE_SLOTS,
    TEAM_LOCATIONS,
    WORKTOP,
)

TOPIC = "/project_a/workbench/state"
PATH = "/api/arm/v1/inventory"
OBJECT_FIELDS = ("object_id", "name", "owner", "location", "home_location")


class WorkbenchLink:
    def __init__(self, publish, allow_motion=False, seed_default=False):
        self.publish = publish
        self.allow_motion = allow_motion
        self.lock = threading.RLock()
        self.snapshot = None
        if seed_default:
            self.snapshot = {
                "objects": [
                    {
                        "object_id": oid,
                        "name": name,
                        "owner": owner,
                        "location": slot,
                        "home_location": slot,
                    }
                    for oid, name, owner, slot in DEFAULT_INVENTORY
                ],
                "received_at": time.time(),
            }
        self.pending = None
        self.seen = OrderedDict()

    def replace(self, body, arm_state=None):
        objects = body.get("objects")
        if not isinstance(objects, list) or not 1 <= len(objects) <= 200:
            raise ValueError("Publish 1–200 objects")
        clean = {}
        for row in objects:
            if not isinstance(row, dict) or not set(OBJECT_FIELDS).issubset(set(row)):
                raise ValueError("Invalid object fields")
            for field in OBJECT_FIELDS[:4]:
                value = row[field]
                if not isinstance(value, str) or not value.strip() or len(value) > 128:
                    raise ValueError(f"Invalid object {field}")
            if (
                row["location"] not in (*TEAM_LOCATIONS, "GRIPPER", "UNKNOWN")
                or (row["home_location"] is not None and row["home_location"] not in STORAGE_SLOTS)
            ):
                raise ValueError("Use exact A1–A4 or B1–B4 storage slots for location and home_location")
            if row["object_id"] in clean:
                raise ValueError("Duplicate object_id")
            clean[row["object_id"]] = {k: row[k] for k in OBJECT_FIELDS}
        for field in ("location", "home_location"):
            slots = [row[field] for row in clean.values() if row[field] in STORAGE_SLOTS]
            if len(slots) != len(set(slots)):
                raise ValueError(f"More than one object uses the same {field} slot")
        with self.lock:
            if self.pending and not body.get("allow_busy_home_sync"):
                # Allow updating home_location metadata from Main PC when no conflicting task
                if arm_state and arm_state.get("active_request_id"):
                    raise ValueError("Wait for the current task before replacing inventory")
            self.snapshot = {"objects": list(clean.values()), "received_at": time.time()}
            self.publish(self.snapshot)
            return copy.deepcopy(self.snapshot)

    def query(self, object_id=""):
        with self.lock:
            return [
                dict(row)
                for row in (self.snapshot or {}).get("objects", [])
                if not object_id or row["object_id"] == object_id
            ]

    def reserve(self, request, status):
        """Bind the HTTP request to this executor and the exact plan it may authorize."""
        with self.lock:
            rid = request["request_id"]
            if rid in self.seen:
                raise ValueError("Request ID already dispatched in this session")
            if self.pending:
                raise ValueError("Wait for the current task to finish")
            if status.get("state") != "IDLE" or not status.get("boot_id"):
                raise ValueError("Arm must report IDLE")
            if status.get("simulated") is not True and not self.allow_motion:
                raise ValueError("Physical authorization is disabled")
            plan = copy.deepcopy(request)
            command = plan["command"]
            if command == "retrieve":
                # Legacy alias: map single-item retrieve from Workbrench to `store`
                oid = plan.pop("object_id")
                rows = self.query(oid)
                if len(rows) != 1:
                    raise ValueError("Publish the selected object's inventory first")
                row = rows[0]
                if plan.get("user_id") and plan.get("user_id") != row["owner"]:
                    raise ValueError("Selected user does not own this object")
                home = row["home_location"]
                if not home or home not in STORAGE_SLOTS:
                    raise ValueError("Retrieve requires an assigned storage slot home_location")
                plan["command"] = "store"
                plan["object_ids"] = [oid]
                command = "store"

            if command in ("pick", "place", "handover"):
                rows = self.query(plan["object_id"])
                if len(rows) != 1:
                    raise ValueError("Publish the selected object's inventory first")
                row = rows[0]
                if plan.get("user_id") and plan.get("user_id") != row["owner"]:
                    raise ValueError("Selected user does not own this object")
                if command in ("pick", "handover") and plan["source_location"] not in PICK_ALLOWED_LOCATIONS:
                    raise ValueError("pick/handover source_location must be A1–A4 or B1–B4")
                if command in ("place", "handover") and plan["target_location"] not in PLACE_ALLOWED_LOCATIONS:
                    raise ValueError("place/handover target_location must be Workbrench, Place_L, or Place_R")
                expected_source = "GRIPPER" if command == "place" else plan["source_location"]
                if row["location"] != expected_source:
                    raise ValueError(
                        f"Inventory location is {row['location']}, expected {expected_source}"
                    )
            elif command == "store":
                if not self.snapshot or not self.snapshot.get("objects"):
                    raise ValueError("Publish inventory before running store")
                for oid in plan.get("object_ids") or ():
                    if not self.query(oid):
                        raise ValueError(f"Unknown object_id in store request: {oid}")

            self.pending = {
                "plan": plan,
                "boot_id": status["boot_id"],
                "expires": time.monotonic() + request.get("timeout_sec", DEFAULT_ACTION_TIMEOUT_SEC) + 10,
                "accepted": False,
            }
            self.seen[rid] = None
            if len(self.seen) > 1024:
                self.seen.popitem(last=False)
            return copy.deepcopy(plan)

    def authorize(self, boot_id, request):
        with self.lock:
            task = self.pending
            if (
                not self.allow_motion
                or not task
                or task["boot_id"] != boot_id
                or task["plan"] != request
                or time.monotonic() >= task["expires"]
            ):
                return False, "No matching authorized LAN test request"
            if not task["accepted"]:
                return False, "PENDING"
            return True, ""

    def _set_object_location_locked(self, obj_id, location):
        if not self.snapshot or not obj_id:
            return False
        for row in self.snapshot["objects"]:
            if row["object_id"] == obj_id:
                row["location"] = location if location in (*TEAM_LOCATIONS, "GRIPPER") else "UNKNOWN"
                return True
        return False

    def observe_state(self, state):
        with self.lock:
            task = self.pending
            if task and (
                task["boot_id"] != state.get("boot_id")
                or time.monotonic() >= task["expires"]
            ):
                self._finish_pending_locked("UNKNOWN" if task["accepted"] else None)

    def observe_event(self, event):
        with self.lock:
            if not self.snapshot:
                return
            kind = event.get("event")
            dirty = False
            if kind == "workspace_scanned" and event.get("location") == WORKTOP:
                for oid in event.get("recognized_objects") or ():
                    dirty |= self._set_object_location_locked(oid, WORKTOP)
            elif kind == "pick_completed" and event.get("object_id"):
                dirty |= self._set_object_location_locked(event["object_id"], "GRIPPER")
            elif kind == "place_completed" and event.get("verified") is True and event.get("object_id"):
                dirty |= self._set_object_location_locked(
                    event["object_id"], event.get("target_location")
                )

            task = self.pending
            if (
                not task
                or task["boot_id"] != event.get("boot_id")
                or task["plan"]["request_id"] != event.get("request_id")
            ):
                if dirty:
                    self.publish(self.snapshot)
                return

            if kind == "accepted":
                task["accepted"] = event.get("request") == task["plan"]
            if event.get("terminal"):
                err = event.get("error") or {}
                if err.get("code") == "OBJECT_NOT_FOUND":
                    self._finish_pending_locked("UNKNOWN")
                    return
                verified = event.get("simulated") is True or event.get("physical_completion") is True
                outcome = event.get("outcome")
                plan = task["plan"]
                if task["accepted"] and verified and outcome == "SUCCEEDED":
                    if plan["command"] in ("store", "home"):
                        self.pending = None
                        if dirty:
                            self.publish(self.snapshot)
                    else:
                        expected = (
                            "GRIPPER" if plan["command"] == "pick" else plan.get("target_location")
                        )
                        location = event.get("object_location")
                        self._finish_pending_locked(
                            location if location is not None and location == expected else "UNKNOWN"
                        )
                elif task["accepted"] and outcome == "ABORTED":
                    ret_to = event.get("returned_to")
                    self._finish_pending_locked(ret_to if ret_to else None)
                else:
                    self._finish_pending_locked("UNKNOWN" if task["accepted"] else None)
                return

            if dirty:
                self.publish(self.snapshot)

    def _finish_pending_locked(self, location):
        plan = self.pending["plan"] if self.pending else {}
        obj = plan.get("object_id")
        self.pending = None
        if obj and location is not None:
            if self._set_object_location_locked(obj, location):
                self.publish(self.snapshot)

    def inventory_service(self, req, res):
        if req.action not in ("objects", "status"):
            res.error = "Only object inventory queries are supported on robot mirror"
        else:
            res.result_json = json.dumps({"objects": self.query(req.item)}, ensure_ascii=False)
            res.ok = True
        return res

    def authorization_service(self, req, res):
        try:
            res.ok, res.error = self.authorize(req.boot_id, json.loads(req.request_json))
        except (ValueError, TypeError):
            res.error = "Invalid request JSON"
        return res
