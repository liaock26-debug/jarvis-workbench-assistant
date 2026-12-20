"""Durable arm receipts for both simulated and cross-device physical arms.

The database follows the arm: what its camera saw and what it verifiably did replaces the record, and a record that
says otherwise never stops or fails a task. Only a finished task without its evidence is an error here.
"""
import json

from project_a_arm_node.protocol import STORAGE_SLOTS, VALID_LOCATIONS, WORKTOP
from project_a_llm.inventory import rehome, settle


class ArmTracking:
    def __init__(self, db):
        self.db = db
        with db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS arm_receipts ("
                "boot TEXT, request_id TEXT, request TEXT, seq INTEGER, "
                "location TEXT, terminal INTEGER, receipt TEXT, "
                "PRIMARY KEY(boot,request_id))"
            )
            # A restarted tracker cannot prove what happened while it was offline.
            self.abandon("TRACKER_RESTARTED")

    def abandon(self, reason):
        receipts = []
        with self.db:
            for row in self.db.execute("SELECT * FROM arm_receipts WHERE terminal=0").fetchall():
                req = json.loads(row["request"])
                obj = req.get("object_id")
                if obj:
                    self.db.execute("UPDATE objects SET location='UNKNOWN' WHERE object_id=?", (obj,))
                else:
                    self.db.execute("UPDATE objects SET location='UNKNOWN' WHERE location='GRIPPER'")
                receipt = dict(
                    schema_version="1.0",
                    boot_id=row["boot"],
                    request_id=row["request_id"],
                    simulated=True,
                    execution="uncertain",
                    error=reason,
                    terminal=True,
                    database_location="UNKNOWN" if obj else None,
                    physical_completion=False,
                )
                self.db.execute(
                    "UPDATE arm_receipts SET terminal=1,receipt=? WHERE boot=? AND request_id=?",
                    (json.dumps(receipt, ensure_ascii=False), row["boot"], row["request_id"]),
                )
                receipts.append(receipt)
        return receipts

    def busy(self):
        return (
            self.db.execute("SELECT 1 FROM arm_receipts WHERE terminal=0 LIMIT 1").fetchone()
            is not None
        )

    def _object_location(self, oid):
        if not oid:
            return None
        row = self.db.execute("SELECT location FROM objects WHERE object_id=?", (oid,)).fetchone()
        return row[0] if row else None

    def _arm_safe_location(self, oid, event):
        """Real-arm contract: an arm_safe failure names where the item is now (event.object_location),
        e.g. source after GRASP_MISSED or after a full target (error.returned_to), UNKNOWN after
        ITEM_NOT_IN_AREA / ITEM_LOST_IN_TRANSIT. Apply it; returns the location or None."""
        err = event.get("error")
        where = event.get("object_location")
        if (not oid or not isinstance(err, dict) or err.get("arm_safe") is not True
                or event.get("held_object") == oid or (err.get("object_id") not in (None, oid))
                or not (where in VALID_LOCATIONS or where == "UNKNOWN")):
            return None
        settle(self.db, oid, where)
        return where

    def reconcile_gripper(self, held):
        """An idle arm says what it holds; a record that disagrees is corrected. Returns True on a change."""
        with self.db:
            changed = self.db.execute("UPDATE objects SET location='UNKNOWN' WHERE location='GRIPPER' AND object_id<>?",
                                      (held or "",)).rowcount
            if held:
                changed += self.db.execute("UPDATE objects SET location='GRIPPER' WHERE object_id=? AND location<>'GRIPPER'",
                                           (held,)).rowcount
        return bool(changed)

    def _finish_store(self, request, event, confirmed):
        summary = event.get("store_result")
        if not isinstance(summary, dict) or not isinstance(summary.get("stored_objects"), list):
            return "MISSING_VERIFIED_MILESTONE" if event.get("outcome") == "SUCCEEDED" else None
        error, area = None, request.get("source_location") or WORKTOP
        can_recover = event.get("outcome") == "SUCCEEDED" and (
            event.get("physical_completion") is True or event.get("simulated") is True
        )
        for item in summary["stored_objects"]:
            oid, target = (item.get("object_id"), item.get("target_location")) if isinstance(item, dict) else (None, None)
            if not isinstance(oid, str) or not oid or target not in STORAGE_SLOTS:
                error = "MISSING_VERIFIED_MILESTONE"
                continue
            if oid in confirmed:
                continue  # its own place_completed event already settled it
            if not can_recover or event.get("held_object") == oid:
                error = error or "MISSING_VERIFIED_MILESTONE"
                continue
            settle(self.db, oid, target)  # wherever the record had it, the arm reports it put away there
            confirmed[oid] = target

        skipped_objects = summary.get("skipped_objects")
        for skipped in skipped_objects if isinstance(skipped_objects, list) else ():
            if not isinstance(skipped, dict):
                continue
            oid = skipped.get("object_id")
            if (skipped.get("reason") in ("NOT_ON_WORKTOP", "ITEM_NOT_IN_AREA", "OBJECT_NOT_FOUND") and isinstance(oid, str)
                    and oid and oid not in confirmed):
                self.db.execute(
                    "UPDATE objects SET location='UNKNOWN' WHERE object_id=? AND location=?",
                    (oid, area),
                )
            elif (skipped.get("reason") == "ITEM_LOST_IN_TRANSIT" and isinstance(oid, str)
                    and oid and oid not in confirmed):
                # Grasped, then not in the gripper on arrival: nobody knows where it is.
                self.db.execute("UPDATE objects SET location='UNKNOWN' WHERE object_id=?", (oid,))
            # GRASP_MISSED / AREA_FULL: the item was never carried away, so its record stays.
        return error

    def consume(self, event):
        if event.get("schema_version") != "1.0":
            return None
        boot = event.get("boot_id")
        rid = event.get("request_id")
        seq = event.get("seq")
        if not boot or not rid or seq is None:
            return None
        simulated = bool(event.get("simulated", False))

        with self.db:
            row = self.db.execute(
                "SELECT * FROM arm_receipts WHERE boot=? AND request_id=?", (boot, rid)
            ).fetchone()
            if row and seq <= row["seq"]:
                return json.loads(row["receipt"]) if row["receipt"] else None

            if event["event"] == "accepted" and not row:
                req = event["request"]
                cmd = req["command"]
                oid = req.get("object_id")
                location = self._object_location(oid)
                receipt = dict(
                    schema_version="1.0",
                    boot_id=boot,
                    request_id=rid,
                    command=cmd,
                    simulated=simulated,
                    execution="running",
                    error=None,
                    database_location=location,
                    terminal=False,
                )
                self.db.execute(
                    "INSERT INTO arm_receipts VALUES (?,?,?,?,?,?,?)",
                    (
                        boot,
                        rid,
                        json.dumps(req, ensure_ascii=False),
                        seq,
                        location,
                        0,
                        json.dumps(receipt, ensure_ascii=False),
                    ),
                )
                return receipt

            if not row or row["terminal"]:
                return json.loads(row["receipt"]) if row and row["receipt"] else None

            req = json.loads(row["request"])
            prev_receipt = json.loads(row["receipt"]) if row["receipt"] else {}
            cmd = req["command"]
            location = row["location"]
            kind = event["event"]
            error = None
            object_found_flag = bool(prev_receipt.get("object_found", False))
            scan_summary = prev_receipt.get("workspace_scan")
            stored_locations = prev_receipt.get("database_locations", {})
            home_changed = prev_receipt.get("home_changed")

            if kind == "workspace_scanned" and event.get("location") == (req.get("source_location") or WORKTOP):
                area = event["location"]
                rec_ids = [str(x) for x in (event.get("recognized_objects") or [])]
                for rec_oid in rec_ids:
                    self.db.execute(
                        "UPDATE objects SET location=? WHERE object_id=? AND location<>'GRIPPER'",
                        (area, rec_oid),
                    )
                if not req.get("object_ids"):
                    if rec_ids:
                        placeholders = ",".join("?" for _ in rec_ids)
                        self.db.execute(
                            f"UPDATE objects SET location='UNKNOWN' WHERE location=? AND object_id NOT IN ({placeholders})",
                            (area, *rec_ids),
                        )
                    else:
                        self.db.execute(
                            "UPDATE objects SET location='UNKNOWN' WHERE location=?",
                            (area,),
                        )
                scan_summary = {
                    "is_empty": bool(event.get("is_empty")),
                    "recognized_objects": rec_ids,
                    "unknown_objects": event.get("unknown_objects") or [],
                }

            elif kind == "object_found":
                object_found_flag = True
                found_oid = event.get("object_id") or req.get("object_id")
                found_loc = event.get("location") or req.get("source_location")
                if found_oid and found_loc in VALID_LOCATIONS:
                    settle(self.db, found_oid, found_loc)  # seen there: whatever the record said
                    if req.get("object_id") == found_oid:
                        location = found_loc

            elif kind == "pick_completed":
                picked_oid = event.get("object_id") or req.get("object_id")
                if picked_oid:
                    settle(self.db, picked_oid, "GRIPPER")
                    if req.get("object_id") == picked_oid:
                        location = "GRIPPER"

            elif kind == "place_completed" and event.get("verified") is True:
                placed_oid = event.get("object_id") or req.get("object_id")
                dst = event.get("target_location")
                if dst not in VALID_LOCATIONS:
                    raise ValueError(f"Unknown verified destination: {dst}")
                if placed_oid:
                    settle(self.db, placed_oid, dst)
                    if req.get("object_id") == placed_oid:
                        location = dst
                        if not event.get("abort_return") and dst == req.get("target_location"):
                            # 「把筆放到 A3」 was asked for and done: from now on A3 is its slot.
                            home_changed = rehome(self.db, placed_oid, dst) or home_changed
                    elif cmd == "store" and not event.get("abort_return"):
                        stored_locations[placed_oid] = dst

            elif kind == "task_completed":
                outcome = event.get("outcome")
                err_obj = event.get("error")
                err_code = err_obj.get("code") if isinstance(err_obj, dict) else None
                oid = req.get("object_id")

                if oid and (known := self._object_location(oid)) is not None:
                    cur_loc = known
                    missed = (err_code in ("OBJECT_NOT_FOUND", "ITEM_NOT_IN_AREA", "WRONG_OBJECT_IN_SLOT")
                              and event.get("held_object") != oid)
                    trusted = None if missed else self._arm_safe_location(oid, event)
                    if trusted:
                        cur_loc = trusted
                    elif err_code == "ITEM_LOST_IN_TRANSIT" and event.get("held_object") != oid:
                        # Grasped but gone on arrival: location unknown, wherever it was recorded.
                        self.db.execute("UPDATE objects SET location='UNKNOWN' WHERE object_id=?", (oid,))
                        cur_loc = "UNKNOWN"
                    elif err_code in ("GRASP_MISSED", "GRASP_FAILED") and event.get("held_object") != oid:
                        # The fingers closed on nothing: the item is still where it was picked from.
                        back = event.get("object_location") or req.get("source_location")
                        if cur_loc == "GRIPPER" and back in VALID_LOCATIONS:
                            settle(self.db, oid, back)
                            cur_loc = back
                    elif missed:
                        # Not seen where the arm looked. A record of another place, not looked at yet, stays.
                        self.db.execute(
                            "UPDATE objects SET location='UNKNOWN' WHERE object_id=? AND location=?",
                            (oid, req.get("source_location")),
                        )
                        cur_loc = self._object_location(oid)
                        other = err_obj.get("looks_like") or err_obj.get("observed_object_id")
                        if other and other != oid and self._object_location(other) not in (None, "GRIPPER"):
                            settle(self.db, other, req["source_location"])  # what the camera saw there instead
                    elif event.get("held_object") == oid:
                        self.db.execute(
                            "UPDATE objects SET location='GRIPPER' WHERE object_id=?",
                            (oid,),
                        )
                        cur_loc = "GRIPPER"
                    elif outcome == "ABORTED":
                        ret_to = event.get("returned_to")
                        if ret_to and cur_loc != ret_to:
                            cur_loc = "UNKNOWN"
                            self.db.execute(
                                "UPDATE objects SET location='UNKNOWN' WHERE object_id=?",
                                (oid,),
                            )
                        elif not ret_to and cur_loc == "GRIPPER":
                            cur_loc = "UNKNOWN"
                            self.db.execute(
                                "UPDATE objects SET location='UNKNOWN' WHERE object_id=?",
                                (oid,),
                            )
                    elif cur_loc == "GRIPPER" or (
                        outcome not in ("SUCCEEDED", "ABORTED")
                        and err_code not in ("CAMERA_TIMEOUT", "WRONG_OBJECT_IN_SLOT", "GRASP_FAILED", "SINGULARITY", "CONTROL_DEVIATION", "TIMEOUT",
                                             "GRASP_MISSED", "AREA_FULL", "WORKTOP_FULL", "GRASP_REFUSED",
                                             "PERCEPTION_NOT_READY", "LOCATION_NOT_TAUGHT")
                        and event.get("object_location") != cur_loc
                    ):
                        # Released or stopped mid-flight without confirmed placement.
                        self.db.execute(
                            "UPDATE objects SET location='UNKNOWN' WHERE object_id=?",
                            (oid,),
                        )
                        cur_loc = "UNKNOWN"
                    location = cur_loc

                    if outcome == "SUCCEEDED" and cmd in ("pick", "place", "handover"):
                        expected = "GRIPPER" if cmd == "pick" else req["target_location"]
                        if location != expected:
                            error = error or "MISSING_VERIFIED_MILESTONE"

                elif cmd == "store":
                    error = self._finish_store(req, event, stored_locations)
                    # The arm stops at the first failed item and names it (error.object_id).
                    failed_oid = err_obj.get("object_id") if isinstance(err_obj, dict) else None
                    if failed_oid:
                        self._arm_safe_location(failed_oid, event)
                    if "held_object" in event and event["held_object"] is None:
                        self.db.execute(
                            "UPDATE objects SET location='UNKNOWN' WHERE location='GRIPPER'"
                        )
                    location = next(iter(stored_locations.values())) if len(stored_locations) == 1 else None

            terminal = kind == "task_completed" or bool(error)
            outcome_val = event.get("outcome")
            if terminal:
                if error:
                    exec_state = "tracking_error"
                elif outcome_val == "SUCCEEDED":
                    exec_state = "completed"
                elif outcome_val == "ABORTED":
                    exec_state = "aborted"
                else:
                    exec_state = "failed"
            else:
                exec_state = "running"

            receipt = dict(
                schema_version="1.0",
                boot_id=boot,
                request_id=rid,
                command=cmd,
                simulated=simulated,
                execution=exec_state,
                outcome=outcome_val,
                error=error or event.get("error"),
                database_location=location,
                object_found=object_found_flag,
                terminal=terminal,
                milestone=kind,
                physical_completion=bool(event.get("physical_completion", False)),
            )
            if scan_summary is not None:
                receipt["workspace_scan"] = scan_summary
            if home_changed:
                receipt["home_changed"] = home_changed
            if cmd == "store":
                receipt["database_locations"] = stored_locations
            if event.get("store_result") is not None:
                receipt["store_result"] = event["store_result"]
            if event.get("returned_to") is not None:
                receipt["returned_to"] = event["returned_to"]
            # Perception ladder (verify/areas): what the camera checked, and a look command's areas.
            for key in ("perception", "look"):
                if event.get(key) is not None:
                    receipt[key] = event[key]

            self.db.execute(
                "UPDATE arm_receipts SET seq=?,location=?,terminal=?,receipt=? WHERE boot=? AND request_id=?",
                (seq, location, int(terminal), json.dumps(receipt, ensure_ascii=False), boot, rid),
            )
            return receipt
