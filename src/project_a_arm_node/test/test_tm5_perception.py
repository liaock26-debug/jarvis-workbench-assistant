"""Perception on the real-TM5 path, against a fake desk whose camera renders what the gripper really did.

FakeWorld (fake_tm_world.py) grasps only when position, height AND yaw are right, carries and drops
rectangles, and renders the eye-in-hand picture from the current tool pose.  Levels off / verify / areas
and every injected failure are checked for a truthful result and a usable (IDLE) arm afterwards.
Simulation only: nothing here proves the real camera, lighting or gripper behave alike.
"""
import json
import os
import sys
import time

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from project_a_arm_node import tm5_image  # noqa: E402
from project_a_arm_node import tm5_perception as tp  # noqa: E402
from project_a_arm_node.fake_tm_core import FakeLink, FakeTmCore, check_motion_order  # noqa: E402
from project_a_arm_node.fake_tm_world import FakeWorld  # noqa: E402
from project_a_arm_node.protocol import ProtocolError, build_command, validate_message  # noqa: E402
from project_a_arm_node.robot_executor import ArmExecutor  # noqa: E402
from project_a_arm_node.tm5_config import validate_config  # noqa: E402
from project_a_arm_node.tm5_driver import Tm5Driver  # noqa: E402

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "config", "tm5_site.example.json")
PHOTO_POSE = [340, 0, 400, 180, 0, 90]
# camera at PHOTO_POSE sees x 60..620, y -380..380 (fake lens; 640x480)
PIXELS = [[0, 0], [640, 0], [640, 480], [0, 480]]
TABLE = [[620, -380], [620, 380], [60, 380], [60, -380]]
RED, BLUE, GREEN, WHITE = (220, 50, 40), (40, 90, 230), (40, 200, 80), (235, 235, 235)


def make_raw(tmp_path, level="verify", areas=None, **per):
    raw = json.load(open(EXAMPLE, encoding="utf-8"))
    raw["state_file"] = None
    raw["motion"]["move_timeout_sec"] = 6
    raw["photo_pose"] = PHOTO_POSE
    raw["photo"] = {"enabled": False, "method": "vision_job", "vision_job": "job1", "image_timeout_sec": 2,
                    "capture_wait_sec": 0.0, "save_dir": None}
    looks = {"main": {"pose": "photo", "calibration": str(tmp_path / "cal.json"),
                      "reference_image": str(tmp_path / "ref.png")}}
    raw["perception"] = {"level": level, "looks": looks, "save_dir": None, "settle_sec": 0.0, **per}
    if areas:
        raw["areas"] = areas
    return raw


class PRig:
    def __init__(self, tmp_path, level="verify", objects=None, sensor=False, calibrate=True, areas=None, **per):
        self.tmp = tmp_path
        raw = make_raw(tmp_path, level, areas, **per)
        raw["gripper"]["use_grasp_sensor"] = sensor
        self.cfg = validate_config(raw)
        self.world = FakeWorld(tp.Homography.from_points(PIXELS, TABLE).H, PHOTO_POSE, objects or {})
        if calibrate:
            (tmp_path / "cal.json").write_text(json.dumps(
                {"pixels": PIXELS, "table_mm": TABLE, "image_size": [640, 480], "pose": PHOTO_POSE}))
            (tmp_path / "ref.png").write_bytes(tm5_image.rgb_array_to_png(self.world.reference()))
        self.core = FakeTmCore(start_pose_mmdeg=self.cfg["home"], limits_mm=self.cfg["workspace_limits_mm"],
                               speed_scale=80.0,
                               gripper={"module": 1, "pin": 0, "close_state": 1, "sensor_pin": 2})
        self.core.world = self.world
        self.events = []
        self.driver = Tm5Driver(config=self.cfg, link=FakeLink(self.core), armed=True, allow_unverified=True)
        self.ex = ArmExecutor(driver=self.driver, publish_event=self.events.append, allow_look=True)

    def run(self, cmd, timeout=60):
        self.ex.submit(cmd)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            for ev in self.events:
                if ev.get("request_id") == cmd["request_id"] and ev.get("terminal"):
                    return ev
            time.sleep(0.02)
        raise AssertionError(f"no terminal event: {[e['event'] for e in self.events][-6:]}")

    def closes(self, since=0):
        return [e for e in self.core.log[since:] if e[0] == "io" and e[2] == 0 and e[3] == 1]

    def at_home(self):
        return max(abs(a - b) for a, b in zip(self.core.pose_mmdeg()[:3], self.cfg["home"][:3])) < 2

    def close(self):
        self.core.shutdown()


