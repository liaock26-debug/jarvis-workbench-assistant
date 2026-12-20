import sqlite3
import time
import uuid

import pytest

from project_a_arm_node.protocol import build_command, build_control
from project_a_arm_node.robot_executor import ArmExecutor
from project_a_arm_node.driver_base import DryRunDriver
from project_a_llm.arm_sim_core import ArmSimulator
from project_a_llm.arm_tracking import ArmTracking


@pytest.mark.parametrize('fault,expected,outcome', [
    ('none', 'Place_R', 'completed'),
    ('object_not_found', 'UNKNOWN', 'failed'),
    ('camera_timeout', 'A1', 'failed'),
    ('grasp_failed', 'A1', 'failed'),
    ('place_verification_failed', 'UNKNOWN', 'failed'),
])
def test_confirmed_milestones_and_camera_not_found_reconciliation(fault, expected, outcome):
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE objects(object_id TEXT PRIMARY KEY, location TEXT, home_location TEXT)')
    db.execute("INSERT INTO objects VALUES ('P01','A1','A1')")
    tracker = ArmTracking(db)
    clock = [0.0]
    receipts, events = [], []
    def receive(event):
        events.append(event)
        result = tracker.consume(event)
        if result:
            receipts.append(result)
    sim = ArmSimulator(publish=receive, clock=lambda: clock[0])
    sim.configure(dict(vision_sec=.1, motion_sec=.1, gripper_sec=.1, fault=fault))
    sim.submit(dict(schema_version='1.0', request_id=str(uuid.uuid4()), sent_at=time.time(),
        command='handover', object_id='P01', source_location='A1', target_location='Place_R'))
    assert db.execute('SELECT location FROM objects').fetchone()[0] == 'A1'
    for _ in range(100):
        clock[0] += .1
        sim.tick()
    assert receipts[-1]['execution'] == outcome
    assert db.execute('SELECT location FROM objects').fetchone()[0] == expected
    assert tracker.consume(events[-1]) == receipts[-1]
    assert not tracker.busy()


