"""Synthetic top-down photos of the workbench for the fake arm stack and the perception tests (numpy only).

``render(site_or_camera, items, perturb)`` paints a dark bench with slot tape seen from the look pose: items
are placed by their pose in robot-base millimetres, so whatever the fake arm believes about the world can
be photographed and fed back through ``perception`` exactly like a real frame. Perturbations inject the
failures a real camera shows: exposure change, glare, the gripper fingers in frame, camera jitter
(look-pose repeatability), sensor noise, and foreign objects.

    from project_a_arm_node import perception_sim as sim
    site = sim.default_site()                       # view "desk" + areas A1..B4, Workbrench, Place_L/R
    rgb, truth = sim.render(site, [{"object_id": "P01", "kind": "pen", "xy_mm": [520, 230], "yaw_deg": 0}])
"""
import math

import numpy as np

from project_a_arm_node import perception as pc

# Fake bench layout in robot-base mm (layout of docs/WORKBENCH_LOCATION_SPEC.md; real values come from teaching).
SIM_LOCATIONS = {
    "A1": [520, 230], "A2": [520, 130], "A3": [420, 230], "A4": [420, 130],
    "B1": [520, -130], "B2": [520, -230], "B3": [420, -130], "B4": [420, -230],
    "Workbrench": [320, 0], "Place_L": [300, 300], "Place_R": [300, -300],
}
# kind -> (long mm, short mm, base colour)
KINDS = {
    "pen": (140, 10, (30, 60, 170)), "eraser": (45, 20, (240, 240, 235)), "tape": (85, 32, (220, 230, 242)),
    "lead": (62, 15, (110, 115, 125)), "scissors": (150, 55, (205, 40, 40)), "key": (60, 24, (205, 170, 75)),
    "coin": (26, 26, (190, 190, 185)), "notes": (76, 76, (250, 230, 90)), "usb": (55, 19, (25, 25, 28)),
    "taperoll": (55, 55, (220, 170, 90)), "stapler": (135, 36, (60, 62, 70)), "phone": (150, 72, (20, 20, 24)),
    "battery": (50, 14, (40, 150, 70)), "marker": (130, 16, (15, 15, 18)), "box": (70, 70, (190, 150, 105)),
}
ITEM_KINDS = {"P01": "pen", "E01": "eraser", "CT01": "tape", "LEAD01": "lead"}


class SimCamera:
    """A fixed look pose: image size and the pixel <-> bench-mm homography (slight perspective)."""

    def __init__(self, size=(1280, 960), centre_mm=(410, 0), mm_per_px=0.62, tilt=0.06, rotation_deg=90.0):
        w, h = size
        self.size = (int(w), int(h))
        cx, cy = centre_mm
        a = math.radians(rotation_deg)
        corners_px = [(0, 0), (w, 0), (w, h), (0, h)]
        corners_mm = []
        for i, (px, py) in enumerate(corners_px):
            dx, dy = (px - w / 2) * mm_per_px, (py - h / 2) * mm_per_px
            k = 1 + tilt * (1 if py < h / 2 else -1)         # the far edge looks smaller (keystone)
            dx *= k
            corners_mm.append((cx + dx * math.cos(a) - dy * math.sin(a), cy + dx * math.sin(a) + dy * math.cos(a)))
        self.px_to_mm = pc.homography(corners_px, corners_mm)
        self.mm_to_px = pc._inverse3(self.px_to_mm)

    def calibration(self):
        w, h = self.size
        marks = [(0.1 * w, 0.1 * h), (0.9 * w, 0.1 * h), (0.9 * w, 0.9 * h), (0.1 * w, 0.9 * h), (0.5 * w, 0.5 * h)]
        return pc.Calibration.from_points(marks, [pc._apply(self.px_to_mm, x, y) for x, y in marks], [w, h],
                                          note="perception_sim camera")


