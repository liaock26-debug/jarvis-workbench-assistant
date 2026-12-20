"""Unit tests for the real-TM5 path (no ROS, no tm_msgs): config, driver steps, safety, failures.

The real Tm5Driver + ArmExecutor run against FakeTmCore through FakeLink (same methods as the ROS
link).  Everything here is verified in simulation only; nothing proves the real robot behaves alike.
"""
import copy
import json
import math
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from project_a_arm_node.fake_tm_core import FakeLink, FakeTmCore, check_motion_order  # noqa: E402
from project_a_arm_node.protocol import build_command, build_control  # noqa: E402
from project_a_arm_node.robot_executor import ArmExecutor  # noqa: E402
from project_a_arm_node.tm5_config import ConfigError, effective_speeds, validate_config  # noqa: E402
from project_a_arm_node.tm5_driver import Tm5Driver  # noqa: E402

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "config", "tm5_site.example.json")


def raw_config(**patch):
    raw = json.load(open(EXAMPLE, encoding="utf-8"))
    raw["state_file"] = None
    raw["motion"]["move_timeout_sec"] = 4
    for key, value in patch.items():
        raw[key] = value
    return raw


class Rig:
    def __init__(self, raw=None, armed=True, speed=60.0, sensor=True, start=None, use_sensor=None):
        if use_sensor is not None:
            raw = raw or raw_config()
            raw["gripper"]["use_grasp_sensor"] = use_sensor
        self.cfg = validate_config(raw or raw_config())
        self.core = FakeTmCore(start_pose_mmdeg=start or self.cfg["home"], limits_mm=self.cfg["workspace_limits_mm"],
                               speed_scale=speed,
                               gripper={"module": 1, "pin": 0, "close_state": 1, "sensor_pin": 2 if sensor else None})
        self.events = []
        self.driver = Tm5Driver(config=self.cfg, link=FakeLink(self.core), armed=armed, allow_unverified=True)
        self.ex = ArmExecutor(driver=self.driver, publish_event=self.events.append)

    def run(self, cmd, timeout=60):
        self.ex.submit(cmd)
        return self.wait(cmd["request_id"], timeout)

    def wait(self, rid, timeout=60):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            for ev in self.events:
                if ev.get("request_id") == rid and ev.get("terminal"):
                    return ev
            time.sleep(0.02)
        raise AssertionError(f"no terminal event for {rid}: {[e['event'] for e in self.events][-8:]}")

    def wait_phase(self, phase, timeout=30):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.ex.phase == phase:
                return
            time.sleep(0.005)
        raise AssertionError(f"phase {phase} not reached (now {self.ex.phase})")

    def close(self):
        self.core.shutdown()


@pytest.fixture
def slow_rig():
    r = Rig(speed=6.0)
    yield r
    r.close()


@pytest.fixture
def rig():
    r = Rig()
    yield r
    r.close()


def handover(obj, src, dst):
    return build_command("handover", object_id=obj, source_location=src, target_location=dst)


# ---------------------------------------------------------------- config
def test_example_config_is_valid_and_first_run_is_slow():
    cfg = validate_config(raw_config())
    sp = effective_speeds(cfg)
    assert cfg["motion"]["first_run"] is True
    assert cfg["driver"]["interface"] == "send_script"
    assert sp["line_mps"] == pytest.approx(0.01)
    assert sp["ptp_percent"] == pytest.approx(5.0)
    raw = raw_config()
    raw["motion"]["first_run"] = False
    assert effective_speeds(validate_config(raw))["ptp_percent"] == pytest.approx(10.0)


