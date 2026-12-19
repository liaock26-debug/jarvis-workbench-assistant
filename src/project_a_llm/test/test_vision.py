"""Vision core and TM camera receiver: no network, no API key, no robot."""
import io
import json
import math
import random
import struct
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from project_a_llm import camera_inbox, vision
from project_a_llm.camera_inbox import CameraInbox, TmImageReceiver, parse_multipart, send_image
from project_a_llm.llm_gemini import KeyRing, ModelUnavailable
from project_a_llm.vision import Calibration, VisionUnavailable, detect, grasp_plan

KNOWN = [{"object_id": "P01", "name": "筆", "owner": "U_A", "location": "A1"},
         {"object_id": "E01", "name": "橡皮擦", "owner": "U_A", "location": "A4"},
         {"object_id": "CT01", "name": "立可帶", "owner": "U_B", "location": "B1"},
         {"object_id": "LEAD01", "name": "筆芯盒", "owner": "U_B", "location": "B2"}]


def png_bytes(width, height, pixel=None, rows=None, filters=(0,)):
    """Encode an RGB PNG; ``filters`` cycles the PNG filter type per row (exercises the decoder)."""
    if rows is None:
        rows = [bytes(c for x in range(width) for c in pixel(x, y)) for y in range(height)]
    raw = bytearray()
    prev = bytes(width * 3)
    for y, row in enumerate(rows):
        kind = filters[y % len(filters)]
        out = bytearray(len(row))
        for i, value in enumerate(row):
            a = row[i - 3] if i >= 3 else 0
            b = prev[i]
            c = prev[i - 3] if i >= 3 else 0
            if kind == 0:
                pred = 0
            elif kind == 1:
                pred = a
            elif kind == 2:
                pred = b
            elif kind == 3:
                pred = (a + b) >> 1
            else:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else b if pb <= pc else c
            out[i] = (value - pred) & 0xFF
        raw += bytes([kind]) + out
        prev = row

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b""))


def desk_with_bar(width=160, height=120, center=(80, 60), length=70, thickness=16, angle=30.0, shadow=True):
    """Wood-coloured desk with one dark rotated bar (and its shadow) as RGB rows."""
    a = math.radians(angle)
    ux, uy = math.cos(a), -math.sin(a)
    rows = []
    rnd = random.Random(1)
    for y in range(height):
        row = bytearray()
        for x in range(width):
            grain = int(8 * math.sin(y * 0.3)) + rnd.randint(-3, 3)
            color = (200 + grain, 170 + grain, 130 + grain)
            for dx, dy, col in ((5, 5, None), (0, 0, (40, 70, 190))) if shadow else ((0, 0, (40, 70, 190)),):
                px, py = x - center[0] - dx, y - center[1] - dy
                along, across = px * ux + py * uy, -px * uy + py * ux
                if abs(along) <= length / 2 and abs(across) <= thickness / 2:
                    color = col if col else tuple(int(v * 0.65) for v in color)
            row += bytes(max(0, min(255, v)) for v in color)
        rows.append(bytes(row))
    return rows


# ---------------------------------------------------------------- JSON repair and normalisation

def test_parse_model_json_repairs_common_damage():
    good = [{"name": "筆", "box_2d": [1, 2, 3, 4]}]
    assert vision.parse_model_json(json.dumps({"objects": good})) == good
    assert vision.parse_model_json("```json\n" + json.dumps(good) + "\n```") == good
    assert vision.parse_model_json('Here you go: {"objects": [{"name": "a", "box_2d": [1,2,3,4]},]} thanks') == [
        {"name": "a", "box_2d": [1, 2, 3, 4]}]
    truncated = '{"objects": [{"name": "a", "box_2d": [1, 2, 3, 4]}, {"name": "b", "box_2d": [5, 6'
    assert vision.parse_model_json(truncated) == [{"name": "a", "box_2d": [1, 2, 3, 4]}]
    assert vision.parse_model_json('{"objects": []}') == []
    with pytest.raises(ValueError):
        vision.parse_model_json("sorry, I cannot see an image")


