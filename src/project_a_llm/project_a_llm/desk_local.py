"""Chat-side local perception for the desk: no network, no language model.

Used by the desk-scan act ("把桌上的新東西登記起來") and the messy-desk tidy:

* ``detect(image, calibration)``: objects in a top-down desk photo, in robot-base millimetres, each with an
  appearance ``signature`` (the identity an item keeps after registration).
* ``assign(detections, items)``: one-to-one match of detections to registered items by signature.
* ``tile_crops(image, detections)``: the new objects cut out and laid side by side in ONE picture, so a
  single Gemini call names all of them (no whole-frame call, no call per object).
* ``twin_calibration()`` / ``render_desk(objects)``: the 3D twin's fake desk camera.

Backend: vision-core's library (``project_a_arm_node.desk_vision``) when present, else the arm adapter's
numpy fallback (``project_a_arm_node.tm5_perception``), so the arm and the chat side compute the same
signature. Everything here degrades to ``available() is False`` (numpy missing) and the caller then
keeps the original Gemini whole-frame scan.
"""
import json
import math
import os
import struct
import zlib

try:
    import numpy as np
except Exception:  # pragma: no cover - plain Windows Python without numpy
    np = None


def _modules():
    """(detector module, adapter module) — whichever exist; both optional."""
    vision_lib = adapter = None
    try:
        from project_a_arm_node import desk_vision as vision_lib
    except Exception:
        vision_lib = None
    try:
        from project_a_arm_node import tm5_perception as adapter
    except Exception:
        adapter = None
    return vision_lib, adapter


def available():
    return np is not None and _modules()[1] is not None


# ---------------------------------------------------------------- images
def decode(image):
    """PNG / BMP bytes (or an RGB array) -> numpy uint8 (h, w, 3), or None if not decodable here."""
    if np is None:
        return None
    if not isinstance(image, (bytes, bytearray, memoryview)):
        array = np.asarray(image)
        return array[..., :3].astype(np.uint8) if array.ndim == 3 else None
    data = bytes(image)
    try:
        from project_a_arm_node import perception
        for decoder in (getattr(perception, "decode_png", None), getattr(perception, "decode_bmp", None)):
            out = decoder(data) if decoder else None
            if out is not None:
                return np.asarray(out)[..., :3].astype(np.uint8)
    except Exception:
        pass
    vision_lib, _ = _modules()
    for name in ("decode_image", "decode"):
        decoder = getattr(vision_lib, name, None) if vision_lib else None
        if decoder:
            try:
                out = decoder(data)
                if out is not None:
                    return np.asarray(out)[..., :3].astype(np.uint8)
            except Exception:
                pass
    return None


def encode_png(rgb):
    """numpy uint8 (h, w, 3) -> PNG bytes (stdlib zlib, filter 0)."""
    rgb = np.ascontiguousarray(np.asarray(rgb, dtype=np.uint8)[..., :3])
    h, w = rgb.shape[:2]
    raw = b"".join(b"\x00" + rgb[y].tobytes() for y in range(h))

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


# ---------------------------------------------------------------- calibration
def calibration(source):
    """A pixel<->mm mapping from a calibration dict / path / object with ``to_dict()``; None if unusable."""
    _, adapter = _modules()
    if adapter is None or source is None:
        return None
    if hasattr(source, "to_mm") and hasattr(source, "to_px"):
        return source
    if hasattr(source, "to_dict") and not isinstance(source, dict):
        source = source.to_dict()
    try:
        return adapter.Homography.load(source)
    except Exception:
        return None


# ---------------------------------------------------------------- detection and identity
def _float_list(values):
    return [round(float(v), 2) for v in values] if values is not None else None


def normalize(det, calib):
    """One detection in the chat side's shape (whichever backend produced it)."""
    get = det.get if isinstance(det, dict) else (lambda key, default=None: getattr(det, key, default))
    center_mm = get("center_mm") or get("xy_mm")
    center_px = get("center_px")
    polygon = get("polygon_mm")
    box = get("box_px")
    if box is None and polygon and calib is not None:
        px = calib.to_px(np.asarray(polygon, dtype=float))
        box = [float(px[:, 0].min()), float(px[:, 1].min()), float(px[:, 0].max()), float(px[:, 1].max())]
    if center_px is None and center_mm is not None and calib is not None:
        center_px = calib.to_px(np.asarray(center_mm, dtype=float)).tolist()
    return dict(xy_mm=_float_list(center_mm), center_px=_float_list(center_px), box_px=_float_list(box),
                yaw_deg=get("yaw_deg"), length_mm=get("length_mm"), width_mm=get("width_mm"),
                signature=get("signature"), confidence=get("confidence"), area=get("area"))