@pytest.mark.parametrize("mutate,needle", [
    (lambda r: r.pop("home"), "home is missing"),
    (lambda r: r.update(interpolate=[["A1", "B4"]]), "same row"),
    (lambda r: r["gripper"].update(use_grasp_sensor=True, grasp_sensor=None), "use_grasp_sensor"),
    (lambda r: r["locations"]["A1"].update(pose=[0.233, 0.24, 0.158, 180, 0, 90]), "looks like metres"),
    (lambda r: r["locations"]["B1"].update(pose=[133, 240, 10, 180, 0, 90]), "outside workspace_limits_mm"),
    (lambda r: r["locations"].update(C1={"pose": [1, 2, 3, 4, 5, 6]}), "unknown IDs"),
    (lambda r: r["gripper"].update(pin=None), "gripper.pin"),
    (lambda r: r["motion"].update(acc_time_sec=500), "seconds, not ms"),
    (lambda r: r.update(robot_ip="robot.local"), "robot_ip"),
    (lambda r: r.update(schema="x"), "schema"),
    (lambda r: r["locations"]["A2"].update(pose=[293, 240, 158, 180, 0]), "6 numbers"),
])
def test_config_rejects_mistakes_with_named_key(mutate, needle):
    raw = raw_config()
    mutate(raw)
    with pytest.raises(ConfigError) as err:
        validate_config(raw)
    assert needle in str(err.value)


def test_unverified_config_refuses_real_link_without_override():
    cfg = validate_config(raw_config())
    with pytest.raises(ValueError, match="operator_verified"):
        Tm5Driver(config=cfg, link=object())


# ---------------------------------------------------------------- happy path & order
def test_handover_sends_correct_units_and_physical_order(rig):
    ev = rig.run(handover("P01", "A1", "Workbrench"))
    assert ev["outcome"] == "SUCCEEDED" and ev["physical_completion"] is True
    assert rig.core.violations == []
    assert check_motion_order(rig.core.log, gripper_pin=0) == []
    moves = [e for e in rig.core.log if e[0] == "move"]
    assert moves[0][2] == [233.0, 240.0, 288.0]  # hover above A1 at transit height
    assert moves[1] == ("move", "PTP_T", [233.0, 240.0, 158.0])  # straight down (PTP like hw3_team16)
    assert moves[-1][2][:2] == [450.0, 60.0]  # retreat above desk spot 0


def test_desk_holds_two_items_on_separate_spots_and_store_picks_them_back(rig):
    assert rig.run(handover("P01", "A1", "Workbrench"))["outcome"] == "SUCCEEDED"
    assert rig.run(handover("CT01", "B1", "Workbrench"))["outcome"] == "SUCCEEDED"
    assert rig.driver._spots == {"P01": ["Workbrench", 0], "CT01": ["Workbrench", 1]}
    ev = rig.run(build_command("store"))
    stored = {s["object_id"]: s["target_location"] for s in ev["store_result"]["stored_objects"]}
    assert stored == {"P01": "A1", "CT01": "B1"}
    assert rig.driver._spots == {}
    assert check_motion_order(rig.core.log, gripper_pin=0) == []
    assert rig.core.violations == []


def test_desk_full_fails_before_moving(rig):
    rig.driver._spots = {f"X{i}": ["Workbrench", i] for i in range(4)}
    n = len(rig.core.log)
    ev = rig.run(handover("P01", "A1", "Workbrench"))
    assert ev["error"]["code"] == "WORKTOP_FULL" and rig.ex.mode == "IDLE"
    assert [e for e in rig.core.log[n:] if e[0] == "move"] == []


# ---------------------------------------------------------------- safety
def test_startup_never_moves_and_unarmed_command_is_refused():
    r = Rig(armed=False)
    try:
        time.sleep(0.3)
        assert [e for e in r.core.log if e[0] in ("move", "io")] == []
        ev = r.run(handover("P01", "A1", "Workbrench"))
        assert ev["error"]["code"] == "NOT_ARMED" and r.ex.mode == "IDLE"
        assert [e for e in r.core.log if e[0] in ("move", "io")] == []
        r.driver.on_operator_message('{"action": "arm"}')
        assert r.run(handover("P01", "A1", "Workbrench"))["outcome"] == "SUCCEEDED"
    finally:
        r.close()


def test_first_motion_requires_home_pose():
    r = Rig(start=[300, 0, 300, 180, 0, 90])
    try:
        ev = r.run(handover("P01", "A1", "Workbrench"))
        assert ev["error"]["code"] == "NOT_AT_HOME" and r.ex.mode == "IDLE"
        assert [e for e in r.core.log if e[0] == "move"] == []
    finally:
        r.close()


