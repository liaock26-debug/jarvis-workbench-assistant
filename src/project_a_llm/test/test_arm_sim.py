"""Deterministic protocol, zone, store, pause/resume/abort and fault tests for 3D ArmSimulator."""
import copy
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


def request(clock, command="handover", rid="job-1", **fields):
    data = dict(schema_version="1.0", request_id=rid, sent_at=clock(), command=command)
    if command in ("pick", "place", "handover"):
        data["object_id"] = "P01"
    if command in ("pick", "handover"):
        data["source_location"] = "A1"
    if command in ("place", "handover"):
        data["target_location"] = "Workbrench"
    data.update(fields)
    return data


def advance(engine, clock, until=None):
    for _ in range(10000):
        if (until and until()) or not engine.active or engine.mode == "PAUSED":
            return
        clock.value += .025
        engine.tick()
    raise AssertionError("Simulation did not finish")


def test_handover_order_and_final_location(sim):
    engine, clock = sim
    engine.submit(request(clock))
    advance(engine, clock)
    kinds = [e["event"] for e in engine.events]
    assert kinds.index("object_found") < kinds.index("pick_completed") < kinds.index("place_completed") < kinds.index("task_completed")
    assert engine.objects["P01"] == "Workbrench"
    assert engine.held_object is None
    assert engine.events[-1]["outcome"] == "SUCCEEDED"
    assert engine.events[-1]["physical_completion"] is False


def test_command_without_timeout_expires_after_120_seconds(sim):
    engine, clock = sim
    engine.submit(request(clock))
    clock.value += 119
    engine.tick()
    assert engine.active
    clock.value += 1
    engine.tick()
    assert engine.events[-1]["error"]["code"] == "TIMEOUT"


def test_pick_then_place_and_home_with_zone_guards(sim):
    engine, clock = sim
    # Every known place may be the source or the target; only places that do not exist are refused.
    assert engine.submit(request(clock, "pick", "bad-pick", source_location="C1"))["error"]["code"] == "UNKNOWN_LOCATION"
    assert engine.submit(request(clock, "handover", "bad-ho", target_location="C1"))["error"]["code"] == "UNKNOWN_LOCATION"

    engine.submit(request(clock, "pick"))
    advance(engine, clock)
    assert engine.held_object == "P01"
    assert engine.objects["P01"] == "GRIPPER"
    assert engine.submit(request(clock, "home", "blocked"))["error"]["code"] == "GRIPPER_OCCUPIED"
    assert engine.submit(request(clock, "place", "bad-place-zone", target_location="C1"))["error"]["code"] == "UNKNOWN_LOCATION"

    engine.submit(request(clock, "place", "place-1", target_location="Place_L"))
    advance(engine, clock)
    engine.submit(request(clock, "home", "home-1"))
    advance(engine, clock)
    assert engine.phase == "IDLE"
    assert engine.tcp == [0.0, .28, .42]


@pytest.mark.parametrize("area", ["Place_L", "Place_R"])
def test_desk_item_is_handed_over_directly(sim, area):
    engine, clock = sim
    engine.submit(request(clock, rid="to-desk"))
    advance(engine, clock)
    assert engine.objects["P01"] == "Workbrench"
    engine.submit(request(clock, rid="to-person", source_location="Workbrench", target_location=area))
    advance(engine, clock)
    assert engine.events[-1]["outcome"] == "SUCCEEDED" and engine.objects["P01"] == area
    # and back again: what lies in a hand-over area can be collected by command
    engine.submit(request(clock, rid="back", source_location=area, target_location="A3"))
    advance(engine, clock)
    assert engine.events[-1]["outcome"] == "SUCCEEDED" and engine.objects["P01"] == "A3"


def test_a_taken_slot_is_found_by_looking_and_the_item_stays_where_it_was(sim):
    engine, clock = sim
    engine.submit(request(clock, rid="into-taken", target_location="A4"))  # the eraser lies there
    advance(engine, clock)
    done = engine.events[-1]
    assert done["outcome"] == "FAILED" and done["error"]["code"] == "WORKTOP_FULL" and done["error"]["arm_safe"]
    assert engine.mode == "IDLE" and engine.held_object is None
    assert (engine.objects["P01"], engine.objects["E01"]) == ("A1", "A4")