# Workbrench is a 100 x 300 mm strip between the slot columns and the place areas, so no two areas overlap.
SIM_HALF_MM = {"slot": 45.0, "Workbrench": (50.0, 150.0), "Place": 80.0}


def default_site(camera=None, *, reference=True, half_mm=None):
    camera = camera or SimCamera()
    half_mm = dict(SIM_HALF_MM, **(half_mm or {}))
    site = pc.Site([pc.View("desk", camera.calibration(), look_pose=[410, 0, 450, 180, 0, 90])],
                   pc.default_areas(SIM_LOCATIONS, half_mm, view="desk"))
    site.camera = camera
    if reference:
        site.set_reference("desk", render(site, [], seed=999)[0])
    return site


def _bench_coords(camera, x0, y0, x1, y1):
    ys, xs = np.mgrid[y0:y1, x0:x1].astype(np.float64)
    return pc.apply_np(camera.px_to_mm, xs + 0.5, ys + 0.5)


def _blur(img, r):
    out = img.astype(np.float32)
    if r <= 0:
        return out
    for axis in (0, 1):
        pad = [(0, 0)] * out.ndim
        pad[axis] = (r, r)
        c = np.cumsum(np.pad(out, pad, mode="edge"), axis=axis)
        c = np.concatenate([np.zeros_like(np.take(c, [0], axis=axis)), c], axis=axis)
        n = out.shape[axis]
        out = (np.take(c, range(2 * r + 1, 2 * r + 1 + n), axis=axis) - np.take(c, range(n), axis=axis)) / (2 * r + 1)
    return out


def _layers(kind, u, v, L, W):
    """(mask, rgb or None for 'shadow only', shaded) layers of one object in its own mm coordinates."""
    def rrect(hl, hw, rad, du=0.0, dv=0.0):
        qx, qy = np.abs(u - du) - (hl - rad), np.abs(v - dv) - (hw - rad)
        return np.hypot(np.maximum(qx, 0), np.maximum(qy, 0)) + np.minimum(np.maximum(qx, qy), 0) - rad <= 0
    col = KINDS.get(kind, (128, 128, 128))[2]
    if kind in ("pen", "marker"):
        body = rrect(L, W, W)
        cap = (20, 30, 80) if kind == "pen" else (40, 40, 44)
        return [(body, col, True), (body & (u > L * 0.55), cap, True), (body & (u < -L * 0.85), (200, 200, 205), True)]
    if kind == "eraser":
        body = rrect(L, W, 2)
        return [(body, col, True), (body & (np.abs(u) < L * 0.45), (40, 90, 200), True)]
    if kind == "tape":
        wheel = L - W                                      # body and wheel together span exactly -L..L
        body = rrect(L - W / 2, W * 0.85, W * 0.6, du=W / 2) | (np.hypot(u + wheel, v) < W)
        return [(body, col, True), (np.hypot(u + wheel, v) < W * 0.65, (120, 170, 230), True)]
    if kind == "lead":
        body = rrect(L, W, 1.5)
        return [(body, col, True), (body & (u > L * 0.65), (240, 120, 30), True)]
    if kind == "scissors":
        # spans exactly -L..L along the axis so the truth length is the painted length
        rc = L - W * 0.49
        blades = rrect(L * 0.55, 4, 3, du=L * 0.45, dv=3) | rrect(L * 0.55, 4, 3, du=L * 0.45, dv=-3)
        handle = rrect((L * 0.1 + rc) / 2, 3, 2, du=(L * -0.1 - rc) / 2 + L * 0.0)
        rings = (np.abs(np.hypot(u + rc, v - W * 0.48) - W * 0.36) < W * 0.13) | \
                (np.abs(np.hypot(u + rc, v + W * 0.48) - W * 0.36) < W * 0.13)
        blades = blades | handle
        return [(blades, (195, 198, 205), True), (rings, col, True)]
    if kind == "key":
        head = np.hypot(u + L * 0.6, v) < W
        return [(head | rrect(L * 0.75, W * 0.3, 2, du=L * 0.25), col, True)]
    if kind in ("coin", "taperoll"):
        r = np.hypot(u, v)
        ring = (r < L) if kind == "coin" else ((r < L) & (r > L * 0.6))
        return [(ring, col, True)]
    if kind == "notes":
        return [(rrect(L, W, 2), col, False)]
    if kind == "usb":
        return [(rrect(L - 6, W, 4, du=-6), col, True), (rrect(6, W * 0.65, 1, du=L - 6), (200, 200, 205), True)]
    if kind == "stapler":
        body = rrect(L, W, W * 0.8)
        return [(body, col, True), (body & (np.abs(v) < W * 0.35) & (u > -L * 0.7), (200, 200, 210), True)]
    if kind == "phone":
        return [(rrect(L, W, 12), col, True), (rrect(L - 6, W - 5, 8), (30, 50, 90), True)]
    if kind == "battery":
        body = rrect(L, W, W * 0.9)
        return [(body, col, True), (body & (u > L * 0.85), (205, 205, 210), True)]
    return [(rrect(L, W, 3), col, True)]