def item(x, y, z=158, length=40, width=16, yaw=0.0, color=RED):
    # A1 is taught with rz 90 -> fingers close along y -> an item whose long axis is x (yaw 0) is graspable
    return {"x": x, "y": y, "z": z, "length": length, "width": width, "yaw": yaw, "color": color}


def handover(obj, src, dst, hints=None):
    cmd = build_command("handover", object_id=obj, source_location=src, target_location=dst)
    if hints is not None:
        cmd["hints"] = hints
    return cmd


@pytest.fixture
def make(tmp_path):
    rigs = []

    def factory(**kw):
        r = PRig(tmp_path, **kw)
        rigs.append(r)
        return r
    yield factory
    for r in rigs:
        r.close()


# ---------------------------------------------------------------- library
def test_detector_finds_centre_yaw_and_size():
    H = tp.Homography.from_points(PIXELS, TABLE)
    objs = [{"x_mm": 233, "y_mm": 240, "yaw_deg": 30, "length_mm": 140, "width_mm": 10, "color": RED},
            {"x_mm": 450, "y_mm": 60, "yaw_deg": -10, "length_mm": 85, "width_mm": 35, "color": WHITE}]
    dets = tp.detect(tp.render(H, objs, seed=2), H, tp.render(H, [], seed=1))
    by_x = sorted(dets, key=lambda d: d["center_mm"][0])
    assert abs(by_x[0]["center_mm"][0] - 233) < 3 and abs(by_x[0]["center_mm"][1] - 240) < 3
    assert tp.angle_gap(by_x[0]["yaw_deg"], tp.norm_yaw(30 + 90)) < 4  # closing direction = short axis
    assert 130 < by_x[0]["length_mm"] < 150 and by_x[0]["width_mm"] < 16
    assert abs(by_x[1]["width_mm"] - 35) < 5


def test_free_spot_respects_neighbours_and_reports_full():
    dets = [{"center_mm": [450, 90], "length_mm": 40, "width_mm": 40,
             "polygon_mm": tp.rectangle(450, 90, 20, 20)}]
    spot = tp.free_spot(tp.rectangle(480, 90, 60, 60), dets, (40, 16), clearance_mm=10, border_mm=5)
    assert spot is not None
    footprint = tp._rect(spot[0], spot[1], spot[2], 60, 36)
    assert not tp.polygons_overlap(footprint, dets[0]["polygon_mm"])
    assert tp.free_spot(tp.rectangle(450, 90, 15, 15), dets, (40, 16)) is None


def test_planar_motion_is_identity_at_calibration_pose():
    H = tp.Homography.from_points(PIXELS, TABLE).H
    same = tp.planar_motion(H, PHOTO_POSE, PHOTO_POSE)
    assert np.allclose(same / same[2, 2], H / H[2, 2])
    moved = tp.planar_motion(H, PHOTO_POSE, [PHOTO_POSE[0] + 10, *PHOTO_POSE[1:]])
    a = tp.Homography(H).to_mm([320, 240])
    b = tp.Homography(moved).to_mm([320, 240])
    assert np.allclose(b - a, [10, 0])


def test_protocol_accepts_signature_hints_and_look_only_when_opted_in():
    cmd = handover("P01", "A1", "Place_L", hints={"signature": [1, 2, 3], "size_mm": [40, 16]})
    validate_message(cmd)
    with pytest.raises(ProtocolError):
        validate_message(handover("P01", "A1", "Place_L", hints={"signature": ["red"]}))
    look = {"schema_version": "1.0", "request_id": "lk", "command": "look", "sent_at": time.time(), "location": "A1"}
    with pytest.raises(ProtocolError):
        validate_message(look)
    assert validate_message(look, allow_look=True)["location"] == "A1"


