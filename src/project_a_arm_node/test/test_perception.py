"""Local perception library (perception.py / perception_sim.py / desk_vision.py): numpy only, no network.

Synthetic renders with exact truth plus the failures a real camera shows. These prove the maths and the
robustness logic; they do not prove the real camera, lens, lighting or calibration (see
docs/VISION_HANDOFF.md, section "Perception on site").
"""
import json
import math
import os
import sys
import time
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from project_a_arm_node import perception as pc  # noqa: E402
from project_a_arm_node import perception_sim as sim  # noqa: E402

SCENE = [{"object_id": "P01", "xy_mm": [525, 228], "axis_deg": 20},
         {"object_id": "E01", "xy_mm": [418, 133], "axis_deg": -35},
         {"object_id": "CT01", "xy_mm": [520, -128], "axis_deg": 80},
         {"object_id": "LEAD01", "xy_mm": [515, -232], "axis_deg": 0},
         {"kind": "scissors", "xy_mm": [330, 40], "axis_deg": 30}]
EXPECTED_AREA = {"P01": "A1", "E01": "A4", "CT01": "B1", "LEAD01": "B2", None: "Workbrench"}


@pytest.fixture(scope="module")
def site():
    return sim.default_site()


def nearest(dets, xy):
    return min(dets, key=lambda d: math.dist(d["xy_mm"], xy))


def axis_error(a, b):
    d = abs(pc._norm_angle(a - b))
    return min(d, 180 - d)


def check_scene(res, truth, centre_mm=3.0, axis_deg=3.0):
    dets = res["detections"]
    used = set()
    for t in truth:
        d = nearest(dets, t["xy_mm"])
        assert math.dist(d["xy_mm"], t["xy_mm"]) <= centre_mm, (t["kind"], d["xy_mm"], t["xy_mm"])
        assert axis_error(d["axis_deg"], t["axis_deg"]) <= axis_deg, (t["kind"], d["axis_deg"], t["axis_deg"])
        used.add(id(d))
    extra = [d for d in dets if id(d) not in used and d["reason"] != "touches_image_edge"]
    assert not extra, extra
    return dets


# ---------------------------------------------------------------- geometry and image I/O
def test_calibration_round_trip_and_hull():
    px = [(100, 100), (1100, 120), (1080, 850), (90, 840)]
    mm = [(600, 200), (600, -200), (300, -190), (310, 210)]
    cal = pc.Calibration.from_points(px, mm, [1280, 960])
    for (u, v), (x, y) in zip(px, mm):
        tx, ty = cal.to_table(u, v)
        assert abs(tx - x) < 0.01 and abs(ty - y) < 0.01
        bu, bv = cal.to_pixel(x, y)
        assert abs(bu - u) < 0.01 and abs(bv - v) < 0.01
    assert cal.contains(450, 0) and not cal.contains(900, 0)
    assert cal.rms_mm() < 0.01


def test_png_round_trip_and_as_rgb_inputs(tmp_path):
    rgb = (np.arange(30 * 40 * 3) % 251).astype(np.uint8).reshape(30, 40, 3)
    data = pc.encode_png(rgb)
    assert np.array_equal(pc.as_rgb(data), rgb)
    path = tmp_path / "x.png"
    path.write_bytes(data)
    assert np.array_equal(pc.as_rgb(str(path)), rgb)
    assert np.array_equal(pc.as_rgb(rgb.astype(np.float32)), rgb)
    bgr = rgb[:, :, ::-1].copy()
    msg = SimpleNamespace(encoding="bgr8", width=40, height=30, step=40 * 3, data=bgr.tobytes())
    assert np.array_equal(pc.as_rgb(msg), rgb)                       # ROS sensor_msgs/Image, as on the arm
    mono = SimpleNamespace(encoding="mono8", width=40, height=30, step=40, data=rgb[:, :, 0].tobytes())
    assert pc.as_rgb(mono).shape == (30, 40, 3)


