"""Desk vision core: one Gemini call names every object on the desk, matches it against the database,
and returns pixel geometry; a planar calibration turns pixels into robot-base millimetres for grasping.

Independent of ROS. Only the standard library is required; numpy (present in the ROS Humble image)
and OpenCV (optional) improve the long-axis angle and size refinement:

* cv2 + numpy: decode any image, segment the object inside its box against the desk colour,
  ``cv2.minAreaRect`` on the largest contour (most precise).
* numpy only: same segmentation for PNG images (built-in PNG decoder), orientation from the
  second moments of the mask (PCA). JPEG cannot be decoded without cv2/PIL, so it falls back to:
* no pixels: the long axis the model reported (two endpoints), else the box aspect ratio with
  ``angle_deg=None`` when the box is nearly square (diagonal objects are then ambiguous).

Contract (used by chat_node / coordinator): ``detect``, ``Calibration``, ``grasp_plan``,
``VisionUnavailable``. Environment:

* ``PROJECT_A_VISION_MODELS``  comma list of Gemini models tried in order.
* ``PROJECT_A_VISION_FAKE``    path of a JSON file returned by ``detect`` with no network call.
* ``PROJECT_A_GRIPPER_MAX_MM`` / ``PROJECT_A_GRIPPER_MIN_MM`` gripper opening limits (placeholders).
* ``PROJECT_A_VISION_AREA_MARGIN_MM`` how far outside the calibrated points a grasp may lie.
"""
import base64
import json
import math
import os
import re
import struct
import threading
import time
import zlib
from http.client import HTTPException

try:  # optional accelerators; every function works without them
    import numpy as np
except Exception:  # pragma: no cover - numpy ships with ROS Humble
    np = None
try:
    import cv2
except Exception:
    cv2 = None

# Measured 2026-12-19, free tier, current prompt (long axis + short-axis width points), one call per image.
# 8 synthetic desk photos 960x720 (textures, shadows, perspective, gripper), 51 objects incl. the 4 DB items:
#   model                          recall  match  name  centre px med/max  angle° (pixels / model points)  s med
#   gemini-robotics-er-2-preview   51/51   90%    80%   1.1 /  9.3         0.5 / 3.1                       4.5
#   gemini-3-flash-preview         51/51   94%    84%   1.0 /  9.8         0.5 / 5.0                       4.7
#   gemini-3.1-flash-lite          51/51   88%    78%   0.9 / 35.4         0.5 / 6.8                       3.0
#   gemini-3.5-flash-lite          50/51   94%    84%   1.6 /  9.8         0.5 / 6.7                       3.5
# 6 Gemini-GENERATED photos on a black table (vision_samples/, not real, not from the arm camera): all
# three shortlisted models found every object, matched every DB item, reported nothing on the empty desk and
# ignored the gripper; with JPEG (no pixel refinement) robotics-er gave the most plausible widths (only two
# genuinely wide objects refused) while 3-flash / 3.1-flash-lite measured scissors across the handles etc.
# robotics-er first for its geometry. Real photos are NOT measured yet. Overridden by PROJECT_A_VISION_MODELS.
DEFAULT_MODELS = "gemini-robotics-er-2-preview,gemini-3-flash-preview,gemini-3.1-flash-lite,gemini-3.5-flash-lite"

# Placeholder gripper limits: replace with the real gripper's values (teammate) via the env vars.
DEFAULT_GRIPPER_MAX_MM = 80.0   # PLACEHOLDER: widest opening usable for a grasp
DEFAULT_GRIPPER_MIN_MM = 2.0    # PLACEHOLDER: thinner than this cannot be held reliably
DEFAULT_AREA_MARGIN_MM = 30.0
MIN_OBJECT_MM = 5.0             # longest side below this is treated as "too small / noise"

MAX_BOX_FRACTION = 0.6          # a box covering more than this share of the image is the desk itself
MIN_BOX_FRACTION = 0.00005
ELONGATED_RATIO = 1.3           # long/short above this needs a known angle to be grasped
# The model's own width points ran narrow on generated photos (eraser 38 px vs ~64 px): widen them so the
# gripper never opens too little. Pixel refinement, when it runs, replaces this estimate.
MODEL_WIDTH_MARGIN = float(os.getenv("PROJECT_A_VISION_WIDTH_MARGIN", "1.4") or 1.4)

IGNORE_WORDS = ("table", "desk", "shadow", "gripper", "robot", "finger", "tray", "divider", "label",
                "sticker", "marking", "background", "surface", "mat", "reflection", "cable")

# Short descriptions sent with the database names so the model can recognise them.
KNOWN_HINTS = {
    "筆": "pen (ballpoint or gel pen; NOT a marker, highlighter or pencil)",
    "橡皮擦": "eraser (rubber, often white with a paper sleeve)",
    "立可帶": "correction tape dispenser (small plastic case with a tape tip)",
    "筆芯盒": "pencil lead refill case (small thin plastic box of mechanical-pencil leads)",
}


class VisionUnavailable(RuntimeError):
    """No key, no reachable model, or an image that cannot be used."""


# ---------------------------------------------------------------- image headers and decoding