_REFERENCE = {}


def reference_for(entry):
    """Empty-desk picture for a real camera photo (PROJECT_A_DESK_REFERENCE, a PNG/BMP taken from the
    same photo pose). A dark desk with uneven light needs it; the twin's flat background does not."""
    path = os.getenv("PROJECT_A_DESK_REFERENCE", "").strip()
    if not path or (entry or {}).get("source") == "arm_sim_twin":
        return None
    try:
        stamp = os.path.getmtime(path)
        if _REFERENCE.get("key") != (path, stamp):
            with open(path, "rb") as handle:
                _REFERENCE.update(key=(path, stamp), image=decode(handle.read()))
        return _REFERENCE.get("image")
    except (OSError, ValueError):
        return None


def detect(image, calib_source, reference=None):
    """Objects in a desk photo (bytes or array). Raises ValueError when the photo cannot be used."""
    if not available():
        raise ValueError("local perception unavailable (numpy or the perception module is missing)")
    rgb = decode(image)
    if rgb is None:
        raise ValueError("photo format not decodable locally (PNG/BMP only)")
    calib = calibration(calib_source)
    if calib is None:
        raise ValueError("no usable desk calibration")
    vision_lib, adapter = _modules()
    found = adapter.detect(rgb, calib, reference)
    return [normalize(d, calib) for d in found]


def distance(a, b):
    """Appearance distance between two signatures (lower is more alike); inf when not comparable.

    Colour means decide (same rule as the arm adapter); a large size mismatch adds a penalty so a red
    pen does not match a red box.
    """
    _, adapter = _modules()
    if not a or not b:
        return math.inf
    try:
        base = float(adapter.signature_distance(a, b)) if adapter else math.dist(a[:3], b[:3])
    except Exception:
        return math.inf
    try:
        if len(a) >= 8 and len(b) >= 8:
            for i in (6, 7):
                big, small = max(a[i], b[i]), max(min(a[i], b[i]), 1.0)
                if big / small > 1.6:
                    base += 25.0 * (big / small - 1.6)
    except (TypeError, ValueError):
        pass
    return base


def match_limit():
    return float(os.getenv("PROJECT_A_SIGNATURE_MAX_DISTANCE", "45"))


def assign(detections, items, max_distance=None):
    """{detection index: (object_id, distance)} — greedy one-to-one by signature distance."""
    limit = match_limit() if max_distance is None else max_distance
    pairs = sorted((distance(det.get("signature"), item.get("signature")), i, item["object_id"])
                   for i, det in enumerate(detections) for item in items if item.get("signature"))
    taken_det, taken_item, out = set(), set(), {}
    for dist, i, oid in pairs:
        if dist > limit or i in taken_det or oid in taken_item:
            continue
        taken_det.add(i)
        taken_item.add(oid)
        out[i] = (oid, round(dist, 1))
    return out


def gripper_limits():
    return (float(os.getenv("PROJECT_A_GRIPPER_MIN_MM", "2")), float(os.getenv("PROJECT_A_GRIPPER_MAX_MM", "80")))


def grasp_check(det):
    """(graspable, reason) from the measured size alone; reason is spoken Chinese ("" when fine)."""
    low, high = gripper_limits()
    width, length = det.get("width_mm"), det.get("length_mm")
    if not isinstance(width, (int, float)):
        return None, ""
    if width > high:
        return False, "太大"
    if width < low:
        return False, "太薄"
    if det.get("yaw_deg") is None and isinstance(length, (int, float)) and length > high:
        return False, "方向看不出來"
    return True, ""