def test_components_are_8_connected_and_shift_matches_reference():
    mask = np.zeros((6, 6), bool)
    mask[0, 0] = mask[1, 1] = mask[2, 2] = True        # diagonal chain: one component
    mask[4, 4] = mask[4, 5] = True
    assert sorted(len(ys) for ys, _ in pc.components(mask)) == [2, 3]
    a = np.random.default_rng(0).random((7, 9, 3)).astype(np.float32)

    def ref(arr, dy, dx):
        h, w = arr.shape[:2]
        return arr[np.clip(np.arange(h) - dy, 0, h - 1)][:, np.clip(np.arange(w) - dx, 0, w - 1)]
    assert all(np.array_equal(pc._shifted(a, dy, dx), ref(a, dy, dx)) for dy in range(-8, 9) for dx in range(-10, 11))


def test_downscale_integer_path_matches_float_mean():
    img = np.random.default_rng(1).integers(0, 256, (40, 64, 3)).astype(np.uint8)
    fast = pc.downscale(img, 4)
    slow = img.astype(np.float32).reshape(10, 4, 16, 4, 3).mean(axis=(1, 3))
    assert np.allclose(fast, slow, atol=1e-4)


# ---------------------------------------------------------------- detection on synthetic renders
def test_clean_scene_every_item_measured_and_in_its_area(site):
    rgb, truth = sim.render(site, SCENE, seed=3)
    res = site.analyze(rgb, "desk")
    dets = check_scene(res, truth, centre_mm=2.0, axis_deg=1.0)
    for t in truth:
        d = nearest(dets, t["xy_mm"])
        assert d["area"] == EXPECTED_AREA[t["object_id"]]
        assert abs(d["long_mm"] - t["long_mm"]) <= 8 and abs(d["short_mm"] - t["short_mm"]) <= 6
        assert d["graspable"], d
        assert abs(axis_error(d["yaw_deg"], d["axis_deg"]) - 90) < 1e-6          # fingers close across
    assert res["method"] == "reference" and res["elapsed_ms"] < 1000


@pytest.mark.parametrize("perturb", [
    {"exposure": 0.75}, {"exposure": 1.3}, {"gradient": 0.12}, {"jitter_px": 3},
    {"glare": [330, -60, 40, 70]}, {"glare": [420, 130, 25, 90]}, {"noise": 4.5, "blur": 2},
    {"exposure": 0.85, "jitter_px": 2, "gripper": True},
])
def test_perturbed_scene_still_correct(site, perturb):
    rgb, truth = sim.render(site, SCENE, perturb, seed=5)
    res = site.analyze(rgb, "desk")
    check_scene(res, truth, centre_mm=4.0, axis_deg=3.0)
    if perturb.get("gripper"):
        edge = [d for d in res["detections"] if d["reason"] == "touches_image_edge"]
        assert edge and not any(d["graspable"] for d in edge)


def test_item_shifted_and_rotated(site):
    moved = [dict(SCENE[0], xy_mm=[505, 250], axis_deg=-60)]
    rgb, truth = sim.render(site, moved, seed=2)
    check_scene(site.analyze(rgb, "desk"), truth, centre_mm=2.0, axis_deg=1.0)


def test_black_marker_on_black_bench_is_found(site):
    rgb, truth = sim.render(site, [{"kind": "marker", "xy_mm": [420, -140], "axis_deg": 70}], seed=4)
    dets = site.analyze(rgb, "desk")["detections"]
    assert dets and math.dist(nearest(dets, truth[0]["xy_mm"])["xy_mm"], truth[0]["xy_mm"]) < 20


def test_empty_bench_has_no_detections(site):
    for perturb in ({}, {"exposure": 1.25, "jitter_px": 2}, {"glare": [450, 0, 40, 80]}):
        rgb, _ = sim.render(site, [], perturb, seed=8)
        assert site.analyze(rgb, "desk")["detections"] == [], perturb