def _restart_rig(tmp_path, pose, joints=None, closed=False):
    """A new driver on the saved state file, with the arm standing at `pose`."""
    raw = raw_config()
    raw["state_file"] = str(tmp_path / "state.json")
    r = Rig(raw=raw, start=pose)
    real = r.core.feedback
    def feedback():
        stamp, msg = real()
        msg.joint_pos = list(joints or [0.0] * 6)
        return stamp, msg
    r.core.feedback = feedback
    if closed:
        r.core.ee_do[0] = 1
    return r


def test_restart_continues_from_where_the_arm_stopped_itself(tmp_path):
    r = _restart_rig(tmp_path, None)
    try:
        assert r.run(handover("P01", "A1", "Workbrench"))["outcome"] == "SUCCEEDED"
        left = list(r.core.pose_mmdeg())
        assert math.dist(left[:3], r.cfg["home"][:3]) > 20                  # a handover does not end at home
        assert json.load(open(tmp_path / "state.json"))["rest"]["pose"][2] >= r.cfg["transit_z_mm"] - 5
    finally:
        r.close()
    saved = (tmp_path / "state.json").read_text()
    r = _restart_rig(tmp_path, left)                                        # same place, new node: just go on
    try:
        assert r.run(handover("E01", "A4", "Workbrench"))["outcome"] == "SUCCEEDED"
    finally:
        r.close()
    moved = [left[0] + 20, *left[1:]]
    for pose, joints, closed in ((moved, None, False),                      # pushed or jogged meanwhile
                                 (left, [0.0, 0.0, 0.02, 0.0, 0.0, 0.0], False),   # same tool pose, other joints
                                 (left, None, True)):                       # something may be in the fingers
        (tmp_path / "state.json").write_text(saved)
        r = _restart_rig(tmp_path, pose, joints, closed)
        try:
            ev = r.run(handover("E01", "A4", "Workbrench"))
            assert ev["error"]["code"] == "NOT_AT_HOME"
            assert [e for e in r.core.log if e[0] == "move"] == []
        finally:
            r.close()


def test_a_low_stop_is_not_a_place_to_continue_from(tmp_path):
    r = _restart_rig(tmp_path, None)
    try:
        low = [*r.cfg["home"][:2], r.cfg["transit_z_mm"] - 60, *r.cfg["home"][3:]]
        stamp, msg = r.core.feedback()
        msg.tool_pose = msg.tool0_pose = [low[0] / 1000, low[1] / 1000, low[2] / 1000, math.pi, 0.0, 0.0]
        r.driver._rest = None
        r.driver._note_rest(msg)
        assert r.driver._rest is None
    finally:
        r.close()


def test_unknown_location_rejected_by_contract(rig):
    ev = rig.ex.submit({"schema_version": "1.0", "request_id": "bad-loc", "command": "pick",
                        "sent_at": time.time(), "object_id": "P01", "source_location": "C9"})
    assert ev["event"] == "rejected" and ev["error"]["code"] == "UNKNOWN_LOCATION"


def test_pose_outside_limits_is_never_sent(rig):
    from project_a_arm_node.driver_base import ArmDriverError
    from project_a_arm_node.tm5_driver import _OperatorCtx
    n = len(rig.core.log)
    with pytest.raises(ArmDriverError) as err:
        rig.driver._move([900, 0, 300, 180, 0, 90], "LINE_T", _OperatorCtx(), "test")
    assert err.value.code == "POSE_OUT_OF_LIMITS"
    assert rig.core.log[n:] == []


def test_hint_outside_limits_refused():
    raw = raw_config()
    raw["vision_hints"] = {"enabled": True, "desk_z_mm": 170, "default_rx_ry": [180, 0]}
    r = Rig(raw=raw)
    try:
        cmd = build_command("store", object_ids=["N01"])
        cmd["hints"] = {"N01": {"xy_mm": [2000, 0]}}
        from project_a_arm_node.driver_base import ArmDriverError
        ctx = type("C", (), {"request": cmd})()
        with pytest.raises(ArmDriverError) as err:
            r.driver._hint_pose("N01", ctx)
        assert err.value.code == "POSE_OUT_OF_LIMITS"
    finally:
        r.close()


