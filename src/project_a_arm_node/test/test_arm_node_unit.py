"""Unit tests for Arm API v1 contract: zones, camera checks, store, stop/resume/abort, SQLite sync & LAN."""
import threading
import time
import urllib.error
import urllib.request

import pytest

from project_a_arm_node.driver_base import ArmHardwareDriver, DryRunDriver
from project_a_arm_node.lan_http import LanEventHub, create_lan_http_server, is_allowed_lan_ip
from project_a_arm_node.protocol import (
    ProtocolError, VALID_LOCATIONS, build_command, build_control, validate_message,
)
from project_a_arm_node.remote_cli import RemoteArmClient, main as cli_main
from project_a_arm_node.robot_executor import ArmExecutor


class FastPhysicalMockDriver(ArmHardwareDriver):
    """Simulates a teammate's physical TM5 driver (`is_physical = True`)."""

    is_physical = True

    def __init__(self, worktop_items=(), unknown_items=()):
        self.calls = []
        self.worktop_items = list(worktop_items)
        self.unknown_items = list(unknown_items)

    def scan_workspace(self, location, known_object_ids, ctx):
        self.calls.append(("scan_workspace", location))
        ctx.sleep(0.02)
        return {
            "recognized_objects": list(self.worktop_items),
            "unknown_objects": [{"label": u, "location": location} for u in self.unknown_items],
            "evidence": {"method": "tm_vision", "location": location},
        }

    def verify_source(self, object_id, source_location, ctx):
        self.calls.append(("verify_source", object_id, source_location))
        ctx.sleep(0.02)
        return {"method": "tm_vision", "confidence": 0.99, "frame_id": "tm_base"}

    def approach_source(self, object_id, source_location, evidence, ctx):
        self.calls.append(("approach_source", source_location))
        ctx.sleep(0.02)

    def descend_pick(self, object_id, source_location, evidence, ctx):
        self.calls.append(("descend_pick", source_location))
        ctx.sleep(0.02)

    def grasp(self, object_id, source_location, ctx):
        self.calls.append(("grasp", object_id))
        ctx.sleep(0.02)

    def verify_grasp(self, object_id, source_location, ctx):
        self.calls.append(("verify_grasp", object_id))
        ctx.sleep(0.02)

    def lift(self, object_id, source_location, ctx):
        self.calls.append(("lift", object_id))
        ctx.sleep(0.02)

    def move_to_target(self, object_id, target_location, ctx):
        self.calls.append(("move_to_target", target_location))
        ctx.sleep(0.02)

    def descend_place(self, object_id, target_location, ctx):
        self.calls.append(("descend_place", target_location))
        ctx.sleep(0.02)

    def release(self, object_id, target_location, ctx):
        self.calls.append(("release", object_id))
        ctx.sleep(0.02)

    def verify_place(self, object_id, target_location, ctx):
        self.calls.append(("verify_place", target_location))
        ctx.sleep(0.02)

    def retreat(self, object_id, target_location, ctx):
        self.calls.append(("retreat", target_location))
        ctx.sleep(0.02)

    def home(self, ctx):
        self.calls.append(("home",))
        ctx.sleep(0.02)


