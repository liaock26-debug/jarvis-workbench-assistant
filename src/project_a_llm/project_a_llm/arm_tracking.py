"""Durable arm receipts for both simulated and cross-device physical arms."""
import json

from project_a_arm_node.protocol import STORAGE_SLOTS, VALID_LOCATIONS, WORKTOP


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
        self.db.execute("UPDATE objects SET location=? WHERE object_id=?", (where, oid))
        return where

    def _finish_store(self, request, event, confirmed):
        summary = event.get("store_result")
        if not isinstance(summary, dict) or not isinstance(summary.get("stored_objects"), list):
            return "MISSING_VERIFIED_MILESTONE" if event.get("outcome") == "SUCCEEDED" else None
        error = None
        can_recover = event.get("outcome") == "SUCCEEDED" and (
            event.get("physical_completion") is True or event.get("simulated") is True
        )
        for item in summary["stored_objects"]:
            if not isinstance(item, dict):
                error = "DATABASE_LOCATION_CONFLICT"
                continue
            oid, target = item.get("object_id"), item.get("target_location")
            if not isinstance(oid, str) or not oid:
                error = "DATABASE_LOCATION_CONFLICT"
                continue
            registered = self.db.execute(
                "SELECT location, home_location FROM objects WHERE object_id=?", (oid,)
            ).fetchone()
            if (not registered or item.get("source_location") != WORKTOP or target not in STORAGE_SLOTS
                    or (request.get("object_ids") and oid not in request["object_ids"])
                    or (oid in confirmed and confirmed[oid] != target)
                    or (oid not in confirmed and registered["home_location"] != target)):
                error = "DATABASE_LOCATION_CONFLICT"
                continue
            if oid not in confirmed or registered["location"] != target:
                if not can_recover or event.get("held_object") == oid:
                    error = error or "MISSING_VERIFIED_MILESTONE"
                    continue
                occupied = self.db.execute(
                    "SELECT 1 FROM objects WHERE location=? AND object_id<>?", (target, oid)
                ).fetchone()
                if occupied:
                    error = "DATABASE_LOCATION_CONFLICT"
                    continue
                self.db.execute("UPDATE objects SET location=? WHERE object_id=?", (target, oid))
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
                    (oid, WORKTOP),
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
                error = None
                if cmd == "place":
                    if location != "GRIPPER":
                        error = "DATABASE_SOURCE_CONFLICT"
                elif cmd in ("pick", "handover"):
                    if location is None or location not in (req.get("source_location"), "UNKNOWN"):
                        error = "DATABASE_SOURCE_CONFLICT"
                receipt = dict(
                    schema_version="1.0",
                    boot_id=boot,
                    request_id=rid,
                    command=cmd,
                    simulated=simulated,
                    execution="tracking_error" if error else "running",
                    error=error,
                    database_location=location,
                    terminal=bool(error),
                )
                self.db.execute(
                    "INSERT INTO arm_receipts VALUES (?,?,?,?,?,?,?)",
                    (
                        boot,
                        rid,
                        json.dumps(req, ensure_ascii=False),
                        seq,
                        location,
                        int(bool(error)),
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

            if kind == "workspace_scanned" and event.get("location") == WORKTOP:
                rec_ids = [str(x) for x in (event.get("recognized_objects") or [])]
                for rec_oid in rec_ids:
                    self.db.execute(
                        "UPDATE objects SET location=? WHERE object_id=? AND location<>'GRIPPER'",
                        (WORKTOP, rec_oid),
                    )
                if not req.get("object_ids"):
                    if rec_ids:
                        placeholders = ",".join("?" for _ in rec_ids)
                        self.db.execute(
                            f"UPDATE objects SET location='UNKNOWN' WHERE location=? AND object_id NOT IN ({placeholders})",
                            (WORKTOP, *rec_ids),
                        )
                    else:
                        self.db.execute(
                            "UPDATE objects SET location='UNKNOWN' WHERE location=?",
                            (WORKTOP,),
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
                    self.db.execute(
                        "UPDATE objects SET location=? WHERE object_id=? AND location='UNKNOWN'",
                        (found_loc, found_oid),
                    )
                    if req.get("object_id") == found_oid:
                        location = found_loc

            elif kind == "pick_completed":
                picked_oid = event.get("object_id") or req.get("object_id")
                if picked_oid:
                    changed = self.db.execute(
                        "UPDATE objects SET location='GRIPPER' WHERE object_id=?",
                        (picked_oid,),
                    )
                    if changed.rowcount != 1 and cmd in ("pick", "handover"):
                        error = "DATABASE_LOCATION_CONFLICT"
                    elif req.get("object_id") == picked_oid:
                        location = "GRIPPER"

            elif kind == "place_completed" and event.get("verified") is True:
                placed_oid = event.get("object_id") or req.get("object_id")
                dst = event.get("target_location")
                if dst not in VALID_LOCATIONS:
                    raise ValueError(f"Unknown verified destination: {dst}")
                if (
                    cmd in ("place", "handover")
                    and not event.get("abort_return")
                    and dst != req.get("target_location")
                ):
                    raise ValueError("Arm destination does not match request")
                if placed_oid:
                    changed = self.db.execute(
                        "UPDATE objects SET location=? WHERE object_id=?",
                        (dst, placed_oid),
                    )
                    if changed.rowcount != 1 and cmd in ("place", "handover"):
                        error = "DATABASE_LOCATION_CONFLICT"
                    elif req.get("object_id") == placed_oid:
                        location = dst
                    elif cmd == "store" and not event.get("abort_return") and changed.rowcount == 1:
                        stored_locations[placed_oid] = dst

            elif kind == "task_completed":
                outcome = event.get("outcome")
                err_obj = event.get("error")
                err_code = err_obj.get("code") if isinstance(err_obj, dict) else None
                oid = req.get("object_id")

                if oid:
                    cur_loc = self._object_location(oid)
                    trusted = self._arm_safe_location(oid, event)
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
                            self.db.execute("UPDATE objects SET location=? WHERE object_id=?", (back, oid))
                            cur_loc = back
                    elif err_code in ("OBJECT_NOT_FOUND", "ITEM_NOT_IN_AREA") and event.get("held_object") != oid:
                        # Camera confirmed the requested slot does not contain the item.
                        self.db.execute(
                            "UPDATE objects SET location='UNKNOWN' WHERE object_id=? AND location=?",
                            (oid, req.get("source_location")),
                        )
                        cur_loc = self._object_location(oid)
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