def sniff_image(image):
    """Return ``(mime, width, height)`` from the file header, or ``(None, 0, 0)``."""
    if not isinstance(image, (bytes, bytearray)) or len(image) < 24:
        return None, 0, 0
    head = bytes(image[:32])
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        w, h = struct.unpack(">II", head[16:24])
        return "image/png", w, h
    if head.startswith(b"BM") and len(image) >= 26:
        w, h = struct.unpack("<ii", bytes(image[18:26]))
        return "image/bmp", abs(w), abs(h)
    if head[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", head[6:10])
        return "image/gif", w, h
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp", *_webp_size(bytes(image[:40]))
    if head.startswith(b"\xff\xd8"):
        return "image/jpeg", *_jpeg_size(image)
    return None, 0, 0


def _webp_size(head):
    kind = head[12:16]
    try:
        if kind == b"VP8 ":
            w, h = struct.unpack("<HH", head[26:30])
            return w & 0x3FFF, h & 0x3FFF
        if kind == b"VP8L":
            b = head[21:25]
            return 1 + (((b[1] & 0x3F) << 8) | b[0]), 1 + (((b[3] & 0xF) << 10) | (b[2] << 2) | (b[1] >> 6))
        if kind == b"VP8X":
            return 1 + int.from_bytes(head[24:27], "little"), 1 + int.from_bytes(head[27:30], "little")
    except (IndexError, struct.error):
        pass
    return 0, 0


def _jpeg_size(image):
    i, n = 2, len(image)
    while i + 9 < n:
        if image[i] != 0xFF:
            i += 1
            continue
        marker = image[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        length = (image[i + 2] << 8) | image[i + 3]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h, w = struct.unpack(">HH", bytes(image[i + 5:i + 9]))
            return w, h
        i += 2 + length
    return 0, 0


def decode_png(data):
    """Decode an 8-bit non-interlaced PNG to a numpy ``(h, w, 3)`` uint8 array (needs numpy).

    Returns None for anything it does not support (other formats, 16-bit, interlaced).
    """
    if np is None or not bytes(data[:8]) == b"\x89PNG\r\n\x1a\n":
        return None
    pos, idat, palette, header = 8, [], None, None
    while pos + 8 <= len(data):
        length, kind = struct.unpack(">I4s", bytes(data[pos:pos + 8]))
        chunk = bytes(data[pos + 8:pos + 8 + length])
        pos += 12 + length
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", chunk)
        elif kind == b"PLTE":
            palette = np.frombuffer(chunk, np.uint8).reshape(-1, 3)
        elif kind == b"IDAT":
            idat.append(chunk)
        elif kind == b"IEND":
            break
    if not header:
        return None
    w, h, depth, ctype, _comp, _filt, interlace = header
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ctype)
    if depth != 8 or interlace or not channels or w * h > 12_000_000:
        return None
    try:
        raw = zlib.decompress(b"".join(idat))
    except zlib.error:
        return None
    stride = w * channels
    if len(raw) < h * (stride + 1):
        return None
    rows = np.frombuffer(raw, np.uint8)[:h * (stride + 1)].reshape(h, stride + 1)
    out = np.zeros((h, stride), np.uint8)
    prev = np.zeros(stride, np.int32)
    for y in range(h):
        kind, line = rows[y, 0], rows[y, 1:].astype(np.int32)
        if kind == 0:
            cur = line
        elif kind == 1:
            cur = np.cumsum(line.reshape(w, channels), axis=0).reshape(-1) & 0xFF
        elif kind == 2:
            cur = (line + prev) & 0xFF
        elif kind in (3, 4):
            cur = _unfilter_slow(kind, line.tolist(), prev.tolist(), channels)
        else:
            return None
        out[y] = cur
        prev = np.asarray(cur, np.int32)
    img = out.reshape(h, w, channels)
    if ctype == 3:
        if palette is None:
            return None
        img = palette[np.minimum(img[:, :, 0], len(palette) - 1)]
    elif channels in (1, 2):
        img = np.repeat(img[:, :, :1], 3, axis=2)
    else:
        img = img[:, :, :3]
    return np.ascontiguousarray(img)


def _unfilter_slow(kind, line, prev, bpp):
    cur = [0] * len(line)
    for i, value in enumerate(line):
        a = cur[i - bpp] if i >= bpp else 0
        b = prev[i]
        if kind == 3:
            cur[i] = (value + ((a + b) >> 1)) & 0xFF
        else:
            c = prev[i - bpp] if i >= bpp else 0
            p = a + b - c
            pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
            cur[i] = (value + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 0xFF
    return np.asarray(cur, np.int32)


def decode_image(image):
    """RGB numpy array of the image, or None when no decoder is available for its format."""
    if np is None:
        return None
    if cv2 is not None:
        bgr = cv2.imdecode(np.frombuffer(bytes(image), np.uint8), cv2.IMREAD_COLOR)
        if bgr is not None:
            return bgr[:, :, ::-1].copy()
    return decode_png(image) if bytes(image[:4]) == b"\x89PNG" else decode_bmp(image)


def decode_bmp(data):
    """Uncompressed 24/32-bit BMP to an RGB numpy array, or None."""
    if np is None or bytes(data[:2]) != b"BM" or len(data) < 54:
        return None
    offset, = struct.unpack("<I", bytes(data[10:14]))
    width, height, _planes, bits, compression = struct.unpack("<iiHHI", bytes(data[18:34]))
    if bits not in (24, 32) or compression not in (0, 3) or width <= 0 or height == 0:
        return None
    channels = bits // 8
    stride = (width * channels + 3) & ~3
    rows = abs(height)
    if len(data) < offset + stride * rows:
        return None
    raw = np.frombuffer(bytes(data[offset:offset + stride * rows]), np.uint8).reshape(rows, stride)
    img = raw[:, :width * channels].reshape(rows, width, channels)[:, :, 2::-1]
    return np.ascontiguousarray(img[::-1] if height > 0 else img)


# ---------------------------------------------------------------- model output repair

def parse_model_json(text):
    """Extract the list of object entries from a model reply, repairing common damage.

    Handles code fences, prose around the JSON, a bare list or ``{"objects": [...]}``, trailing
    commas, and a reply cut off mid-list (the complete entries are kept). Returns a list (maybe
    empty); raises ValueError only when nothing JSON-like is present at all.
    """
    if not isinstance(text, str):
        raise ValueError("model reply is not text")
    text = re.sub(r"```(?:json)?", "", text).strip()
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        raise ValueError("no JSON in model reply")
    text = text[min(starts):]
    for candidate in (text, re.sub(r",\s*([}\]])", r"\1", text)):
        try:
            return _entries(json.loads(candidate))
        except ValueError:
            pass
    try:  # extra text after the JSON value
        value, _end = json.JSONDecoder().raw_decode(re.sub(r",\s*([}\]])", r"\1", text))
        return _entries(value)
    except ValueError:
        pass
    return _salvage(text)


def _entries(value):
    if isinstance(value, dict):
        for key in ("objects", "items", "detections", "results"):
            if isinstance(value.get(key), list):
                return value[key]
        if "box_2d" in value:
            return [value]
        lists = [v for v in value.values() if isinstance(v, list) and all(isinstance(i, dict) for i in v)]
        return lists[0] if len(lists) == 1 else []
    if isinstance(value, list):
        return value
    return []


def _salvage(text):
    """Collect every complete ``{...}`` entry that carries a box from a truncated reply."""
    found, decoder = [], json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(value, dict) and "box_2d" in value and value not in found:
            found.append(value)
    if not found:
        raise ValueError("unrecoverable model reply")
    return found


def _num(value, default=None):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


def _box(value):
    """``[ymin, xmin, ymax, xmax]`` clamped to 0..1000 and ordered, or None."""
    if isinstance(value, dict):
        value = [value.get(k) for k in ("ymin", "xmin", "ymax", "xmax")]
    if isinstance(value, str):
        value = re.findall(r"-?\d+(?:\.\d+)?", value)
    while isinstance(value, (list, tuple)) and len(value) == 1 and isinstance(value[0], (list, tuple, str)):
        value = value[0] if not isinstance(value[0], str) else re.findall(r"-?\d+(?:\.\d+)?", value[0])
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    nums = [_num(v) for v in value]
    if any(v is None for v in nums):
        return None
    if max(nums) <= 1.0 and min(nums) >= 0.0 and max(nums) > 0:  # 0..1 instead of 0..1000
        nums = [v * 1000 for v in nums]
    y0, x0, y1, x1 = [min(1000.0, max(0.0, v)) for v in nums]
    y0, y1 = sorted((y0, y1))
    x0, x1 = sorted((x0, x1))
    if y1 - y0 < 1 or x1 - x0 < 1:
        return None
    return [round(y0, 1), round(x0, 1), round(y1, 1), round(x1, 1)]


def _axis(value):
    """Two ``[y, x]`` endpoints (0..1000) of the long axis, or None."""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    points = []
    for p in value:
        if isinstance(p, dict):
            p = [p.get("y"), p.get("x")]
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            return None
        y, x = _num(p[0]), _num(p[1])
        if y is None or x is None:
            return None
        points.append((min(1000.0, max(0.0, y)), min(1000.0, max(0.0, x))))
    return points


def _short_name(value, limit=6):
    text = re.sub(r"\s+", "", str(value or "")).strip("「」\"'.,，。")
    return text[:limit]


def normalize_entry(raw, known_ids, width, height):
    """One model entry -> contract object, or None when the entry is unusable."""
    if not isinstance(raw, dict):
        return None
    box = _box(raw.get("box_2d") or raw.get("box") or raw.get("bbox"))
    if box is None:
        return None
    name_en = str(raw.get("name_en") or raw.get("label") or raw.get("english") or "").strip()[:40]
    name = _short_name(raw.get("name") or raw.get("name_zh") or "")
    if not name:
        name = _short_name(name_en, 12) or "物品"
    if any(word in name_en.lower() for word in IGNORE_WORDS) or name in ("桌子", "桌面", "影子", "陰影", "夾爪", "機械手臂"):
        return None
    match = raw.get("match")
    if match is not None:
        match = str(match).strip()
        if match.lower() in ("", "null", "none", "new", "false"):
            match = None
    if match is not None and match not in known_ids:
        match = None
    confidence = _num(raw.get("confidence", raw.get("score")), 0.5)
    if confidence > 1.0:
        confidence = confidence / 100.0 if confidence <= 100 else 1.0
    obj = {
        "name": name,
        "name_en": name_en,
        "color": _short_name(raw.get("color") or raw.get("colour") or "", 8),
        "match": match,
        "confidence": round(min(1.0, max(0.0, confidence)), 3),
        "box_2d": box,
    }
    _fill_geometry(obj, width, height, _axis(raw.get("axis") or raw.get("long_axis")),
                   _axis(raw.get("short_axis") or raw.get("width_axis")))
    return obj


# ---------------------------------------------------------------- geometry helpers

def box_px(box, width, height):
    """``(x0, y0, x1, y1)`` in pixels for a 0..1000 ``box_2d``."""
    y0, x0, y1, x1 = box
    return x0 * width / 1000.0, y0 * height / 1000.0, x1 * width / 1000.0, y1 * height / 1000.0


def _norm_angle(deg):
    """Undirected axis angle in (-90, 90]."""
    deg = math.fmod(deg, 180.0)
    if deg <= -90:
        deg += 180
    elif deg > 90:
        deg -= 180
    return round(deg, 1)


def _fill_geometry(obj, width, height, axis=None, short_axis=None):
    """Centre, angle and size from the box, improved by the model's long and short axes when plausible."""
    x0, y0, x1, y1 = box_px(obj["box_2d"], width, height)
    bw, bh = x1 - x0, y1 - y0
    obj["center_px"] = [round((x0 + x1) / 2, 1), round((y0 + y1) / 2, 1)]
    obj["angle_deg"], obj["size_px"] = _box_only_geometry(bw, bh)
    obj["_geometry"] = "box"
    if axis:
        (ay0, ax0), (ay1, ax1) = axis
        dx, dy = (ax1 - ax0) * width / 1000.0, (ay1 - ay0) * height / 1000.0
        length = math.hypot(dx, dy)
        if length >= 0.5 * max(bw, bh) and length <= 1.25 * math.hypot(bw, bh):
            theta = math.atan2(-dy, dx)
            c, s = abs(math.cos(theta)), abs(math.sin(theta))
            length = min(length, math.hypot(bw, bh))
            # box extents of a rotated rectangle: bw = L|c| + W|s|, bh = L|s| + W|c|
            estimates = [(bw - length * c) / s if s > 0.2 else None, (bh - length * s) / c if c > 0.2 else None]
            estimates = [e for e in estimates if e is not None and e > 0]
            short = min(estimates) if estimates else min(bw, bh)
            short = max(1.0, min(short, length))
            measured = None
            if short_axis:  # the model's own width points: no need to guess from the box shape
                (sy0, sx0), (sy1, sx1) = short_axis
                measured = math.hypot((sx1 - sx0) * width / 1000.0, (sy1 - sy0) * height / 1000.0)
                if not 0.02 * length <= measured <= 1.1 * length:
                    measured = None
            if measured is not None:
                short = max(1.0, measured if measured >= 0.8 * length else min(length, measured * MODEL_WIDTH_MARGIN))
            elif short < 0.3 * min(bw, bh) and max(bw, bh) < 1.25 * min(bw, bh):
                return  # a square or round object whose "long axis" is its diagonal: keep the box geometry
            obj["angle_deg"] = _norm_angle(math.degrees(theta))
            obj["size_px"] = [round(length, 1), round(short, 1)]
            obj["_geometry"] = "axis"
            obj["_axis_angle"] = obj["angle_deg"]


def _box_only_geometry(bw, bh):
    long_side, short_side = max(bw, bh), min(bw, bh)
    if short_side <= 0 or long_side / short_side < 1.6:
        return None, [round(long_side, 1), round(short_side, 1)]  # square-ish: a diagonal object is ambiguous
    return (0.0 if bw >= bh else 90.0), [round(long_side, 1), round(short_side, 1)]


def iou(a, b):
    """Intersection over union and intersection over the smaller box, for 0..1000 boxes."""
    y0, x0 = max(a[0], b[0]), max(a[1], b[1])
    y1, x1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, y1 - y0) * max(0.0, x1 - x0)
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    union = area_a + area_b - inter
    return (inter / union if union else 0.0), (inter / min(area_a, area_b) if min(area_a, area_b) else 0.0)


def filter_objects(objects):
    """Drop boxes covering most of the image, specks, and overlapping duplicates; settle matches."""
    kept = []
    for obj in sorted(objects, key=lambda o: -o["confidence"]):
        y0, x0, y1, x1 = obj["box_2d"]
        fraction = (y1 - y0) * (x1 - x0) / 1e6
        if fraction > MAX_BOX_FRACTION or fraction < MIN_BOX_FRACTION:
            continue
        duplicate = False
        for other in kept:
            overlap, contained = iou(obj["box_2d"], other["box_2d"])
            if overlap > 0.6 or (contained > 0.85 and (obj["name"] == other["name"] or overlap > 0.4)):
                duplicate = True
                break
        if not duplicate:
            kept.append(obj)
    used = set()
    for obj in kept:  # a database item is in one place: the most confident detection keeps the match
        if obj["match"] in used:
            obj["match"] = None
        elif obj["match"]:
            used.add(obj["match"])
    kept.sort(key=lambda o: (o["center_px"][1], o["center_px"][0]))
    return kept


# ---------------------------------------------------------------- pixel refinement

def _otsu(values):
    hist, edges = np.histogram(values, bins=64)
    total = hist.sum()
    if total == 0:
        return float(values.mean()) if values.size else 0.0
    centers = (edges[:-1] + edges[1:]) / 2
    weight = np.cumsum(hist)
    mean = np.cumsum(hist * centers)
    between = (mean[-1] * weight - mean * total) ** 2 / np.maximum(weight * (total - weight), 1e-9)
    return float(centers[int(np.argmax(between[:-1]))])


def object_mask(rgb, box):
    """Foreground mask inside an (expanded) box, separating the object from desk colour and shadow.

    Returns ``(mask, x_offset, y_offset)`` or None.
    """
    h, w = rgb.shape[:2]
    x0, y0, x1, y1 = box_px(box, w, h)
    pad = 0.12 * max(x1 - x0, y1 - y0) + 4
    cx0, cy0 = int(max(0, x0 - pad)), int(max(0, y0 - pad))
    cx1, cy1 = int(min(w, x1 + pad)), int(min(h, y1 + pad))
    crop = rgb[cy0:cy1, cx0:cx1].astype(np.float32)
    if crop.shape[0] < 8 or crop.shape[1] < 8:
        return None
    band = np.concatenate([crop[:3].reshape(-1, 3), crop[-3:].reshape(-1, 3),
                           crop[:, :3].reshape(-1, 3), crop[:, -3:].reshape(-1, 3)])
    bg = np.median(band, axis=0)
    dist = np.sqrt(((crop - bg) ** 2).sum(axis=2))
    bright = crop.sum(axis=2) + 1.0
    bg_bright = float(bg.sum()) + 1.0
    ratio = bright / bg_bright
    chroma = np.sqrt(((crop / bright[..., None] - bg / bg_bright) ** 2).sum(axis=2)) * 255
    shadow = (ratio > 0.3) & (ratio < 0.97) & (chroma < 10)   # darker desk of the same hue
    threshold = max(30.0, _otsu(dist.reshape(-1)))
    mask = (dist > threshold) & ~shadow
    inner = 0.04 * max(x1 - x0, y1 - y0) + 3        # foreground only inside the model's box (+ a little)
    keep = np.zeros_like(mask)
    keep[max(0, int(y0 - inner) - cy0):max(0, int(y1 + inner) - cy0 + 1),
         max(0, int(x0 - inner) - cx0):max(0, int(x1 + inner) - cx0 + 1)] = True
    mask &= keep
    mask[:3], mask[-3:], mask[:, :3], mask[:, -3:] = False, False, False, False
    return mask, cx0, cy0


def largest_component(mask):
    """Keep the largest 4-connected blob of a boolean mask (pure numpy + Python BFS)."""
    from collections import deque
    h, w = mask.shape
    flat = mask.reshape(-1).copy()
    labels = np.zeros(h * w, np.int32)
    best, best_size, current = 0, 0, 0
    for start in np.flatnonzero(flat):
        if labels[start]:
            continue
        current += 1
        labels[start] = current
        queue, size = deque([start]), 0
        while queue:
            i = queue.popleft()
            size += 1
            y, x = divmod(int(i), w)
            for j, ok in ((i - w, y > 0), (i + w, y < h - 1), (i - 1, x > 0), (i + 1, x < w - 1)):
                if ok and flat[j] and not labels[j]:
                    labels[j] = current
                    queue.append(j)
        if size > best_size:
            best, best_size = current, size
    return (labels == best).reshape(h, w) if best else mask


def refine_geometry(rgb, obj):
    """Improve ``center_px``/``angle_deg``/``size_px`` from the pixels inside the box. True if used."""
    found = object_mask(rgb, obj["box_2d"])
    if found is None:
        return False
    mask, ox, oy = found
    h, w = rgb.shape[:2]
    x0, y0, x1, y1 = box_px(obj["box_2d"], w, h)
    box_area = max(1.0, (x1 - x0) * (y1 - y0))
    result = _min_area_rect_cv2(mask) if cv2 is not None else _pca_rect(mask)
    if result is None:
        return False
    (cx, cy), long_side, short_side, angle, area = result
    cx, cy = cx + ox, cy + oy
    diag = math.hypot(x1 - x0, y1 - y0)
    margin = 0.15 * diag
    if not (area >= 0.12 * box_area and long_side <= 1.3 * diag
            and x0 - margin <= cx <= x1 + margin and y0 - margin <= cy <= y1 + margin):
        return False
    axis_angle = obj.get("_axis_angle")
    if axis_angle is not None and long_side < 2.5 * short_side:
        diff = abs(_norm_angle(angle - axis_angle))
        if min(diff, 180 - diff) > 30:
            return False  # a low-contrast object (white on white) segmented badly: keep the model's axis
    t = math.radians(angle)
    c, s = abs(math.cos(t)), abs(math.sin(t))
    bw, bh = x1 - x0, y1 - y0
    if long_side * c + short_side * s > 1.15 * bw + 6 or long_side * s + short_side * c > 1.15 * bh + 6:
        return False  # the blob spills out of the model's box: something else got mixed in
    # Low-contrast ends (a silver pen tip, white eraser ends) are missed by the mask but are inside the
    # model's box: when the box implies a longer object, stretch along the long axis towards the box.
    implied = [v for v in ((bw - short_side * s) / c if c > 0.3 else None,
                           (bh - short_side * c) / s if s > 0.3 else None) if v is not None]
    if implied and min(implied) > 1.06 * long_side:
        ux, uy = math.cos(t), -math.sin(t)
        bcx, bcy = (x0 + x1) / 2, (y0 + y1) / 2
        shift = (bcx - cx) * ux + (bcy - cy) * uy
        cx, cy = cx + shift * ux, cy + shift * uy
        long_side = min(implied)
    # Never report the object narrower than its box allows (a too-small opening would hit the object).
    box_short = [v for v in ((bw - long_side * c) / s if s > 0.3 else None,
                             (bh - long_side * s) / c if c > 0.3 else None) if v is not None and v > 0]
    if box_short and short_side < 0.7 * min(box_short):
        short_side = 0.85 * min(box_short)
    obj["center_px"] = [round(cx, 1), round(cy, 1)]
    obj["angle_deg"] = _norm_angle(angle)
    obj["size_px"] = [round(long_side, 1), round(max(1.0, short_side), 1)]
    obj["_geometry"] = "cv2" if cv2 is not None else "mask"
    return True


def _min_area_rect_cv2(mask):
    m = mask.astype(np.uint8) * 255
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    found = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    contours = found[0] if len(found) == 2 else found[1]
    if not contours:
        return None
    contour = max(contours, key=cv2.contourArea)
    area = float(cv2.contourArea(contour))
    rect = cv2.minAreaRect(contour)
    points = cv2.boxPoints(rect)
    edges = [points[1] - points[0], points[2] - points[1]]
    lengths = [float(np.hypot(*e)) for e in edges]
    k = 0 if lengths[0] >= lengths[1] else 1
    dx, dy = float(edges[k][0]), float(edges[k][1])
    return (float(rect[0][0]), float(rect[0][1])), max(lengths), min(lengths), math.degrees(math.atan2(-dy, dx)), area


def _pca_rect(mask):
    if mask.sum() < 250_000:
        mask = largest_component(mask)
    ys, xs = np.nonzero(mask)
    if xs.size < 12:
        return None
    pts = np.stack([xs, ys], axis=1).astype(np.float64)
    mean = pts.mean(axis=0)
    cov = np.cov((pts - mean).T)
    values, vectors = np.linalg.eigh(cov)
    major = vectors[:, int(np.argmax(values))]
    minor = np.array([-major[1], major[0]])
    along, across = (pts - mean) @ major, (pts - mean) @ minor
    a0, a1 = np.percentile(along, [1, 99])
    b0, b1 = np.percentile(across, [1, 99])
    center = mean + major * (a0 + a1) / 2 + minor * (b0 + b1) / 2
    long_side, short_side = float(a1 - a0) + 1, float(b1 - b0) + 1
    angle = math.degrees(math.atan2(-major[1], major[0]))
    if short_side > long_side:
        long_side, short_side, angle = short_side, long_side, angle + 90
    return (float(center[0]), float(center[1])), long_side, short_side, angle, float(xs.size)


# ---------------------------------------------------------------- the Gemini call

_KEYS, _KEYS_LOCK = None, threading.Lock()


def _keyring():
    global _KEYS
    from project_a_llm.llm_gemini import KeyRing
    with _KEYS_LOCK:
        if _KEYS is None:
            _KEYS = KeyRing.from_env()
        return _KEYS


def model_order(models=None):
    if isinstance(models, str):
        models = models.split(",")
    if not models:
        models = (os.getenv("PROJECT_A_VISION_MODELS") or DEFAULT_MODELS).split(",")
    return [m.strip() for m in models if m and m.strip()]


def known_items(known):
    """Normalise database rows to ``{object_id, name, description}`` (rows without an id are skipped)."""
    items = []
    for row in known or ():
        if not isinstance(row, dict):
            continue
        object_id = str(row.get("object_id") or row.get("id") or "").strip()
        name = str(row.get("name") or "").strip()
        if not object_id or not name:
            continue
        description = str(row.get("description") or KNOWN_HINTS.get(name, "")).strip()
        items.append({"object_id": object_id, "name": name, "description": description})
    return items


def build_prompt(known):
    lines = [
        "This is a top-down photo of a work desk taken by a camera mounted on a robot arm.",
        "List every separate loose object lying on the desk surface.",
        "Ignore: the desk or table itself and its texture or grain, shadows, reflections, the robot arm, "
        "its gripper or fingers, cables, slot dividers or tray walls, tape markings, printed labels and "
        "stickers on the desk.",
    ]
    if known:
        lines.append("Items already registered in the database (id: name - description):")
        lines += [f'- "{k["object_id"]}": {k["name"]}' + (f' - {k["description"]}' if k["description"] else "")
                  for k in known]
        lines.append('For each detected object decide whether it IS one of these registered items; if so put its '
                     'id in "match", otherwise null. Use each id at most once and only when you are confident.')
    lines += [
        "For each object return:",
        '"name": short Traditional Chinese name, at most 6 characters (for example 剪刀); when it matches a '
        "registered item use exactly that item's name;",
        '"name_en": short English name; "color": main colour in Traditional Chinese (for example 藍色);',
        '"match": registered id or null; "confidence": 0 to 1;',
        '"box_2d": [ymin, xmin, ymax, xmax] normalized to 0-1000, tight around the object;',
        '"axis": [[y1, x1], [y2, x2]] the two end points of the object\'s longest dimension, normalized to 0-1000;',
        '"short_axis": [[y1, x1], [y2, x2]] the two edge points straight across the object at its middle, '
        'perpendicular to "axis" (its width), normalized to 0-1000.',
        'Name other writing tools specifically (麥克筆, 螢光筆, 鉛筆) instead of plain 筆.',
        'Answer only JSON: {"objects": [...]} (an empty list when the desk is empty).',
    ]
    return "\n".join(lines)


def _call_model(model, image, mime, prompt, timeout, keys):
    from project_a_llm.llm_gemini import Gemini
    gemini = Gemini(model, keys=keys, timeout=timeout)
    config = gemini._generation_config(False, 4096)
    config.update(temperature=0.2, responseMimeType="application/json")
    body = {"contents": [{"role": "user", "parts": [
        {"text": prompt}, {"inline_data": {"mime_type": mime, "data": base64.b64encode(bytes(image)).decode()}}]}],
        "generationConfig": config}
    with gemini._request(body, False, timeout) as response:
        data = json.load(response)
    candidates = data.get("candidates") or []
    if not candidates:
        reason = (data.get("promptFeedback") or {}).get("blockReason") or "no candidates"
        raise ValueError(f"empty reply ({reason})")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    return parse_model_json(text)


def detect(image, mime="image/jpeg", known=(), *, models=None, timeout=25.0, keys=None):
    """Identify every object in a desk photo; see the module docstring for the contract.

    ``keys`` (optional extension) is a shared ``llm_gemini.KeyRing``; by default one is built from
    the environment once per process. Raises VisionUnavailable when no model gives a usable answer.
    """
    started = time.monotonic()
    fake = os.getenv("PROJECT_A_VISION_FAKE", "").strip()
    if fake:
        return fake_result(fake, image, started)
    sniffed, width, height = sniff_image(image)
    if not sniffed or not width or not height:
        raise VisionUnavailable("無法辨識的影像（不是 PNG/JPEG/BMP/GIF/WebP，或檔案損毀）")
    mime = sniffed  # trust the bytes, not the caller's label
    items = known_items(known)
    known_ids = {k["object_id"] for k in items}
    prompt = build_prompt(items)
    keys = keys if keys is not None else _keyring()
    if not keys:
        raise VisionUnavailable("尚未設定 GEMINI_API_KEY，無法辨識影像")
    errors = []
    for model in model_order(models):
        remaining = timeout - (time.monotonic() - started)
        if remaining < 2:
            errors.append("time budget spent")
            break
        try:
            entries = _call_model(model, image, mime, prompt, remaining, keys)
        except (ValueError, KeyError, TypeError, OSError, HTTPException, RuntimeError) as error:
            errors.append(f"{model}: {type(error).__name__}: {str(error)[:160]}")
            continue
        objects = [o for o in (normalize_entry(e, known_ids, width, height) for e in entries) if o]
        objects = filter_objects(objects)
        refine_all(image, objects)
        return {"objects": [_public(o) for o in objects], "model": model, "image_size": [width, height],
                "elapsed_ms": int((time.monotonic() - started) * 1000)}
    raise VisionUnavailable("影像辨識失敗：" + " | ".join(errors or ["no model configured"]))


def refine_all(image, objects):
    """Pixel refinement for every object when the image can be decoded; returns the method used."""
    if not objects or np is None:
        return "none"
    try:
        rgb = decode_image(image)
    except Exception:
        rgb = None
    if rgb is None:
        return "none"
    for obj in objects:
        try:
            refine_geometry(rgb, obj)
        except Exception:  # never fail a detection because of the refinement
            continue
    return "cv2" if cv2 is not None else "mask"


def _public(obj):
    keys = ("name", "name_en", "color", "match", "confidence", "box_2d", "center_px", "angle_deg", "size_px")
    return {k: obj.get(k) for k in keys}


def fake_result(path, image=b"", started=None):
    """Offline mode: the JSON file's content in the contract shape (missing fields are derived)."""
    started = time.monotonic() if started is None else started
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as error:
        raise VisionUnavailable(f"PROJECT_A_VISION_FAKE 無法讀取：{error}") from error
    if isinstance(data, list):
        data = {"objects": data}
    if not isinstance(data, dict):
        raise VisionUnavailable("PROJECT_A_VISION_FAKE 內容必須是物件或清單")
    size = data.get("image_size")
    if not (isinstance(size, list) and len(size) == 2):
        _mime, w, h = sniff_image(image)
        size = [w or 640, h or 480]
    objects = []
    for raw in data.get("objects") or []:
        if not isinstance(raw, dict):
            continue
        obj = normalize_entry({**raw, "match": None}, set(), size[0], size[1])
        if obj is None:
            continue
        obj["match"] = raw.get("match")
        for key in ("name", "center_px", "angle_deg", "size_px", "confidence", "color", "name_en"):
            if key in raw:
                obj[key] = raw[key]
        objects.append(_public(obj))
    return {"objects": objects, "model": data.get("model") or "fake", "image_size": [int(size[0]), int(size[1])],
            "elapsed_ms": int(data.get("elapsed_ms") or (time.monotonic() - started) * 1000)}


# ---------------------------------------------------------------- desk calibration

def _solve(matrix, vector):
    """Gaussian elimination with partial pivoting (small dense systems)."""
    n = len(vector)
    a = [list(map(float, row)) + [float(vector[i])] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(a[r][col]))
        if abs(a[pivot][col]) < 1e-12:
            raise ValueError("calibration points are degenerate (collinear or repeated)")
        a[col], a[pivot] = a[pivot], a[col]
        for r in range(n):
            if r != col:
                f = a[r][col] / a[col][col]
                if f:
                    a[r] = [x - f * y for x, y in zip(a[r], a[col])]
    return [a[i][n] / a[i][i] for i in range(n)]


def _matmul(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)] for i in range(3)]