def _paint(img, camera, kind, xy, axis_deg, size=None, light=(6.0, 6.0)):
    long_mm, short_mm, _ = KINDS.get(kind, (60, 30, (128, 128, 128)))
    if size:
        long_mm, short_mm = size
    L, W = long_mm / 2, short_mm / 2
    reach = L + 15
    corners = [pc._apply(camera.mm_to_px, xy[0] + dx, xy[1] + dy) for dx in (-reach, reach) for dy in (-reach, reach)]
    h, w = img.shape[:2]
    x0 = max(0, int(min(c[0] for c in corners)) - 2)
    x1 = min(w, int(max(c[0] for c in corners)) + 3)
    y0 = max(0, int(min(c[1] for c in corners)) - 2)
    y1 = min(h, int(max(c[1] for c in corners)) + 3)
    if x1 <= x0 or y1 <= y0:
        return
    bx, by = _bench_coords(camera, x0, y0, x1, y1)
    a = math.radians(axis_deg)
    ux, uy = math.cos(a), math.sin(a)

    def local(dx, dy):
        px, py = bx - xy[0] - dx, by - xy[1] - dy
        return px * ux + py * uy, -px * uy + py * ux
    region = img[y0:y1, x0:x1]
    su, sv = local(*light)
    shadow = np.zeros(bx.shape, np.float32)
    for mask, _c, _s in _layers(kind, su, sv, L, W):
        shadow = np.maximum(shadow, mask.astype(np.float32))
    region *= (1 - 0.5 * _blur(shadow, 3))[..., None]
    u, v = local(0.0, 0.0)
    for mask, color, shaded in _layers(kind, u, v, L, W):
        if color is None or not mask.any():
            continue
        c = np.array(color, np.float32)
        if shaded:
            k = 0.9 + 0.2 * np.cos(np.clip(v / max(W, 1.0), -1.5, 1.5) * 1.2)
            region[mask] = c * k[mask][:, None]
        else:
            region[mask] = c


def _bench(camera, rng, tone=(34, 34, 38), tape=True):
    w, h = camera.size
    bx, by = _bench_coords(camera, 0, 0, w, h)
    grain = np.sin(bx * 0.05 + 2 * np.sin(by * 0.01)) * 2.0
    img = np.empty((h, w, 3), np.float32)
    img[:] = np.array(tone, np.float32)
    img += grain[..., None] + rng.normal(0, 1.5, (h, w, 1))
    if tape:   # slot outlines (white tape) around the storage slots, as on a real bench
        for name, (x, y) in SIM_LOCATIONS.items():
            if name[0] not in "AB":
                continue
            edge = (np.abs(np.maximum(np.abs(bx - x), np.abs(by - y)) - 48) < 1.5)
            img[edge] = (150, 150, 145)
    return img


