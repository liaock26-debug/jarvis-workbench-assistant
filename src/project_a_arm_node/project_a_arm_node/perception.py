"""Local perception for the workbench arm: no network, no language model.

Finds objects on the bench in a top-down photo from a fixed look pose, measures them in robot-base
millimetres through a planar calibration, judges whether the gripper can take them, and matches them
to registered items by appearance. Used many times per carry by the arm driver (real and fake) and,
for registration, by the chat side. Standard library + numpy; OpenCV is used only when present.

Units and conventions (shared with ``project_a_llm.vision``):

* image pixels: x right, y down; RGB uint8 arrays ``(h, w, 3)``.
* table: robot base frame, millimetres, the bench plane.
* ``axis_deg``: direction of an object's long axis in the base XY plane, from +X towards +Y.
* ``yaw_deg``: direction the gripper fingers close along (the short axis), folded into (-90, 90].

Segmentation compares each photo with an EMPTY-BENCH REFERENCE taken from the same look pose:
re-alignment (phase correlation, sub-pixel), per-channel exposure gain, soft colourless glare removed,
tolerance on reference edges (slot tape), shadows suppressed (darker, same colour) unless the dark region
is a thick or lone body (a black object on a black bench), relative darkness on a dark bench, hysteresis
thresholds, 8-connected components. Without a reference it falls back to "differs from the local table
colour" (fine for spread-out objects; weak on touching clutter and glare). Sizes and the minimum-object
filter are in mm. An unusable frame (noise, black, blown out, wrong pose) raises ``BadPhoto``.

Main entry points: ``Site.analyze / objects_in / area_occupied / free_spot / compare / check_point``,
``match``, ``site_from_tm5_config``. ``desk_vision.detect_local`` adapts this to ``tm5_perception``;
``perception_setup`` is the on-site calibration tool; ``perception_sim`` renders test photos.
"""
import json
import math
import os
import struct
import time
import zlib
from pathlib import Path

try:
    import numpy as np
except Exception:  # pragma: no cover - Calibration still works without numpy (plain Windows Python)
    np = None
try:
    import cv2
except Exception:
    cv2 = None

DEFAULT_AREA_MARGIN_MM = 30.0


# ---------------------------------------------------------------- image decoding (moved from vision.py)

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


def _norm_angle(deg):
    """Undirected axis angle in (-90, 90]."""
    deg = math.fmod(deg, 180.0)
    if deg <= -90:
        deg += 180
    elif deg > 90:
        deg -= 180
    return round(deg, 1)


# ---------------------------------------------------------------- planar calibration (moved from vision.py)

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


# ---------------------------------------------------------------- parameters (env overridable)

def _env(name, default):
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return float(default)


def params():
    """Gripper and detection parameters. Gripper values are PLACEHOLDERS until measured on the arm."""
    return {
        "gripper_max_mm": _env("PROJECT_A_GRIPPER_MAX_MM", 80.0),     # PLACEHOLDER widest usable opening
        "gripper_min_mm": _env("PROJECT_A_GRIPPER_MIN_MM", 2.0),      # PLACEHOLDER thinner cannot be held
        "finger_width_mm": _env("PROJECT_A_FINGER_WIDTH_MM", 20.0),   # PLACEHOLDER finger size along the object
        "finger_depth_mm": _env("PROJECT_A_FINGER_DEPTH_MM", 12.0),   # PLACEHOLDER finger thickness
        "clearance_mm": _env("PROJECT_A_GRASP_CLEARANCE_MM", 8.0),    # free gap wanted beside the object
        "min_object_mm": _env("PROJECT_A_MIN_OBJECT_MM", 8.0),        # smaller blobs are dust / tape ends
        "min_area_mm2": _env("PROJECT_A_MIN_OBJECT_AREA_MM2", 40.0),
        "work_width_px": _env("PROJECT_A_PERCEPTION_WIDTH_PX", 720.0),  # analysis resolution (speed)
    }


# ---------------------------------------------------------------- image input / output

def _ros_to_rgb(msg):
    encoding = str(getattr(msg, "encoding", "")).lower()
    channels = {"bgr8": 3, "rgb8": 3, "8uc3": 3, "bgra8": 4, "rgba8": 4, "mono8": 1, "8uc1": 1}.get(encoding)
    if channels is None:
        raise ValueError(f"unsupported image encoding {encoding!r}")
    w, h, step = int(msg.width), int(msg.height), int(msg.step)
    data = np.frombuffer(bytes(msg.data), np.uint8)
    if step < w * channels or data.size < step * h:
        raise ValueError("incomplete image data")
    img = data[:step * h].reshape(h, step)[:, :w * channels].reshape(h, w, channels)
    if channels == 1:
        return np.repeat(img, 3, axis=2)
    if encoding in ("bgr8", "8uc3", "bgra8"):
        return np.ascontiguousarray(img[:, :, 2::-1])
    return np.ascontiguousarray(img[:, :, :3])


def as_rgb(image):
    """RGB uint8 ``(h, w, 3)`` from an array, a ROS ``sensor_msgs/Image``, image bytes, a path or an inbox entry."""
    if np is None:
        raise RuntimeError("perception needs numpy")
    if isinstance(image, dict) and "image" in image:
        image = image["image"]
    if isinstance(image, np.ndarray):
        img = image
        if img.ndim == 2:
            img = np.repeat(img[:, :, None], 3, axis=2)
        if img.ndim != 3 or img.shape[2] not in (3, 4):
            raise ValueError(f"expected an (h, w, 3) image, got shape {img.shape}")
        if img.dtype != np.uint8:
            img = np.clip(img, 0, 255).astype(np.uint8)
        return np.ascontiguousarray(img[:, :, :3])
    if hasattr(image, "encoding") and hasattr(image, "data"):
        return _ros_to_rgb(image)
    if isinstance(image, (str, Path)):
        image = Path(image).read_bytes()
    if isinstance(image, (bytes, bytearray, memoryview)):
        data = bytes(image)
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            img = decode_png(data)
        elif data[:2] == b"BM":
            img = decode_bmp(data)
        else:
            img = None
        if img is None and cv2 is not None:
            bgr = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            img = None if bgr is None else bgr[:, :, ::-1].copy()
        if img is None:
            try:
                from PIL import Image  # optional
                import io
                img = np.asarray(Image.open(io.BytesIO(data)).convert("RGB"))
            except Exception:
                img = None
        if img is None:
            raise ValueError("cannot decode image (PNG/BMP built in; JPEG needs OpenCV or Pillow)")
        return np.ascontiguousarray(img)
    raise TypeError(f"unsupported image type {type(image).__name__}")


def encode_png(rgb, level=3):
    """PNG bytes for an RGB uint8 array (filter 0; numpy + zlib)."""
    rgb = as_rgb(rgb)
    h, w = rgb.shape[:2]
    raw = np.concatenate([np.zeros((h, 1), np.uint8), rgb.reshape(h, w * 3)], axis=1).tobytes()

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, level)) + chunk(b"IEND", b""))


def downscale(img, factor):
    """Block-mean downscale by an integer factor (float32 result)."""
    if factor <= 1:
        return img.astype(np.float32)
    h, w = img.shape[:2]
    h2, w2 = h // factor, w // factor
    crop = img[:h2 * factor, :w2 * factor]
    if crop.dtype == np.uint8 and factor <= 16:            # strided integer adds: much faster than a float mean
        total = np.zeros((h2, w2) + crop.shape[2:], np.uint16)
        for i in range(factor):
            for j in range(factor):
                total += crop[i::factor, j::factor]
        return total.astype(np.float32) * (1.0 / (factor * factor))
    return crop.astype(np.float32).reshape(h2, factor, w2, factor, -1).mean(axis=(1, 3))