# ---------------------------------------------------------------- one picture for the one naming call
def tile_crops(image, detections, margin_px=12, gap_px=24, height_px=200):
    """(PNG bytes, [(x0, x1) per detection]) — each object cropped and scaled to one row, dark gaps between."""
    rgb = decode(image)
    if rgb is None:
        raise ValueError("photo format not decodable locally")
    h, w = rgb.shape[:2]
    tiles = []
    for det in detections:
        box = det.get("box_px")
        if not box:
            cx, cy = det.get("center_px") or (w / 2, h / 2)
            box = [cx - 60, cy - 60, cx + 60, cy + 60]
        x0, y0 = max(0, int(box[0] - margin_px)), max(0, int(box[1] - margin_px))
        x1, y1 = min(w, int(math.ceil(box[2] + margin_px))), min(h, int(math.ceil(box[3] + margin_px)))
        crop = rgb[y0:max(y1, y0 + 2), x0:max(x1, x0 + 2)]
        scale = height_px / crop.shape[0]
        new_w = max(2, int(round(crop.shape[1] * scale)))
        ys = np.minimum((np.arange(height_px) / scale).astype(int), crop.shape[0] - 1)
        xs = np.minimum((np.arange(new_w) / scale).astype(int), crop.shape[1] - 1)
        tiles.append(crop[ys][:, xs])
    background = np.median(rgb.reshape(-1, 3), axis=0).astype(np.uint8)
    total = sum(t.shape[1] for t in tiles) + gap_px * (len(tiles) + 1)
    canvas = np.empty((height_px + 2 * gap_px, total, 3), dtype=np.uint8)
    canvas[:] = background
    ranges, x = [], gap_px
    for tile in tiles:
        canvas[gap_px:gap_px + height_px, x:x + tile.shape[1]] = tile
        ranges.append((x, x + tile.shape[1]))
        x += tile.shape[1] + gap_px
    return encode_png(canvas), ranges


def names_from_tiles(found, ranges):
    """Map a vision.detect() answer on the tiled picture back to the tiles: {tile index: object}."""
    out = {}
    for obj in found or []:
        center = obj.get("center_px") or []
        if not center:
            continue
        index = next((i for i, (x0, x1) in enumerate(ranges) if x0 - 12 <= center[0] <= x1 + 12), None)
        if index is None:
            continue
        best = out.get(index)
        if best is None or (obj.get("confidence") or 0) > (best.get("confidence") or 0):
            out[index] = obj
    return out


# ---------------------------------------------------------------- the 3D twin's desk camera
# The twin desk (Workbrench) is centred at (0, -210) mm in the robot base frame; the camera sees a
# 480 x 360 mm window of it in a 640 x 480 picture (0.75 mm per pixel), image x = robot +X.
TWIN_VIEW = dict(size=(640, 480), x_mm=(-240.0, 240.0), y_mm=(-30.0, -390.0))
TWIN_BACKGROUND = (40, 40, 46)
# Appearance of the seed items in the twin's pictures (long side, short side, RGB colour).
TWIN_LOOKS = {
    "P01": dict(length_mm=140.0, width_mm=12.0, color=(40, 90, 210)),
    "E01": dict(length_mm=50.0, width_mm=22.0, color=(235, 235, 230)),
    "CT01": dict(length_mm=75.0, width_mm=32.0, color=(230, 120, 30)),
    "LEAD01": dict(length_mm=90.0, width_mm=40.0, color=(150, 60, 170)),
}


def twin_calibration():
    (w, h), (x0, x1), (y0, y1) = TWIN_VIEW["size"], TWIN_VIEW["x_mm"], TWIN_VIEW["y_mm"]
    return dict(pixels=[[0, 0], [w, 0], [w, h], [0, h]], table_mm=[[x0, y0], [x1, y0], [x1, y1], [x0, y1]],
                image_size=[w, h], note="3D twin desk camera (synthetic)")


def render_desk(objects, seed=0):
    """PNG of the twin desk. objects: [{x_mm, y_mm, yaw_deg (long axis), length_mm, width_mm, color}]."""
    _, adapter = _modules()
    calib = calibration(twin_calibration())
    rgb = adapter.render(calib, objects, size=TWIN_VIEW["size"], background=TWIN_BACKGROUND, noise=2.0, seed=seed)
    return encode_png(rgb)


def dumps(value):
    return json.dumps(value, ensure_ascii=False)


_TWIN_SIGNATURES = {}


def twin_seed_signature(oid):
    """The signature the twin camera produces for a seed item (the twin knows its own looks)."""
    if oid not in TWIN_LOOKS or not available():
        return None
    if oid not in _TWIN_SIGNATURES:
        try:
            png = render_desk([dict(x_mm=0.0, y_mm=-210.0, yaw_deg=30.0, **TWIN_LOOKS[oid])])
            found = detect(png, twin_calibration())
            _TWIN_SIGNATURES[oid] = found[0]["signature"] if found else None
        except Exception:
            _TWIN_SIGNATURES[oid] = None
    return _TWIN_SIGNATURES[oid]
