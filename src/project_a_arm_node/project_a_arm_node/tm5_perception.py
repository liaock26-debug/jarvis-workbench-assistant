"""Arm-side perception adapter: camera pixels -> objects in base-frame mm, per AREA (numpy only).

The real backend is vision-core's `desk_vision.py` (same package) when it exists; until then -- and as a
safety net on a lab PC without it -- this file carries a small numpy-only fallback:
  - Homography      pixel <-> robot base mm (planar desk, from the 4-point calibration JSON)
  - detect()        foreground = |image - empty-bench reference| (or - background colour), connected
                    components, per object centre / yaw / length / width in mm (PCA in mm space), colour signature
  - render()        synthetic top-down picture of rectangles (the fake TM camera uses it)
  - occupancy(), match(), free_spot(), in_polygon(), shrink check helpers
Yaw convention (same as vision.py grasp_plan): `yaw_deg` = finger CLOSING direction = the object's short axis,
in base XY measured from +X towards +Y, in (-90, 90].
"""
import json
import math
from pathlib import Path

import numpy as np

try:  # vision-core's library (desk_vision -> perception.py), when present, wins
    from project_a_arm_node import desk_vision as _dv  # noqa: F401
except Exception:  # pragma: no cover - depends on the other session's file
    _dv = None
BACKEND = {"use": True, "name": "desk_vision" if _dv is not None else "builtin", "last_error": None}


# ---------------------------------------------------------------- geometry
def in_polygon(point, polygon):
    x, y = point
    inside = False
    n = len(polygon)
    for i in range(n):
        x1, y1 = polygon[i]
        x2, y2 = polygon[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            xi = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < xi:
                inside = not inside
    return inside


def distance_to_edges(point, polygon):
    px, py = point
    best = float("inf")
    n = len(polygon)
    for i in range(n):
        (x1, y1), (x2, y2) = polygon[i], polygon[(i + 1) % n]
        dx, dy = x2 - x1, y2 - y1
        t = 0.0 if dx == dy == 0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy)))
        best = min(best, math.hypot(px - (x1 + t * dx), py - (y1 + t * dy)))
    return best


def rectangle(cx, cy, hx, hy):
    return [[cx - hx, cy - hy], [cx + hx, cy - hy], [cx + hx, cy + hy], [cx - hx, cy + hy]]


def angle_signed(deg):
    """Map an angle difference to (-180, 180]."""
    d = (deg + 180.0) % 360.0 - 180.0
    return 180.0 if d == -180.0 else d


def angle_gap(a, b):
    return abs(angle_signed(a - b))


def grow(polygon, margin):
    """Convex polygon pushed outwards by `margin` mm (vertices moved away from the centroid)."""
    cx = sum(p[0] for p in polygon) / len(polygon)
    cy = sum(p[1] for p in polygon) / len(polygon)
    out = []
    for x, y in polygon:
        d = math.hypot(x - cx, y - cy) or 1.0
        out.append([x + (x - cx) / d * margin * 1.42, y + (y - cy) / d * margin * 1.42])
    return out


def norm_yaw(deg):
    """Map any angle to (-90, 90] (a closing direction has no sign)."""
    d = (deg + 90.0) % 180.0 - 90.0
    return 90.0 if d == -90.0 else d