def test_bad_photos_are_refused(site):
    w, h = site.camera.size
    noise = np.random.default_rng(0).integers(0, 255, (h, w, 3)).astype(np.uint8)
    for img in (noise, np.zeros((h, w, 3), np.uint8), np.full((h, w, 3), 255, np.uint8)):
        with pytest.raises(pc.BadPhoto):
            site.analyze(img, "desk")


def test_without_reference_the_table_colour_fallback_works():
    plain = sim.default_site(reference=False)
    rgb, truth = sim.render(plain, SCENE[:2] + SCENE[3:4], {"tape": False}, seed=6)   # markings need a reference
    res = plain.analyze(rgb, "desk")
    assert res["method"] == "table_colour"
    for t in truth:
        assert math.dist(nearest(res["detections"], t["xy_mm"])["xy_mm"], t["xy_mm"]) < 4


def test_no_cv2_path_gives_the_same_answer(site, monkeypatch):
    rgb, truth = sim.render(site, SCENE[:2], seed=9)
    monkeypatch.setattr(pc, "cv2", None)
    a = site.analyze(rgb, "desk")["detections"]
    check_scene({"detections": a}, truth, centre_mm=2.0, axis_deg=1.0)


def test_speed_full_resolution_frame():
    camera = sim.SimCamera(size=(2592, 1944), mm_per_px=0.62 * 1280 / 2592)
    big = sim.default_site(camera)
    rgb, truth = sim.render(big, SCENE[:3], {"jitter_px": 3}, seed=1)
    big.analyze(rgb, "desk")                                   # first call prepares the reference
    started = time.perf_counter()
    res = big.analyze(rgb, "desk")
    elapsed = time.perf_counter() - started
    check_scene(res, truth, centre_mm=3.0, axis_deg=2.0)
    assert elapsed < 0.6, elapsed                              # ~0.13 s measured; generous for slow CI


# ---------------------------------------------------------------- areas, matching, free spots, comparing
def test_area_occupied_objects_in_and_missing_item(site):
    rgb, _ = sim.render(site, SCENE[1:], seed=3)                 # pen missing from A1
    res = site.analyze(rgb, "desk")
    assert site.area_occupied(rgb, "A1", res) == {"area": "A1", "occupied": False, "count": 0, "detections": []}
    assert site.area_occupied(rgb, "A4", res)["count"] == 1
    assert [d["area"] for d in site.objects_in(rgb, "Workbrench", res)] == ["Workbrench"]


def registered(site):
    rgb, truth = sim.render(site, SCENE[:4], seed=3)
    dets = site.analyze(rgb, "desk")["detections"]
    return [{"object_id": t["object_id"], "signature": nearest(dets, t["xy_mm"])["signature"]} for t in truth]


def test_match_finds_items_after_they_moved_and_flags_foreign(site):
    items = registered(site)
    shuffled = [dict(SCENE[0], xy_mm=[320, -40]), dict(SCENE[1], xy_mm=[520, 230], axis_deg=50),
                dict(SCENE[2], xy_mm=[420, -230]), dict(SCENE[3], xy_mm=[300, 300], axis_deg=-70)]
    rgb, truth = sim.render(site, shuffled, {"foreign": [{"kind": "key", "xy_mm": [420, 230]}]}, seed=12)
    dets = site.analyze(rgb, "desk")["detections"]
    result = pc.match(dets, items)
    by_id = {m["object_id"]: m for m in result["matches"]}
    for t in truth:
        if t["foreign"]:
            continue
        m = by_id[t["object_id"]]
        assert math.dist(dets[m["index"]]["xy_mm"], t["xy_mm"]) < 5, t["object_id"]
        assert not m["ambiguous"], m
    foreign = [i for i in result["unmatched"] if math.dist(dets[i]["xy_mm"], [420, 230]) < 10]
    assert foreign and result["missing"] == []