def test_pause_stops_robot_and_sends_nothing_until_resume(slow_rig):
    cmd = handover("P01", "A1", "Place_L")
    slow_rig.ex.submit(cmd)
    slow_rig.wait_phase("MOVING_TO_TARGET")
    time.sleep(0.05)
    slow_rig.ex.submit(build_control("stop"), control=True)
    time.sleep(0.2)
    n, pose = len(slow_rig.core.log), slow_rig.core.pose_mmdeg()
    time.sleep(0.8)
    assert slow_rig.ex.mode == "PAUSED"
    assert slow_rig.core.log[n:] == []
    assert math.dist(pose[:3], slow_rig.core.pose_mmdeg()[:3]) < 0.5
    assert ("event", "stop") in slow_rig.core.log
    slow_rig.ex.submit(build_control("resume"), control=True)
    ev = slow_rig.wait(cmd["request_id"])
    assert ev["outcome"] == "SUCCEEDED" and ev["object_location"] == "Place_L"
    assert check_motion_order(slow_rig.core.log, gripper_pin=0) == []


def test_abort_while_carrying_puts_item_back(slow_rig):
    cmd = handover("E01", "A4", "Place_R")
    slow_rig.ex.submit(cmd)
    slow_rig.wait_phase("MOVING_TO_TARGET")
    slow_rig.ex.submit(build_control("abort"), control=True)
    ev = slow_rig.wait(cmd["request_id"])
    assert ev["outcome"] == "ABORTED" and ev["returned_to"] == "A4" and ev["held_object"] is None
    assert check_motion_order(slow_rig.core.log, gripper_pin=0) == []
    assert slow_rig.core.violations == []
    home = slow_rig.cfg["home"]
    assert math.dist(slow_rig.core.pose_mmdeg()[:3], home[:3]) < 3


def test_emergency_stop_latches_until_rearmed(slow_rig):
    cmd = handover("P01", "A1", "Workbrench")
    slow_rig.ex.submit(cmd)
    slow_rig.wait_phase("DESCENDING_PICK")
    slow_rig.ex.submit(build_control("emergency_stop"), control=True)
    ev = slow_rig.wait(cmd["request_id"])
    assert ev["outcome"] == "STOPPED"
    slow_rig.ex.submit(build_control("reset_stop"), control=True)
    ev = slow_rig.run(handover("CT01", "B1", "Workbrench"))
    assert ev["error"]["code"] == "NOT_ARMED"


# ---------------------------------------------------------------- failures from the controller
@pytest.mark.parametrize("fault,code,before", [
    ("feedback_stop", "FEEDBACK_STALE", False),
    ("motion_error", "ROBOT_ERROR", False),
    ("never_arrive", "MOTION_TIMEOUT", False),
    ("estop", "ROBOT_ESTOP", False),
    ("service_timeout", ("TM_SERVICE_TIMEOUT", "GRIPPER_IO_TIMEOUT"), False),  # whichever call comes first
    ("reject", ("TM_COMMAND_REJECTED", "GRIPPER_IO_REJECTED"), False),
    ("drop_object", "GRASP_FAILED", True),  # only with gripper.use_grasp_sensor = true
    ("project_stop", "ROBOT_NOT_READY", True),
])
def test_controller_failures_report_clear_errors(fault, code, before):
    r = Rig(speed=8.0, use_sensor=True)
    try:
        cmd = handover("P01", "A1", "Workbrench")
        if before:
            r.core.set_fault(fault)
            ev = r.run(cmd)
        else:
            r.ex.submit(cmd)
            r.wait_phase("APPROACHING_SOURCE")
            r.core.set_fault(fault)
            ev = r.wait(cmd["request_id"], timeout=30)
        assert ev["outcome"] == "FAILED" and ev["physical_completion"] is False
        assert ev["error"]["code"] in ((code,) if isinstance(code, str) else code)
        assert ev["error"]["message"] and not ev["error"]["message"].isascii()  # plain Chinese for the chat
        expected_mode = "IDLE" if code == "ROBOT_NOT_READY" else "FAULT"
        assert r.ex.mode == expected_mode
        if fault not in ("service_timeout", "reject"):
            assert ("event", "stop") in r.core.log or code == "ROBOT_NOT_READY" or fault == "drop_object"
    finally:
        r.core.set_fault("none")
        r.close()