def _inverse3(m):
    (a, b, c), (d, e, f), (g, h, i) = m
    det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    if abs(det) < 1e-15:
        raise ValueError("singular homography")
    return [[(e * i - f * h) / det, (c * h - b * i) / det, (b * f - c * e) / det],
            [(f * g - d * i) / det, (a * i - c * g) / det, (c * d - a * f) / det],
            [(d * h - e * g) / det, (b * g - a * h) / det, (a * e - b * d) / det]]


def _normalizer(points):
    mx = sum(p[0] for p in points) / len(points)
    my = sum(p[1] for p in points) / len(points)
    spread = sum(math.hypot(p[0] - mx, p[1] - my) for p in points) / len(points) or 1.0
    s = math.sqrt(2) / spread
    return [[s, 0, -s * mx], [0, s, -s * my], [0, 0, 1]]


def _apply(h, x, y):
    w = h[2][0] * x + h[2][1] * y + h[2][2]
    if abs(w) < 1e-12:
        raise ValueError("point maps to infinity")
    return (h[0][0] * x + h[0][1] * y + h[0][2]) / w, (h[1][0] * x + h[1][1] * y + h[1][2]) / w


def homography(src, dst):
    """Least-squares planar homography mapping ``src`` points onto ``dst`` (>= 4 pairs)."""
    if len(src) != len(dst) or len(src) < 4:
        raise ValueError("need at least 4 point pairs")
    t1, t2 = _normalizer(src), _normalizer(dst)
    ns = [_apply(t1, *p) for p in src]
    nd = [_apply(t2, *p) for p in dst]
    ata = [[0.0] * 8 for _ in range(8)]
    atb = [0.0] * 8
    for (x, y), (u, v) in zip(ns, nd):
        for row, rhs in (([x, y, 1, 0, 0, 0, -x * u, -y * u], u), ([0, 0, 0, x, y, 1, -x * v, -y * v], v)):
            for i in range(8):
                atb[i] += row[i] * rhs
                for j in range(8):
                    ata[i][j] += row[i] * row[j]
    h = _solve(ata, atb) + [1.0]
    hn = [h[0:3], h[3:6], h[6:9]]
    result = _matmul(_inverse3(t2), _matmul(hn, t1))
    scale = result[2][2] or 1.0
    return [[v / scale for v in row] for row in result]