def test_match_is_ambiguous_between_identical_items(site):
    pen_sig = registered(site)[0]
    rgb, _ = sim.render(site, [dict(SCENE[0]), dict(SCENE[0], xy_mm=[320, -40], axis_deg=-20)], seed=14)
    result = pc.match(site.analyze(rgb, "desk")["detections"], [pen_sig])
    assert result["matches"][0]["ambiguous"]


def test_free_spot_and_area_full(site):
    rgb, _ = sim.render(site, [], seed=3)
    empty = site.free_spot(rgb, "A2", (60, 30))
    assert empty["ok"] and math.dist(empty["xy_mm"], sim.SIM_LOCATIONS["A2"]) < 5
    clutter = [{"kind": "box", "xy_mm": [520, 130], "axis_deg": 0}]
    rgb, _ = sim.render(site, clutter, seed=3)
    assert site.free_spot(rgb, "A2", (60, 30))["reason"] == "AREA_FULL"
    rgb, _ = sim.render(site, [{"kind": "pen", "xy_mm": [320, 0], "axis_deg": 90}], seed=3)
    spot = site.free_spot(rgb, "Workbrench", (60, 30))
    assert spot["ok"]
    half_x, half_y = (30, 15) if spot["axis_deg"] == 0 else (15, 30)
    gap_x = abs(spot["xy_mm"][0] - 320) - half_x - 5          # the pen: 10 mm wide along y, 140 mm long
    gap_y = abs(spot["xy_mm"][1]) - half_y - 70
    assert max(gap_x, gap_y) >= 4, spot                        # clear of the pen, with some clearance
    analysis = site.analyze(rgb, "desk")                                   # summary-only obstacles work too
    assert site.free_spot(None, "Workbrench", (60, 30), analysis=analysis)["ok"]


def test_compare_left_arrived_stayed(site):
    before, _ = sim.render(site, SCENE[:3], seed=3)
    after, _ = sim.render(site, [SCENE[0], dict(SCENE[1], xy_mm=[300, 300]), SCENE[2]], {"jitter_px": 1}, seed=4)
    diff = site.compare(before, after)
    assert diff["changed"] and len(diff["left"]) == 1 and len(diff["arrived"]) == 1 and len(diff["stayed"]) == 2
    assert math.dist(diff["left"][0]["xy_mm"], SCENE[1]["xy_mm"]) < 5
    assert not site.compare(before, before, area="A1")["changed"]


def test_grasp_reasons(site):
    rgb, _ = sim.render(site, [{"kind": "box", "xy_mm": [320, 0], "axis_deg": 0},
                               {"kind": "pen", "xy_mm": [520, 230], "axis_deg": 0},
                               {"kind": "battery", "xy_mm": [520, 250], "axis_deg": 0}], seed=3)
    narrow = pc.Site(site.views, site.areas, {"gripper_max_mm": 50})
    dets = narrow.analyze(rgb, "desk")["detections"]
    assert nearest(dets, [320, 0])["reason"] == "too_wide"
    assert {nearest(dets, [520, 230])["reason"], nearest(dets, [520, 250])["reason"]} == {"fingers_blocked"}


def test_check_point_reports_centre_error(site):
    rgb, _ = sim.render(site, [{"kind": "coin", "xy_mm": [450, 50]}], seed=3)
    good = site.check_point(rgb, "desk", [450, 50], tolerance_mm=3)
    bad = site.check_point(rgb, "desk", [460, 50], tolerance_mm=3)
    assert good["ok"] and good["error_mm"] < 1.5 and not bad["ok"]


def test_signature_from_box_resembles_the_analysed_signature(site):
    rgb, truth = sim.render(site, SCENE[:2], seed=3)
    dets = site.analyze(rgb, "desk")["detections"]
    pen, eraser = nearest(dets, SCENE[0]["xy_mm"]), nearest(dets, SCENE[1]["xy_mm"])
    sig = pc.signature_from_box(rgb, box_px=pen["box_px"], calibration=site.views["desk"].calibration)
    assert pc.similarity(sig, pen["signature"]) > pc.similarity(sig, eraser["signature"]) + 0.15