class Homography:
    """Planar mapping pixel (u, v) <-> base (x, y) mm. JSON like vision.Calibration: matrix or pixels+table_mm."""

    def __init__(self, matrix, image_size=None):
        self.H = np.asarray(matrix, dtype=float).reshape(3, 3)
        self.Hinv = np.linalg.inv(self.H)
        self.image_size = tuple(image_size) if image_size else None

    @classmethod
    def from_points(cls, pixels, table_mm, image_size=None):
        rows = []
        for (u, v), (x, y) in zip(pixels, table_mm):
            rows.append([u, v, 1, 0, 0, 0, -x * u, -x * v, -x])
            rows.append([0, 0, 0, u, v, 1, -y * u, -y * v, -y])
        _u, _s, vt = np.linalg.svd(np.asarray(rows, dtype=float))
        h = vt[-1].reshape(3, 3)
        return cls(h / h[2, 2], image_size)

    @classmethod
    def load(cls, path_or_dict):
        data = path_or_dict
        if not isinstance(data, dict):
            data = json.loads(Path(path_or_dict).expanduser().read_text(encoding="utf-8"))
        if data.get("matrix"):
            return cls(data["matrix"], data.get("image_size"))
        if len(data.get("pixels") or []) >= 4:
            return cls.from_points(data["pixels"], data["table_mm"], data.get("image_size"))
        raise ValueError("calibration needs 'matrix' or >= 4 'pixels' + 'table_mm' pairs")

    def to_mm(self, uv):
        uv = np.asarray(uv, dtype=float)
        pts = np.c_[uv.reshape(-1, 2), np.ones(uv.size // 2)] @ self.H.T
        return (pts[:, :2] / pts[:, 2:3]).reshape(uv.shape)

    def to_px(self, xy):
        xy = np.asarray(xy, dtype=float)
        pts = np.c_[xy.reshape(-1, 2), np.ones(xy.size // 2)] @ self.Hinv.T
        return (pts[:, :2] / pts[:, 2:3]).reshape(xy.shape)

    def to_dict(self):
        return {"matrix": self.H.tolist(), "image_size": list(self.image_size) if self.image_size else None}


# ---------------------------------------------------------------- detection (fallback)
def _label(mask):
    """4-connected components of a boolean mask (pure numpy/python, fine for <= 640x480 at step 2)."""
    h, w = mask.shape
    labels = np.zeros((h, w), dtype=np.int32)
    current = 0
    ys, xs = np.nonzero(mask)
    for y0, x0 in zip(ys, xs):
        if labels[y0, x0]:
            continue
        current += 1
        stack = [(y0, x0)]
        labels[y0, x0] = current
        while stack:
            y, x = stack.pop()
            for ny, nx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not labels[ny, nx]:
                    labels[ny, nx] = current
                    stack.append((ny, nx))
    return labels, current


def detect(image, calib, reference=None, *, min_area_mm2=150.0, threshold=40, step=2):
    """List of detection dicts (see module doc). `image` uint8 HxWx3 RGB; `calib` a Homography."""
    if _dv is not None and hasattr(_dv, "detect_local") and BACKEND["use"]:
        try:
            return [_as_dict(d) for d in _dv.detect_local(image, calib, reference, min_area_mm2=min_area_mm2)]
        except ValueError:
            raise  # bad photo: the caller reports it truthfully
        except Exception as err:  # pragma: no cover - a bug in the richer backend must not stop the arm
            BACKEND["last_error"] = repr(err)
    return detect_fallback(image, calib, reference, min_area_mm2=min_area_mm2, threshold=threshold, step=step)


def detect_fallback(image, calib, reference=None, *, min_area_mm2=150.0, threshold=40, step=2):
    """The small built-in detector (numpy only)."""
    img = np.asarray(image, dtype=np.int16)[::step, ::step, :3]
    if reference is not None and np.asarray(reference).shape == np.asarray(image).shape:
        base = np.asarray(reference, dtype=np.int16)[::step, ::step, :3]
    else:
        base = np.median(img.reshape(-1, 3), axis=0).astype(np.int16)
    diff = np.abs(img - base).sum(axis=2)
    mask = diff > threshold
    if mask.mean() > 0.6:  # almost everything "changed": bad photo / lighting change
        raise ValueError("photo differs from the empty-bench reference almost everywhere (lighting / pose?)")
    labels, n = _label(mask)
    out = []
    for lab in range(1, n + 1):
        ys, xs = np.nonzero(labels == lab)
        if len(xs) < 6:
            continue
        uv = np.c_[xs * step + step / 2.0, ys * step + step / 2.0]
        mm = calib.to_mm(uv)
        # pixel area in mm2: local Jacobian of the homography at the centroid
        c = mm.mean(axis=0)
        cu = uv.mean(axis=0)
        j = calib.to_mm(np.array([cu, cu + [step, 0], cu + [0, step]]))
        px_area = abs(np.cross(j[1] - j[0], j[2] - j[0]))
        area = px_area * len(xs)
        if area < min_area_mm2:
            continue
        # minimum-area rectangle over 2-degree steps (PCA alone gives the diagonal of a square)
        rel = mm - c
        best = None
        for deg in range(0, 180, 2):
            t = math.radians(deg)
            u = np.array([math.cos(t), math.sin(t)])
            v = np.array([-math.sin(t), math.cos(t)])
            pu, pv = rel @ u, rel @ v
            box = (pu.max() - pu.min()) * (pv.max() - pv.min())
            if best is None or box < best[0]:
                best = (box, u, v, pu, pv)
        _box, u, v, pu, pv = best
        if pu.max() - pu.min() >= pv.max() - pv.min():
            long_axis, short_axis, proj_l, proj_s = u, v, pu, pv
        else:
            long_axis, short_axis, proj_l, proj_s = v, u, pv, pu
        length = float(proj_l.max() - proj_l.min()) + math.sqrt(px_area)
        width = float(proj_s.max() - proj_s.min()) + math.sqrt(px_area)
        yaw = None if length < 1.15 * width else norm_yaw(math.degrees(math.atan2(long_axis[1], long_axis[0])) + 90.0)
        colours = np.asarray(image)[ys * step, xs * step, :3].astype(float)
        sig = [round(v, 1) for v in (*colours.mean(axis=0), *colours.std(axis=0))] + [round(length, 1), round(width, 1)]
        hull = [[float(w) for w in c + long_axis * a + short_axis * b]
                for a, b in ((proj_l.min(), proj_s.min()), (proj_l.max(), proj_s.min()),
                             (proj_l.max(), proj_s.max()), (proj_l.min(), proj_s.max()))]
        out.append({"center_mm": [round(float(c[0]), 1), round(float(c[1]), 1)], "yaw_deg": yaw,
                    "length_mm": round(length, 1), "width_mm": round(width, 1), "area_mm2": round(float(area), 1),
                    "polygon_mm": hull, "center_px": [round(float(v), 1) for v in cu],
                    "signature": sig, "confidence": round(min(1.0, area / max(length * width, 1.0)), 2)})
    out.sort(key=lambda d: -d["area_mm2"])
    return out


def _as_dict(d):  # pragma: no cover - adapts the other backend's objects
    if isinstance(d, dict):
        return d
    return {k: getattr(d, k, None) for k in ("center_mm", "yaw_deg", "length_mm", "width_mm", "area_mm2",
                                             "polygon_mm", "center_px", "signature", "confidence")}


def occupancy(detections, polygon):
    return [d for d in detections if in_polygon(d["center_mm"], polygon)]


def signature_distance(a, b):
    a, b = np.asarray(a[:3], float), np.asarray(b[:3], float)  # colour means are the robust part
    return float(np.linalg.norm(a - b))


RGB8 = "rgb8"  # [mean R,G,B, std R,G,B, length, width]: what detect() always emits


def hue_version():
    """The richer signature version the desk_vision backend offers (e.g. "hue12v1"), or None."""
    if _dv is not None and BACKEND["use"] and hasattr(_dv, "signature_distance") and hasattr(_dv, "SIGNATURE_VERSION"):
        return _dv.SIGNATURE_VERSION
    return None


def make_sig(vector, version=None):
    """A signature we can compare: {"version", "vec"}; None if the version is not understood here."""
    if not isinstance(vector, (list, tuple)) or not vector:
        return None
    version = version or RGB8
    if version == RGB8 and len(vector) >= 3:
        return {"version": RGB8, "vec": list(vector)}
    if version == hue_version():
        return {"version": version, "vec": list(vector)}
    return None


def sig_of_det(det):
    """The best signature of a detection for comparing it with later pictures (hue if available)."""
    hv = hue_version()
    if hv and det.get("signature_vector"):
        return {"version": hv, "vec": list(det["signature_vector"])}
    return make_sig(det.get("signature"))


def sig_distance(det, sig, rgb_max=60.0):
    """Normalised distance: <= 1 means "the same item" under that version's own threshold; inf if not comparable."""
    if not sig:
        return float("inf")
    if sig["version"] == RGB8:
        return signature_distance(det["signature"], sig["vec"]) / rgb_max
    if sig["version"] == hue_version() and det.get("signature_vector"):
        return _dv.signature_distance(det["signature_vector"], sig["vec"]) / _dv.SAME_ITEM_MAX_DISTANCE
    return float("inf")


def match(detections, signature, max_distance=60.0):
    """Best detection for a signature: (det, distance) or (None, distance).  `signature` is a make_sig() dict
    (distance normalised, <= 1 = same item) or a plain rgb8 list (distance in colour units vs max_distance)."""
    if not detections or not signature:
        return None, None
    if isinstance(signature, dict):
        best = min(detections, key=lambda d: sig_distance(d, signature, max_distance or 60.0))
        dist = sig_distance(best, signature, max_distance or 60.0)
        return (best, dist) if dist <= 1.0 else (None, dist)
    best = min(detections, key=lambda d: signature_distance(d["signature"], signature))
    dist = signature_distance(best["signature"], signature)
    return (best, dist) if max_distance is None or dist <= max_distance else (None, dist)


def _rect(cx, cy, yaw_long_deg, length, width):
    a = math.radians(yaw_long_deg)
    ux, uy, vx, vy = math.cos(a), math.sin(a), -math.sin(a), math.cos(a)
    return [[cx + ux * a_ + vx * w, cy + uy * a_ + vy * w]
            for a_, w in ((-length / 2, -width / 2), (length / 2, -width / 2), (length / 2, width / 2),
                          (-length / 2, width / 2))]


def polygons_overlap(p, q):
    """Separating-axis test for two convex polygons."""
    for poly in (p, q):
        n = len(poly)
        for i in range(n):
            (x1, y1), (x2, y2) = poly[i], poly[(i + 1) % n]
            ax, ay = y1 - y2, x2 - x1
            a = [ax * x + ay * y for x, y in p]
            b = [ax * x + ay * y for x, y in q]
            if max(a) < min(b) or max(b) < min(a):
                return False
    return True


def free_spot(polygon, detections, item_size_mm, *, clearance_mm=15.0, border_mm=10.0, step_mm=5.0, prefer=None,
              yaw_long_deg=None, inside="centre", bounds=None, ordered=False):
    """[x, y, yaw_long_deg] in `polygon` where an item (length, width) fits without touching others, or None.

    The item footprint is a rectangle (long axis at yaw_long_deg, also tried rotated 90 deg), grown by
    clearance_mm, that must not overlap any detected object's outline.  inside="centre": only the centre
    has to lie border_mm inside the area (a storage slot is a label, an item may overhang it);
    inside="footprint": the whole footprint does.  `bounds` = {"x": [lo, hi], "y": [lo, hi]} keeps the
    footprint inside the workspace box.
    """
    length, width = (item_size_mm if ordered else (max(item_size_mm), min(item_size_mm)))
    xs = [p[0] for p in polygon]
    ys = [p[1] for p in polygon]
    want = prefer or [sum(xs) / len(xs), sum(ys) / len(ys)]
    base_yaw = 0.0 if yaw_long_deg is None else yaw_long_deg
    others = [d.get("polygon_mm") or _rect(d["center_mm"][0], d["center_mm"][1], 0, d["length_mm"], d["length_mm"])
              for d in detections]
    best, best_d = None, None
    for yaw in (base_yaw, base_yaw + 90.0):
        for x in np.arange(min(xs), max(xs) + 1e-6, step_mm):
            for y in np.arange(min(ys), max(ys) + 1e-6, step_mm):
                p = (float(x), float(y))
                dd = math.dist(p, want) + (0.0 if yaw == base_yaw else 5.0)
                if best_d is not None and dd >= best_d:
                    continue
                corners = _rect(p[0], p[1], yaw, length, width)
                if inside == "footprint":
                    if not all(in_polygon(c, polygon) and distance_to_edges(c, polygon) >= border_mm for c in corners):
                        continue
                elif not in_polygon(p, polygon) or distance_to_edges(p, polygon) < border_mm:
                    continue
                if bounds and not all(bounds["x"][0] <= c[0] <= bounds["x"][1]
                                      and bounds["y"][0] <= c[1] <= bounds["y"][1] for c in corners):
                    continue
                grown = _rect(p[0], p[1], yaw, length + 2 * clearance_mm, width + 2 * clearance_mm)
                if any(polygons_overlap(grown, o) for o in others):
                    continue
                best, best_d = (p[0], p[1], yaw), dd
    if best is None:
        return None
    return [round(best[0], 1), round(best[1], 1), round(((best[2] + 90.0) % 180.0) - 90.0, 1)]


def planar_motion(matrix, pose_from, pose_to, rz_sign=1.0):
    """Homography for a camera that moved with the tool from pose_from to pose_to ([x, y, z, rx, ry, rz] mm/deg).

    Valid when both poses look straight down from the same height (same z, rx, ry): the tool then only
    rotated about the vertical axis through the TCP and translated, and the desk picture moves rigidly.
    rz_sign = +1 if a positive rz turns the tool counter-clockwise seen from above (checked on site by
    `start.sh vision-check`).
    """
    da = math.radians(rz_sign * (pose_to[5] - pose_from[5]))
    c, s = math.cos(da), math.sin(da)
    t0 = np.array([[1, 0, -pose_from[0]], [0, 1, -pose_from[1]], [0, 0, 1.0]])
    rot = np.array([[c, -s, 0], [s, c, 0], [0, 0, 1.0]])
    t1 = np.array([[1, 0, pose_to[0]], [0, 1, pose_to[1]], [0, 0, 1.0]])
    return t1 @ rot @ t0 @ np.asarray(matrix, dtype=float)


# ---------------------------------------------------------------- synthetic camera (fake TM)
def render(calib, objects, size=(640, 480), background=(40, 40, 46), noise=3.0, seed=0):
    """Top-down picture: each object {x_mm, y_mm, yaw_deg (long axis), length_mm, width_mm, color}."""
    if _dv is not None and hasattr(_dv, "render_topdown"):  # pragma: no cover
        return _dv.render_topdown(calib, objects, size=size)
    w, h = size
    uu, vv = np.meshgrid(np.arange(w) + 0.5, np.arange(h) + 0.5)
    mm = calib.to_mm(np.stack([uu, vv], axis=-1))
    img = np.empty((h, w, 3), dtype=float)
    img[:] = background
    for o in objects:
        a = math.radians(o.get("yaw_deg", 0.0))
        dx, dy = mm[..., 0] - o["x_mm"], mm[..., 1] - o["y_mm"]
        along = dx * math.cos(a) + dy * math.sin(a)
        across = -dx * math.sin(a) + dy * math.cos(a)
        inside = (np.abs(along) <= o["length_mm"] / 2) & (np.abs(across) <= o["width_mm"] / 2)
        img[inside] = o.get("color", (220, 200, 40))
    if noise:
        img += np.random.default_rng(seed).normal(0, noise, img.shape)
    return np.clip(img, 0, 255).astype(np.uint8)


def ros_image_to_rgb(msg):
    """sensor_msgs/Image (bgr8/rgb8/bgra8/rgba8/mono8) -> numpy RGB uint8 HxWx3."""
    enc = (msg.encoding or "").lower()
    ch = {"bgr8": 3, "rgb8": 3, "8uc3": 3, "bgra8": 4, "rgba8": 4, "mono8": 1, "8uc1": 1}.get(enc)
    if ch is None:
        raise ValueError(f"unsupported image encoding {msg.encoding!r}")
    raw = np.frombuffer(bytes(msg.data), dtype=np.uint8)
    rows = raw[: msg.height * msg.step].reshape(msg.height, msg.step)[:, : msg.width * ch]
    img = rows.reshape(msg.height, msg.width, ch)
    if ch == 1:
        return np.repeat(img, 3, axis=2)
    if enc in ("bgr8", "8uc3", "bgra8"):
        return img[:, :, 2::-1][:, :, :3].copy()
    return img[:, :, :3].copy()


def load_rgb_image(path):
    """Read a PNG written by tm5_image.save_png (8-bit RGB / gray, non-interlaced) with zlib only."""
    import struct
    import zlib
    data = Path(path).expanduser().read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"{path} is not a PNG")
    pos, idat, w = 8, b"", None
    while pos < len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        tag = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        if tag == b"IHDR":
            w, h, depth, ctype = struct.unpack(">IIBB", body[:10])
            if depth != 8 or ctype not in (0, 2):
                raise ValueError("only 8-bit RGB / gray PNG supported")
        elif tag == b"IDAT":
            idat += body
        pos += 12 + length
    ch = 3 if ctype == 2 else 1
    raw = np.frombuffer(zlib.decompress(idat), dtype=np.uint8).reshape(h, 1 + w * ch)
    if np.any(raw[:, 0] != 0):
        raise ValueError("PNG uses row filters; save it with tm5_image.save_png")
    img = raw[:, 1:].reshape(h, w, ch)
    return np.repeat(img, 3, axis=2) if ch == 1 else img.copy()
