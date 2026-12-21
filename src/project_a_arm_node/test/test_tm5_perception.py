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


# ---------------------------------------------------------------------------------- check_target_full = false
def test_unseen_target_goes_there_when_the_camera_wrongly_sees_an_empty_desk_as_full(make):
    # lab 2026-12-20: the paper had moved since the empty-bench photo, so one "item" covered the whole empty area
    def phantom(rig):
        vis, real = rig.driver.vision(), rig.driver.vision().detect

        def detect(name, image, pose=None):
            dets, matrix = real(name, image, pose)
            x, y = rig.cfg["locations"]["Place_L"]["poses"][0][:2]
            return dets + [{"center_mm": [x + 40, y + 40], "yaw_deg": 0.0, "length_mm": 258.0, "width_mm": 227.0,
                            "area_mm2": 10507.0, "confidence": 0.4, "center_px": [0, 0], "signature": [250.0] * 8,
                            "polygon_mm": tp._rect(x + 40, y + 40, 0.0, 227.0, 258.0)}], matrix
        vis.detect = detect
    for check in (True, False):
        r = make(level="areas", objects={"P01": item(233, 240)}, check_target_full=check)
        phantom(r)
        ev = r.run(handover("P01", "A1", "Place_L"))
        if check:
            assert ev["error"]["code"] == "WORKTOP_FULL" and r.closes() == []
            continue
        assert ev["outcome"] == "SUCCEEDED", ev.get("error")
        assert "target_free" in ev["perception"]["skipped"] and "placed" in ev["perception"]["verified"]
        taught = r.cfg["locations"]["Place_L"]["poses"][0]
        assert max(abs(a - b) for a, b in zip(r.world.where("P01"), taught[:2])) < 6


def test_unseen_place_after_pick_command_does_not_put_it_back(make):
    blockers = {f"X{i}": item(332 + dx, -300 + dy, z=170, length=30, width=30, color=WHITE)
                for i, (dx, dy) in enumerate([(-22, -22), (22, -22), (-22, 22), (22, 22), (0, 0)])}
    r = make(level="areas", objects={"P01": item(233, 240), **blockers}, check_target_full=False)
    assert r.run(build_command("pick", object_id="P01", source_location="A1"))["outcome"] == "SUCCEEDED"
    ev = r.run(build_command("place", object_id="P01", target_location="Place_L"))
    assert ev["outcome"] == "SUCCEEDED", ev.get("error")


@pytest.mark.parametrize("check, before_grasp", [(True, ["main", "desk"]), (False, ["main"])])
def test_unseen_takes_no_picture_of_the_target_before_the_grasp(make, tmp_path, check, before_grasp):
    view = {"pose": "photo", "calibration": str(tmp_path / "cal.json"), "reference_image": str(tmp_path / "ref.png")}
    r = make(level="areas", objects={"P01": item(233, 240)}, check_target_full=check,
             looks={"main": view, "desk": view}, areas={"Workbrench": {"look": "desk"}})
    seen, real = [], r.driver._look

    def spy(loc, ctx, label=None):
        out = real(loc, ctx, label)
        seen.append((out.name, len(r.closes())))
        return out
    r.driver._look = spy
    assert r.run(handover("P01", "A1", "Workbrench"))["outcome"] == "SUCCEEDED"
    assert [name for name, closed in seen if closed == 0] == before_grasp


def test_unseen_second_item_goes_beside_the_first_and_both_can_be_stored(make):
    r = make(level="areas", objects={"P01": item(233, 240), "CT01": item(133, 240, color=BLUE)},
             check_target_full=False)
    assert r.run(handover("P01", "A1", "Workbrench"))["outcome"] == "SUCCEEDED"
    assert r.run(handover("CT01", "B1", "Workbrench"))["outcome"] == "SUCCEEDED"
    (ax, ay), (bx, by) = r.world.where("P01"), r.world.where("CT01")
    assert ((ax - bx) ** 2 + (ay - by) ** 2) ** 0.5 > 25
    assert set(r.driver._placed) == {"P01", "CT01"}
    cmd = build_command("store")
    cmd["hints"] = {"P01": {"signature": [220, 50, 40, 0, 0, 0, 40, 16]},
                    "CT01": {"signature": [40, 90, 230, 0, 0, 0, 40, 16]}}
    assert r.run(cmd, timeout=120)["outcome"] == "SUCCEEDED"
    assert r.driver._placed == {}  # picked up again: the spots are free