# ---------------------------------------------------------------- persistence and configuration
def test_site_save_load_round_trip(site, tmp_path):
    path = tmp_path / "perception_site.json"
    site.save(path)
    again = pc.Site.load(path)
    assert set(again.areas) == set(site.areas) and again.views["desk"].reference is not None
    rgb, truth = sim.render(site, SCENE[:2], seed=3)
    check_scene(again.analyze(rgb, "desk"), truth, centre_mm=2.0, axis_deg=1.0)


def test_site_from_tm5_config(site, tmp_path):
    site.views["desk"].calibration.save(tmp_path / "cal.json")
    (tmp_path / "ref.png").write_bytes(pc.encode_png(site.views["desk"].reference))
    cfg = {"perception": {"level": "areas", "calibration": "cal.json", "reference_image": "ref.png",
                          "min_area_mm2": 100, "grasp": {"max_width_mm": 60, "neighbour_clearance_mm": 12}},
           "areas": {"A1": {"polygon": pc.rectangle(520, 230, 45)}}}
    built = pc.site_from_tm5_config(cfg, tmp_path)
    assert built.params()["gripper_max_mm"] == 60 and built.params()["clearance_mm"] == 12
    rgb, truth = sim.render(site, SCENE[:1], seed=3)
    assert built.objects_in(rgb, "A1")[0]["area"] == "A1"
    # the arm config's current schema: perception.looks + areas with a look name
    cfg = {"photo_pose": [410, 0, 450, 180, 0, 90],
           "perception": {"looks": {"main": {"pose": "photo", "calibration": "cal.json", "reference_image": "ref.png"},
                                    "side": {"pose": "photo", "calibration": "missing.json"}},
                          "default_look": "main", "grasp": {"max_width_mm": 60}},
           "areas": {"A1": {"polygon": pc.rectangle(520, 230, 45), "look": "main", "source": "config"}}}
    built = pc.site_from_tm5_config(cfg, tmp_path)
    assert list(built.views) == ["main"] and built.views["main"].look_pose == cfg["photo_pose"]
    assert built.objects_in(rgb, "A1")[0]["area"] == "A1"


def test_desk_vision_bridge_schema(site):
    from project_a_arm_node import desk_vision
    tp = pytest.importorskip("project_a_arm_node.tm5_perception")
    cal = site.views["desk"].calibration
    homography = tp.Homography(cal.matrix, site.camera.size)
    rgb, truth = sim.render(site, SCENE[:2], seed=3)
    out = desk_vision.detect_local(rgb, homography, site.views["desk"].reference, min_area_mm2=150)
    assert len(out) == 2
    for d in out:
        assert {"center_mm", "yaw_deg", "length_mm", "width_mm", "area_mm2", "polygon_mm", "center_px",
                "signature", "confidence"} <= set(d)
        assert len(d["signature"]) == 8 and len(d["polygon_mm"]) == 4
    pen = min(out, key=lambda d: math.dist(d["center_mm"], SCENE[0]["xy_mm"]))
    assert axis_error(pen["yaw_deg"], SCENE[0]["axis_deg"] + 90) < 2
    assert json.dumps(out)                                     # plain JSON-able values only


