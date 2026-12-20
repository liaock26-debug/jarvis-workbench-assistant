"""On-site setup steps (arm_vision) against the fake controller + fake desk: reference photo, coin
calibration, yaw offset, detect-and-touch, gripper-sensor discovery.  Simulation only."""
import builtins
import json
import os
import random
import sys

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from project_a_arm_node import arm_vision  # noqa: E402
from project_a_arm_node import tm5_perception as tp  # noqa: E402
from project_a_arm_node.arm_check import Guide  # noqa: E402
from project_a_arm_node.fake_tm_core import FakeLink, FakeTmCore  # noqa: E402
from project_a_arm_node.fake_tm_world import FakeWorld  # noqa: E402
from project_a_arm_node.tm5_config import load_config  # noqa: E402

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "config", "tm5_site.example.json")
PHOTO_POSE = [340, 0, 400, 180, 0, 90]
PIXELS = [[0, 0], [640, 0], [640, 480], [0, 480]]
TABLE = [[620, -380], [620, 380], [60, 380], [60, -380]]
COINS = [[200, -250], [520, -150], [300, 120], [480, 300], [150, 320]]


@pytest.fixture
def site(tmp_path):
    raw = json.load(open(EXAMPLE, encoding="utf-8"))
    raw["state_file"] = None
    raw["motion"]["move_timeout_sec"] = 6
    raw["photo_pose"] = PHOTO_POSE
    raw["photo"] = {"enabled": False, "method": "vision_job", "vision_job": "job1", "image_timeout_sec": 2,
                    "capture_wait_sec": 0.0, "save_dir": None}
    raw["perception"] = {"level": "off", "settle_sec": 0.0, "save_dir": None}
    shuffled = COINS[:]
    random.Random(4).shuffle(shuffled)
    raw["desk_marks"] = {f"mark{i + 1}": xy for i, xy in enumerate(shuffled)}
    path = tmp_path / "tm5_site.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    cfg = load_config(str(path))
    world = FakeWorld(tp.Homography.from_points(PIXELS, TABLE).H, PHOTO_POSE)
    core = FakeTmCore(start_pose_mmdeg=cfg["home"], limits_mm=cfg["workspace_limits_mm"], speed_scale=80.0,
                      gripper={"module": 1, "pin": 0, "close_state": 1, "sensor_pin": 2})
    core.world = world
    yield path, cfg, core, world
    core.shutdown()


def coin(xy):
    return {"x": xy[0], "y": xy[1], "z": 150, "length": 20, "width": 20, "color": (230, 180, 40)}


def test_pairing_recovers_shuffled_touch_order():
    H = tp.Homography.from_points(PIXELS, TABLE)
    pixels = [list(H.to_px(np.array(c, float))) for c in COINS]
    touched = [COINS[i] for i in (3, 0, 4, 1, 2)]
    homo, rms, perm, ratio = arm_vision.best_pairing(pixels, touched)
    assert rms < 0.5 and ratio > 3
    assert np.allclose(homo.to_mm(np.array([320, 240.0])), H.to_mm(np.array([320, 240.0])), atol=1)


def test_reference_calib_yaw_touch_and_summary(site, monkeypatch, capsys):
    path, cfg, core, world = site
    sess = arm_vision.Session(cfg, Guide(auto_yes=True), link=FakeLink(core))
    assert arm_vision.step_reference(sess, "main", str(path)) == 0
    assert (path.parent / "vision" / "main_reference.png").is_file()
    for i, xy in enumerate(COINS):
        world.add(f"coin{i}", **coin(xy))
    assert arm_vision.step_calib(sess, "main", str(path), n_coins=5, marks=True) == 0
    cal = json.loads((path.parent / "vision" / "main_calibration.json").read_text())
    assert cal["rms_mm"] < 3 and cal["pose"][:3] == pytest.approx(PHOTO_POSE[:3], abs=1)
    world.objects.clear()
    assert arm_vision.step_reference(sess, "main", str(path)) == 0

    # yaw: pen laid at A1 the way the taught pose grasps it, but the camera/tool rz differ by 12 deg
    world.yaw_offset = -12.0
    world.add("pen", x=233, y=240, z=158, length=120, width=9, yaw=12.0, color=(220, 50, 40))
    assert arm_vision.step_yaw(sess, "A1", str(path)) == 0
    offset = json.loads(path.read_text())["perception"]["grasp"]["yaw_offset_deg"]
    assert offset == pytest.approx(-12.0, abs=3)

    world.objects.clear()
    world.add("box", x=240, y=232, z=158, length=40, width=16, yaw=20.0, color=(40, 90, 230))
    monkeypatch.setattr(builtins, "input", lambda prompt="": "y")
    sess.cfg["perception"]["grasp"]["yaw_offset_deg"] = 0.0
    assert arm_vision.step_touch(sess, "A1") == 0
    status = arm_vision.load_status(cfg)
    assert status["touch"]["result"] == "aligned"
    assert status["touch"]["pose"][:2] == pytest.approx([240, 232], abs=3)
    lowest = min(e[2][2] for e in core.log if e[0] == "move")
    assert lowest >= 158 + 15 - 0.5  # never below 15 mm above the grasp height
    sess.close()
    assert arm_vision.summary(load_config(str(path))) == 0
    out = capsys.readouterr().out
    assert "對準" in out or "aligned" in out


def test_gripper_test_finds_the_holding_input(site):
    path, cfg, core, world = site

    class PenGuide(Guide):
        def confirm(self, title, lines):
            if "筆" in title:  # the person puts a pen between the open fingers
                p = core.pose_mmdeg()
                world.add("pen", x=p[0], y=p[1], z=p[2], length=100, width=9, yaw=p[5] - 90)
            return True

    assert arm_vision.step_gripper(cfg, str(path), PenGuide(), link=FakeLink(core)) == 0
    raw = json.loads(path.read_text())
    assert raw["gripper"]["use_grasp_sensor"] is True
    assert raw["gripper"]["grasp_sensor"] == {"module": "end_effector", "pin": 2, "active": 1}


def test_level_switch_writes_config_only_with_valid_level(site):
    path, *_ = site
    arm_vision.set_perception_key(str(path), "level", "verify")
    assert json.loads(path.read_text())["perception"]["level"] == "verify"
    with pytest.raises(Exception):
        arm_vision.set_perception_key(str(path), "level", "everything")
    assert json.loads(path.read_text())["perception"]["level"] == "verify"