# ---------------------------------------------------------------- level off = unchanged
def test_off_level_never_looks_and_moves_exactly_as_before(make):
    r = make(level="off", objects={"P01": item(233, 240)})
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["outcome"] == "SUCCEEDED" and ev["perception"]["level"] == "off" and ev["perception"]["verified"] == []
    assert r.core.vision_jobs == [] and r.core.violations == []
    scripts_world = [e[1] for e in r.core.log if e[0] == "script"]
    plain = PRig(r.tmp, level="off")  # same config, no objects at all: the blind arm does the same moves
    try:
        plain.core.world = None
        plain.run(handover("P01", "A1", "Place_L"))
        assert [e[1] for e in plain.core.log if e[0] == "script"] == scripts_world
    finally:
        plain.close()


# ---------------------------------------------------------------- verify
def test_verify_happy_path_checks_three_times(make):
    r = make(level="verify", objects={"P01": item(233, 240)})
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["outcome"] == "SUCCEEDED", ev.get("error")
    assert ev["perception"]["verified"] == ["source_present", "grasp", "placed"]
    assert ev["perception"]["looks"] == 3 and len(r.core.vision_jobs) == 3
    x, y = r.world.where("P01")
    assert abs(x - 332) < 3 and abs(y + 300) < 3
    assert check_motion_order(r.core.log, gripper_pin=0) == [] and r.core.violations == []


def test_verify_item_missing_is_not_grasped(make):
    r = make(level="verify", objects={"CT01": item(293, 240, color=BLUE)})
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["error"]["code"] == "OBJECT_NOT_FOUND" and ev["error"]["reason"] == "ITEM_NOT_IN_AREA"
    assert ev["object_location"] == "UNKNOWN" and r.ex.mode == "IDLE"
    assert r.closes() == [] and r.at_home()


def test_verify_missed_grasp_retries_once_then_succeeds(make):
    r = make(level="verify", objects={"P01": item(233, 240)})
    r.world.schedule("grasp", 1, "slip")
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["outcome"] == "SUCCEEDED" and ev["perception"]["retries"] == 1
    assert len(r.closes()) == 2


def test_verify_missed_grasp_twice_reports_grasp_missed_and_stays_usable(make):
    r = make(level="verify", objects={"P01": item(233, 240)})
    r.world.schedule("grasp", 1, "slip")
    r.world.schedule("grasp", 2, "slip")
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["error"]["code"] == "GRASP_FAILED" and ev["error"]["reason"] == "GRASP_MISSED"
    assert ev["object_location"] == "A1" and ev["held_object"] is None
    assert r.ex.mode == "IDLE" and r.at_home() and r.world.where("P01") == (233.0, 240.0)
    assert r.run(handover("P01", "A1", "Place_L"))["outcome"] == "SUCCEEDED"  # next command works


def test_verify_drop_in_transit_is_reported_lost(make):
    r = make(level="verify", objects={"P01": item(233, 240)})
    r.world.schedule("after", 2, "drop_in_transit")
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["error"]["code"] == "ITEM_LOST_IN_TRANSIT"
    assert ev["object_location"] == "UNKNOWN" and ev["held_object"] is None and r.ex.mode == "IDLE"


def test_verify_drop_caught_by_grasp_sensor_mid_carry(make):
    r = make(level="verify", objects={"P01": item(233, 240)}, sensor=True)
    r.world.schedule("after", 2, "drop_in_transit")
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["error"]["code"] == "ITEM_LOST_IN_TRANSIT" and ev["error"]["reason"] == "DROPPED_IN_TRANSIT"
    assert len(r.core.vision_jobs) == 2  # caught before the place look


def test_verify_item_taken_after_look_is_never_claimed_delivered(make):
    r = make(level="verify", objects={"P01": item(233, 240)})
    r.world.schedule("after", 1, "remove", object_id="P01")
    ev = r.run(handover("P01", "A1", "Place_L"))
    # without a grasp sensor the empty source looks like success; the place look catches it
    assert ev["error"]["code"] == "ITEM_LOST_IN_TRANSIT" and ev["object_location"] == "UNKNOWN"


def test_verify_economy_only_looks_after_pick(make):
    r = make(level="verify", objects={"P01": item(233, 240)}, after_pick_only=True)
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["outcome"] == "SUCCEEDED" and len(r.core.vision_jobs) == 1
    assert ev["perception"]["skipped"] == ["source_present", "placed"]


def test_bad_photo_is_a_camera_problem_not_a_success(make):
    r = make(level="verify", objects={"P01": item(233, 240)})
    r.world.schedule("before", 1, "bad_photo")
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["error"]["code"] == "CAMERA_TIMEOUT" and ev["error"]["reason"] == "BAD_PHOTO"
    assert r.ex.mode == "IDLE" and r.closes() == []