# ---------------------------------------------------------------- binary morphology and components

def _shift_or(mask, r):
    out = mask.copy()
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            if dx * dx + dy * dy > r * r or (dx == 0 and dy == 0):
                continue
            ys = slice(max(dy, 0), mask.shape[0] + min(dy, 0))
            yd = slice(max(-dy, 0), mask.shape[0] + min(-dy, 0))
            xs = slice(max(dx, 0), mask.shape[1] + min(dx, 0))
            xd = slice(max(-dx, 0), mask.shape[1] + min(-dx, 0))
            out[yd, xd] |= mask[ys, xs]
    return out


def dilate(mask, r=1):
    return _shift_or(mask, r) if r > 0 else mask.copy()


def erode(mask, r=1):
    return ~_shift_or(~mask, r) if r > 0 else mask.copy()


def _cross(mask, grow):
    """One step of a 4-neighbour (cross) dilation (grow=True) or erosion."""
    m = mask if grow else ~mask
    out = m.copy()
    out[1:] |= m[:-1]
    out[:-1] |= m[1:]
    out[:, 1:] |= m[:, :-1]
    out[:, :-1] |= m[:, 1:]
    return out if grow else ~out


def open_round(mask, r):
    """Morphological opening with an octagon of radius ``r`` (alternating cross / square steps): keeps
    parts at least about ``2r + 1`` pixels thick at ANY orientation (a square would drop diagonal bars)."""
    m = mask
    for i in range(r):
        m = _cross(m, False) if i % 2 == 0 else erode(m, 1)
    for i in range(r):
        m = _cross(m, True) if i % 2 == 0 else dilate(m, 1)
    return m


def components(mask):
    """8-connected components of a boolean mask -> list of (ys, xs) int arrays (run-length union-find)."""
    h, w = mask.shape
    padded = np.zeros((h, w + 2), np.int8)
    padded[:, 1:-1] = mask
    edges = np.diff(padded, axis=1)
    starts_y, starts_x = np.nonzero(edges == 1)
    ends_y, ends_x = np.nonzero(edges == -1)
    n = starts_y.size
    if n == 0:
        return []
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    row_first = np.searchsorted(starts_y, np.arange(h + 1))
    sy, sx, ex = starts_y.tolist(), starts_x.tolist(), ends_x.tolist()   # run = [sx, ex) on row sy
    for row in range(1, h):
        a0, a1 = row_first[row - 1], row_first[row]
        b0, b1 = row_first[row], row_first[row + 1]
        i, j = a0, b0
        while i < a1 and j < b1:
            if sx[j] <= ex[i] and sx[i] <= ex[j]:   # overlap incl. diagonal touch (8-connectivity)
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri
            if ex[i] < ex[j]:
                i += 1
            else:
                j += 1
    groups = {}
    for k in range(n):
        groups.setdefault(find(k), []).append(k)
    result = []
    for runs in groups.values():
        lengths = [ex[k] - sx[k] for k in runs]
        ys = np.repeat(np.array([sy[k] for k in runs]), lengths)
        xs = np.concatenate([np.arange(sx[k], ex[k]) for k in runs])
        result.append((ys, xs))
    return result


def _fill_polygon(shape, polygon):
    """Boolean mask of the pixels whose centre lies inside a polygon given in pixel coordinates."""
    h, w = shape
    mask = np.zeros((h, w), bool)
    if polygon is None or len(polygon) < 3:
        return mask
    pts = np.asarray(polygon, float)
    x0, y0 = max(0, int(pts[:, 0].min())), max(0, int(pts[:, 1].min()))
    x1, y1 = min(w, int(math.ceil(pts[:, 0].max())) + 1), min(h, int(math.ceil(pts[:, 1].max())) + 1)
    if x1 <= x0 or y1 <= y0:
        return mask
    ys, xs = np.mgrid[y0:y1, x0:x1]
    mask[y0:y1, x0:x1] = points_in_polygon(xs + 0.0, ys + 0.0, pts)
    return mask


def points_in_polygon(x, y, polygon):
    """Even-odd test, vectorised over numpy arrays ``x`` and ``y``."""
    pts = np.asarray(polygon, float)
    inside = np.zeros(np.shape(x), bool)
    j = len(pts) - 1
    for i in range(len(pts)):
        xi, yi, xj, yj = pts[i, 0], pts[i, 1], pts[j, 0], pts[j, 1]
        crosses = (yi > y) != (yj > y)
        with np.errstate(divide="ignore", invalid="ignore"):
            xint = (xj - xi) * (y - yi) / (yj - yi + 1e-12) + xi
        inside ^= crosses & (x < xint)
        j = i
    return inside