def test_normalize_entry_validates_every_field():
    ids = {"P01", "E01"}
    assert vision.normalize_entry({"name": "x"}, ids, 640, 480) is None
    assert vision.normalize_entry({"name": "x", "box_2d": [1, 2, 3]}, ids, 640, 480) is None
    assert vision.normalize_entry("junk", ids, 640, 480) is None
    assert vision.normalize_entry({"name_en": "robot gripper", "box_2d": [0, 0, 100, 100]}, ids, 640, 480) is None
    obj = vision.normalize_entry({"name": "一支很長很長的原子筆", "name_en": "pen", "color": "藍色",
                                  "match": "P01", "confidence": 87, "box_2d": [600, 900, 400, 100]},
                                 ids, 640, 480)
    assert obj["name"] == "一支很長很長" and obj["match"] == "P01" and obj["confidence"] == 0.87
    assert obj["box_2d"] == [400, 100, 600, 900]          # reordered
    assert obj["center_px"] == [320.0, 240.0]
    assert obj["angle_deg"] == 0.0 and obj["size_px"] == [512.0, 96.0]
    fraction = vision.normalize_entry({"name": "a", "box_2d": [0.1, 0.1, 0.2, 0.3], "match": "ZZZ"}, ids, 1000, 1000)
    assert fraction["box_2d"] == [100, 100, 200, 300] and fraction["match"] is None
    nested = vision.normalize_entry({"name": "a", "box_2d": [[100, 200, 300, 400]]}, ids, 1000, 1000)
    assert nested["box_2d"] == [100, 200, 300, 400]
    assert vision.parse_model_json('{"detected": [{"box_2d": [1, 2, 3, 4]}]}') == [{"box_2d": [1, 2, 3, 4]}]
    nulled = vision.normalize_entry({"name": "a", "box_2d": [1, 1, 50, 50], "match": "null"}, ids, 10, 10)
    assert nulled["match"] is None


def axis_entry(angle, length=100, thickness=10):
    """Model-style entry for a bar centred in a 1000x1000 image: tight box plus long-axis end points."""
    a = math.radians(angle)
    dx, dy = math.cos(a) * length / 2, -math.sin(a) * length / 2
    hw = abs(dx) + abs(math.sin(a)) * thickness / 2
    hh = abs(dy) + abs(math.cos(a)) * thickness / 2
    return {"name": "筆", "box_2d": [500 - hh, 500 - hw, 500 + hh, 500 + hw],
            "axis": [[500 - dy, 500 - dx], [500 + dy, 500 + dx]]}


def test_axis_gives_angle_and_short_side_for_diagonal_objects():
    obj = vision.normalize_entry(axis_entry(30), set(), 1000, 1000)
    assert obj["angle_deg"] == pytest.approx(30.0, abs=0.5)
    assert obj["size_px"][0] == pytest.approx(100, abs=2) and obj["size_px"][1] == pytest.approx(10, abs=3)
    no_axis = vision.normalize_entry({**axis_entry(45), "axis": None}, set(), 1000, 1000)
    assert no_axis["angle_deg"] is None        # square box: direction is ambiguous
    # at exactly 45 deg a thin bar's axis equals the square box's diagonal (as for a square sticky note),
    # so without pixels the angle stays unknown and grasp_plan refuses instead of guessing
    assert vision.normalize_entry(axis_entry(45), set(), 1000, 1000)["angle_deg"] is None


def test_short_axis_points_resolve_diagonal_objects(monkeypatch):
    monkeypatch.setattr(vision, "MODEL_WIDTH_MARGIN", 1.4)
    entry = axis_entry(45)
    # width points straight across the middle: 10 px apart, perpendicular to the long axis
    a = math.radians(45)
    nx, ny = math.sin(a) * 5, math.cos(a) * 5            # unit normal (image coords) times half width
    entry["short_axis"] = [[500 - ny, 500 - nx], [500 + ny, 500 + nx]]
    obj = vision.normalize_entry(entry, set(), 1000, 1000)
    assert obj["angle_deg"] == pytest.approx(45.0, abs=0.5) and obj["_geometry"] == "axis"
    assert obj["size_px"][1] == pytest.approx(14.0, abs=0.5)   # 10 px widened by the safety margin
    square = {"name": "便利貼", "box_2d": [400, 400, 600, 600], "axis": [[400, 400], [600, 600]],
              "short_axis": [[400, 600], [600, 400]]}
    note = vision.normalize_entry(square, set(), 1000, 1000)
    assert note["size_px"][1] == pytest.approx(note["size_px"][0], rel=0.05)   # compact: not widened
    bad = vision.normalize_entry({**entry, "short_axis": [[0, 0], [1000, 1000]]}, set(), 1000, 1000)
    assert bad["angle_deg"] is None                    # implausible width points are ignored