def test_not_calibrated_refuses_before_moving(make):
    r = make(level="verify", objects={"P01": item(233, 240)}, calibrate=False)
    n = len(r.core.log)
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["error"]["code"] == "PERCEPTION_NOT_READY" and r.ex.mode == "IDLE"
    assert [e for e in r.core.log[n:] if e[0] == "move"] == []


# ---------------------------------------------------------------- areas
def test_areas_grasps_shifted_and_rotated_item(make):
    r = make(level="areas", objects={"P01": item(233, 240)})
    r.world.schedule("before", 1, "shift", object_id="P01", dx=9, dy=-7, dyaw=35)
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["outcome"] == "SUCCEEDED", ev.get("error")
    src = ev["perception"]["detections_used"]["source"]
    assert abs(src["center_mm"][0] - 242) < 3 and abs(src["center_mm"][1] - 233) < 3
    assert r.world.events[-1][0] == "released" and r.core.violations == []
    x, y = r.world.where("P01")
    assert tp.in_polygon((x, y), r.cfg["areas"]["Place_L"]["polygon"])


def test_areas_without_perception_a_shifted_item_is_missed(make):
    # the same nudge with taught points only: the blind arm closes on nothing and claims success
    r = make(level="off", objects={"P01": item(233, 240)})
    r.world.objects["P01"].update(x=242, y=233, yaw=35)
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["outcome"] == "SUCCEEDED" and r.world.where("P01") == (242.0, 233.0)


def test_areas_picks_the_item_matching_its_signature(make):
    # a wider A1 area (taught by polygon) holding a foreign object next to the wanted one
    wide = {"A1": {"polygon": [[180, 205], [290, 205], [290, 275], [180, 275]]}}
    r = make(level="areas", areas=wide, objects={"FOREIGN": item(205, 240, length=24, width=12, color=GREEN),
                                                 "P01": item(255, 240, length=30, width=14, color=RED)})
    sig = [220, 50, 40, 0, 0, 0, 30, 14]
    ev = r.run(handover("P01", "A1", "Place_R", hints={"signature": sig}))
    assert ev["outcome"] == "SUCCEEDED", ev.get("error")
    assert r.world.where("FOREIGN") == (205.0, 240.0)
    assert tp.in_polygon(r.world.where("P01"), r.cfg["areas"]["Place_R"]["polygon"])


def test_areas_unknown_appearance_is_not_grasped(make):
    r = make(level="areas", objects={"FOREIGN": item(233, 240, color=GREEN)})
    ev = r.run(handover("P01", "A1", "Place_R", hints={"signature": [220, 50, 40]}))
    assert ev["error"]["code"] == "OBJECT_NOT_FOUND" and r.closes() == []


def test_areas_full_target_fails_before_grasping(make):
    blockers = {f"X{i}": item(332 + dx, -300 + dy, z=170, length=30, width=30, color=WHITE)
                for i, (dx, dy) in enumerate([(-22, -22), (22, -22), (-22, 22), (22, 22), (0, 0)])}
    r = make(level="areas", objects={"P01": item(233, 240), **blockers})
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["error"]["code"] == "WORKTOP_FULL" and ev["error"]["reason"] == "AREA_FULL"
    assert r.closes() == [] and r.ex.mode == "IDLE" and r.world.where("P01") == (233.0, 240.0)


def test_areas_refuses_a_grasp_that_would_hit_a_neighbour(make):
    r = make(level="areas", objects={"P01": item(233, 240), "N": item(233, 262, length=30, width=8, color=BLUE)})
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["error"]["code"] == "GRASP_REFUSED" and "旁邊" in ev["error"]["message"]
    assert r.closes() == [] and r.ex.mode == "IDLE"


def test_areas_refuses_an_item_wider_than_the_gripper(make):
    r = make(level="areas", objects={"BIG": item(233, 240, length=70, width=50, color=WHITE)})
    r.cfg["perception"]["grasp"]["max_width_mm"] = 40.0
    ev = r.run(handover("BIG", "A1", "Place_L"))
    assert ev["error"]["code"] == "GRASP_REFUSED" and "夾爪" in ev["error"]["message"]