def _convex_hull(points):
    pts = sorted(set((float(x), float(y)) for x, y in points))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _segment_distance(p, a, b):
    ax, ay, bx, by = a[0], a[1], b[0], b[1]
    dx, dy = bx - ax, by - ay
    length = dx * dx + dy * dy
    t = 0.0 if not length else max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / length))
    return math.hypot(p[0] - ax - t * dx, p[1] - ay - t * dy)


class Calibration:
    """Pixel -> desk plane (mm, robot base frame) for one fixed photo pose, from >= 4 point pairs."""

    def __init__(self, matrix, pixels=(), table_mm=(), image_size=None, created_at=None, note=""):
        self.matrix = [list(map(float, row)) for row in matrix]
        self.inverse = _inverse3(self.matrix)
        self.pixels = [list(map(float, p)) for p in pixels]
        self.table_mm = [list(map(float, p)) for p in table_mm]
        self.image_size = list(image_size) if image_size else None
        self.created_at = created_at or time.strftime("%Y-%m-%dT%H:%M:%S%z")
        self.note = note
        self.hull = _convex_hull(self.table_mm) if len(self.table_mm) >= 3 else []

    @classmethod
    def from_points(cls, pixels, table_mm, image_size=None, note=""):
        pixels = [tuple(map(float, p[:2])) for p in pixels]
        table_mm = [tuple(map(float, p[:2])) for p in table_mm]
        return cls(homography(pixels, table_mm), pixels, table_mm, image_size, note=note)

    def to_table(self, x_px, y_px):
        x, y = _apply(self.matrix, float(x_px), float(y_px))
        return round(x, 2), round(y, 2)

    def to_pixel(self, x_mm, y_mm):
        x, y = _apply(self.inverse, float(x_mm), float(y_mm))
        return round(x, 2), round(y, 2)

    def rms_mm(self):
        """Root-mean-square reprojection error of the calibration points (mm)."""
        if not self.pixels:
            return 0.0
        errors = [math.dist(self.to_table(*p), t) ** 2 for p, t in zip(self.pixels, self.table_mm)]
        return round(math.sqrt(sum(errors) / len(errors)), 3)

    def contains(self, x_mm, y_mm, margin_mm=None):
        """True when the point lies inside the calibrated points' hull (plus a margin)."""
        if margin_mm is None:
            margin_mm = float(os.getenv("PROJECT_A_VISION_AREA_MARGIN_MM", DEFAULT_AREA_MARGIN_MM))
        hull = self.hull
        if len(hull) < 3:
            return True
        p = (float(x_mm), float(y_mm))
        inside = True
        for i in range(len(hull)):
            a, b = hull[i], hull[(i + 1) % len(hull)]
            if (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0]) < 0:
                inside = False
                break
        if inside:
            return True
        return min(_segment_distance(p, hull[i], hull[(i + 1) % len(hull)]) for i in range(len(hull))) <= margin_mm

    def to_dict(self):
        return {"type": "desk_homography", "version": 1, "matrix": self.matrix, "pixels": self.pixels,
                "table_mm": self.table_mm, "image_size": self.image_size, "created_at": self.created_at,
                "rms_mm": self.rms_mm(), "note": self.note,
                "frame": "TM5 robot base, millimetres, desk plane (z fixed by the photo pose)"}

    def save(self, path):
        tmp = str(path) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self.to_dict(), handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    @classmethod
    def load(cls, path):
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        if data.get("matrix"):
            return cls(data["matrix"], data.get("pixels", ()), data.get("table_mm", ()), data.get("image_size"),
                       data.get("created_at"), data.get("note", ""))
        return cls.from_points(data["pixels"], data["table_mm"], data.get("image_size"), data.get("note", ""))