def test_cross_device_non_simulated_store_and_abort_sync_sqlite():
    """Verify ArmTracking syncs real/cross-device (`simulated=False`) store & abort events accurately."""
    db = sqlite3.connect(':memory:', check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE objects(object_id TEXT PRIMARY KEY, name TEXT, owner TEXT, location TEXT, home_location TEXT)')
    # Suppose SQLite thought P01 was still in A1 and E01 was on Workbrench,
    # while physically P01 was placed on Workbrench by hand and E01 was taken away!
    # Also user changed P01's default home_location to A3.
    db.execute("INSERT INTO objects VALUES ('P01','筆','U_A','A1','A3')")
    db.execute("INSERT INTO objects VALUES ('E01','橡皮擦','U_A','Workbrench','A4')")
    db.execute("INSERT INTO objects VALUES ('CT01','立可帶','U_B','B1','B1')")
    tracker = ArmTracking(db)

    events_q = []
    receipts = []
    drv = DryRunDriver()
    drv.configure({"vision_sec": 0.02, "motion_sec": 0.03, "gripper_sec": 0.02})
    drv.reset_world({"P01": "Workbrench", "E01": "UNKNOWN", "CT01": "B1", "LEAD01": "B2"})
    ex = ArmExecutor(
        driver=drv,
        publish_event=events_q.append,
        simulated=False,
    )
    rows = [dict(r) for r in db.execute("SELECT * FROM objects").fetchall()]
    ex.update_inventory(rows)

    def drain():
        while events_q:
            ev = events_q.pop(0)
            rec = tracker.consume(ev)
            if rec:
                receipts.append(rec)

    # 1. Run `store` -> reconciles E01 -> UNKNOWN, sees P01 on Workbrench, stores P01 into new home A3!
    ex.submit(build_command("store", request_id="lan-store-1"))
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        drain()
        if receipts and receipts[-1].get("request_id") == "lan-store-1" and receipts[-1].get("terminal"):
            break
        time.sleep(0.02)
    assert receipts[-1]["execution"] == "completed"
    assert receipts[-1]["simulated"] is False
    assert receipts[-1]["database_locations"] == {"P01": "A3"}
    assert receipts[-1]["database_location"] == "A3"
    assert db.execute("SELECT location FROM objects WHERE object_id='P01'").fetchone()[0] == "A3"
    assert db.execute("SELECT location FROM objects WHERE object_id='E01'").fetchone()[0] == "UNKNOWN"

    # 2. Start handover(CT01, B1 -> Place_L), pause (`stop`) after pick, then `abort` ("放棄放回")
    receipts.clear()
    drv.configure({"motion_sec": 0.25, "vision_sec": 0.02, "gripper_sec": 0.02})
    ex.submit(build_command("handover", request_id="lan-abort-1", object_id="CT01", source_location="B1", target_location="Place_L"))
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline and ex.snapshot()["held_object"] != "CT01":
        drain()
        time.sleep(0.02)
    time.sleep(0.05)
    drain()
    ex.submit(build_control("stop", request_id="lan-stop-1"), control=True)
    assert ex.snapshot()["state"] == "PAUSED"

    ex.submit(build_control("abort", request_id="lan-ab-ctrl"), control=True)
    while time.monotonic() < deadline:
        drain()
        if receipts and receipts[-1].get("request_id") == "lan-abort-1" and receipts[-1].get("terminal"):
            break
        time.sleep(0.02)
    assert receipts[-1]["execution"] == "aborted"
    assert receipts[-1]["returned_to"] == "B1"
    assert db.execute("SELECT location FROM objects WHERE object_id='CT01'").fetchone()[0] == "B1"
    assert not tracker.busy()


def test_restart_marks_unfinished_unknown():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE objects(object_id TEXT PRIMARY KEY, location TEXT)')
    db.execute("INSERT INTO objects VALUES ('P01','A1')")
    tracker = ArmTracking(db)
    sim = ArmSimulator(publish=tracker.consume)
    sim.submit(dict(schema_version='1.0', request_id=str(uuid.uuid4()), sent_at=time.time(),
        command='pick', object_id='P01', source_location='A1'))
    tracker = ArmTracking(db)
    assert not tracker.busy()
    assert db.execute('SELECT location FROM objects').fetchone()[0] == 'UNKNOWN'


@pytest.mark.parametrize('physical,occupied,expected,error', [
    (True, False, 'A1', None),
    (False, False, 'UNKNOWN', 'MISSING_VERIFIED_MILESTONE'),
    (True, True, 'A1', None),  # the record had the eraser there: what the arm did wins, the record is corrected
])
def test_store_terminal_recovers_missing_place_event(physical, occupied, expected, error):
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE objects(object_id TEXT PRIMARY KEY, location TEXT, home_location TEXT)')
    db.execute("INSERT INTO objects VALUES ('P01','Workbrench','A1'), ('E01',?,'A4')",
               ('A1' if occupied else 'A4',))
    tracker = ArmTracking(db)
    common = dict(schema_version='1.0', boot_id='robot', request_id='store-1', simulated=False)
    tracker.consume(dict(common, seq=1, event='accepted', request=dict(command='store', object_ids=['P01'])))
    tracker.consume(dict(common, seq=2, event='pick_completed', object_id='P01'))
    terminal = dict(common, seq=4, event='task_completed', outcome='SUCCEEDED', held_object=None,
                    physical_completion=physical, store_result=dict(stored_objects=[
                        dict(object_id='P01', source_location='Workbrench', target_location='A1')]))
    receipt = tracker.consume(terminal)
    assert receipt['error'] == error
    assert receipt['database_locations'] == ({'P01': expected} if error is None else {})
    assert db.execute("SELECT location FROM objects WHERE object_id='P01'").fetchone()[0] == expected
    assert db.execute("SELECT location FROM objects WHERE object_id='E01'").fetchone()[0] == (
        'UNKNOWN' if occupied else 'A4')
    assert tracker.consume(terminal) == receipt
    assert not tracker.busy()