def test_filter_drops_oversize_duplicates_and_double_matches():
    def obj(name, box, conf, match=None):
        return vision.normalize_entry({"name": name, "box_2d": box, "confidence": conf, "match": match},
                                      {"P01"}, 1000, 1000)
    objects = [obj("桌面", [0, 0, 990, 990], 0.9),                     # the desk itself
               obj("筆", [100, 100, 200, 400], 0.9, "P01"),
               obj("筆", [105, 102, 205, 398], 0.6, "P01"),           # duplicate box
               obj("筆", [600, 600, 650, 900], 0.5, "P01"),           # second pen: cannot also be P01
               obj("點", [10, 10, 10.5, 10.5], 0.9)]
    kept = vision.filter_objects([o for o in objects if o])
    assert [(o["name"], o["match"], o["confidence"]) for o in kept] == [("筆", "P01", 0.9), ("筆", None, 0.5)]


def test_sniff_image_headers():
    assert vision.sniff_image(png_bytes(7, 5, rows=[bytes(21)] * 5)) == ("image/png", 7, 5)
    jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" \
           b"\xff\xc0\x00\x11\x08\x01\xe0\x02\x80\x03\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    assert vision.sniff_image(jpeg) == ("image/jpeg", 640, 480)
    assert vision.sniff_image(b"not an image at all, really") == (None, 0, 0)


# ---------------------------------------------------------------- detect with a fake Gemini

class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def gemini_reply(text):
    return FakeResponse(json.dumps({"candidates": [{"content": {"parts": [{"text": text}]}}]}).encode())


def test_detect_falls_through_models_and_matches(monkeypatch):
    calls = []
    good = {"objects": [
        {"name": "筆", "name_en": "pen", "color": "藍色", "match": "P01", "confidence": 0.9,
         "box_2d": [100, 100, 150, 600]},
        {"name": "剪刀", "name_en": "scissors", "color": "紅色", "match": None, "confidence": 0.8,
         "box_2d": [500, 500, 700, 700]},
        {"name": "夾爪", "name_en": "gripper finger", "box_2d": [0, 400, 200, 500]}]}

    def fake_request(self, body, stream, timeout):
        calls.append(self.model)
        assert body["contents"][0]["parts"][1]["inline_data"]["mime_type"] == "image/png"
        assert "P01" in body["contents"][0]["parts"][0]["text"]
        if self.model == "m-busy":
            raise ModelUnavailable("503")
        if self.model == "m-broken":
            return gemini_reply("I see a pen and some scissors.")
        return gemini_reply(json.dumps(good))
    monkeypatch.setattr("project_a_llm.llm_gemini.Gemini._request", fake_request)
    monkeypatch.delenv("PROJECT_A_VISION_FAKE", raising=False)
    image = png_bytes(200, 100, rows=[bytes([200, 170, 130] * 200)] * 100)
    result = detect(image, "image/jpeg", KNOWN, models="m-busy,m-broken,m-good", keys=KeyRing(["AIzaFAKE"]))
    assert calls == ["m-busy", "m-broken", "m-good"]
    assert result["model"] == "m-good" and result["image_size"] == [200, 100]
    names = [(o["name"], o["match"]) for o in result["objects"]]
    assert names == [("筆", "P01"), ("剪刀", None)]
    pen = result["objects"][0]
    assert set(pen) == {"name", "name_en", "color", "match", "confidence", "box_2d", "center_px", "angle_deg",
                        "size_px"}
    assert pen["center_px"] == [70.0, 12.5] and pen["angle_deg"] == 0.0


def test_detect_errors_are_vision_unavailable(monkeypatch):
    monkeypatch.delenv("PROJECT_A_VISION_FAKE", raising=False)
    image = png_bytes(4, 4, rows=[bytes(12)] * 4)
    with pytest.raises(VisionUnavailable):
        detect(b"garbage bytes that are no image", known=KNOWN, keys=KeyRing(["AIzaFAKE"]))
    with pytest.raises(VisionUnavailable):
        detect(image, keys=KeyRing([]))

    def always_down(self, body, stream, timeout):
        raise ModelUnavailable("429")
    monkeypatch.setattr("project_a_llm.llm_gemini.Gemini._request", always_down)
    with pytest.raises(VisionUnavailable, match="429"):
        detect(image, models=["a", "b"], keys=KeyRing(["AIzaFAKE"]))