def test_setup_cli_end_to_end(site, tmp_path, capsys):
    """The on-site steps on sim photos: calibrate (6 points), reference, areas, check, analyze + overlay."""
    from project_a_arm_node import perception_setup as ps
    cam = site.camera
    marks = [[520, 230], [520, -230], [300, -230], [300, 230], [410, 0], [450, 60]]
    pts = "; ".join(f"{u:.1f},{v:.1f}={x},{y}" for (x, y) in marks for u, v in [pc._apply(cam.mm_to_px, x, y)])
    empty, _ = sim.render(site, [], seed=21)
    (tmp_path / "empty.png").write_bytes(pc.encode_png(empty))
    s = str(tmp_path / "site.json")
    assert ps.main(["calibrate", "--site", s, "--image", str(tmp_path / "empty.png"), "--points", pts]) == 0
    assert "leave-one-out RMS" in capsys.readouterr().out
    assert ps.main(["reference", "--site", s, "--image", str(tmp_path / "empty.png")]) == 0
    (tmp_path / "loc.json").write_text(json.dumps(sim.SIM_LOCATIONS))
    assert ps.main(["areas", "--site", s, "--locations", str(tmp_path / "loc.json")]) == 0
    coin, _ = sim.render(site, [{"kind": "coin", "xy_mm": [450, 60]}], seed=22)
    (tmp_path / "coin.png").write_bytes(pc.encode_png(coin))
    assert ps.main(["check", "--site", s, "--image", str(tmp_path / "coin.png"), "--expect", "450,60"]) == 0
    assert ps.main(["check", "--site", s, "--image", str(tmp_path / "coin.png"), "--expect", "460,60"]) == 1
    desk, _ = sim.render(site, SCENE, seed=23)
    (tmp_path / "desk.png").write_bytes(pc.encode_png(desk))
    capsys.readouterr()
    assert ps.main(["analyze", "--site", s, "--image", str(tmp_path / "desk.png"), "--svg",
                    str(tmp_path / "desk.svg")]) == 0
    out = capsys.readouterr().out
    assert "5 object(s)" in out and "A1" in out and (tmp_path / "desk.svg").read_text().count("<polygon") == 5
    assert ps.main(["report", "--site", s]) == 0
    assert "leave-one-out RMS" in capsys.readouterr().out
    bad = ps.main(["calibrate", "--site", s, "--points", "1,1=0,0; 2,2=1,1; 3,3=2,2"])
    assert bad == 2


def test_desk_vision_mask_and_signature_vector(site):
    from project_a_arm_node import desk_vision as dv
    cal = site.views["desk"].calibration
    ref = site.views["desk"].reference
    rgb, _ = sim.render(site, SCENE[:2], seed=3)
    masked = dv.detect_local(rgb, cal, ref, mask_polygons_mm=[pc.rectangle(525, 228, 90, 40, 20)])
    assert len(masked) == 1 and math.dist(masked[0]["center_mm"], SCENE[1]["xy_mm"]) < 3
    assert len(dv.detect_local(rgb, cal, ref)) == 2                          # the mask does not stick
    rgb2, _ = sim.render(site, [dict(SCENE[0], xy_mm=[320, -40], axis_deg=-50), dict(SCENE[1], xy_mm=[520, 230])],
                         {"exposure": 1.15, "jitter_px": 1}, seed=7)
    before = dv.detect_local(rgb, cal, ref)
    after = dv.detect_local(rgb2, cal, ref)
    pen0, eraser0 = nearest_c(before, SCENE[0]["xy_mm"]), nearest_c(before, SCENE[1]["xy_mm"])
    pen1, eraser1 = nearest_c(after, [320, -40]), nearest_c(after, [520, 230])
    vec = dv.signature_vector
    assert len(vec(pen0)) == 20 and json.dumps(vec(pen0)) and dv.SIGNATURE_VERSION
    same = dv.signature_distance(vec(pen0), vec(pen1))
    other = dv.signature_distance(vec(pen0), vec(eraser1))
    assert same <= dv.SAME_ITEM_MAX_DISTANCE < other, (same, other)
    assert dv.signature_distance(vec(eraser0), vec(eraser1)) <= dv.SAME_ITEM_MAX_DISTANCE
    assert dv.signature_distance(None, vec(pen0)) == 1.0


def nearest_c(dets, xy):
    return min(dets, key=lambda d: math.dist(d["center_mm"], xy))