def test_unseen_memory_survives_a_restart_and_is_cleared_by_the_home_reset(make, tmp_path):
    r = make(level="areas", objects={"P01": item(233, 240)}, check_target_full=False)
    r.cfg["state_file"] = str(tmp_path / "state.json")
    assert r.run(handover("P01", "A1", "Place_L"))["outcome"] == "SUCCEEDED"
    again = Tm5Driver(config=r.cfg, link=FakeLink(r.core), armed=True, allow_unverified=True)
    assert again._placed["P01"]["loc"] == "Place_L"
    again.sync_world_from_inventory([{"object_id": "P01", "location": "A1"}])
    assert again._placed == {} and json.loads((tmp_path / "state.json").read_text())["placed"] == {}


def test_unseen_storage_slots_are_still_checked(make):
    r = make(level="areas", objects={"P01": item(452, 58, z=170), "X": item(233, 240, color=WHITE, width=30)},
             check_target_full=False)
    cmd = build_command("store")
    cmd["hints"] = {"P01": {"signature": [220, 50, 40, 0, 0, 0, 40, 16]}}
    r.run(cmd, timeout=90)
    assert r.driver._placed == {} and "target_free" not in r.driver.task_report(cmd["request_id"])["skipped"]


# ---------------------------------------------------------------- lab patch 2026-12-20: tidy without signatures
LOOKS = {"P01": {"length_mm": [40, 40], "width_mm": [16, 16], "rgb": list(RED)},
         "CT01": {"length_mm": [40, 40], "width_mm": [16, 16], "rgb": list(BLUE)}}


def store_of(ev):
    assert ev["outcome"] == "SUCCEEDED", ev.get("error")
    return {s["object_id"]: s["target_location"] for s in ev["store_result"]["stored_objects"]}


def test_areas_store_uses_learned_looks_and_takes_only_what_was_asked(make):
    r = make(level="areas", objects={"P01": item(452, 58, z=170, color=RED),
                                     "CT01": item(512, 122, z=170, yaw=0, color=BLUE)})
    r.driver._looks = json.loads(json.dumps(LOOKS))
    ev = r.run(build_command("store", object_ids=["CT01"]), timeout=90)
    assert store_of(ev) == {"CT01": "B1"}
    assert tp.in_polygon(r.world.where("CT01"), r.cfg["areas"]["B1"]["polygon"])
    assert r.world.where("P01") == pytest.approx((452, 58), abs=1)


def test_areas_store_finds_an_item_registered_from_a_photo_by_its_position(make):
    r = make(level="areas", objects={"N01": item(452, 58, z=170, color=GREEN),
                                     "CT01": item(512, 122, z=170, yaw=0, color=BLUE)})
    r.driver._looks = json.loads(json.dumps(LOOKS))
    r.ex.inventory_catalog["N01"] = {"location": "Workbrench", "home_location": "A1"}
    r.ex.known_locations.pop("P01", None)
    r.ex.inventory_catalog.pop("P01", None)
    cmd = build_command("store", object_ids=["N01", "CT01"])
    cmd["hints"] = {"N01": {"name_en": "marker", "xy_mm": [466, 70], "yaw_deg": 80.0}}
    ev = r.run(cmd, timeout=90)
    assert store_of(ev) == {"N01": "A1", "CT01": "B1"}
    assert tp.in_polygon(r.world.where("N01"), r.cfg["areas"]["A1"]["polygon"])