def test_areas_place_into_full_area_puts_item_back_at_its_source(make):
    blockers = {f"X{i}": item(332 + dx, -300 + dy, z=170, length=30, width=30, color=WHITE)
                for i, (dx, dy) in enumerate([(-22, -22), (22, -22), (-22, 22), (22, 22), (0, 0)])}
    r = make(level="areas", objects={"P01": item(233, 240), **blockers})
    assert r.run(build_command("pick", object_id="P01", source_location="A1"))["outcome"] == "SUCCEEDED"
    ev = r.run(build_command("place", object_id="P01", target_location="Place_L"))
    assert ev["error"]["code"] == "WORKTOP_FULL" and ev["error"]["returned_to"] == "A1"
    assert ev["held_object"] is None and ev["object_location"] == "A1" and r.ex.mode == "IDLE"
    assert r.world.held is None and tp.in_polygon(r.world.where("P01"), r.cfg["areas"]["A1"]["polygon"])
    assert r.at_home()


def test_areas_place_into_full_area_can_keep_holding_when_configured(make):
    blockers = {f"X{i}": item(332 + dx, -300 + dy, z=170, length=30, width=30, color=WHITE)
                for i, (dx, dy) in enumerate([(-22, -22), (22, -22), (-22, 22), (22, 22), (0, 0)])}
    r = make(level="areas", objects={"P01": item(233, 240), **blockers}, return_if_target_full=False)
    assert r.run(build_command("pick", object_id="P01", source_location="A1"))["outcome"] == "SUCCEEDED"
    ev = r.run(build_command("place", object_id="P01", target_location="Place_L"))
    assert ev["error"]["code"] == "WORKTOP_FULL" and ev["held_object"] == "P01" and r.ex.mode == "IDLE"
    assert r.world.held == "P01"
    ev = r.run(build_command("place", object_id="P01", target_location="Place_R"))
    assert ev["outcome"] == "SUCCEEDED" and r.world.held is None


def test_areas_store_finds_desk_items_by_signature(make):
    r = make(level="areas", objects={"P01": item(452, 58, z=170, color=RED),
                                     "CT01": item(512, 122, z=170, yaw=0, color=BLUE)})
    hints = {"P01": {"signature": [220, 50, 40, 0, 0, 0, 40, 16]},
             "CT01": {"signature": [40, 90, 230, 0, 0, 0, 40, 16]}}
    cmd = build_command("store")
    cmd["hints"] = hints
    ev = r.run(cmd, timeout=90)
    assert ev["outcome"] == "SUCCEEDED", ev.get("error")
    stored = {s["object_id"]: s["target_location"] for s in ev["store_result"]["stored_objects"]}
    assert stored == {"P01": "A1", "CT01": "B1"}
    assert tp.in_polygon(r.world.where("P01"), r.cfg["areas"]["A1"]["polygon"])
    assert tp.in_polygon(r.world.where("CT01"), r.cfg["areas"]["B1"]["polygon"])


# ---------------------------------------------------------------- look command & runtime switch
def test_look_reports_areas(make):
    r = make(level="verify", objects={"P01": item(233, 240), "CT01": item(452, 60, z=170, color=BLUE)})
    cmd = {"schema_version": "1.0", "request_id": "look-1", "command": "look", "sent_at": time.time()}
    ev = r.run(cmd)
    assert ev["outcome"] == "SUCCEEDED"
    assert ev["look"]["areas"]["A1"]["occupied"] and ev["look"]["areas"]["Workbrench"]["occupied"]
    assert not ev["look"]["areas"]["A2"]["occupied"]
    assert any(e["event"] == "look_result" for e in r.events) and r.at_home()


def test_runtime_switch_through_operator_topic(make):
    r = make(level="off", objects={"P01": item(233, 240)})
    r.driver.on_operator_message(json.dumps({"action": "perception", "level": "verify"}))
    assert r.ex.snapshot()["tm5"]["perception"]["level"] == "verify"
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["perception"]["level"] == "verify" and len(r.core.vision_jobs) == 3
    r.driver.on_operator_message(json.dumps({"action": "perception", "level": "bogus"}))
    assert r.driver.perception_level() == "verify"