def point_in_polygon(x, y, polygon):
    """Pure-Python even-odd test for one point."""
    inside, j = False, len(polygon) - 1
    for i in range(len(polygon)):
        xi, yi = polygon[i][0], polygon[i][1]
        xj, yj = polygon[j][0], polygon[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


# ---------------------------------------------------------------- segmentation

def _triangle_threshold(values, bins=128):
    hist, edges = np.histogram(values, bins=bins)
    peak = int(np.argmax(hist))
    nz = np.nonzero(hist)[0]
    end = int(nz[-1]) if nz.size else bins - 1
    if end <= peak + 1:
        return float(edges[min(bins, peak + 1)])
    xs = np.arange(peak, end + 1)
    # distance of each histogram point to the line from the peak to the far end
    x0, y0, x1, y1 = peak, hist[peak], end, hist[end]
    dist = np.abs((y1 - y0) * xs - (x1 - x0) * hist[xs] + x1 * y0 - y1 * x0)
    return float(edges[int(xs[int(np.argmax(dist))]) + 1])


def estimate_shift(img, reference, max_shift=10):
    """Integer (dy, dx) that best aligns ``reference`` onto ``img`` (phase correlation on grey levels)."""
    a = img.mean(axis=2)
    b = reference.mean(axis=2)
    a = a - a.mean()
    b = b - b.mean()
    fa, fb = np.fft.rfft2(a), np.fft.rfft2(b)
    cross = fa * np.conj(fb)
    corr = np.fft.irfft2(cross / (np.abs(cross) + 1e-9), s=a.shape)
    h, w = a.shape
    corr = np.roll(np.roll(corr, max_shift, axis=0), max_shift, axis=1)[:2 * max_shift + 1, :2 * max_shift + 1]
    iy, ix = np.unravel_index(int(np.argmax(corr)), corr.shape)

    def refine(cm, c0, cp):     # parabola through the peak and its neighbours -> sub-pixel offset
        den = cm - 2 * c0 + cp
        return 0.0 if abs(den) < 1e-12 else max(-0.5, min(0.5, 0.5 * (cm - cp) / den))
    fy = refine(corr[iy - 1, ix], corr[iy, ix], corr[iy + 1, ix]) if 0 < iy < corr.shape[0] - 1 else 0.0
    fx = refine(corr[iy, ix - 1], corr[iy, ix], corr[iy, ix + 1]) if 0 < ix < corr.shape[1] - 1 else 0.0
    return float(iy - max_shift + fy), float(ix - max_shift + fx)


def _shifted(arr, dy, dx):
    """Shift an image by (dy, dx) pixels (bilinear for fractions), repeating the edge (no wrap-around)."""
    if dy != int(dy) or dx != int(dx):
        iy, ix = math.floor(dy), math.floor(dx)
        fy, fx = dy - iy, dx - ix
        a, b = _shifted(arr, iy, ix), _shifted(arr, iy, ix + 1)
        c, d = _shifted(arr, iy + 1, ix), _shifted(arr, iy + 1, ix + 1)
        return (a * (1 - fx) + b * fx) * (1 - fy) + (c * (1 - fx) + d * fx) * fy
    dy, dx = int(dy), int(dx)
    h, w = arr.shape[:2]
    if dy == 0 and dx == 0:
        return arr.copy()
    if abs(dy) >= h or abs(dx) >= w:
        ys = np.clip(np.arange(h) - dy, 0, h - 1)
        xs = np.clip(np.arange(w) - dx, 0, w - 1)
        return arr[ys][:, xs]
    out = np.empty_like(arr)
    # rows: out[y] = arr[y - dy] (clamped); plain slices instead of fancy indexing (several times faster)
    sy0, sy1 = max(0, -dy), h - max(0, dy)
    out[max(0, dy):max(0, dy) + (sy1 - sy0)] = arr[sy0:sy1]
    if dy > 0:
        out[:dy] = out[dy]
    elif dy < 0:
        out[h + dy:] = out[h + dy - 1]
    if dx:
        tmp = out.copy()
        sx0, sx1 = max(0, -dx), w - max(0, dx)
        out[:, max(0, dx):max(0, dx) + (sx1 - sx0)] = tmp[:, sx0:sx1]
        if dx > 0:
            out[:, :dx] = out[:, dx:dx + 1]
        else:
            out[:, w + dx:] = out[:, w + dx - 1:w + dx]
    return out


def _local_background(img, table, block=24, span=7):
    """Table colour around every pixel: block medians of table-like pixels, median over ``span`` x ``span``
    blocks (objects smaller than about half that window vanish), bilinearly interpolated."""
    h, w = img.shape[:2]
    gh, gw = max(1, h // block), max(1, w // block)
    bh, bw = h // gh, w // gw
    crop = img[:gh * bh, :gw * bw].reshape(gh, bh, gw, bw, 3)
    grid = np.median(crop.transpose(0, 2, 1, 3, 4).reshape(gh, gw, -1, 3), axis=2)
    r = span // 2
    padded = np.pad(grid, ((r, r), (r, r), (0, 0)), mode="edge")
    stack = np.stack([padded[dy:dy + gh, dx:dx + gw] for dy in range(span) for dx in range(span)])
    # per block keep the window entries closest in brightness to the global table, then take their median
    bright = stack.sum(axis=3)
    order = np.argsort(np.abs(bright - float(table.sum())), axis=0)[: max(3, span * span // 2)]
    chosen = np.take_along_axis(stack, order[..., None], axis=0)
    smooth = np.median(chosen, axis=0)
    gy = np.clip((np.arange(h) + 0.5) / bh - 0.5, 0, gh - 1)
    gx = np.clip((np.arange(w) + 0.5) / bw - 0.5, 0, gw - 1)
    y0, x0 = np.floor(gy).astype(int), np.floor(gx).astype(int)
    y1, x1 = np.minimum(y0 + 1, gh - 1), np.minimum(x0 + 1, gw - 1)
    fy, fx = (gy - y0)[:, None, None], (gx - x0)[None, :, None]
    top = smooth[y0][:, x0] * (1 - fx) + smooth[y0][:, x1] * fx
    bottom = smooth[y1][:, x0] * (1 - fx) + smooth[y1][:, x1] * fx
    return (top * (1 - fy) + bottom * fy).astype(np.float32)


def _smooth_lift(img, ref, cell=4):
    """Smooth, colourless light added to the scene (glare, a lamp switched on): ``(h, w)`` float.

    Glare adds about the same amount to every channel and fades softly; objects have edges. The lift is the
    per-pixel minimum over channels of ``img - ref``, reduced to the minimum of each ``cell`` x ``cell``
    block (an object edge in a block pulls it to zero), median-smoothed over 3x3 blocks and interpolated.
    """
    lift = np.maximum(0.0, (img - ref).min(axis=2))
    h, w = lift.shape
    gh, gw = -(-h // cell), -(-w // cell)
    pad = np.zeros((gh * cell, gw * cell), np.float32)
    pad[:h, :w] = lift
    pad[h:, :] = pad[h - 1:h, :] if h % cell else pad[h:, :]
    pad[:, w:] = pad[:, w - 1:w] if w % cell else pad[:, w:]
    grid = pad.reshape(gh, cell, gw, cell).min(axis=(1, 3))
    padded = np.pad(grid, 1, mode="edge")
    stack = [padded[1 + dy:1 + dy + gh, 1 + dx:1 + dx + gw] for dy in (-1, 0, 1) for dx in (-1, 0, 1)]
    grid = np.median(np.stack(stack), axis=0)
    if float(grid.max()) < 4.0:
        return None
    glare = _glare_regions(lift)
    if glare is None:
        return None
    gy = (np.arange(h) + 0.5) / cell - 0.5
    gx = (np.arange(w) + 0.5) / cell - 0.5
    y0 = np.clip(np.floor(gy).astype(int), 0, gh - 1)
    x0 = np.clip(np.floor(gx).astype(int), 0, gw - 1)
    y1, x1 = np.minimum(y0 + 1, gh - 1), np.minimum(x0 + 1, gw - 1)
    fy = np.clip(gy - y0, 0, 1)[:, None]
    fx = np.clip(gx - x0, 0, 1)[None, :]
    top = grid[y0][:, x0] * (1 - fx) + grid[y0][:, x1] * fx
    bottom = grid[y1][:, x0] * (1 - fx) + grid[y1][:, x1] * fx
    return ((top * (1 - fy) + bottom * fy) * glare).astype(np.float32)


def _glare_regions(lift, level=8.0, sharp=4.0):
    """Where the colourless brightening is glare: regions above ``level`` whose outline fades softly.

    Glare falls off over many pixels (slope ~1 level/px at the outline); a bright grey object has a step
    edge (slope 10+). A region counts as glare when over a third of its outline is soft (glare touching an
    object still qualifies; a lone grey object does not). Returns a 0..1 weight
    (grown by a few pixels to cover the glare's tail), or None when there is no glare.
    """
    above = lift > level
    if not above.any():
        return None
    g = np.zeros_like(lift)
    g[1:-1, :] = np.abs(lift[2:, :] - lift[:-2, :]) / 2
    g[:, 1:-1] = np.maximum(g[:, 1:-1], np.abs(lift[:, 2:] - lift[:, :-2]) / 2)
    edge = above & ~erode(above, 1)
    glare = np.zeros(lift.shape, bool)
    for ys, xs in components(above):
        if ys.size < 30:
            continue
        on = edge[ys, xs]
        if on.any() and float(np.mean(g[ys[on], xs[on]] < sharp)) > 0.35:
            glare[ys, xs] = True
    if not glare.any():
        return None
    return dilate(glare, 4).astype(np.float32)


def fill_holes(mask):
    """Fill background regions fully enclosed by the mask."""
    holes = np.zeros_like(mask)
    h, w = mask.shape
    for ys, xs in components(~mask):
        if ys.min() > 0 and xs.min() > 0 and ys.max() < h - 1 and xs.max() < w - 1:
            holes[ys, xs] = True
    return mask | holes


class BadPhoto(ValueError):
    """The photo cannot be trusted (noise, black or blown-out frame, wrong pose): a camera problem."""


def _max3(arr):
    out = arr.copy()
    out[1:] = np.maximum(out[1:], arr[:-1])
    out[:-1] = np.maximum(out[:-1], arr[1:])
    tmp = out.copy()
    out[:, 1:] = np.maximum(out[:, 1:], tmp[:, :-1])
    out[:, :-1] = np.maximum(out[:, :-1], tmp[:, 1:])
    return out


def _dark_objects(shadow, dist, low, core_px=4, max_fraction=0.05):
    """Shadow candidates that are really dark OBJECTS (a black marker on a black bench).

    On a dark bench a black object and a cast shadow are equally dark and equally sharp, so shape decides:
    a shadow next to its object is a thin strip (a few mm, the light's offset), a black object is a thick
    body. Dark regions that survive an opening of ``core_px`` (about 6.5 mm), and dark regions standing
    alone (touching no other foreground), are objects. Very large regions stay shadow (a person's shadow).
    """
    cand = shadow & (dist > low)
    if not cand.any():
        return shadow
    out = shadow.copy()
    thick = open_round(cand, core_px) & cand
    out &= ~thick
    others = dilate((dist > low) & ~shadow, 2)
    limit = max_fraction * cand.size
    for ys, xs in components(cand):
        if ys.size < 12 or ys.size > limit:
            if ys.size > limit:
                out[ys, xs] = True
            continue
        if not others[ys, xs].any():
            # a lone dark region is an object only if it is not a thin strip (a shadow cut off from its object)
            y0, x0 = ys.min(), xs.min()
            crop = np.zeros((ys.max() - y0 + 3, xs.max() - x0 + 3), bool)
            crop[ys - y0 + 1, xs - x0 + 1] = True
            if open_round(crop, (core_px + 1) // 2).any():
                out[ys, xs] = False
    return out


def photo_problem(img, info, weak):
    """Why a photo is unusable, or None. ``weak`` = low-threshold foreground before cleaning."""
    spread = float(img.reshape(-1, 3).std(axis=0).max())
    if spread < 1.5:
        return "uniform frame (lens covered, black or blown-out image)"
    level = float(img.mean())
    if level < 6 or level > 248:
        return "frame too dark or too bright"
    changed = float(weak.mean())
    if changed > 0.6:
        return f"{changed:.0%} of the picture differs from the empty bench (lighting, pose or noise)"
    gain = info.get("gain")
    if gain and (min(gain) <= 0.41 or max(gain) >= 2.49):
        return "exposure far from the reference (gain at its limit)"
    if info.get("noise", 0.0) > 25.0:
        return "picture is mostly noise"
    return None


def foreground(img, reference=None, ignore=None, px_mm=1.2):
    """Foreground mask at the given resolution plus diagnostics.

    ``img`` / ``reference``: float32 ``(h, w, 3)``. With a reference: exposure-corrected colour difference,
    shadows (darker, same chromaticity) suppressed, hysteresis thresholding. Without: distance from the
    dominant table colour (triangle threshold).
    """
    info = {}
    core_px = max(1, int(round(6.5 / max(px_mm, 0.1))))     # half-thickness separating a body from a shadow
    if reference is not None and reference.shape == img.shape:
        diff0 = np.abs(img - reference).sum(axis=2)
        bg = diff0 <= np.percentile(diff0, 60)
        gain = np.ones(3, np.float32)
        for c in range(3):
            r = float(np.median(reference[:, :, c][bg]))
            if r < 12.0:
                # bench clipped to black (0/0 says nothing about exposure): compare the lit pixels instead
                lit = (reference[:, :, c] > 40.0) & (reference[:, :, c] < 235.0)
                if lit.mean() >= 0.01:
                    gain[c] = np.clip(float(np.median(img[:, :, c][lit] / reference[:, :, c][lit])), 0.4, 2.5)
                continue
            gain[c] = np.clip(float(np.median(img[:, :, c][bg])) / max(r, 1.0), 0.4, 2.5)
        dy, dx = estimate_shift(img, reference)              # look-pose repeatability: re-align first
        ref = _shifted(reference, dy, dx) * gain
        lift = _smooth_lift(img, ref)                        # glare: remove soft colourless light first
        if lift is not None:
            img = img - lift[..., None]
            info["glare_max"] = round(float(lift.max()), 1)
        # compare with the best of the 3x3 neighbourhood: sharp edges (slot tape) survive sub-pixel jitter
        dist, best = None, None
        for oy in (-1, 0, 1):
            for ox in (-1, 0, 1):
                cand = _shifted(ref, oy, ox) if (oy or ox) else ref
                d = np.sqrt(((img - cand) ** 2).sum(axis=2))
                if dist is None:
                    dist, best = d, cand
                else:
                    better = d < dist
                    dist = np.where(better, d, dist)
                    best = np.where(better[..., None], cand, best)
        ref = best
        # on a dark bench a near-black object differs little in absolute RGB but a lot in relative brightness
        rb = ref.sum(axis=2) + 3.0
        dark_weight = np.clip((300.0 - rb) / 150.0, 0.0, 1.0)
        rel = (1.0 - (img.sum(axis=2) + 3.0) / rb) * 150.0 * dark_weight
        dist = np.maximum(dist, np.maximum(0.0, rel))       # seeds: only darker (glare never seeds)
        # edges of the reference (tape, slot marks) get a tolerance: misregistration shows up only there
        grey = reference.mean(axis=2)
        grad = np.zeros_like(grey)
        grad[:, 1:-1] = np.abs(grey[:, 2:] - grey[:, :-2]) / 2
        grad[1:-1, :] = np.maximum(grad[1:-1, :], np.abs(grey[2:, :] - grey[:-2, :]) / 2)
        grad = _shifted(np.maximum.reduce([_shifted(grad, oy, ox) for oy in (-1, 0, 1) for ox in (-1, 0, 1)]),
                        round(dy), round(dx))
        grow_dist = np.maximum(0.0, dist - 0.35 * grad)    # growing objects: gentle tolerance
        dist = np.maximum(0.0, dist - 1.2 * grad)          # seeding objects: strict tolerance
        bright, rbright = img.sum(axis=2) + 3.0, ref.sum(axis=2) + 3.0
        ratio = bright / rbright
        chroma = np.sqrt(((img / bright[..., None] - ref / rbright[..., None]) ** 2).sum(axis=2)) * 255
        neutral = (chroma < 10) | (rbright < 150)            # chromaticity is noise on a near-black bench
        shadow = (ratio > 0.42) & (ratio < 0.97) & neutral   # darker, same colour: a shadow, not an object
        shadow = _dark_objects(shadow, dist, 12.0, core_px)  # ...unless it is a thick or lone dark body
        noise = 1.4826 * float(np.median(np.abs(dist - np.median(dist))))
        high = max(32.0, 6.0 * noise + float(np.median(dist)))
        low = max(18.0, 0.55 * high)
        info.update(method="reference", gain=[round(float(g), 3) for g in gain], threshold=round(high, 1),
                    shift_px=[round(dy, 2), round(dx, 2)], noise=round(noise, 2))
    else:
        table = np.median(img.reshape(-1, 3), axis=0)
        background = _local_background(img, table)          # uneven light: compare with the nearby table
        dist = np.sqrt(((img - background) ** 2).sum(axis=2))
        shadow = np.zeros(dist.shape, bool)
        grow_dist = dist
        med = float(np.median(dist))
        noise = 1.4826 * float(np.median(np.abs(dist - med)))
        high = max(50.0, min(_triangle_threshold(dist.reshape(-1)), med + 10.0 * noise + 25.0))
        low = max(25.0, 0.6 * high)
        info.update(method="table_colour", table_rgb=[round(float(v), 1) for v in table], threshold=round(high, 1))
    weak = (grow_dist > low) & ~shadow
    info["problem"] = photo_problem(img, info, weak)
    if ignore is not None:
        weak &= ~ignore
    weak = erode(dilate(weak, 1), 1)           # close pinholes
    weak = dilate(erode(weak, 1), 1)           # open speckle
    strong = weak & (dist > high)
    keep = np.zeros_like(weak)
    for ys, xs in components(weak):
        if strong[ys, xs].any():
            keep[ys, xs] = True
    if info.get("glare_max"):
        keep = fill_holes(keep)                # bright objects under glare keep their outline only
    info["dist"] = dist
    return keep, info


# ---------------------------------------------------------------- measuring objects in millimetres

def apply_np(h, x, y):
    """Vectorised homography."""
    w = h[2][0] * x + h[2][1] * y + h[2][2]
    return (h[0][0] * x + h[0][1] * y + h[0][2]) / w, (h[1][0] * x + h[1][1] * y + h[1][2]) / w


def _fold(deg):
    return _norm_angle(deg)


def _hsv_stats(colors):
    """Signature colour statistics of an ``(n, 3)`` float array of RGB samples."""
    c = np.asarray(colors, np.float32).reshape(-1, 3)
    if c.size == 0:
        return {"rgb": [0, 0, 0], "hue_hist": [0.0] * 12, "sat": 0.0, "val": 0.0}
    mx, mn = c.max(axis=1), c.min(axis=1)
    sat = np.where(mx > 1, (mx - mn) / np.maximum(mx, 1), 0.0)
    r, g, b = c[:, 0], c[:, 1], c[:, 2]
    d = np.maximum(mx - mn, 1e-6)
    hue = np.where(mx == r, ((g - b) / d) % 6, np.where(mx == g, (b - r) / d + 2, (r - g) / d + 4))
    weights = sat * (mx > 25)                      # hue means nothing for grey or near-black pixels
    hist, _ = np.histogram(hue, bins=12, range=(0, 6), weights=weights)
    total = float(hist.sum())
    hist = hist / total if total > 0 else hist
    return {"rgb": [int(v) for v in np.median(c, axis=0)], "hue_hist": [round(float(v), 4) for v in hist],
            "sat": round(float(sat.mean()), 4), "val": round(float(mx.mean() / 255.0), 4)}


def measure(points_px, calibration, cell_px=1.0):
    """Centre, axes and size in mm of a pixel point set (full-resolution pixel coordinates)."""
    xs, ys = points_px[:, 0], points_px[:, 1]
    mx, my = apply_np(calibration.matrix, xs, ys)
    pts = np.stack([mx, my], axis=1)
    mean = pts.mean(axis=0)
    cx, cy = float(np.mean(xs)), float(np.mean(ys))
    jx = apply_np(calibration.matrix, np.array([cx - cell_px / 2, cx + cell_px / 2, cx, cx]),
                  np.array([cy, cy, cy - cell_px / 2, cy + cell_px / 2]))
    cell_mm = max(1e-3, math.sqrt(abs((jx[0][1] - jx[0][0]) * (jx[1][3] - jx[1][2])
                                      - (jx[1][1] - jx[1][0]) * (jx[0][3] - jx[0][2]))))
    if len(pts) >= 3:
        cov = np.cov((pts - mean).T)
        values, vectors = np.linalg.eigh(cov)
        u = vectors[:, int(np.argmax(values))]
    else:
        u = np.array([1.0, 0.0])
    v = np.array([-u[1], u[0]])
    a, b = (pts - mean) @ u, (pts - mean) @ v
    lo, hi = (0.5, 99.5) if len(pts) > 200 else (0, 100)
    a0, a1 = np.percentile(a, [lo, hi])
    b0, b1 = np.percentile(b, [lo, hi])
    centre = mean + u * (a0 + a1) / 2 + v * (b0 + b1) / 2
    long_mm, short_mm = float(a1 - a0) + cell_mm, float(b1 - b0) + cell_mm
    axis = math.degrees(math.atan2(u[1], u[0]))
    if cv2 is not None and len(pts) >= 5:   # tighter rectangle for boxy objects (hw3: minAreaRect)
        (rcx, rcy), (rw, rh), _ = cv2.minAreaRect(pts.astype(np.float32))
        if rw * rh < 0.97 * (long_mm - cell_mm) * (short_mm - cell_mm):
            box = cv2.boxPoints(((rcx, rcy), (rw, rh), _))
            e0, e1 = box[1] - box[0], box[2] - box[1]
            edge = e0 if np.hypot(*e0) >= np.hypot(*e1) else e1
            axis = math.degrees(math.atan2(edge[1], edge[0]))
            long_mm, short_mm = max(rw, rh) + cell_mm, min(rw, rh) + cell_mm
            centre = np.array([rcx, rcy])
            u = np.array([math.cos(math.radians(axis)), math.sin(math.radians(axis))])
    if short_mm > long_mm:
        long_mm, short_mm, axis = short_mm, long_mm, axis + 90
    return {"xy_mm": [round(float(centre[0]), 1), round(float(centre[1]), 1)], "axis_deg": _fold(axis),
            "yaw_deg": _fold(axis + 90), "long_mm": round(long_mm, 1), "short_mm": round(short_mm, 1),
            "area_mm2": round(len(pts) * cell_mm * cell_mm, 1), "_pts": pts, "_u": u}


def grasp_check(det, others, calibration, p, edge=False):
    """Fill ``graspable``/``reason``/``open_mm`` of one detection; ``others`` = other detections' mm points."""
    short = det["short_mm"]
    reason = "ok"
    if edge:
        reason = "touches_image_edge"
    elif not calibration.contains(*det["xy_mm"]):
        reason = "outside_calibration"
    elif det["long_mm"] < p["min_object_mm"]:
        reason = "too_small"
    elif short < p["gripper_min_mm"]:
        reason = "too_thin"
    elif short + 6.0 > p["gripper_max_mm"]:
        reason = "too_wide"
    else:
        u = np.array([math.cos(math.radians(det["axis_deg"])), math.sin(math.radians(det["axis_deg"]))])
        v = np.array([-u[1], u[0]])
        c = np.array(det["xy_mm"])
        reach = short / 2 + p["clearance_mm"] + p["finger_depth_mm"]
        for pts in others:
            rel = pts - c
            a, b = rel @ u, np.abs(rel @ v)
            if np.any((np.abs(a) <= p["finger_width_mm"] / 2) & (b > short / 2) & (b <= reach)):
                reason = "fingers_blocked"
                break
    det["graspable"] = reason == "ok"
    det["reason"] = reason
    det["width_mm"] = det["short_mm"]
    det["open_mm"] = round(min(p["gripper_max_mm"], short + 2 * p["clearance_mm"]), 1)
    return det


def signature(det, colors):
    """Appearance signature stored with a registered item (``hints["signature"]``)."""
    sig = {"v": 1, "long_mm": det.get("long_mm"), "short_mm": det.get("short_mm"), "area_mm2": det.get("area_mm2")}
    sig.update(_hsv_stats(colors))
    return sig


PUBLIC_KEYS = ("xy_mm", "yaw_deg", "axis_deg", "long_mm", "short_mm", "width_mm", "open_mm", "area_mm2",
               "graspable", "reason", "area", "center_px", "box_px", "signature", "score")


def _public(det):
    return {k: det.get(k) for k in PUBLIC_KEYS}


# ---------------------------------------------------------------- matching detections to registered items

def similarity(sig_a, sig_b):
    """0..1 appearance similarity of two signatures (size, hue histogram, median colour)."""
    if not sig_a or not sig_b:
        return 0.0
    parts, weights = [], []
    la, sa, lb, sb = sig_a.get("long_mm"), sig_a.get("short_mm"), sig_b.get("long_mm"), sig_b.get("short_mm")
    if la and lb and sa and sb:
        rel = abs(la - lb) / max(la, lb, 1.0) + abs(sa - sb) / max(sa, sb, 4.0)
        parts.append(math.exp(-2.5 * rel))
        weights.append(0.45)
    ha, hb = sig_a.get("hue_hist") or [], sig_b.get("hue_hist") or []
    colourful = min(sig_a.get("sat", 0), sig_b.get("sat", 0))
    if len(ha) == len(hb) == 12 and sum(ha) > 0 and sum(hb) > 0:
        bc = sum(math.sqrt(max(0.0, x) * max(0.0, y)) for x, y in zip(ha, hb))
        w = 0.35 * min(1.0, colourful / 0.25)
        parts.append(bc)
        weights.append(w)
    ra, rb = sig_a.get("rgb"), sig_b.get("rgb")
    if ra and rb:
        d = math.dist(ra, rb)
        parts.append(max(0.0, 1.0 - d / 160.0))
        weights.append(0.2 + 0.35 * (1 - min(1.0, colourful / 0.25)))
    if not weights or sum(weights) == 0:
        return 0.0
    return round(sum(p * w for p, w in zip(parts, weights)) / sum(weights), 4)


def match(detections, items, *, min_confidence=0.55, margin=0.08):
    """Assign detections to registered items by appearance.

    ``items``: ``[{"object_id", "signature"}]``. Returns ``{"matches": [{"object_id", "index", "confidence",
    "ambiguous", "candidates": [[index, score], ...]}], "unmatched": [detection indexes], "missing": [ids]}``.
    A match is ``ambiguous`` when its score is below ``min_confidence`` or another detection scores within
    ``margin`` of it (the caller should then ask or look again instead of guessing).
    """
    sigs = [d.get("signature") if isinstance(d, dict) else None for d in detections]
    table = []
    for item in items:
        scores = [(i, similarity(item.get("signature"), s)) for i, s in enumerate(sigs)]
        scores.sort(key=lambda t: -t[1])
        table.append((item.get("object_id"), scores))
    pairs = sorted(((score, oid, i) for oid, scores in table for i, score in scores), reverse=True)
    used_d, used_i, chosen = set(), set(), {}
    for score, oid, i in pairs:
        if oid in used_i or i in used_d or score <= 0:
            continue
        used_i.add(oid)
        used_d.add(i)
        chosen[oid] = (i, score)
    result = []
    for oid, scores in table:
        if oid not in chosen:
            continue
        i, score = chosen[oid]
        rivals = [s for j, s in scores if j != i]
        ambiguous = score < min_confidence or (bool(rivals) and rivals[0] >= score - margin)
        result.append({"object_id": oid, "index": i, "confidence": score, "ambiguous": ambiguous,
                       "candidates": [[j, s] for j, s in scores[:3]]})
    return {"matches": result, "unmatched": [i for i in range(len(detections)) if i not in used_d],
            "missing": [oid for oid, _ in table if oid not in chosen]}


# ---------------------------------------------------------------- site: views, areas and the operations

def rectangle(cx, cy, half_x, half_y=None, angle_deg=0.0):
    """Rectangle polygon (mm) centred on (cx, cy)."""
    half_y = half_x if half_y is None else half_y
    a = math.radians(angle_deg)
    c, s = math.cos(a), math.sin(a)
    return [[round(cx + dx * c - dy * s, 2), round(cy + dx * s + dy * c, 2)]
            for dx, dy in ((-half_x, -half_y), (half_x, -half_y), (half_x, half_y), (-half_x, half_y))]


DEFAULT_HALF_MM = {"slot": 45.0, "Workbrench": 150.0, "Place": 80.0}


def default_areas(locations, half_mm=None, view="desk"):
    """Areas as rectangles around taught poses: ``{"A1": [x, y, ...] or {"xy_mm": [x, y]}, ...}``."""
    half = dict(DEFAULT_HALF_MM, **(half_mm or {}))
    areas = {}
    for name, pose in (locations or {}).items():
        if pose is None:
            continue
        xy = pose.get("xy_mm") if isinstance(pose, dict) else pose
        kind = "Workbrench" if name == "Workbrench" else "Place" if name.startswith("Place") else "slot"
        size = half[kind]
        hx, hy = (size, size) if isinstance(size, (int, float)) else size
        areas[name] = Area(name, rectangle(float(xy[0]), float(xy[1]), float(hx), float(hy)), view)
    return areas


class Area:
    def __init__(self, name, polygon_mm, view="desk"):
        self.name, self.view = name, view
        self.polygon_mm = [[float(x), float(y)] for x, y in polygon_mm]

    def contains(self, x, y):
        return point_in_polygon(x, y, self.polygon_mm)

    def size_mm2(self):
        p = self.polygon_mm
        return abs(sum(p[i][0] * p[(i + 1) % len(p)][1] - p[(i + 1) % len(p)][0] * p[i][1]
                       for i in range(len(p)))) / 2.0

    def centroid(self):
        n = len(self.polygon_mm)
        return [sum(p[0] for p in self.polygon_mm) / n, sum(p[1] for p in self.polygon_mm) / n]

    def to_dict(self):
        return {"polygon_mm": self.polygon_mm, "view": self.view}


class View:
    """One look pose: its calibration, empty-bench reference, and pixels to ignore (e.g. the fingers)."""

    def __init__(self, name, calibration, reference=None, look_pose=None, ignore_px=None):
        self.name, self.calibration, self.look_pose = name, calibration, look_pose
        self.reference = None if reference is None else as_rgb(reference)
        self.ignore_px = ignore_px or []
        self._cache = {}

    def work_factor(self, width, p):
        return max(1, int(math.ceil(width / max(160.0, p["work_width_px"]))))

    def prepared_reference(self, factor, shape):
        if self.reference is None or self.reference.shape[:2] != shape:
            return None
        if factor not in self._cache:
            self._cache = {factor: downscale(self.reference, factor)}
        return self._cache[factor]


class Site:
    """Everything the arm needs to look: views (look poses) and named areas on the bench."""

    def __init__(self, views, areas=None, params_override=None):
        self.views = {v.name: v for v in views} if isinstance(views, (list, tuple)) else dict(views)
        self.areas = dict(areas or {})
        self.params_override = dict(params_override or {})

    # -- persistence
    @classmethod
    def load(cls, path):
        path = Path(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        views = []
        for name, v in data.get("views", {}).items():
            cal = v["calibration"]
            calibration = (Calibration(cal["matrix"], cal.get("pixels", ()), cal.get("table_mm", ()),
                                       cal.get("image_size"), cal.get("created_at"), cal.get("note", ""))
                           if cal.get("matrix") else Calibration.from_points(cal["pixels"], cal["table_mm"],
                                                                             cal.get("image_size")))
            ref = v.get("reference")
            reference = (path.parent / ref) if ref else None
            views.append(View(name, calibration, reference if reference and reference.is_file() else None,
                              v.get("look_pose"), v.get("ignore_px")))
        areas = {name: Area(name, a["polygon_mm"], a.get("view", "desk")) for name, a in data.get("areas", {}).items()}
        return cls(views, areas, data.get("params"))

    def save(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        views = {}
        for name, v in self.views.items():
            entry = {"calibration": v.calibration.to_dict(), "look_pose": v.look_pose, "ignore_px": v.ignore_px,
                     "reference": None}
            if v.reference is not None:
                ref_name = f"{path.stem}_{name}_reference.png"
                (path.parent / ref_name).write_bytes(encode_png(v.reference))
                entry["reference"] = ref_name
            views[name] = entry
        data = {"version": 1, "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "views": views,
                "areas": {n: a.to_dict() for n, a in self.areas.items()}, "params": self.params_override}
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)

    def params(self):
        p = params()
        p.update({k: float(v) for k, v in self.params_override.items() if k in p})
        return p

    def view_for(self, view_or_area=None):
        if view_or_area in self.areas:
            return self.views[self.areas[view_or_area].view]
        if view_or_area in self.views:
            return self.views[view_or_area]
        if view_or_area is None and len(self.views) == 1:
            return next(iter(self.views.values()))
        raise KeyError(f"unknown view or area {view_or_area!r}")

    def set_reference(self, view, image):
        self.views[view].reference = as_rgb(image)
        self.views[view]._cache = {}

    # -- core analysis
    def _analyze(self, image, view):
        started = time.perf_counter()
        v = self.view_for(view)
        p = self.params()
        rgb = as_rgb(image)
        h, w = rgb.shape[:2]
        f = v.work_factor(w, p)
        small = downscale(rgb, f)
        ref = v.prepared_reference(f, (h, w))
        ignore = None
        for poly in v.ignore_px:
            m = _fill_polygon(small.shape[:2], [[x / f, y / f] for x, y in poly])
            ignore = m if ignore is None else ignore | m
        cal = v.calibration
        cx, cy = w / 2.0, h / 2.0
        px_mm = math.dist(cal.to_table(cx, cy), cal.to_table(cx + f, cy))   # mm per working pixel
        mask, info = foreground(small, ref, ignore, px_mm=px_mm)
        if info.get("problem"):
            raise BadPhoto(info["problem"])
        sh, sw = mask.shape
        cal = v.calibration
        dets, points, edges = [], [], []
        for ys, xs in components(mask):
            if ys.size < 4:
                continue
            idx = np.arange(ys.size)
            if ys.size > 6000:
                idx = idx[:: int(math.ceil(ys.size / 6000))]
            pts_px = np.stack([(xs[idx] + 0.5) * f - 0.5, (ys[idx] + 0.5) * f - 0.5], axis=1)
            det = measure(pts_px, cal, cell_px=f)
            det["area_mm2"] = round(det["area_mm2"] * ys.size / len(idx), 1)
            if det["long_mm"] < p["min_object_mm"] or det["area_mm2"] < p["min_area_mm2"]:
                continue
            colors = small[ys[idx], xs[idx]]
            det["signature"] = signature(det, colors)
            det["_rgb_mean"], det["_rgb_std"] = colors.mean(axis=0), colors.std(axis=0)
            contrast = float(info["dist"][ys, xs].mean())
            det["score"] = round(min(1.0, contrast / (2.5 * info["threshold"])), 3)
            det["center_px"] = [round(v_, 1) for v_ in cal.to_pixel(*det["xy_mm"])]
            det["box_px"] = [int(xs.min() * f), int(ys.min() * f), int((xs.max() + 1) * f), int((ys.max() + 1) * f)]
            det["area"] = self._area_of(det["xy_mm"], v.name)
            edges.append(bool(ys.min() == 0 or xs.min() == 0 or ys.max() == sh - 1 or xs.max() == sw - 1))
            points.append(det["_pts"])
            dets.append(det)
        for i, det in enumerate(dets):
            grasp_check(det, [pts for j, pts in enumerate(points) if j != i], cal, p, edges[i])
        info.pop("dist", None)
        info.update(view=v.name, image_size=[w, h], work_factor=f,
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
        return dets, info

    def _area_of(self, xy, view):
        """Name of the smallest area (of this view) containing the point, or None."""
        best = None
        for a in self.areas.values():
            if a.view == view and a.contains(*xy):
                size = a.size_mm2()
                if best is None or size < best[0]:
                    best = (size, a.name)
        return best[1] if best else None

    def analyze(self, image, view=None):
        """All detections in a photo from ``view`` (a view name, or an area name to use its view)."""
        dets, info = self._analyze(image, view)
        return dict(info, detections=[_public(d) for d in dets])

    def objects_in(self, image, area, analysis=None):
        """Detections assigned to the area (pass ``analysis`` to reuse an ``analyze`` result).

        A detection belongs to the smallest area containing its centre, so an item in a slot that lies
        inside a large workbench area counts for the slot only.
        """
        a = self.areas[area]
        result = analysis if analysis is not None else self.analyze(image, a.view)
        return [d for d in result["detections"] if self._area_of(d["xy_mm"], a.view) == area]

    def area_occupied(self, image, area, analysis=None):
        found = self.objects_in(image, area, analysis)
        return {"area": area, "occupied": bool(found), "count": len(found), "detections": found}

    def free_spot(self, image, area, footprint_mm=(60.0, 30.0), *, grid_mm=2.5, analysis=None):
        """A place inside the area where an object of ``footprint_mm`` (long, short) fits, away from others.

        Returns ``{"ok", "xy_mm", "axis_deg", "yaw_deg", "clearance_mm", "reason"}``; ``reason`` is
        ``"AREA_FULL"`` when nothing fits.
        """
        a = self.areas[area]
        v = self.views[a.view]
        if analysis is None:
            dets, _info = self._analyze(image, a.view)
            obstacles = [d["_pts"] for d in dets]
        else:
            obstacles = [_rect_points(d, grid_mm / 2) for d in analysis["detections"]]
        poly = np.array(a.polygon_mm)
        x0, y0 = poly.min(axis=0)
        x1, y1 = poly.max(axis=0)
        gx = np.arange(x0 + grid_mm / 2, x1, grid_mm)
        gy = np.arange(y0 + grid_mm / 2, y1, grid_mm)
        X, Y = np.meshgrid(gx, gy)
        inside = points_in_polygon(X, Y, poly)
        inside &= np.vectorize(lambda x, y: v.calibration.contains(x, y, 0.0))(X, Y) if v.calibration.hull else True
        occupied = np.zeros(X.shape, bool)
        for pts in obstacles:
            ix = np.clip(((pts[:, 0] - x0) / grid_mm).astype(int), -1, len(gx))
            iy = np.clip(((pts[:, 1] - y0) / grid_mm).astype(int), -1, len(gy))
            ok = (ix >= 0) & (ix < len(gx)) & (iy >= 0) & (iy < len(gy))
            occupied[iy[ok], ix[ok]] = True
        cx, cy = a.centroid()
        long_mm, short_mm = max(footprint_mm), min(footprint_mm)
        clearance = self.params()["clearance_mm"]
        for margin in (2 * clearance, clearance, clearance / 2, 0.0):
            blocked = ~inside | dilate(occupied, int(math.ceil(margin / grid_mm)))
            integral = np.pad(blocked.astype(np.int32).cumsum(0).cumsum(1), ((1, 0), (1, 0)))
            best = None
            for axis_deg, (hx, hy) in ((0.0, (long_mm / 2, short_mm / 2)), (90.0, (short_mm / 2, long_mm / 2))):
                kx, ky = int(math.ceil(hx / grid_mm)), int(math.ceil(hy / grid_mm))
                if 2 * kx + 1 > len(gx) or 2 * ky + 1 > len(gy):
                    continue
                win = (integral[2 * ky + 1:, 2 * kx + 1:] - integral[:-2 * ky - 1, 2 * kx + 1:]
                       - integral[2 * ky + 1:, :-2 * kx - 1] + integral[:-2 * ky - 1, :-2 * kx - 1])
                fy, fx = np.nonzero(win == 0)
                if fy.size == 0:
                    continue
                px, py = gx[fx + kx], gy[fy + ky]
                k = int(np.argmin((px - cx) ** 2 + (py - cy) ** 2))
                d = float((px[k] - cx) ** 2 + (py[k] - cy) ** 2)
                if best is None or d < best[0]:
                    best = (d, float(px[k]), float(py[k]), axis_deg)
            if best is not None:
                _d, bx, by, axis_deg = best
                return {"ok": True, "xy_mm": [round(bx, 1), round(by, 1)], "axis_deg": axis_deg,
                        "yaw_deg": _fold(axis_deg + 90), "clearance_mm": margin, "reason": "ok"}
        return {"ok": False, "xy_mm": None, "axis_deg": None, "yaw_deg": None, "clearance_mm": 0.0,
                "reason": "AREA_FULL"}

    def compare(self, before, after, area=None, tol_mm=15.0, view=None):
        """Which objects left / arrived between two photos (whole view, or one area)."""
        def dets(img):
            if area is not None:
                return self.objects_in(img, area)
            return self.analyze(img, view)["detections"]
        b, a = dets(before), dets(after)
        stayed, left, used = [], [], set()
        for d in b:
            best, best_dist = None, None
            for j, e in enumerate(a):
                if j in used:
                    continue
                dist = math.dist(d["xy_mm"], e["xy_mm"])
                ratio = e["long_mm"] / max(d["long_mm"], 1e-3)
                if dist <= max(tol_mm, 0.5 * d["short_mm"]) and 0.6 <= ratio <= 1.6 and (
                        best_dist is None or dist < best_dist):
                    best, best_dist = j, dist
            if best is None:
                left.append(d)
            else:
                used.add(best)
                stayed.append(a[best])
        arrived = [e for j, e in enumerate(a) if j not in used]
        return {"left": left, "arrived": arrived, "stayed": stayed, "changed": bool(left or arrived)}

    def check_point(self, image, view, expected_xy_mm, tolerance_mm=5.0):
        """Calibration sanity check: one object placed on a known point; report the centre error."""
        result = self.analyze(image, view)
        if not result["detections"]:
            return {"ok": False, "error_mm": None, "reason": "no object found", "detections": []}
        best = min(result["detections"], key=lambda d: math.dist(d["xy_mm"], expected_xy_mm))
        err = math.dist(best["xy_mm"], expected_xy_mm)
        return {"ok": err <= tolerance_mm, "error_mm": round(err, 1), "found_mm": best["xy_mm"],
                "reason": "ok" if err <= tolerance_mm else f"centre off by {err:.1f} mm", "detection": best}


def _rect_points(det, step):
    """Points filling a detection's rectangle (mm), for occupancy when only the summary is known."""
    a = math.radians(det["axis_deg"])
    u, v = np.array([math.cos(a), math.sin(a)]), np.array([-math.sin(a), math.cos(a)])
    la = np.arange(-det["long_mm"] / 2, det["long_mm"] / 2 + step, step)
    lb = np.arange(-det["short_mm"] / 2, det["short_mm"] / 2 + step, step)
    A, B = np.meshgrid(la, lb)
    return np.array(det["xy_mm"]) + A.reshape(-1, 1) * u + B.reshape(-1, 1) * v


def site_from_tm5_config(cfg, base_dir=None):
    """Build a Site from a validated ``tm5_config`` dict.

    Current schema: ``perception.looks = {name: {pose, calibration, reference_image}}`` (one view per look;
    ``pose`` "photo"/"home" resolves to ``cfg["photo_pose"]``/``cfg["home"]``) and ``areas = {loc: {polygon,
    look}}``. The older single ``perception.calibration`` / ``reference_image`` form is read as one view
    named ``"look"``. Looks whose calibration file does not exist yet are skipped (setup not done).
    Grasp limits come from ``perception.grasp`` (max/min width, neighbour clearance) and ``min_area_mm2``.
    """
    per = cfg.get("perception") or {}
    base = Path(base_dir or Path(cfg.get("_path", ".")).parent)

    def resolve(name):
        if not name:
            return None
        path = Path(name).expanduser()
        return path if path.is_absolute() else base / path

    looks = per.get("looks") or {"look": {"calibration": per.get("calibration"),
                                          "reference_image": per.get("reference_image"),
                                          "pose": per.get("look_pose")}}
    views = []
    for name, look in looks.items():
        cal_path = resolve(look.get("calibration"))
        if cal_path is None or not cal_path.is_file():
            continue
        ref_path = resolve(look.get("reference_image"))
        pose = look.get("pose")
        if isinstance(pose, str):
            pose = {"photo": cfg.get("photo_pose"), "home": cfg.get("home")}.get(pose)
        views.append(View(name, Calibration.load(cal_path), ref_path if ref_path is not None and ref_path.is_file()
                          else None, pose if isinstance(pose, list) else None))
    if not views:
        raise FileNotFoundError("no perception look has a calibration file yet (run the vision setup first)")
    names = {v.name for v in views}
    default = per.get("default_look") if per.get("default_look") in names else views[0].name
    areas = {}
    for loc, a in (cfg.get("areas") or {}).items():
        if not isinstance(a, dict) or not a.get("polygon"):
            continue
        view = a.get("look") or default
        areas[loc] = Area(loc, a["polygon"], view if view in names else default)
    g = per.get("grasp") or {}
    override = {"gripper_max_mm": g.get("max_width_mm"), "gripper_min_mm": g.get("min_width_mm"),
                "clearance_mm": g.get("neighbour_clearance_mm"), "min_area_mm2": per.get("min_area_mm2")}
    return Site(views, areas, {k: v for k, v in override.items() if v is not None})


def signature_from_box(image, box_2d=None, *, box_px=None, calibration=None):
    """Appearance signature of the object inside a box (e.g. a Gemini detection at registration time).

    Segments against the colour around the box (no reference needed). Sizes need ``calibration``.
    Prefer the signature ``Site.analyze`` gives (reference-based, shadows removed): this fallback can pick
    up bench markings or a shadow inside the box.
    """
    rgb = as_rgb(image)
    h, w = rgb.shape[:2]
    if box_px is None:
        y0, x0, y1, x1 = box_2d
        box_px = [x0 * w / 1000.0, y0 * h / 1000.0, x1 * w / 1000.0, y1 * h / 1000.0]
    bx0, by0, bx1, by1 = [float(v) for v in box_px]
    pad = 0.1 * max(bx1 - bx0, by1 - by0) + 3
    cx0, cy0 = int(max(0, bx0 - pad)), int(max(0, by0 - pad))
    cx1, cy1 = int(min(w, bx1 + pad)), int(min(h, by1 + pad))
    crop = rgb[cy0:cy1, cx0:cx1].astype(np.float32)
    if crop.shape[0] < 4 or crop.shape[1] < 4:
        return None
    band = np.concatenate([crop[:2].reshape(-1, 3), crop[-2:].reshape(-1, 3),
                           crop[:, :2].reshape(-1, 3), crop[:, -2:].reshape(-1, 3)])
    table = np.median(band, axis=0)
    dist = np.sqrt(((crop - table) ** 2).sum(axis=2))
    mask = dist > max(30.0, _triangle_threshold(dist.reshape(-1)))
    inside = np.zeros_like(mask)
    inside[int(max(0, by0 - cy0)):int(by1 - cy0) + 1, int(max(0, bx0 - cx0)):int(bx1 - cx0) + 1] = True
    mask &= inside                                     # the padding is only there to learn the table colour
    comps = components(mask)
    if not comps:
        return None
    ys, xs = max(comps, key=lambda c: c[0].size)
    det = {"long_mm": None, "short_mm": None, "area_mm2": None}
    if calibration is not None:
        pts = np.stack([xs + cx0, ys + cy0], axis=1).astype(float)
        m = measure(pts[:: max(1, len(pts) // 6000)], calibration)
        det = {k: m[k] for k in ("long_mm", "short_mm", "area_mm2")}
    return signature(det, crop[ys, xs])