def test_store_says_not_on_worktop_when_nothing_there_looks_like_it(make):
    r = make(level="areas", objects={"FOREIGN": item(452, 58, z=170, color=GREEN)})
    r.driver._looks = json.loads(json.dumps(LOOKS))
    ev = r.run(build_command("store", object_ids=["P01"]), timeout=60)
    assert store_of(ev) == {}
    assert ev["store_result"]["skipped_objects"] == [
        {"object_id": "P01", "reason": "NOT_ON_WORKTOP", "area": "Workbrench"}]
    assert r.world.where("FOREIGN") == pytest.approx((452, 58), abs=1)


def test_identify_rules(make):
    r = make(level="areas")
    d, det = r.driver, lambda x, y, rgb: {"center_mm": [x, y], "length_mm": 40, "width_mm": 16, "signature": list(rgb)}
    d._looks = json.loads(json.dumps(LOOKS))
    red, red2, green = det(450, 60, RED), det(510, 120, RED), det(470, 100, GREEN)
    assert d._identify([green, red], "Workbrench")["P01"] is red
    assert d._identify([red], "Workbrench", wanted=("CT01",)) == {}       # looks like P01: never taken for CT01
    d._looks["N09"] = dict(LOOKS["P01"])                                  # twins: not guessed
    assert d._identify([red], "Workbrench") == {}
    d._placed["N09"] = {"loc": "Workbrench", "center_mm": [512, 121], "yaw_deg": 0, "length_mm": 40, "width_mm": 16}
    assert d._identify([red2], "Workbrench")["N09"] is red2               # unless this arm put one of them there
    two = {"N01": {"xy_mm": [470, 95]}, "N02": {"xy_mm": [472, 102]}}
    assert d._by_hint_position([green], "Workbrench", two) == {}          # contested
    assert d._by_hint_position([green], "Workbrench", {"N01": {"xy_mm": [470, 95]}})["N01"] is green
    assert d._by_hint_position([green], "Workbrench", {"N01": {"xy_mm": [470, 145]}}) == {}


def test_learned_look_is_kept_when_something_else_lies_in_the_slot(make, tmp_path):
    r = make(level="areas")
    r.driver.cfg["_path"] = str(tmp_path / "site.json")
    det = {"center_mm": [0, 0], "length_mm": 40, "width_mm": 16, "signature": list(RED)}
    r.driver._learn_look("P01", "Workbrench", det)
    assert "P01" not in r.driver._looks                                   # only from a storage slot
    r.driver._learn_look("P01", "A1", det)
    r.driver._learn_look("P01", "A1", dict(det, signature=list(BLUE)))
    assert r.driver._looks["P01"]["rgb"] == list(RED) and r.driver._load_looks() == r.driver._looks


def test_reference_follows_a_sheet_that_moved_centimetres():
    cv2 = pytest.importorskip("cv2")
    ref = np.full((1944, 2592, 3), 5, np.uint8)
    cv2.rectangle(ref, (700, 300), (1900, 1700), (190, 190, 190), -1)
    cv2.rectangle(ref, (900, 500), (1700, 1500), (20, 20, 20), 8)
    now = cv2.warpAffine(ref, np.float32([[1, 0, 260], [0, 1, -200]]), (2592, 1944), borderValue=(5, 5, 5))
    moved = tp.align_reference(now, ref)
    assert np.abs(moved.astype(int) - now).mean() < 2.0 < np.abs(ref.astype(int) - now).mean()


def test_reference_follows_a_slightly_skewed_sheet_so_printed_lines_vanish():
    cv2 = pytest.importorskip("cv2")
    ref = np.full((1944, 2592, 3), 5, np.uint8)
    cv2.rectangle(ref, (450, 250), (2300, 1800), (190, 190, 190), -1)
    cv2.rectangle(ref, (500, 500), (2240, 1500), (20, 20, 20), 10)
    skew = np.float32([[1.006, 0.012, -20], [-0.004, 0.994, 12]])
    now = cv2.warpAffine(ref, skew, (2592, 1944), borderValue=(5, 5, 5))
    cv2.rectangle(now, (1700, 1300), (1850, 1520), (30, 60, 160), -1)     # an item across the printed frame
    moved = tp.align_reference(now, ref).astype(int)
    frame = cv2.warpAffine((ref[..., 0] == 20).astype(np.uint8), skew, (2592, 1944)).astype(bool)
    frame[1250:1570, 1650:1900] = False
    assert (np.abs(moved - now)[frame].mean(axis=1) > 60).mean() < 0.05