def _gripper(img, rng):
    h, w = img.shape[:2]
    cx = w * rng.uniform(0.35, 0.65)
    ys, xs = np.mgrid[0:h, 0:w]
    length = h * rng.uniform(0.08, 0.14)
    fingers = ((np.abs(xs - cx + 70) < 22) | (np.abs(xs - cx - 70) < 22)) & (ys < length)
    palm = (np.abs(xs - cx) < 110) & (ys < length * 0.35)
    img[fingers | palm] = (150, 152, 158)
    img[palm] = (110, 112, 118)


def render(site_or_camera, items, perturb=None, seed=0):
    """Photograph a fake world. Returns ``(rgb uint8, truth)``.

    ``items``: ``[{"object_id", "kind", "xy_mm": [x, y], "yaw_deg" or "axis_deg", "size_mm": [long, short]}]``
    (``kind`` defaults from the object id; ``yaw_deg`` is the finger-closing direction as in perception).
    ``perturb``: ``{"exposure": 1.0, "gradient": 0.0, "glare": [x_mm, y_mm, radius_mm, strength],
    "gripper": False, "jitter_px": 0.0, "noise": 2.0, "blur": 1, "foreign": [items], "tape": True}``
    (``tape``: False paints a bare bench without the slot outlines).
    """
    camera = getattr(site_or_camera, "camera", site_or_camera)
    if not isinstance(camera, SimCamera):
        raise TypeError("render needs a SimCamera or a site built by default_site()")
    p = dict(perturb or {})
    rng = np.random.default_rng(seed)
    img = _bench(camera, np.random.default_rng(12345), tape=p.get("tape", True))   # the bench never changes
    truth = []
    for item in list(items) + list(p.get("foreign") or []):
        kind = item.get("kind") or ITEM_KINDS.get(item.get("object_id"), "box")
        if "axis_deg" in item:
            axis = float(item["axis_deg"])
        else:
            axis = float(item.get("yaw_deg", 90.0)) - 90.0
        _paint(img, camera, kind, item["xy_mm"], axis, item.get("size_mm"))
        long_mm, short_mm, _ = KINDS.get(kind, (60, 30, None))
        if item.get("size_mm"):
            long_mm, short_mm = item["size_mm"]
        truth.append({"object_id": item.get("object_id"), "kind": kind, "xy_mm": list(item["xy_mm"]),
                      "axis_deg": pc._norm_angle(axis), "yaw_deg": pc._norm_angle(axis + 90),
                      "long_mm": long_mm, "short_mm": short_mm, "foreign": item in (p.get("foreign") or []),
                      "center_px": [round(v, 1) for v in pc._apply(camera.mm_to_px, *item["xy_mm"])]})
    h, w = img.shape[:2]
    if p.get("glare"):
        gx, gy, gr, gs = p["glare"]
        bx, by = _bench_coords(camera, 0, 0, w, h)
        img += (gs * np.exp(-((bx - gx) ** 2 + (by - gy) ** 2) / (2 * gr * gr)))[..., None]
    if p.get("gripper"):
        _gripper(img, rng)
    gain = float(p.get("exposure", 1.0))
    grad = float(p.get("gradient", 0.0))
    img *= (gain * (1 + grad * np.linspace(-1, 1, w)))[None, :, None]
    jitter = float(p.get("jitter_px", 0.0))
    if jitter:
        dx, dy = rng.uniform(-jitter, jitter, 2)
        ix, iy = int(round(dx)), int(round(dy))
        img = np.roll(np.roll(img, iy, axis=0), ix, axis=1)
    img = _blur(img, int(p.get("blur", 1)))
    img += rng.normal(0, float(p.get("noise", 2.0)), img.shape)
    return np.clip(img, 0, 255).astype(np.uint8), truth