def test_fallback_measures_a_square_by_its_sides_not_its_diagonal():
    H = tp.Homography.from_points(PIXELS, TABLE)
    objs = [{"x_mm": 300, "y_mm": 0, "yaw_deg": 30, "length_mm": 40, "width_mm": 40, "color": WHITE}]
    det = tp.detect_fallback(tp.render(H, objs, seed=3), H, tp.render(H, [], seed=1))[0]
    assert 36 < det["length_mm"] < 46 and 36 < det["width_mm"] < 46 and det["yaw_deg"] is None


@pytest.mark.parametrize("backend", [True, False], ids=["desk_vision", "builtin"])
def test_both_detectors_grasp_a_nudged_item(make, backend, monkeypatch):
    monkeypatch.setitem(tp.BACKEND, "use", backend)
    r = make(level="areas", objects={"P01": item(233, 240)})
    r.world.schedule("before", 1, "shift", object_id="P01", dx=-6, dy=8, dyaw=-25)
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["outcome"] == "SUCCEEDED", ev.get("error")
    assert ev["perception"]["verified"] == ["source_present", "grasp", "placed"]


def test_look_names_known_items_and_ignores_foreign_signature_versions(make):
    r = make(level="verify", objects={"P01": item(233, 240), "CT01": item(452, 60, z=170, color=BLUE)})
    cmd = {"schema_version": "1.0", "request_id": "look-n", "command": "look", "sent_at": time.time(),
           "hints": {"P01": {"signature": [220, 50, 40, 0, 0, 0, 40, 16]},
                     "CT01": {"signature": [40, 90, 230], "signature_version": "hue12-v1"}}}
    ev = r.run(cmd)
    a1 = ev["look"]["areas"]["A1"]["detections"][0]
    wb = ev["look"]["areas"]["Workbrench"]["detections"][0]
    assert a1["object_id"] == "P01" and a1["signature_version"] == "rgb8"
    assert wb["object_id"] is None  # a signature this matcher does not understand is not guessed at


def test_failure_names_the_object_during_store(make):
    r = make(level="areas", objects={"CT01": item(512, 122, z=170, color=BLUE)})
    cmd = build_command("store")
    cmd["hints"] = {"P01": {"signature": [220, 50, 40, 0, 0, 0, 40, 16]},
                    "CT01": {"signature": [40, 90, 230, 0, 0, 0, 40, 16]}}
    r.world.schedule("grasp", 1, "slip")
    r.world.schedule("grasp", 2, "slip")
    ev = r.run(cmd, timeout=90)
    assert ev["error"]["code"] == "GRASP_FAILED" and ev["error"]["object_id"] == "CT01"
    assert r.ex.known_locations.get("CT01") == "Workbrench" and r.ex.mode == "IDLE"


def test_areas_places_items_where_they_can_be_grasped_again(make):
    # the arm's own placements must pass its own grasp check later (finger sweep kept clear)
    r = make(level="areas", objects={"P01": item(233, 240), "CT01": item(133, 240, color=BLUE)})
    assert r.run(handover("P01", "A1", "Workbrench"))["outcome"] == "SUCCEEDED"
    assert r.run(handover("CT01", "B1", "Workbrench"))["outcome"] == "SUCCEEDED"
    cmd = build_command("store")
    cmd["hints"] = {"P01": {"signature": [220, 50, 40, 0, 0, 0, 40, 16]},
                    "CT01": {"signature": [40, 90, 230, 0, 0, 0, 40, 16]}}
    ev = r.run(cmd, timeout=120)
    assert ev["outcome"] == "SUCCEEDED", ev.get("error")
    assert {s["object_id"] for s in ev["store_result"]["stored_objects"]} == {"P01", "CT01"}


def test_hue_signature_from_desk_vision_matches_when_backend_offers_it(make):
    if tp.hue_version() is None:
        pytest.skip("desk_vision backend without signature vectors")
    r = make(level="areas", objects={"P01": item(233, 240)})
    look = {"schema_version": "1.0", "request_id": "look-h", "command": "look", "sent_at": time.time(),
            "location": "A1"}
    det = r.run(look)["look"]["areas"]["A1"]["detections"][0]
    vec = det["signature_" + tp.hue_version()]
    hints = {"signature": vec, "signature_version": tp.hue_version()}
    r.world.schedule("before", "+1", "shift", object_id="P01", dx=5, dy=-4, dyaw=20)
    ev = r.run(handover("P01", "A1", "Place_L", hints=hints))
    assert ev["outcome"] == "SUCCEEDED", ev.get("error")