# ---------------------------------------------------------------- grasp planning

def _env_float(name, default):
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return float(default)


def grasp_plan(obj, calibration, *, gripper_max_mm=None, gripper_min_mm=None):
    """Grasp hint for one detected object, closing the gripper across the object's short axis.

    ``yaw_deg`` is the direction the fingers close along, in the robot base XY plane, measured from
    +X towards +Y and folded into (-90, 90]. ``width_mm`` is the object's short side (add clearance).
    """
    max_mm = gripper_max_mm if gripper_max_mm is not None else _env_float("PROJECT_A_GRIPPER_MAX_MM",
                                                                          DEFAULT_GRIPPER_MAX_MM)
    min_mm = gripper_min_mm if gripper_min_mm is not None else _env_float("PROJECT_A_GRIPPER_MIN_MM",
                                                                          DEFAULT_GRIPPER_MIN_MM)
    plan = {"xy_mm": [0.0, 0.0], "yaw_deg": 0.0, "width_mm": 0.0, "graspable": False, "reason": ""}
    try:
        cx, cy = map(float, obj["center_px"])
        x_mm, y_mm = calibration.to_table(cx, cy)
    except (KeyError, TypeError, ValueError) as error:
        plan["reason"] = f"缺少物體中心或校正無效：{error}"
        return plan
    plan["xy_mm"] = [round(x_mm, 1), round(y_mm, 1)]
    size = obj.get("size_px") or [0, 0]
    try:
        long_px, short_px = max(map(float, size)), min(map(float, size))
    except (TypeError, ValueError):
        long_px = short_px = 0.0
    angle = obj.get("angle_deg")
    if long_px <= 0:
        plan["reason"] = "缺少物體尺寸"
        return plan
    if angle is None:
        if short_px <= 0 or long_px / short_px > ELONGATED_RATIO:
            plan["reason"] = "長形物體但方向未知（影像無法判斷角度），不夾取"
            return plan
        angle = 0.0  # round or square: any direction works
    a = math.radians(float(angle))
    ux, uy = math.cos(a), -math.sin(a)          # long axis in image coordinates (y down)
    vx, vy = -uy, ux                            # short axis
    p1 = calibration.to_table(cx + vx * short_px / 2, cy + vy * short_px / 2)
    p2 = calibration.to_table(cx - vx * short_px / 2, cy - vy * short_px / 2)
    q1 = calibration.to_table(cx + ux * long_px / 2, cy + uy * long_px / 2)
    q2 = calibration.to_table(cx - ux * long_px / 2, cy - uy * long_px / 2)
    long_mm = math.dist(q1, q2)
    # Perspective does not keep right angles: take the long axis on the desk, close perpendicular to it there.
    dx, dy = (q1[0] - q2[0]) / (long_mm or 1), (q1[1] - q2[1]) / (long_mm or 1)
    width_mm = abs((p1[0] - p2[0]) * dy - (p1[1] - p2[1]) * dx) if long_mm else math.dist(p1, p2)
    plan["width_mm"] = round(width_mm, 1)
    plan["yaw_deg"] = _norm_angle(math.degrees(math.atan2(dx, -dy)))
    if not calibration.contains(x_mm, y_mm):
        plan["reason"] = "位置在校正範圍外，座標不可信"
    elif long_mm < MIN_OBJECT_MM:
        plan["reason"] = f"物體太小（{long_mm:.0f} mm）"
    elif width_mm < min_mm:
        plan["reason"] = f"物體太薄（{width_mm:.1f} mm < 夾爪下限 {min_mm:.0f} mm）"
    elif width_mm > max_mm:
        plan["reason"] = f"物體太寬（{width_mm:.0f} mm > 夾爪最大開口 {max_mm:.0f} mm）"
    else:
        plan["graspable"] = True
        plan["reason"] = "ok"
    return plan