def test_chat_side_wording_uses_arm_message_for_new_codes():
    llm_dir = os.path.join(os.path.dirname(__file__), "..", "..", "project_a_llm")
    sys.path.insert(0, llm_dir)
    try:
        from project_a_llm.chat_core import arm_error_text
    except Exception:  # pragma: no cover - chat deps missing on the robot PC
        pytest.skip("chat_core not importable here")
    msg = "手臂狀態回饋中斷（1.0 秒沒更新），已停止動作，請檢查 TM driver 與網路"
    assert arm_error_text({"code": "FEEDBACK_STALE", "message": msg}) == msg


# ---------------------------------------------------------------- photo behind a flag
def test_photo_rejected_unless_enabled(rig):
    cmd = {"schema_version": "1.0", "request_id": "ph-1", "command": "photo", "sent_at": time.time(),
           "location": "Workbrench"}
    assert rig.ex.submit(dict(cmd))["error"]["code"] == "INVALID_COMMAND"
    raw = raw_config()
    raw["photo_pose"] = [450, 90, 400, 180, 0, 90]
    raw["photo"] = {"enabled": True, "method": "io_trigger", "capture_wait_sec": 0.1,
                    "trigger": {"module": "end_effector", "pin": 3, "state": 1, "pulse_sec": 0.1}}
    r = Rig(raw=raw)
    try:
        r.ex.allow_photo = True
        cmd["request_id"], cmd["sent_at"] = "ph-2", time.time()
        ev = r.run(cmd)
        assert ev["outcome"] == "SUCCEEDED"
        assert [450.0, 90.0, 400.0] == [e for e in r.core.log if e[0] == "move"][0][2]
    finally:
        r.close()


def test_config_deep_copy_untouched():
    raw = raw_config()
    before = copy.deepcopy(raw)
    validate_config(raw)
    assert raw == before


# ---------------------------------------------------------------- lab-PC interface (send_script) details
def test_motion_scripts_match_the_hw3_format(rig):
    assert rig.run(handover("P01", "A1", "Workbrench"))["outcome"] == "SUCCEEDED"
    scripts = [e[1] for e in rig.core.log if e[0] == "script"]
    assert scripts[0] == 'PTP("CPP",233.00,240.00,288.00,180.00,0.00,90.00,5,200,0,false)'
    assert all(s.startswith('PTP("CPP",') for s in scripts if "CPP" in s)
    assert ("io", 1, 0, 1) in rig.core.log and ("io", 1, 0, 0) in rig.core.log  # set_io module 1 pin 0


def test_works_without_velocity_fields_in_feedback():
    r = Rig()
    try:
        r.core.velocity_fields = False  # arrival judged from pose stillness only
        assert r.run(handover("P01", "A1", "Place_L"))["outcome"] == "SUCCEEDED"
        assert r.core.violations == []
    finally:
        r.close()


def test_set_positions_interface_still_works():
    raw = raw_config()
    raw["driver"]["interface"] = "set_positions"
    r = Rig(raw=raw)
    try:
        assert r.run(handover("P01", "A1", "Workbrench"))["outcome"] == "SUCCEEDED"
        assert not [e for e in r.core.log if e[0] == "script"]
        assert r.core.violations == []
    finally:
        r.close()


def test_grasp_sensor_switch_off_ignores_sensor():
    r = Rig(use_sensor=False)
    try:
        r.core.set_fault("drop_object")
        assert r.run(handover("P01", "A1", "Workbrench"))["outcome"] == "SUCCEEDED"
    finally:
        r.core.set_fault("none")
        r.close()


# ---------------------------------------------------------------- partial teaching, interpolation, offsets
def partial_raw():
    raw = raw_config()
    for loc in ("A2", "A3", "B2", "B3", "Place_R"):
        raw["locations"].pop(loc)
    raw["interpolate"] = [["A1", "A4"]]
    raw["locations"]["A1"]["pose"] = [233, 240, 158, 180, 0, 90]
    raw["locations"]["A4"]["pose"] = [233, 420, 164, 180, 0, 90]
    return raw