def test_fake_mode_needs_no_network(monkeypatch, tmp_path):
    def no_network(*args, **kwargs):
        raise AssertionError("network used in fake mode")
    monkeypatch.setattr(vision, "_call_model", no_network)
    path = tmp_path / "fake.json"
    path.write_text(json.dumps({"image_size": [640, 480], "model": "scenario", "objects": [
        {"name": "剪刀", "name_en": "scissors", "color": "紅色", "match": None, "confidence": 0.9,
         "box_2d": [400, 300, 600, 500], "angle_deg": 30.0},
        {"name": "筆", "match": "P01", "box_2d": [100, 100, 150, 600]}]}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("PROJECT_A_VISION_FAKE", str(path))
    result = detect(b"", known=[])
    assert result["model"] == "scenario" and result["image_size"] == [640, 480]
    scissors, pen = result["objects"]
    assert scissors["angle_deg"] == 30.0 and scissors["center_px"] == [256.0, 240.0]
    assert pen["match"] == "P01" and pen["size_px"] == [320.0, 24.0]
    monkeypatch.setenv("PROJECT_A_VISION_FAKE", str(tmp_path / "missing.json"))
    with pytest.raises(VisionUnavailable):
        detect(b"")


# ---------------------------------------------------------------- pixels

@pytest.mark.skipif(vision.np is None, reason="numpy not installed")
def test_png_decoder_handles_all_filter_types():
    rows = [bytes((x * 7 + y * 3 + c * 50) & 0xFF for x in range(9) for c in range(3)) for y in range(6)]
    decoded = vision.decode_png(png_bytes(9, 6, rows=rows, filters=(0, 1, 2, 3, 4)))
    assert decoded.shape == (6, 9, 3)
    assert decoded.tobytes() == b"".join(rows)


@pytest.mark.skipif(vision.np is None, reason="numpy not installed")
@pytest.mark.parametrize("angle", [0.0, 30.0, -60.0, 90.0])
def test_refinement_recovers_angle_and_size_despite_shadow(angle):
    image = png_bytes(160, 120, rows=desk_with_bar(angle=angle), filters=(1, 2, 4))
    a = math.radians(angle)
    hw = abs(35 * math.cos(a)) + abs(8 * math.sin(a))
    hh = abs(35 * math.sin(a)) + abs(8 * math.cos(a))
    box = [(60 - hh - 2) / 120 * 1000, (80 - hw - 2) / 160 * 1000,
           (60 + hh + 2) / 120 * 1000, (80 + hw + 2) / 160 * 1000]
    obj = vision.normalize_entry({"name": "筆", "box_2d": box}, set(), 160, 120)
    assert vision.refine_all(image, [obj]) in ("mask", "cv2")
    assert obj["angle_deg"] == pytest.approx(vision._norm_angle(angle), abs=4) or abs(abs(obj["angle_deg"]) - 90) < 4
    assert obj["size_px"][0] == pytest.approx(71, abs=6) and obj["size_px"][1] == pytest.approx(17, abs=5)
    assert obj["center_px"][0] == pytest.approx(80, abs=2.5) and obj["center_px"][1] == pytest.approx(60, abs=2.5)


@pytest.mark.skipif(vision.np is None, reason="numpy not installed")
def test_bmp_decoder_and_low_contrast_tip_stretch():
    rows = desk_with_bar(angle=0.0, shadow=False)
    bmp_rows = b"".join(bytes(r[i + 2 - 2 * (i % 3)] for i in range(len(r))) + b"" for r in reversed(rows))
    header = struct.pack("<2sIHHI", b"BM", 54 + len(bmp_rows), 0, 0, 54)
    info = struct.pack("<IiiHHIIiiII", 40, 160, 120, 1, 24, 0, len(bmp_rows), 0, 0, 0, 0)
    decoded = vision.decode_bmp(header + info + bmp_rows)
    assert decoded.tobytes() == b"".join(rows)
    # desk-coloured 20 px tip at the left end: the box (from the model) includes it, the mask does not
    image = [bytearray(r) for r in rows]
    for y in range(52, 69):
        for x in range(25, 45):
            image[y][x * 3:x * 3 + 3] = bytes([205, 175, 135])
    box = [51 / 120 * 1000, 25 / 160 * 1000, 69 / 120 * 1000, 116 / 160 * 1000]
    obj = vision.normalize_entry({"name": "筆", "box_2d": box}, set(), 160, 120)
    assert vision.refine_geometry(vision.decode_png(png_bytes(160, 120, rows=[bytes(r) for r in image])), obj)
    assert obj["size_px"][0] == pytest.approx(89, abs=5) and obj["center_px"][0] == pytest.approx(70.5, abs=3)


# ---------------------------------------------------------------- calibration and grasp

def test_homography_round_trip_affine_and_perspective(tmp_path):
    pixels = [(100, 80), (540, 90), (560, 420), (90, 400), (320, 250)]
    affine = [(300 + 0.5 * x, -100 - 0.5 * y) for x, y in pixels]
    cal = Calibration.from_points(pixels, affine, image_size=[640, 480])
    assert cal.to_table(320, 240) == pytest.approx((460, -220), abs=1e-6)
    assert cal.rms_mm() < 1e-6
    truth = [[0.9, 0.1, 250.0], [-0.05, -1.1, -50.0], [0.0004, 0.0002, 1.0]]   # strong perspective
    table = [vision._apply(truth, *p) for p in pixels]
    cal = Calibration.from_points(pixels, table, image_size=[640, 480])
    for x, y in [(200, 200), (600, 30), (10, 470)]:
        assert cal.to_table(x, y) == pytest.approx(vision._apply(truth, x, y), abs=0.006)
        assert cal.to_pixel(*cal.to_table(x, y)) == pytest.approx((x, y), abs=0.02)
    path = tmp_path / "cal.json"
    cal.save(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["image_size"] == [640, 480] and data["created_at"] and len(data["pixels"]) == 5
    assert Calibration.load(path).to_table(123, 321) == pytest.approx(cal.to_table(123, 321), abs=0.006)
    with pytest.raises(ValueError):
        Calibration.from_points([(0, 0), (1, 1), (2, 2), (3, 3)], [(0, 0), (1, 1), (2, 2), (3, 3)])
    with pytest.raises(ValueError):
        Calibration.from_points(pixels[:3], table[:3])


def scale_cal():
    """1 px = 1 mm, image x -> robot +X, image y down -> robot -Y; points cover 0..400 px."""
    pixels = [(0, 0), (400, 0), (400, 400), (0, 400)]
    return Calibration.from_points(pixels, [(x, -y) for x, y in pixels])


def test_grasp_plan_closes_across_short_axis():
    cal = scale_cal()
    plan = grasp_plan({"center_px": [200, 100], "angle_deg": 0.0, "size_px": [120, 15]}, cal,
                      gripper_max_mm=80, gripper_min_mm=2)
    assert plan["graspable"] and plan["reason"] == "ok"
    assert plan["xy_mm"] == [200.0, -100.0] and plan["width_mm"] == 15.0
    assert abs(plan["yaw_deg"]) == 90.0            # pen along robot X: fingers close along Y
    plan = grasp_plan({"center_px": [200, 200], "angle_deg": 45.0, "size_px": [120, 20]}, cal,
                      gripper_max_mm=80, gripper_min_mm=2)
    assert plan["graspable"] and plan["yaw_deg"] == pytest.approx(-45.0, abs=0.2)


@pytest.mark.parametrize("obj,expected", [
    ({"center_px": [200, 200], "angle_deg": 0.0, "size_px": [150, 120]}, "太寬"),
    ({"center_px": [200, 200], "angle_deg": 0.0, "size_px": [3, 2]}, "太小"),
    ({"center_px": [200, 200], "angle_deg": 0.0, "size_px": [100, 1]}, "太薄"),
    ({"center_px": [200, 200], "angle_deg": None, "size_px": [120, 30]}, "方向未知"),
    ({"center_px": [900, 200], "angle_deg": 0.0, "size_px": [60, 20]}, "校正範圍外"),
    ({"angle_deg": 0.0, "size_px": [60, 20]}, "缺少"),
])
def test_grasp_plan_refuses_with_reason(obj, expected):
    plan = grasp_plan(obj, scale_cal(), gripper_max_mm=80, gripper_min_mm=2)
    assert not plan["graspable"] and expected in plan["reason"]


def test_grasp_plan_square_object_without_angle_and_env_limits(monkeypatch):
    plan = grasp_plan({"center_px": [100, 100], "angle_deg": None, "size_px": [40, 38]}, scale_cal())
    assert plan["graspable"] and plan["width_mm"] == 38.0
    monkeypatch.setenv("PROJECT_A_GRIPPER_MAX_MM", "30")
    plan = grasp_plan({"center_px": [100, 100], "angle_deg": None, "size_px": [40, 38]}, scale_cal())
    assert not plan["graspable"] and "30" in plan["reason"]


# ---------------------------------------------------------------- camera inbox and receiver

def test_inbox_latest_age_and_wait_newer():
    now = [100.0]
    inbox = CameraInbox(clock=lambda: now[0])
    assert inbox.latest() is None and inbox.wait_newer(0, 0.05) is None
    inbox.put(b"\x89PNG\r\n\x1a\nfirst", source="test")
    item = inbox.latest()
    assert item["mime"] == "image/png" and item["source"] == "test" and item["received_at"] == 100.0
    now[0] = 130.0
    assert inbox.latest(max_age_sec=10) is None and inbox.latest(max_age_sec=60) is not None
    assert inbox.wait_newer(100.0, 0.05) is None

    def later():
        time.sleep(0.15)
        now[0] = 131.0
        inbox.put(b"\xff\xd8second", "image/jpeg", "late")
    threading.Thread(target=later).start()
    started = time.monotonic()
    item = inbox.wait_newer(100.0, 3)
    assert item and item["image"] == b"\xff\xd8second" and 0.1 < time.monotonic() - started < 2


def test_parse_multipart_is_binary_safe():
    data = bytes(range(256)) * 3 + b"\r\n--x\r\n\r\n"
    body = (b"--BOUND\r\nContent-Disposition: form-data; name=\"image\"; filename=\"a.png\"\r\n"
            b"Content-Type: image/png\r\n\r\n" + data + b"\r\n--BOUND\r\nContent-Disposition: form-data; "
            b"name=\"model_id\"\r\n\r\nabc\r\n--BOUND--\r\n")
    fields = parse_multipart("multipart/form-data; boundary=BOUND", body)
    assert fields["image"] == (data, "a.png", "image/png") and fields["model_id"][0] == b"abc"


def get_json(url):
    with urlopen(url, timeout=5) as response:
        return json.loads(response.read())


def test_receiver_emulator_round_trip_on_free_port():
    inbox = CameraInbox()
    receiver = TmImageReceiver(inbox, "127.0.0.1", 0).start()
    base = f"http://127.0.0.1:{receiver.port}"
    try:
        assert get_json(base + "/api") == {"result": "api", "message": "running"}
        assert get_json(base + "/api/status") == {"result": "status", "message": "im ok"}
        assert get_json(base + "/api/other") == {"result": "fail", "message": "wrong request"}
        image = png_bytes(16, 8, rows=[bytes([13, 10, 45] * 16)] * 8)   # bytes look like CRLF and dashes
        reply = send_image(image, base, "DET")
        assert reply["message"] == "success" and reply["result"] is None and len(reply["annotations"]) == 3
        got = inbox.latest()
        assert got["image"] == image and got["mime"] == "image/png" and got["source"].startswith("tm:DET:")
        assert send_image(image, base + "/api", "CLS") == {"message": "success", "result": "NG", "score": 0.987}
        assert send_image(image, base, "XYZ") == {"message": "no method", "result": None}
        request = Request(base + "/api/DET", data=b"--b\r\n\r\n--b--", method="POST",
                          headers={"Content-Type": "multipart/form-data; boundary=b"})
        with pytest.raises(HTTPError) as error:
            urlopen(request, timeout=5)
        assert error.value.code == 400
    finally:
        receiver.stop()


def test_receiver_forwards_raw_bytes_with_content_type():
    got, done = {}, threading.Event()

    class Sink(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            got["body"] = self.rfile.read(int(self.headers["Content-Length"]))
            got["type"] = self.headers["Content-Type"]
            got["method"] = self.headers["X-Camera-Method"]
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
            done.set()
    sink = ThreadingHTTPServer(("127.0.0.1", 0), Sink)
    threading.Thread(target=sink.serve_forever, daemon=True).start()
    receiver = TmImageReceiver(f"http://127.0.0.1:{sink.server_address[1]}/api/camera", "127.0.0.1", 0,
                               det_reply="empty").start()
    try:
        jpeg = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 4
        reply = send_image(jpeg, f"http://127.0.0.1:{receiver.port}", "DET")
        assert reply == {"message": "success", "annotations": [], "result": None}
        assert done.wait(5)
        assert got == {"body": jpeg, "type": "image/jpeg", "method": "DET"}
    finally:
        receiver.stop()
        sink.shutdown()
        sink.server_close()


def test_camera_inbox_module_is_standard_library_only():
    source = open(camera_inbox.__file__, encoding="utf-8").read()
    assert "project_a_llm" not in "".join(line for line in source.splitlines() if line.startswith(("import", "from")))