def test_areas_store_takes_back_an_item_this_arm_put_down_even_if_only_part_of_it_is_seen(make):
    r = make(level="areas", objects={"P01": item(452, 58, z=170, length=20, width=8, color=GREEN)})
    r.driver._looks = {"P01": dict(LOOKS["P01"], width_mm=[21, 21])}       # learned in its slot: bigger, other colour
    assert store_of(r.run(build_command("store", object_ids=["P01"]), timeout=60)) == {}     # could be anything
    r.driver._placed["P01"] = {"loc": "Workbrench", "center_mm": [456, 62], "yaw_deg": 90.0, "length_mm": 40.0,
                               "width_mm": 21.0}
    r.ex.known_locations["P01"] = "Workbrench"
    assert store_of(r.run(build_command("store", object_ids=["P01"]), timeout=90)) == {"P01": "A1"}


def test_something_that_cannot_be_separated_is_not_called_empty(make):
    r = make(level="areas", objects={})
    poly = r.cfg["areas"]["A1"]["polygon"]
    cx, cy = (sum(p[i] for p in poly) / len(poly) for i in (0, 1))
    look = r.cfg["areas"]["A1"]["look"]
    def blob(x, y, length, width):
        return {"center_mm": [x, y], "length_mm": length, "width_mm": width,
                "polygon_mm": tp._rect(x, y, 0.0, length, width)}
    inside = [a["polygon"] for a in r.cfg["areas"].values() if a["look"] == look]
    far = next((cx + dx, cy + dy) for dx in range(0, 400, 5) for dy in (0, 60, -60)
               if not any(tp.in_polygon((cx + dx, cy + dy), p) for p in inside))
    reach = 2 * max(abs(far[0] - cx), abs(far[1] - cy)) + 40
    assert r.driver._unclear([blob(*far, reach, reach)], "A1")
    assert not r.driver._unclear([blob(*far, reach, 3.0)], "A1")      # a printed line is not an item
    assert not r.driver._unclear([blob(cx, cy, 40, 16)], "A1")        # a normal item belongs to an area
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["error"]["reason"] == "ITEM_NOT_IN_AREA"                # really empty stays "empty"


@pytest.mark.parametrize("area", ["Place_L", "Place_R"])
def test_item_on_the_desk_is_handed_over_without_going_back_to_its_slot(make, area):
    r = make(level="areas", objects={"P01": item(233, 240), "CT01": item(133, 240, color=BLUE)},
             check_target_full=False)
    assert r.run(handover("P01", "A1", "Workbrench"))["outcome"] == "SUCCEEDED"
    assert r.run(handover("CT01", "B1", "Workbrench"))["outcome"] == "SUCCEEDED"
    other = r.world.where("CT01")
    ev = r.run(handover("P01", "Workbrench", area))
    assert ev["outcome"] == "SUCCEEDED", ev.get("error")
    assert ev["object_location"] == area and r.driver._placed["P01"]["loc"] == area
    assert tp.in_polygon(r.world.where("P01"), r.cfg["areas"][area]["polygon"])
    assert r.world.where("CT01") == other and r.core.violations == [] and r.ex.mode == "IDLE"