def wait_until(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError("Condition timed out")


def make_fast_executor(**kwargs):
    events = []
    drv = DryRunDriver()
    drv.configure({"vision_sec": 0.03, "motion_sec": 0.04, "gripper_sec": 0.03})
    ex = ArmExecutor(driver=drv, publish_event=events.append, **kwargs)
    return ex, drv, events


def test_protocol_validation_and_zone_restrictions():
    cmd = build_command("handover", object_id="P01", source_location="A1", target_location="Workbrench")
    assert cmd["command"] == "handover"
    assert cmd["timeout_sec"] == 120
    assert build_command("home", timeout_sec=12)["timeout_sec"] == 12

    store_all = build_command("store")
    assert store_all["command"] == "store"
    assert "object_ids" not in store_all

    store_sub = build_command("store", object_ids=["P01", "CT01"])
    assert store_sub["object_ids"] == ["P01", "CT01"]

    # The command decides: any known place may be the source or the target, the camera checks the rest.
    for place in VALID_LOCATIONS:
        assert build_command("pick", object_id="P01", source_location=place)["source_location"] == place
        assert build_command("place", object_id="P01", target_location=place)["target_location"] == place
        for other in VALID_LOCATIONS:
            carry = build_command("handover", object_id="P01", source_location=place, target_location=other)
            assert (carry["source_location"], carry["target_location"]) == (place, other)
    # Only a blind sweep of a hand-over area stays refused: people put their own things there.
    with pytest.raises(ProtocolError):
        build_command("store", source_location="Place_L")
    with pytest.raises(ProtocolError) as ez:
        build_command("store", source_location="A1", object_ids=["P01"])
    assert ez.value.code == "INVALID_ZONE"

    with pytest.raises(ProtocolError) as e_unk:
        validate_message({**cmd, "target_location": "MARS"})
    assert e_unk.value.code == "UNKNOWN_LOCATION"

    with pytest.raises(ProtocolError) as e1:
        validate_message({**cmd, "extra": 1})
    assert e1.value.code == "INVALID_REQUEST"

    with pytest.raises(ProtocolError) as e2:
        validate_message({**cmd, "schema_version": "2.0"})
    assert e2.value.code == "UNSUPPORTED_VERSION"

    with pytest.raises(ProtocolError) as e3:
        validate_message({"schema_version": "1.0", "request_id": "x", "command": "fly", "sent_at": time.time()})
    assert e3.value.code == "INVALID_COMMAND"

    for c_name in ("stop", "resume", "abort"):
        ctrl = build_control(c_name)
        assert ctrl["command"] == c_name


def test_lan_ip_allowlist():
    assert is_allowed_lan_ip("127.0.0.1") is True
    assert is_allowed_lan_ip("::1") is True
    assert is_allowed_lan_ip("192.168.1.42") is True
    assert is_allowed_lan_ip("172.24.16.1") is True
    assert is_allowed_lan_ip("100.90.12.3") is True
    assert is_allowed_lan_ip("8.8.8.8") is False
    assert is_allowed_lan_ip("8.8.8.8", allow_public=True) is True


def test_handover_full_milestone_order_and_replay():
    ex, _, events = make_fast_executor(simulated=False)
    req = build_command(
        "handover",
        request_id="h-001",
        object_id="P01",
        source_location="A1",
        target_location="Place_R",
    )
    ack = ex.submit(req)
    assert ack["event"] == "accepted"
    wait_until(lambda: any(e["event"] == "task_completed" for e in events))

    kinds = [e["event"] for e in events]
    assert kinds[0] == "accepted"
    assert "object_found" in kinds
    assert "pick_completed" in kinds
    assert "place_completed" in kinds
    assert kinds[-1] == "task_completed"
    assert kinds.index("object_found") < kinds.index("pick_completed") < kinds.index("place_completed")

    final = events[-1]
    assert final["outcome"] == "SUCCEEDED"
    assert final["object_location"] == "Place_R"
    assert final["held_object"] is None
    assert final["physical_completion"] is False

    replay = ex.submit(req)
    assert replay["replayed"] is True
    assert replay["seq"] == final["seq"]
    assert replay["outcome"] == "SUCCEEDED"

    conflict = ex.submit({**req, "target_location": "Place_L"})
    assert conflict["event"] == "rejected"
    assert conflict["error"]["code"] == "ID_CONFLICT"


def test_physical_driver_sets_physical_completion_true():
    events = []
    drv = FastPhysicalMockDriver()
    ex = ArmExecutor(driver=drv, publish_event=events.append, simulated=False)
    req = build_command("handover", object_id="LEAD01", source_location="B2", target_location="Workbrench")
    ex.submit(req)
    wait_until(lambda: any(e["event"] == "task_completed" for e in events))
    final = events[-1]
    assert final["outcome"] == "SUCCEEDED"
    assert final["simulated"] is False
    assert final["physical_completion"] is True
    assert drv.calls[0] == ("verify_source", "LEAD01", "B2")
    assert drv.calls[-1] == ("retreat", "Workbrench")


def test_split_pick_place_home_and_gripper_guards():
    ex, _, events = make_fast_executor()
    ex.submit(build_command("pick", request_id="p1", object_id="E01", source_location="A4"))
    wait_until(lambda: ex.snapshot()["state"] == "IDLE" and ex.snapshot()["held_object"] == "E01")

    rej_home = ex.submit(build_command("home", request_id="h-bad"))
    assert rej_home["event"] == "rejected"
    assert rej_home["error"]["code"] == "GRIPPER_OCCUPIED"

    rej_place = ex.submit(build_command("place", request_id="pl-bad", object_id="P01", target_location="Workbrench"))
    assert rej_place["error"]["code"] == "NOT_HOLDING_OBJECT"

    ex.submit(build_command("place", request_id="pl-ok", object_id="E01", target_location="Place_L"))
    wait_until(lambda: ex.snapshot()["state"] == "IDLE" and ex.snapshot()["held_object"] is None)

    ex.submit(build_command("home", request_id="h-ok"))
    wait_until(lambda: any(e.get("request_id") == "h-ok" and e["event"] == "task_completed" for e in events))
    assert ex.snapshot()["state"] == "IDLE"


def test_object_not_found_returns_to_idle_and_marks_unknown():
    ex, drv, events = make_fast_executor()
    drv.configure({"fault": "object_not_found"})
    ex.submit(build_command("pick", request_id="miss-1", object_id="P01", source_location="A1"))
    wait_until(lambda: any(e.get("request_id") == "miss-1" and e["event"] == "task_completed" for e in events))
    term = next(e for e in events if e.get("request_id") == "miss-1" and e["event"] == "task_completed")
    assert term["outcome"] == "FAILED"
    assert term["error"]["code"] == "OBJECT_NOT_FOUND"
    assert term["object_location"] == "UNKNOWN"
    # Arm stays IDLE (healthy) so LLM can accept the user's next command without reset_fault
    assert ex.snapshot()["state"] == "IDLE"

    # Real camera/hardware timeout latches FAULT
    drv.configure({"fault": "camera_timeout"})
    ex.submit(build_command("pick", request_id="cam-err", object_id="E01", source_location="A4"))
    wait_until(lambda: ex.snapshot()["state"] == "FAULT")
    ex.submit(build_control("reset_fault", request_id="rf-1"), control=True)
    assert ex.snapshot()["state"] == "IDLE"


def test_store_empty_dynamic_home_and_unknown_objects():
    ex, drv, events = make_fast_executor()

    # 1. Empty Workbrench -> reports is_empty=True
    ex.submit(build_command("store", request_id="st-empty"))
    wait_until(lambda: any(e.get("request_id") == "st-empty" and e["event"] == "task_completed" for e in events))
    empty_term = next(e for e in events if e.get("request_id") == "st-empty" and e["event"] == "task_completed")
    assert empty_term["outcome"] == "SUCCEEDED"
    assert empty_term["store_result"]["is_empty"] is True
    assert empty_term["store_result"]["stored_objects"] == []

    # 2. Move P01 & CT01 to Workbrench, update CT01 home_location from B1 -> B3 (simulating user `set_home`),
    #    and inject an unknown object on Workbrench!
    ex.submit(build_command("handover", request_id="mv-p", object_id="P01", source_location="A1", target_location="Workbrench"))
    wait_until(lambda: ex.snapshot()["state"] == "IDLE" and drv.objects["P01"] == "Workbrench")
    ex.submit(build_command("handover", request_id="mv-c", object_id="CT01", source_location="B1", target_location="Workbrench"))
    wait_until(lambda: ex.snapshot()["state"] == "IDLE" and drv.objects["CT01"] == "Workbrench")

    # Sync updated SQLite home_location (CT01 -> B3)
    ex.update_inventory([
        {"object_id": "P01", "name": "筆", "owner": "U_A", "location": "Workbrench", "home_location": "A1"},
        {"object_id": "E01", "name": "橡皮擦", "owner": "U_A", "location": "A4", "home_location": "A4"},
        {"object_id": "CT01", "name": "立可帶", "owner": "U_B", "location": "Workbrench", "home_location": "B3"},
        {"object_id": "LEAD01", "name": "筆芯盒", "owner": "U_B", "location": "B2", "home_location": "B2"},
    ])
    drv.configure({"unknown_worktop_objects": ["MUG_UNKNOWN"]})

    # Store only CT01 first
    ex.submit(build_command("store", request_id="st-ct01", object_ids=["CT01"]))
    wait_until(lambda: any(e.get("request_id") == "st-ct01" and e["event"] == "task_completed" for e in events))
    ct_term = next(e for e in events if e.get("request_id") == "st-ct01" and e["event"] == "task_completed")
    assert ct_term["outcome"] == "SUCCEEDED"
    assert ct_term["store_result"]["stored_objects"] == [
        {"object_id": "CT01", "source_location": "Workbrench", "target_location": "B3"}
    ]
    assert len(ct_term["store_result"]["unknown_objects"]) == 1
    assert drv.objects["CT01"] == "B3"
    assert drv.objects["P01"] == "Workbrench"  # Untouched because object_ids=["CT01"]

    # Now store all remaining items on Workbrench -> P01 returns to A1, MUG_UNKNOWN reported
    ex.submit(build_command("store", request_id="st-all"))
    wait_until(lambda: any(e.get("request_id") == "st-all" and e["event"] == "task_completed" for e in events))
    all_term = next(e for e in events if e.get("request_id") == "st-all" and e["event"] == "task_completed")
    assert all_term["outcome"] == "SUCCEEDED"
    assert all_term["store_result"]["stored_objects"] == [
        {"object_id": "P01", "source_location": "Workbrench", "target_location": "A1"}
    ]
    assert all_term["store_result"]["unknown_objects"][0]["label"] == "MUG_UNKNOWN"
    assert drv.objects["P01"] == "A1"


def test_stop_pause_then_resume_and_stop_then_abort_put_back():
    events = []
    drv = DryRunDriver()
    drv.configure({"vision_sec": 0.02, "motion_sec": 0.35, "gripper_sec": 0.02})
    ex = ArmExecutor(driver=drv, publish_event=events.append)

    # 1. Pause (stop) mid-handover after grasp, then RESUME
    ex.submit(build_command("handover", request_id="pause-resume", object_id="P01", source_location="A1", target_location="Place_L"))
    wait_until(lambda: ex.snapshot()["held_object"] == "P01")

    pause_ev = ex.submit(build_control("stop", request_id="stop-1", sent_at=0), control=True)
    assert pause_ev["event"] == "control_completed"
    assert ex.snapshot()["state"] == "PAUSED"
    assert ex.snapshot()["held_object"] == "P01"

    resume_ev = ex.submit(build_control("resume", request_id="res-1"), control=True)
    assert resume_ev["event"] == "control_completed"
    wait_until(lambda: ex.snapshot()["state"] == "IDLE" and ex.snapshot()["held_object"] is None)
    done_ev = next(e for e in events if e.get("request_id") == "pause-resume" and e["event"] == "task_completed")
    assert done_ev["outcome"] == "SUCCEEDED"
    assert drv.objects["P01"] == "Place_L"

    # 2. Pause (stop) mid-handover while holding CT01, then ABORT ("放棄放回") -> returns CT01 to B1 & homes!
    ex.submit(build_command("handover", request_id="pause-abort", object_id="CT01", source_location="B1", target_location="Place_R"))
    wait_until(lambda: ex.snapshot()["held_object"] == "CT01")

    ex.submit(build_control("stop", request_id="stop-2"), control=True)
    assert ex.snapshot()["state"] == "PAUSED"

    drv.configure({"motion_sec": 0.04, "vision_sec": 0.02, "gripper_sec": 0.02})
    abort_ack = ex.submit(build_control("abort", request_id="ab-1"), control=True)
    assert abort_ack["event"] == "control_completed"

    wait_until(lambda: ex.snapshot()["state"] == "IDLE" and ex.snapshot()["held_object"] is None)
    aborted_task = next(e for e in events if e.get("request_id") == "pause-abort" and e["event"] == "task_completed")
    assert aborted_task["outcome"] == "ABORTED"
    assert aborted_task["returned_to"] == "B1"
    assert drv.objects["CT01"] == "B1"


def test_workbench_link_store_and_legacy_retrieve():
    from project_a_arm_node.workbench_link import WorkbenchLink

    snapshots = []
    mirror = WorkbenchLink(snapshots.append, allow_motion=True)
    mirror.replace({"objects": [{
        "object_id": "E01", "name": "橡皮擦", "owner": "U_A",
        "location": "Workbrench", "home_location": "A4",
    }]}, None)
    state = {"state": "IDLE", "boot_id": "boot", "simulated": False}
    request = {
        "schema_version": "1.0", "command": "retrieve", "request_id": "return-1",
        "object_id": "E01", "user_id": "U_A", "timeout_sec": 60, "sent_at": time.time(),
    }
    plan = mirror.reserve(request, state)
    assert plan["command"] == "store" and plan["object_ids"] == ["E01"]
    assert mirror.authorize("boot", plan) == (False, "PENDING")
    mirror.observe_event({"event": "accepted", "boot_id": "boot", "request_id": "return-1", "request": plan})
    assert mirror.authorize("boot", plan) == (True, "")
    mirror.observe_event({
        "event": "place_completed", "boot_id": "boot", "request_id": "return-1",
        "object_id": "E01", "target_location": "A4", "verified": True,
    })
    mirror.observe_event({
        "event": "task_completed", "boot_id": "boot", "request_id": "return-1",
        "terminal": True, "outcome": "SUCCEEDED", "physical_completion": True,
    })
    assert mirror.query("E01")[0]["location"] == "A4"


def run(ex, events, command, rid, **fields):
    ack = ex.submit(build_command(command, request_id=rid, **fields))
    assert ack["event"] == "accepted", ack
    wait_until(lambda: any(e.get("request_id") == rid and e["event"] == "task_completed" for e in events))
    return next(e for e in events if e.get("request_id") == rid and e["event"] == "task_completed")


def test_a_wrong_record_never_blocks_storing_when_the_slot_is_seen_empty():
    ex, drv, events = make_fast_executor()
    drv.reset_world({"P01": "Workbrench", "E01": "Place_L", "CT01": "B1", "LEAD01": "B2"})
    # The inventory is wrong: it has the eraser in A1, the slot of the pen.
    ex.update_inventory([
        {"object_id": "P01", "name": "筆", "owner": "U_A", "location": "Workbrench", "home_location": "A1"},
        {"object_id": "E01", "name": "橡皮擦", "owner": "U_A", "location": "A1", "home_location": "A4"},
    ])
    done = run(ex, events, "store", "st-wrong", object_ids=["P01"])
    assert done["store_result"]["stored_objects"] == [
        {"object_id": "P01", "source_location": "Workbrench", "target_location": "A1"}]
    rows = {row["object_id"]: row["location"] for row in ex.get_inventory_rows()}
    assert rows["P01"] == "A1" and rows["E01"] == "UNKNOWN"  # corrected, two items never share a slot


def test_a_slot_that_is_really_taken_or_cannot_be_seen_is_left_alone():
    ex, drv, events = make_fast_executor()
    drv.reset_world({"P01": "Workbrench", "E01": "A1", "CT01": "B1", "LEAD01": "B2"})
    rows = [
        {"object_id": "P01", "name": "筆", "owner": "U_A", "location": "Workbrench", "home_location": "A1"},
        {"object_id": "E01", "name": "橡皮擦", "owner": "U_A", "location": "A1", "home_location": "A4"},
    ]
    ex.update_inventory(rows)
    assert run(ex, events, "store", "st-full")["store_result"]["skipped_objects"][0]["reason"] == "HOME_OCCUPIED"
    blind = FastPhysicalMockDriver()  # no eyes: only then does the record decide
    ex2 = ArmExecutor(driver=blind, publish_event=events.append)
    ex2.update_inventory(rows)
    full = run(ex2, events, "handover", "ho-blind", object_id="P01", source_location="Workbrench", target_location="A1")
    assert full["error"]["code"] == "WORKTOP_FULL" and full["error"]["occupied_by"] == "E01"
    assert blind.calls == [] and ex2.snapshot()["state"] == "IDLE"


def test_handover_puts_an_item_into_the_slot_that_was_asked_for():
    ex, drv, events = make_fast_executor()
    for n, (source, target) in enumerate((("A1", "A3"), ("A3", "Workbrench"), ("Workbrench", "A2"), ("A2", "Place_L"),
                                          ("Place_L", "Place_R"), ("Place_R", "Workbrench"))):
        done = run(ex, events, "handover", f"any-{n}", object_id="P01", source_location=source, target_location=target)
        assert done["outcome"] == "SUCCEEDED" and drv.objects["P01"] == target


def test_workbench_link_follows_the_request_instead_of_refusing_it():
    from project_a_arm_node.workbench_link import WorkbenchLink

    state = {"state": "IDLE", "boot_id": "boot", "simulated": False}

    def reserve(source, target):
        mirror = WorkbenchLink(lambda _: None, allow_motion=True)
        mirror.replace({"objects": [{"object_id": "E01", "name": "橡皮擦", "owner": "U_A",
                                     "location": source, "home_location": "A4"}]}, None)
        return mirror.reserve(dict(command="handover", request_id=f"{source}-{target}", object_id="E01",
                                   source_location=source, target_location=target, timeout_sec=60), state)

    for source, target in (("Workbrench", "Place_L"), ("Workbrench", "A1"), ("Place_L", "Place_R"),
                           ("Place_R", "Workbrench"), ("A3", "A4")):
        assert reserve(source, target)["target_location"] == target

    published = []
    mirror = WorkbenchLink(published.append, allow_motion=True)
    mirror.replace({"objects": [
        {"object_id": "E01", "name": "橡皮擦", "owner": "U_A", "location": "Place_L", "home_location": "A4"},
        {"object_id": "P01", "name": "筆", "owner": "U_A", "location": "A4", "home_location": "A1"}]}, None)
    plan = mirror.reserve(dict(command="handover", request_id="r", object_id="E01", source_location="Workbrench",
                               target_location="A4", timeout_sec=60), state)
    assert plan["source_location"] == "Workbrench"  # the record says Place_L: the arm goes and looks
    mirror.observe_event({"event": "place_completed", "boot_id": "boot", "request_id": "r", "object_id": "E01",
                          "target_location": "A4", "verified": True})
    assert {row["object_id"]: row["location"] for row in mirror.query()} == {"E01": "A4", "P01": "UNKNOWN"}


def test_lan_http_sse_inventory_and_remote_cli():
    hub = LanEventHub()
    drv = DryRunDriver()
    drv.configure({"vision_sec": 0.03, "motion_sec": 0.04, "gripper_sec": 0.03})
    ex = ArmExecutor(driver=drv, publish_event=hub.record_event, simulated=False)
    hub.record_state(ex.snapshot())

    def submit_fn(raw, control=False):
        ev = ex.submit(raw, control=control)
        hub.record_state(ex.snapshot())
        return (409 if ev["event"] == "rejected" else 202), ev

    def put_inv(body):
        rows = ex.update_inventory(body["objects"], sync_driver_world=bool(body.get("sync_world")))
        hub.record_state(ex.snapshot())
        return {"objects": rows}

    server = create_lan_http_server(
        host="127.0.0.1",
        port=0,
        hub=hub,
        submit_fn=submit_fn,
        mode_label="unit_test",
        auth_token="secret123",
        inventory_get=ex.get_inventory_rows,
        inventory_put=put_inv,
    )
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()

    try:
        with urllib.request.urlopen(url + "/", timeout=2.0) as panel:
            assert panel.status == 200
            assert b"X-Arm-Token" in panel.read()
        with pytest.raises(urllib.error.HTTPError) as stream_unauth:
            urllib.request.urlopen(url + "/api/arm/v1/stream", timeout=2.0)
        assert stream_unauth.value.code == 401

        # CLI status + handover (A1 -> Workbrench) + dynamic home_location update + store (Workbrench -> A3)!
        assert cli_main(["--url", url, "--token", "secret123", "--json", "status"]) == 0
        assert cli_main([
            "--url", url, "--token", "secret123",
            "handover", "--object", "P01", "--source", "A1", "--target", "Workbrench",
        ]) == 0
        assert drv.objects["P01"] == "Workbrench"

        # Update P01 home_location to A3 over LAN API (simulating user `set_home` on Main PC)
        client = RemoteArmClient(url, token="secret123")
        st_code, _ = client.post("/api/arm/v1/inventory", {"objects": [
            {"object_id": "P01", "name": "筆", "owner": "U_A", "location": "Workbrench", "home_location": "A3"},
            {"object_id": "E01", "name": "橡皮擦", "owner": "U_A", "location": "A4", "home_location": "A4"},
            {"object_id": "CT01", "name": "立可帶", "owner": "U_B", "location": "B1", "home_location": "B1"},
            {"object_id": "LEAD01", "name": "筆芯盒", "owner": "U_B", "location": "B2", "home_location": "B2"},
        ]})
        assert st_code == 200

        # Run CLI store -> P01 returns to new home_location A3!
        assert cli_main(["--url", url, "--token", "secret123", "store"]) == 0
        assert drv.objects["P01"] == "A3"
    finally:
        hub.close()
        server.shutdown()
        server.server_close()
