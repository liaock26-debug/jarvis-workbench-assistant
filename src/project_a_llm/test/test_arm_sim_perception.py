"""The 3D twin speaks the real arm's perception contract: levels, perception block, look, failure codes/reasons."""
import pytest

from project_a_llm.arm_sim_core import ArmSimulator, ProtocolError


class Clock:
    value = 1000.0

    def __call__(self):
        return self.value


@pytest.fixture
def sim():
    clock = Clock()
    engine = ArmSimulator(clock=clock, wall=clock)
    engine.configure(dict(vision_sec=.1, motion_sec=.1, gripper_sec=.1))
    return engine, clock


def req(clock, command="handover", rid="job-1", **fields):
    data = dict(schema_version="1.0", request_id=rid, sent_at=clock(), command=command)
    if command in ("pick", "place", "handover"):
        data["object_id"] = "P01"
    if command in ("pick", "handover"):
        data["source_location"] = "A1"
    if command in ("place", "handover"):
        data["target_location"] = "Workbrench"
    data.update(fields)
    return data


def run(engine, clock, data):
    engine.submit(data)
    for _ in range(10000):
        if not engine.active:
            return engine.events[-1]
        clock.value += .025
        engine.tick()
    raise AssertionError("did not finish")


def test_off_level_reports_nothing_verified(sim):
    engine, clock = sim
    ev = run(engine, clock, req(clock))
    assert ev["outcome"] == "SUCCEEDED"
    assert ev["perception"] == {"level": "off", "looks": 0, "verified": [], "skipped": ["camera_off"],
                                "detections_used": {}}


def test_verify_level_success_lists_three_checks(sim):
    engine, clock = sim
    engine.configure({"perception": "verify"})
    ev = run(engine, clock, req(clock))
    assert ev["perception"]["verified"] == ["source_present", "grasp", "placed"]
    assert engine.snapshot()["perception"]["level"] == "verify"


@pytest.mark.parametrize("fault,code,reason,location", [
    ("item_missing", "OBJECT_NOT_FOUND", "ITEM_NOT_IN_AREA", "UNKNOWN"),
    ("grasp_missed", "GRASP_FAILED", "GRASP_MISSED", "A1"),
    ("lost_in_transit", "ITEM_LOST_IN_TRANSIT", "NOT_SEEN_AT_TARGET", "UNKNOWN"),
    ("area_full", "WORKTOP_FULL", "AREA_FULL", "A1"),
    ("bad_photo", "CAMERA_TIMEOUT", "BAD_PHOTO", "A1"),
])
def test_injected_failures_are_truthful_and_leave_the_twin_idle(sim, fault, code, reason, location):
    engine, clock = sim
    engine.configure({"perception": "verify", "vision_fault": fault})
    ev = run(engine, clock, req(clock))
    err = ev["error"]
    assert (err["code"], err["reason"], err["arm_safe"], err["object_id"]) == (code, reason, True, "P01")
    assert ev["object_location"] == location and ev["held_object"] is None
    assert engine.mode == "IDLE"
    engine.configure({"vision_fault": "none"})
    if location != "UNKNOWN":
        assert run(engine, clock, req(clock, rid="job-2"))["outcome"] == "SUCCEEDED"


def test_grasp_refused_only_at_areas_and_retry_once_succeeds(sim):
    engine, clock = sim
    engine.configure({"perception": "areas", "vision_fault": "grasp_refused"})
    assert run(engine, clock, req(clock))["error"]["code"] == "GRASP_REFUSED"
    engine.configure({"vision_fault": "grasp_missed_once"})
    ev = run(engine, clock, req(clock, rid="job-2"))
    assert ev["outcome"] == "SUCCEEDED" and ev["perception"]["retries"] == 1


def test_look_reports_areas_and_names_hinted_items(sim):
    engine, clock = sim
    engine.configure({"perception": "verify"})
    ev = run(engine, clock, req(clock, command="look", rid="look-1", hints={"P01": {"signature": [1, 2, 3]}}))
    a1 = ev["look"]["areas"]["A1"]
    assert ev["outcome"] == "SUCCEEDED" and a1["occupied"] and a1["detections"][0]["object_id"] == "P01"
    assert any(e["event"] == "look_result" for e in engine.events)
    with pytest.raises(ProtocolError):
        engine.configure({"vision_fault": "everything"})


def test_store_failure_names_the_item_and_its_location(sim):
    engine, clock = sim
    engine.configure({"perception": "verify"})
    assert run(engine, clock, req(clock))["outcome"] == "SUCCEEDED"  # P01 now on the Workbrench
    engine.configure({"vision_fault": "grasp_missed"})
    ev = run(engine, clock, req(clock, command="store", rid="store-1"))
    assert ev["error"]["code"] == "GRASP_FAILED" and ev["error"]["object_id"] == "P01"
    assert ev["object_id"] == "P01" and ev["object_location"] == "Workbrench" and engine.mode == "IDLE"