def test_desk_handover_takes_the_asked_item_by_look_or_by_position(make):
    r = make(level="areas", objects={"N01": item(452, 58, z=170, color=GREEN),
                                     "CT01": item(512, 122, z=170, yaw=0, color=BLUE)}, check_target_full=False)
    r.driver._looks = json.loads(json.dumps(LOOKS))
    for oid, home in (("N01", "A1"), ("CT01", "B1")):
        r.ex.inventory_catalog[oid] = {"location": "Workbrench", "home_location": home}
        r.ex.known_locations[oid] = "Workbrench"
    r.ex.known_locations.pop("P01", None)
    r.ex.inventory_catalog.pop("P01", None)
    ev = r.run(handover("CT01", "Workbrench", "Place_R"))
    assert ev["outcome"] == "SUCCEEDED", ev.get("error")
    assert r.world.where("N01") == pytest.approx((452, 58), abs=1)
    ev = r.run(handover("N01", "Workbrench", "Place_L", hints={"xy_mm": [466, 70], "yaw_deg": 80.0}))
    assert ev["outcome"] == "SUCCEEDED", ev.get("error")
    assert tp.in_polygon(r.world.where("N01"), r.cfg["areas"]["Place_L"]["polygon"])
    assert tp.in_polygon(r.world.where("CT01"), r.cfg["areas"]["Place_R"]["polygon"])


def test_desk_handover_of_a_missing_item_grasps_nothing(make):
    r = make(level="areas", objects={"P01": item(233, 240)}, check_target_full=False)
    r.ex.inventory_catalog["P01"] = {"location": "Workbrench", "home_location": "A1"}
    r.ex.known_locations["P01"] = "Workbrench"
    ev = r.run(handover("P01", "Workbrench", "Place_L"))
    assert ev["error"]["code"] == "OBJECT_NOT_FOUND" and r.closes() == [] and r.ex.mode == "IDLE"


def test_a_slot_pick_is_refused_only_when_the_item_there_is_clearly_another_one(make):
    r = make(level="areas", objects={"CT01": item(233, 240, color=BLUE)})
    r.driver._looks = json.loads(json.dumps(LOOKS))
    ev = r.run(handover("P01", "A1", "Place_L"))
    assert ev["error"]["code"] == "WRONG_OBJECT_IN_SLOT" and ev["error"]["reason"] == "APPEARANCE_MISMATCH"
    assert r.ex.mode == "IDLE" and r.closes() == [] and r.world.where("CT01") == pytest.approx((233, 240), abs=1)
    det = {"center_mm": [0, 0], "length_mm": 40, "width_mm": 16, "signature": list(GREEN)}
    assert r.driver._looks_like_another("P01", det) is None                               # unlike anything: no claim
    assert r.driver._looks_like_another("P01", dict(det, signature=list(RED))) is None
    assert r.driver._looks_like_another("N01", dict(det, signature=list(RED))) is None    # look never learned
    assert r.driver._looks_like_another("CT01", dict(det, signature=list(RED))) == "P01"


def test_slot_occupied_looks_at_the_slot(make):
    from project_a_arm_node.tm5_driver import _OperatorCtx
    r = make(level="areas", objects={"P01": item(233, 240, color=RED)})
    assert r.driver.slot_occupied("A1", _OperatorCtx()) is True
    assert r.driver.slot_occupied("A2", _OperatorCtx()) is False
    assert r.driver.slot_occupied("Workbrench", _OperatorCtx()) is None
    r.driver._plevel = "verify"
    assert r.driver.slot_occupied("A1", _OperatorCtx()) is None


# ---------------------------------------------------------------- 2026-12-20: the camera and the command decide
def record(r, oid, location, home):
    r.ex.inventory_catalog[oid] = {"object_id": oid, "location": location, "home_location": home}
    r.ex.known_locations[oid] = location


def test_store_goes_ahead_when_the_records_are_wrong_about_the_slot(make):
    r = make(level="areas", objects={"P01": item(452, 58, z=170, color=RED)})
    r.driver._looks = json.loads(json.dumps(LOOKS))
    record(r, "E01", "A1", "A4")  # the database has the eraser in the pen's slot, the camera sees it empty
    assert store_of(r.run(build_command("store", object_ids=["P01"]), timeout=90)) == {"P01": "A1"}
    assert r.ex.known_locations == {**r.ex.known_locations, "P01": "A1", "E01": "UNKNOWN"}
    assert r.core.violations == []