def test_interpolation_fills_row_and_explicit_slot_wins():
    cfg = validate_config(partial_raw())
    assert cfg["locations"]["A2"]["poses"][0][:3] == pytest.approx([233, 300, 160])
    assert cfg["locations"]["A3"]["poses"][0][:3] == pytest.approx([233, 360, 162])
    assert cfg["locations"]["A2"]["interpolated"] is True
    assert cfg["untaught"] == ["B2", "B3", "Place_R"]
    raw = partial_raw()
    raw["locations"]["A3"] = {"pose": [240, 365, 170, 180, 0, 90]}
    assert validate_config(raw)["locations"]["A3"]["poses"][0][:3] == [240, 365, 170]


def test_untaught_location_refused_politely_before_moving():
    r = Rig(raw=partial_raw())
    try:
        for cmd in (handover("CT01", "B2", "Workbrench"), handover("P01", "A1", "Place_R")):
            ev = r.run(cmd)
            assert ev["error"]["code"] == "LOCATION_NOT_TAUGHT" and r.ex.mode == "IDLE"
            assert "還沒有教點位" in ev["error"]["message"]
        assert [e for e in r.core.log if e[0] in ("move", "io")] == []
        assert r.run(handover("P01", "A2", "Workbrench"))["outcome"] == "SUCCEEDED"  # interpolated slot
    finally:
        r.close()


def test_store_skips_items_whose_home_slot_is_untaught():
    r = Rig(raw=partial_raw())
    try:
        assert r.run(handover("P01", "A1", "Workbrench"))["outcome"] == "SUCCEEDED"
        r.driver._spots["CT02"] = ["Workbrench", 1]
        r.ex.inventory_catalog["CT02"] = {"location": "Workbrench", "home_location": "B2"}
        r.ex.known_locations["CT02"] = "Workbrench"
        ev = r.run(build_command("store"))
        assert ev["outcome"] == "SUCCEEDED"
        assert [s["object_id"] for s in ev["store_result"]["stored_objects"]] == ["P01"]
        skipped = {s["object_id"]: s["reason"] for s in ev["store_result"]["skipped_objects"]}
        assert skipped.get("CT02") == "LOCATION_NOT_TAUGHT"
    finally:
        r.close()


def test_per_item_grasp_offset_and_approach():
    raw = raw_config()
    raw["items"] = {"E01": {"grasp_z_offset_mm": 12, "approach_height_mm": 120}}
    r = Rig(raw=raw)
    try:
        assert r.run(handover("E01", "A4", "Place_L"))["outcome"] == "SUCCEEDED"
        moves = [e[2] for e in r.core.log if e[0] == "move"]
        assert moves[1] == [293.0, 300.0, 170.0]  # taught 158 + 12
        assert [332.0, -300.0, 185.0] in moves  # place 170 + 12 + release 3
        assert [332.0, -300.0, 305.0] in moves  # hover = place + 120 above it
        assert check_motion_order(r.core.log, gripper_pin=0) == []
    finally:
        r.close()


# ---------------------------------------------------------------- real photo (Vision_DoJob -> techman_image)
def photo_raw(tmp_path, **photo):
    raw = raw_config()
    raw["photo_pose"] = [230, 230, 400, -180, 0, 135]
    raw["photo"] = {"enabled": True, "method": "vision_job", "vision_job": "job1", "capture_wait_sec": 0.1,
                    "image_timeout_sec": 2, "save_dir": str(tmp_path), **photo}
    return raw


def test_photo_vision_job_returns_png(tmp_path):
    r = Rig(raw=photo_raw(tmp_path))
    try:
        r.ex.allow_photo = True
        cmd = {"schema_version": "1.0", "request_id": "ph-v", "command": "photo", "sent_at": time.time(),
               "location": "Workbrench"}
        ev = r.run(cmd)
        assert ev["outcome"] == "SUCCEEDED"
        assert r.core.vision_jobs == ["job1"]
        shot = [e for e in r.events if e["event"] == "photo_captured"][0]
        assert shot["width"] == 64 and shot["delivered"] is False
        data = open(shot["saved_path"], "rb").read()
        assert data.startswith(b"\x89PNG") and len(data) == shot["png_bytes"]
    finally:
        r.close()