def test_object_not_found_returns_idle_while_hardware_faults_latch(sim):
    engine, clock = sim
    engine.configure(dict(fault="object_not_found"))
    engine.submit(request(clock, rid="miss"))
    advance(engine, clock)
    assert engine.mode == "IDLE"
    assert engine.events[-1]["error"]["code"] == "OBJECT_NOT_FOUND"
    assert engine.objects["P01"] == "UNKNOWN"

    # A missed grasp is camera-checked and safe (like the real arm): IDLE, item still at its source.
    engine.reset_world()
    engine.configure(dict(fault="grasp_failed"))
    engine.submit(request(clock, rid="missed-grasp"))
    advance(engine, clock)
    assert engine.mode == "IDLE"
    assert engine.events[-1]["error"]["code"] == "GRASP_FAILED"
    assert engine.objects["P01"] == "A1" and engine.held_object is None

    # Restore demo world and test latching hardware faults
    engine.reset_world()
    for idx, (fault, code, location) in enumerate([
        ("camera_timeout", "CAMERA_TIMEOUT", "A1"),
        ("place_verification_failed", "PLACE_VERIFICATION_FAILED", "Workbrench"),
        ("singularity", "SINGULARITY", "A1"),
        ("control_deviation", "CONTROL_DEVIATION", "A1"),
    ]):
        engine.reset_world()
        engine.configure(dict(fault=fault))
        engine.submit(request(clock, rid=f"f-{idx}"))
        advance(engine, clock)
        assert engine.mode == "FAULT"
        assert engine.events[-1]["error"]["code"] == code
        assert engine.objects["P01"] == location
        assert engine.submit(request(clock, rid=f"blk-{idx}"))["error"]["code"] == "FAULT_LATCHED"
        engine.submit(request(clock, "reset_fault", f"rst-{idx}"), True)
        assert engine.mode == "IDLE"


def test_stop_pause_resume_and_abort_return(sim):
    engine, clock = sim
    # 1. stop -> resume
    engine.submit(request(clock, rid="job-resume"))
    advance(engine, clock, lambda: engine.phase == "MOVING_TO_TARGET")
    assert engine.held_object == "P01"
    pos = engine.tcp.copy()
    engine.submit(request(clock, "stop", "pause-1", sent_at=0), True)
    assert engine.mode == "PAUSED"
    clock.value += 10.0
    engine.tick()
    assert engine.tcp == pos and engine.held_object == "P01"

    engine.submit(request(clock, "resume", "res-1"), True)
    assert engine.mode == "BUSY"
    advance(engine, clock)
    assert engine.mode == "IDLE" and engine.objects["P01"] == "Workbrench"

    # 2. stop -> abort (puts CT01 back to B1 and returns to HOME)
    engine.submit(request(clock, rid="job-abort", object_id="CT01", source_location="B1", target_location="Place_R"))
    advance(engine, clock, lambda: engine.phase == "MOVING_TO_TARGET")
    assert engine.held_object == "CT01"
    engine.submit(request(clock, "stop", "pause-2"), True)
    assert engine.mode == "PAUSED"
    engine.submit(request(clock, "abort", "abort-2"), True)
    advance(engine, clock)
    assert engine.mode == "IDLE"
    assert engine.held_object is None
    assert engine.objects["CT01"] == "B1"
    assert engine.last_request["outcome"] == "ABORTED"
    assert engine.last_request["returned_to"] == "B1"


def test_store_with_dynamic_catalog_and_unknown_objects(sim):
    engine, clock = sim
    # Empty worktop
    engine.submit(request(clock, "store", "store-empty"))
    advance(engine, clock)
    assert engine.last_request["store_result"]["is_empty"] is True

    # Move P01 to Workbrench, update P01 home_location to A2, add unknown object
    engine.submit(request(clock, "handover", "to-wt"))
    advance(engine, clock)
    engine.update_catalog([{"object_id": "P01", "name": "筆", "owner": "U_A", "home_location": "A2"}])
    engine.configure(dict(unknown_worktop_objects=["CUP_1"]))

    engine.submit(request(clock, "store", "store-run"))
    advance(engine, clock)
    sr = engine.last_request["store_result"]
    assert sr["stored_objects"] == [{"object_id": "P01", "source_location": "Workbrench", "target_location": "A2"}]
    assert sr["unknown_objects"][0]["label"] == "CUP_1"
    assert engine.objects["P01"] == "A2"


def test_duplicate_never_executes_twice_conflict_preserves_replay(sim):
    engine, clock = sim
    command = request(clock)
    engine.submit(command)
    engine.submit(command)
    advance(engine, clock)
    assert len([e for e in engine.events if e["event"] == "accepted"]) == 1
    bad = dict(command, object_id="E01")
    assert engine.submit(bad)["error"]["code"] == "ID_CONFLICT"
    replay = engine.submit(command)
    assert replay["replayed"] and replay["outcome"] == "SUCCEEDED"


def test_validation_and_world_reset_rules(sim):
    engine, clock = sim
    for update in ({"sent_at": 0}, {"timeout_sec": float("nan")}, {"schema_version": "2"}, {"target_location": "XYZ"}, {"unexpected": True}):
        result = engine.submit(request(clock, rid=str(update), **update))
        assert result["event"] == "rejected"
    before = copy.deepcopy(engine.config)
    with pytest.raises(ProtocolError):
        engine.configure(dict(motion_sec=-1))
    assert before == engine.config
    engine.submit(request(clock))
    with pytest.raises(ProtocolError):
        engine.reset_world()