def test_store_leaves_the_item_when_the_slot_is_seen_to_be_taken(make):
    r = make(level="areas", objects={"P01": item(452, 58, z=170, color=RED), "CT01": item(233, 240, color=BLUE)})
    r.driver._looks = json.loads(json.dumps(LOOKS))
    record(r, "CT01", "A1", "B1")
    ev = r.run(build_command("store", object_ids=["P01"]), timeout=90)
    assert store_of(ev) == {} and ev["store_result"]["skipped_objects"][0]["reason"] == "HOME_OCCUPIED"
    assert r.closes() == [] and r.ex.mode == "IDLE"


@pytest.mark.parametrize("source", ["Workbrench", "Place_L", "Place_R"])
def test_named_items_are_put_into_the_slot_that_was_asked_for(make, source):
    r = make(level="areas", objects={"P01": item(233, 240)}, check_target_full=False)
    assert r.run(handover("P01", "A1", source))["outcome"] == "SUCCEEDED"
    ev = r.run(handover("P01", source, "B1"))
    assert ev["outcome"] == "SUCCEEDED", ev.get("error")
    assert tp.in_polygon(r.world.where("P01"), r.cfg["areas"]["B1"]["polygon"]) and r.core.violations == []
    ev = r.run(handover("P01", "B1", "A1"))  # and straight from one slot to another
    assert ev["outcome"] == "SUCCEEDED", ev.get("error")
    assert tp.in_polygon(r.world.where("P01"), r.cfg["areas"]["A1"]["polygon"])


@pytest.mark.parametrize("area", ["Place_L", "Place_R"])
def test_store_collects_a_named_item_from_a_hand_over_area(make, area):
    r = make(level="areas", objects={"P01": item(233, 240), "CT01": item(133, 240, color=BLUE)},
             check_target_full=False)
    assert r.run(handover("P01", "A1", area))["outcome"] == "SUCCEEDED"
    ev = r.run(build_command("store", object_ids=["P01"], source_location=area), timeout=90)
    assert store_of(ev) == {"P01": "A1"} and r.core.violations == []


def test_a_slot_that_is_seen_to_be_taken_gets_nothing_on_top(make):
    r = make(level="areas", objects={"P01": item(233, 240), "CT01": item(133, 240, color=BLUE)})
    r.ex.known_locations["CT01"] = r.ex.inventory_catalog["CT01"]["location"] = "UNKNOWN"  # nobody recorded it
    ev = r.run(handover("P01", "A1", "B1"))
    assert ev["error"]["code"] == "WORKTOP_FULL" and r.ex.mode == "IDLE"
    assert r.world.where("CT01") == pytest.approx((133, 240), abs=1)
    assert tp.in_polygon(r.world.where("P01"), r.cfg["areas"]["A1"]["polygon"])


def test_areas_store_finds_a_photo_item_lying_where_this_arm_once_put_another_one(make):
    """2026-12-21 on the real arm: the arm had put the eraser on the desk, a person moved it away and laid a new
    USB stick near that spot.  Jarvis had just seen the stick on a photo; that fresh position must win over the
    arm's older memory of where it put the eraser (the pick itself already checks in this order)."""
    r = make(level="areas", objects={"N03": item(452, 58, z=170, color=GREEN)})
    r.driver._looks = json.loads(json.dumps(LOOKS))
    r.driver._placed["CT01"] = {"loc": "Workbrench", "center_mm": [468, 72], "yaw_deg": 0.0, "length_mm": 40.0,
                                "width_mm": 16.0}                     # put here by the arm, since moved away by hand
    r.ex.known_locations["CT01"] = "Workbrench"
    r.ex.inventory_catalog["N03"] = {"location": "Workbrench", "home_location": "A1"}
    cmd = build_command("store", object_ids=["N03"])
    cmd["hints"] = {"N03": {"name_en": "USB flash drive", "xy_mm": [455, 60], "yaw_deg": 80.0}}
    ev = r.run(cmd, timeout=90)
    assert store_of(ev) == {"N03": "A1"}, ev.get("store_result")
    assert tp.in_polygon(r.world.where("N03"), r.cfg["areas"]["A1"]["polygon"])