def test_photo_without_image_reports_camera_timeout(tmp_path):
    r = Rig(raw=photo_raw(tmp_path))
    try:
        r.ex.allow_photo = True
        r.core.set_fault("no_image")
        cmd = {"schema_version": "1.0", "request_id": "ph-n", "command": "photo", "sent_at": time.time(),
               "location": "Workbrench"}
        ev = r.run(cmd)
        assert ev["error"]["code"] == "CAMERA_TIMEOUT" and "image_talker" in ev["error"]["message"]
    finally:
        r.core.set_fault("none")
        r.close()


def test_png_encoder_roundtrip_header():
    from project_a_arm_node.fake_tm_core import make_test_image
    from project_a_arm_node.tm5_image import ros_image_to_png
    import struct
    import zlib
    png = ros_image_to_png(make_test_image(8, 4))
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", png[16:24])
    assert (width, height) == (8, 4)
    idat_len = struct.unpack(">I", png[33:37])[0]
    raw = zlib.decompress(png[41:41 + idat_len])
    assert len(raw) == 4 * (1 + 8 * 3)
    assert raw[1:4] == bytes((0, 0, 0))  # first pixel RGB from BGR (0, 0, 0)


# ---------------------------------------------------------------- on-site discovery (read-only)
def test_discover_finds_driver_hints_in_history(tmp_path):
    from project_a_arm_node.tm5_discover import driver_hints
    (tmp_path / ".bash_history").write_text(
        "ls\nexport ROS_DOMAIN_ID=20\nros2 run tm_driver tm_driver robot_ip:=192.168.10.2\n"
        "ros2 run tm_driver tm_driver robot_ip:=192.168.10.2\ncd colcon_ws\n", encoding="utf-8")
    ws = tmp_path / "colcon_ws" / "src" / "notes"
    ws.mkdir(parents=True)
    (ws / "README.md").write_text("start: ros2 run tm_driver tm_driver robot_ip:=192.168.50.108\n", encoding="utf-8")
    (tmp_path / "colcon_ws" / "build").mkdir()
    (tmp_path / "colcon_ws" / "build" / "x.txt").write_text("robot_ip:=10.0.0.9", encoding="utf-8")
    lines, ips, domains = driver_hints(tmp_path)
    assert ips[0] == "192.168.10.2" and "192.168.50.108" in ips and "10.0.0.9" not in ips
    assert domains == [20]
    assert any("~/.bash_history" in p for p, _l in lines)


def test_robot_status_names_the_one_next_action():
    from types import SimpleNamespace
    from project_a_arm_node.tm5_discover import robot_status
    base = dict(is_svr_connected=True, is_sct_connected=True, robot_link=True, is_data_table_correct=True,
                e_stop=False, robot_error=False, error_code=0, error_content="", project_run=True,
                project_pause=False, project_speed=100, ma_mode=1)
    rows, action, extra = robot_status(SimpleNamespace(**base))
    assert action is None and all(ok for ok, _t in rows)
    _r, action, _e = robot_status(SimpleNamespace(**{**base, "project_run": False, "is_sct_connected": False}))
    assert "Listen" in action and "Play" in action
    _r, action, _e = robot_status(SimpleNamespace(**{**base, "e_stop": True}))
    assert "急停" in action
    _r, _a, extra = robot_status(SimpleNamespace(**{**base, "project_speed": 30}))
    assert any("30%" in line for line in extra)


def test_discover_verdict_when_robot_ports_answer(tmp_path, capsys, monkeypatch):
    import socket
    from project_a_arm_node import tm5_discover
    socks = []
    try:
        for port in (5891, 5890):
            srv = socket.socket()
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", port))
            srv.listen(4)
            socks.append(srv)
    except OSError:
        pytest.skip("ports 5890/5891 busy on this machine")
    monkeypatch.setattr(tm5_discover, "DEFAULT_ROBOT_IP", "127.0.0.1")
    monkeypatch.setattr(tm5_discover, "_ros_graph", lambda seconds=3.0: ([], 0, None, True))
    try:
        assert tm5_discover.discover(config_robot_ip="127.0.0.1", home=tmp_path) == 0
    finally:
        for srv in socks:
            srv.close()
    out = capsys.readouterr().out
    assert "127.0.0.1" in out and "Listen 節點在等" in out and "start.sh driver 127.0.0.1" in out
