#!/usr/bin/env python3
"""Try the desk vision on real images, build a synthetic evaluation set, or make a desk calibration.

Detect (real Gemini API, responses cached so re-runs cost nothing):
    python3 scripts/vision_probe.py vision_samples/              # every image in a folder
    python3 scripts/vision_probe.py photo.jpg --models gemini-3-flash-preview,gemini-3.1-flash-lite
    python3 scripts/vision_probe.py photo.jpg --calibration desk_cal.json   # also print grasp plans
  Prints one row per (image, model), writes ``<image>.<model>.overlay.svg`` next to each image and, when
  ``<image>.truth.json`` exists, scores the result (recall, name/match accuracy, centre/angle error).

Synthetic evaluation set (needs numpy):
    python3 scripts/vision_probe.py --synth /tmp/vision_eval --count 8

Calibration of the fixed photo pose (4+ desk points with known robot-base mm coordinates):
    python3 scripts/vision_probe.py --calibrate photo.png --out desk_cal.json \
        --points "112,95=300,200; 845,101=600,200; 860,640=600,-100; 98,630=300,-100"
  Without ``--points`` it asks for one ``px py X_mm Y_mm`` line per point; ``--pick`` writes
  ``photo.png.pick.html``: open it in a browser and click the points to read their pixel coordinates.
"""
import argparse
import hashlib
import html
import json
import math
import os
import random
import struct
import sys
import time
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "project_a_llm"))

from project_a_llm import vision  # noqa: E402
from project_a_llm.vision import Calibration, grasp_plan  # noqa: E402

DEFAULT_KNOWN = [{"object_id": "P01", "name": "筆", "owner": "U_A", "location": "A1"},
                 {"object_id": "E01", "name": "橡皮擦", "owner": "U_A", "location": "A4"},
                 {"object_id": "CT01", "name": "立可帶", "owner": "U_B", "location": "B1"},
                 {"object_id": "LEAD01", "name": "筆芯盒", "owner": "U_B", "location": "B2"}]
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}
CACHE_DIR = Path(os.getenv("PROJECT_A_VISION_CACHE", Path.home() / ".cache" / "project_a_vision"))


# ---------------------------------------------------------------- cached model calls

def install_cache(enabled=True):
    original = vision._call_model

    def cached(model, image, mime, prompt, timeout, keys):
        key = hashlib.sha256(model.encode() + b"\0" + prompt.encode() + b"\0" + bytes(image)).hexdigest()[:32]
        path = CACHE_DIR / f"{key}.json"
        if enabled and path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            cached.hits += 1
            cached.last_seconds = data["seconds"]
            return data["entries"]
        started = time.monotonic()
        entries = original(model, image, mime, prompt, timeout, keys)
        cached.last_seconds = time.monotonic() - started
        if enabled:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"model": model, "seconds": cached.last_seconds, "entries": entries},
                                       ensure_ascii=False), encoding="utf-8")
        return entries
    cached.hits, cached.last_seconds = 0, 0.0
    vision._call_model = cached
    return cached


# ---------------------------------------------------------------- overlay

COLORS = ["#ff3b30", "#34c759", "#007aff", "#ff9500", "#af52de", "#00c7be", "#ffcc00", "#ff2d55"]


def write_overlay(image_path, result, out_path, truth=None, calibration=None):
    w, h = result["image_size"]
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
             f'width="{w}" height="{h}" viewBox="0 0 {w} {h}">',
             f'<image href="{html.escape(os.path.relpath(image_path, Path(out_path).parent).replace(os.sep, "/"))}" '
             f'x="0" y="0" width="{w}" height="{h}"/>']
    for item in (truth or {}).get("objects", []):
        x, y = item["center_px"]
        parts.append(f'<circle cx="{x}" cy="{y}" r="5" fill="none" stroke="white" stroke-width="2" '
                     f'stroke-dasharray="3,2"/>')
    font = max(14, int(w / 55))
    for i, obj in enumerate(result["objects"]):
        color = COLORS[i % len(COLORS)]
        x0, y0, x1, y1 = vision.box_px(obj["box_2d"], w, h)
        cx, cy = obj["center_px"]
        parts.append(f'<rect x="{x0:.1f}" y="{y0:.1f}" width="{x1 - x0:.1f}" height="{y1 - y0:.1f}" fill="none" '
                     f'stroke="{color}" stroke-width="3"/>')
        if obj["angle_deg"] is not None:
            a = math.radians(obj["angle_deg"])
            half = obj["size_px"][0] / 2
            dx, dy = math.cos(a) * half, -math.sin(a) * half
            parts.append(f'<line x1="{cx - dx:.1f}" y1="{cy - dy:.1f}" x2="{cx + dx:.1f}" y2="{cy + dy:.1f}" '
                         f'stroke="{color}" stroke-width="2"/>')
        parts.append(f'<circle cx="{cx}" cy="{cy}" r="4" fill="{color}"/>')
        label = f'{obj["name"]} {obj["color"]}' + (f' = {obj["match"]}' if obj["match"] else " (新)")
        if calibration is not None:
            plan = grasp_plan(obj, calibration)
            label += f' | {plan["xy_mm"][0]:.0f},{plan["xy_mm"][1]:.0f}mm' + ("" if plan["graspable"] else " ✗")
        ty = y0 - 6 if y0 > font + 8 else y1 + font + 4
        parts.append(f'<text x="{x0:.1f}" y="{ty:.1f}" font-size="{font}" font-family="sans-serif" '
                     f'fill="{color}" stroke="black" stroke-width="3" paint-order="stroke">{html.escape(label)}</text>')
    parts.append(f'<text x="8" y="{h - 10}" font-size="{font}" fill="white" stroke="black" stroke-width="3" '
                 f'paint-order="stroke" font-family="sans-serif">{html.escape(result["model"])} '
                 f'{result["elapsed_ms"]} ms, {len(result["objects"])} objects</text></svg>')
    Path(out_path).write_text("\n".join(parts), encoding="utf-8")


# ---------------------------------------------------------------- scoring against truth

SYNONYMS = {
    "剪刀": ["剪刀"], "鑰匙": ["鑰匙", "钥匙"], "硬幣": ["硬幣", "錢幣", "銅板", "幣"],
    "便利貼": ["便利貼", "便條", "貼紙", "便籤"], "隨身碟": ["隨身碟", "USB", "隨身"], "膠帶": ["膠帶", "膠台"],
    "釘書機": ["釘書", "訂書"], "手機": ["手機"], "電池": ["電池"], "筆": ["筆"], "橡皮擦": ["橡皮"],
    "立可帶": ["立可帶", "修正帶"], "筆芯盒": ["筆芯", "鉛筆芯"],
}


def score(result, truth):
    """Greedy centre matching of predictions to truth; returns per-image counts and errors."""
    preds = list(result["objects"])
    stats = dict(truth=len(truth["objects"]), found=0, name_ok=0, match_ok=0, extra=0, centre=[], angle=[])
    for item in truth["objects"]:
        tx, ty = item["center_px"]
        radius = max(25.0, 0.5 * item["size_px"][0])
        best = min(preds, key=lambda p: math.dist(p["center_px"], (tx, ty)), default=None)
        if best is None or math.dist(best["center_px"], (tx, ty)) > radius:
            continue
        preds.remove(best)
        stats["found"] += 1
        stats["centre"].append(math.dist(best["center_px"], (tx, ty)))
        stats["match_ok"] += int(best["match"] == item.get("match"))
        stats["name_ok"] += int(any(s.lower() in (best["name"] + best["name_en"]).lower()
                                    for s in SYNONYMS.get(item["name"], [item["name"]])))
        if item["size_px"][0] > 1.6 * item["size_px"][1] and best["angle_deg"] is not None:
            diff = abs(vision._norm_angle(best["angle_deg"] - item["angle_deg"]))
            stats["angle"].append(min(diff, 180 - diff))
    stats["extra"] = len(preds)
    return stats


# ---------------------------------------------------------------- synthetic desk photos

def png_encode(rgb):
    h, w = rgb.shape[:2]
    raw = b"".join(b"\x00" + rgb[y].tobytes() for y in range(h))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


# (name, known id, length mm, width mm, painter)
SHAPES = [
    ("筆", "P01", 140, 11, "pen"), ("橡皮擦", "E01", 45, 22, "eraser"), ("立可帶", "CT01", 85, 32, "tape"),
    ("筆芯盒", "LEAD01", 62, 15, "lead"), ("剪刀", None, 150, 60, "scissors"), ("鑰匙", None, 60, 24, "key"),
    ("硬幣", None, 27, 27, "coin"), ("便利貼", None, 76, 76, "notes"), ("隨身碟", None, 55, 19, "usb"),
    ("膠帶", None, 55, 55, "taperoll"), ("釘書機", None, 135, 36, "stapler"), ("手機", None, 150, 72, "phone"),
    ("電池", None, 50, 14, "battery"),
]


def synth(out_dir, count=8, seed=7):
    np = vision.np
    if np is None:
        raise SystemExit("--synth needs numpy")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    nrng = np.random.default_rng(seed)
    ppm = 2.0                       # canvas pixels per mm
    desk_w, desk_h = 520, 390       # mm visible on the desk canvas
    cw, ch = int(desk_w * ppm), int(desk_h * ppm)
    iw, ih = 960, 720
    for index in range(count):
        tones = [(196, 160, 118), (214, 188, 150), (170, 128, 90), (205, 205, 200), (120, 124, 130)][index % 5]
        canvas = wood(np, nrng, cw, ch, tones)
        picks = [s for s in SHAPES[:4] if rng.random() < 0.8] + rng.sample(SHAPES[4:], rng.randint(2, 4))
        placed, truth_objects = [], []
        for name, known_id, length, width, painter in picks:
            for _ in range(200):
                radius = length / 2 + 6
                cx, cy = rng.uniform(radius, desk_w - radius), rng.uniform(radius, desk_h - radius)
                if all(math.dist((cx, cy), (px, py)) > radius + pr for px, py, pr in placed):
                    break
            else:
                continue
            placed.append((cx, cy, radius))
            angle = rng.uniform(-90, 90)
            paint(np, canvas, painter, cx * ppm, cy * ppm, length * ppm, width * ppm, angle, nrng)
            truth_objects.append(dict(name=name, match=known_id, desk_mm=[cx, cy], angle_desk=angle,
                                      length_mm=length, width_mm=width))
        # camera: perspective + rotation (desk canvas -> image)
        tilt = rng.uniform(-0.08, 0.08)
        corners = [(0, 0), (cw, 0), (cw, ch), (0, ch)]
        m = 60
        dst = [(m + iw * tilt, m), (iw - m + iw * tilt * 0.3, m + ih * 0.05 * rng.uniform(-1, 1)),
               (iw - m * 0.3, ih - m * 0.4), (m * 0.4, ih - m * 0.2)]
        rot = math.radians(rng.uniform(-6, 6))
        dst = [((x - iw / 2) * math.cos(rot) - (y - ih / 2) * math.sin(rot) + iw / 2,
                (x - iw / 2) * math.sin(rot) + (y - ih / 2) * math.cos(rot) + ih / 2) for x, y in dst]
        canvas_to_image = vision.homography(corners, dst)
        image = warp(np, canvas, vision._inverse3(canvas_to_image), iw, ih, background=(60, 60, 64))
        intrude_gripper(np, image, rng)
        light = np.linspace(0.85, 1.08, iw)[None, :, None] * np.linspace(1.05, 0.9, ih)[:, None, None]
        image = np.clip(image * light + nrng.normal(0, 3.0, image.shape), 0, 255)
        image = blur(np, image, 1).astype(np.uint8)
        for item in truth_objects:
            x, y = item["desk_mm"]
            a = math.radians(item["angle_desk"])
            ux, uy = math.cos(a), -math.sin(a)
            c = vision._apply(canvas_to_image, x * ppm, y * ppm)
            e1 = vision._apply(canvas_to_image, (x + ux * item["length_mm"] / 2) * ppm,
                               (y + uy * item["length_mm"] / 2) * ppm)
            e2 = vision._apply(canvas_to_image, (x - ux * item["length_mm"] / 2) * ppm,
                               (y - uy * item["length_mm"] / 2) * ppm)
            s1 = vision._apply(canvas_to_image, (x - uy * item["width_mm"] / 2) * ppm,
                               (y + ux * item["width_mm"] / 2) * ppm)
            s2 = vision._apply(canvas_to_image, (x + uy * item["width_mm"] / 2) * ppm,
                               (y - ux * item["width_mm"] / 2) * ppm)
            item["center_px"] = [round(c[0], 1), round(c[1], 1)]
            item["angle_deg"] = vision._norm_angle(math.degrees(math.atan2(-(e2[1] - e1[1]), e2[0] - e1[0])))
            item["size_px"] = [round(math.dist(e1, e2), 1), round(math.dist(s1, s2), 1)]
            # robot base frame for the truth: X = 250 + desk y, Y = 260 - desk x  (desk seen from the robot)
            item["robot_mm"] = [round(250 + y, 1), round(260 - x, 1)]
        markers_mm = [(20, 20), (500, 20), (500, 370), (20, 370)]
        truth = {"image_size": [iw, ih], "objects": truth_objects,
                 "calibration_points": {"pixels": [list(vision._apply(canvas_to_image, x * ppm, y * ppm))
                                                   for x, y in markers_mm],
                                        "table_mm": [[250 + y, 260 - x] for x, y in markers_mm]}}
        name = f"synth_{index + 1:02d}.png"
        (out / name).write_bytes(png_encode(image))
        (out / (name + ".truth.json")).write_text(json.dumps(truth, ensure_ascii=False, indent=1), encoding="utf-8")
        print("wrote", out / name, len(truth_objects), "objects")


def wood(np, nrng, w, h, tone):
    y = np.arange(h)[:, None]
    x = np.arange(w)[None, :]
    low = blur(np, nrng.normal(0, 1, (h // 16 + 2, w // 16 + 2, 1)), 1)
    low = np.kron(low[:, :, 0], np.ones((16, 16)))[:h, :w][:, :, None]
    grain = np.sin(y * 0.08 + 3 * np.sin(x * 0.004) + low[:, :, 0] * 2.0)[:, :, None]
    base = np.array(tone, float)[None, None, :]
    img = base * (1 + 0.05 * grain + 0.04 * low) + nrng.normal(0, 4, (h, w, 3))
    return np.clip(img, 0, 255)


def blur(np, img, r):
    out = img.astype(float)
    for axis in (0, 1):
        pad = [(0, 0)] * out.ndim
        pad[axis] = (r, r)
        p = np.pad(out, pad, mode="edge")
        c = np.cumsum(p, axis=axis)
        c = np.concatenate([np.zeros_like(np.take(c, [0], axis=axis)), c], axis=axis)
        n = out.shape[axis]
        upper = np.take(c, range(2 * r + 1, 2 * r + 1 + n), axis=axis)
        out = (upper - np.take(c, range(0, n), axis=axis)) / (2 * r + 1)
    return out


def warp(np, src, inverse, w, h, background):
    ys, xs = np.mgrid[0:h, 0:w].astype(float)
    den = inverse[2][0] * xs + inverse[2][1] * ys + inverse[2][2]
    sx = (inverse[0][0] * xs + inverse[0][1] * ys + inverse[0][2]) / den
    sy = (inverse[1][0] * xs + inverse[1][1] * ys + inverse[1][2]) / den
    sh, sw = src.shape[:2]
    inside = (sx >= 0) & (sy >= 0) & (sx < sw - 1) & (sy < sh - 1)
    x0 = np.clip(np.floor(sx).astype(int), 0, sw - 2)
    y0 = np.clip(np.floor(sy).astype(int), 0, sh - 2)
    fx, fy = (sx - x0)[..., None], (sy - y0)[..., None]
    out = (src[y0, x0] * (1 - fx) * (1 - fy) + src[y0, x0 + 1] * fx * (1 - fy)
           + src[y0 + 1, x0] * (1 - fx) * fy + src[y0 + 1, x0 + 1] * fx * fy)
    out[~inside] = background
    return out


def paint(np, img, kind, cx, cy, length, width, angle, nrng):
    """Draw one object (with a soft shadow) centred at canvas pixel (cx, cy)."""
    h, w = img.shape[:2]
    r = int(length / 2 + 30)
    x0, x1, y0, y1 = max(0, int(cx - r)), min(w, int(cx + r)), max(0, int(cy - r)), min(h, int(cy + r))
    ys, xs = np.mgrid[y0:y1, x0:x1].astype(float)
    a = math.radians(angle)
    ux, uy = math.cos(a), -math.sin(a)

    def local(dx=0.0, dy=0.0):
        px, py = xs - cx - dx, ys - cy - dy
        return px * ux + py * uy, -px * uy + py * ux     # along, across
    L, W = length / 2, width / 2

    def rrect(u, v, hl, hw, rad):
        qx, qy = np.abs(u) - (hl - rad), np.abs(v) - (hw - rad)
        return np.hypot(np.maximum(qx, 0), np.maximum(qy, 0)) + np.minimum(np.maximum(qx, qy), 0) - rad <= 0

    def shapes(u, v):
        """List of (mask, rgb, shade) layers for this object kind."""
        if kind == "pen":
            body = rrect(u, v, L, W, W)
            return [(body, (30, 60, 170), True), (body & (u > L * 0.55), (20, 30, 80), True),
                    (body & (u < -L * 0.85), (200, 200, 205), True),
                    (rrect(u - L * 0.6, v - W * 1.1, L * 0.3, W * 0.25, 1), (25, 35, 90), False)]
        if kind == "eraser":
            body = rrect(u, v, L, W, 3)
            sleeve = body & (np.abs(u) < L * 0.45)
            return [(body, (245, 245, 240), True), (sleeve, (40, 90, 200), True),
                    (sleeve & (np.abs(v) < W * 0.25) & (np.abs(u) < L * 0.3), (250, 250, 250), False)]
        if kind == "tape":
            body = rrect(u + W * 0.3, v, L - W * 0.3, W, W * 0.9) | (np.hypot(u + L * 0.35, v) < W * 1.15)
            return [(body, (225, 235, 245), True), (np.hypot(u + L * 0.35, v) < W * 0.8, (120, 170, 230), True),
                    (np.hypot(u + L * 0.35, v) < W * 0.3, (240, 240, 240), False),
                    (rrect(u - L * 0.9, v, L * 0.1, W * 0.35, 1), (250, 250, 250), False)]
        if kind == "lead":
            body = rrect(u, v, L, W, 2)
            lines = body & (np.abs((v / (W / 3)) % 1 - 0.5) < 0.12) & (u < L * 0.6)
            return [(body, (90, 95, 105), True), (lines, (30, 30, 30), False),
                    (body & (u > L * 0.65), (240, 120, 30), True)]
        if kind == "scissors":
            blades = (rrect(u - L * 0.35, v - 3, L * 0.65, 5, 4) | rrect(u - L * 0.35, v + 3, L * 0.65, 5, 4))
            ring1 = np.abs(np.hypot(u + L * 0.55, v - W * 0.5) - W * 0.38) < W * 0.12
            ring2 = np.abs(np.hypot(u + L * 0.55, v + W * 0.5) - W * 0.38) < W * 0.12
            return [(blades, (190, 195, 200), True), (ring1 | ring2, (210, 40, 40), True)]
        if kind == "key":
            head = np.hypot(u + L * 0.6, v) < W
            hole = np.hypot(u + L * 0.8, v) < W * 0.25
            shaft = rrect(u - L * 0.25, v, L * 0.75, W * 0.3, 2)
            teeth = (u > 0) & (v > 0) & (v < W * 0.7) & ((u / 8) % 1 < 0.5) & (u < L * 0.9)
            return [(head | shaft | teeth, (200, 165, 70), True), (hole, None, False)]
        if kind == "coin":
            disc = np.hypot(u, v) < L
            return [(disc, (190, 190, 185), True), (np.abs(np.hypot(u, v) - L * 0.8) < 1.5, (150, 150, 145), False)]
        if kind == "notes":
            pad = rrect(u, v, L, W, 2)
            return [(pad, (250, 230, 90), True), (pad & (np.abs(u) > L - 4), (230, 205, 70), False)]
        if kind == "usb":
            return [(rrect(u + 6, v, L - 6, W, 4), (25, 25, 28), True),
                    (rrect(u - L + 12, v, 12, W * 0.65, 1), (200, 200, 205), True)]
        if kind == "taperoll":
            rr = np.hypot(u, v)
            return [((rr < L) & (rr > L * 0.6), (220, 170, 90), True),
                    ((rr <= L * 0.6) & (rr > L * 0.55), (170, 120, 60), False)]
        if kind == "stapler":
            body = rrect(u, v, L, W, W * 0.8)
            return [(body, (60, 62, 70), True), (body & (np.abs(v) < W * 0.35) & (u > -L * 0.7), (200, 200, 210), True)]
        if kind == "phone":
            body = rrect(u, v, L, W, 12)
            return [(body, (20, 20, 24), True), (rrect(u, v, L - 6, W - 5, 8), (30, 50, 90), True),
                    (np.hypot(u - L + 14, v - W + 14) < 5, (10, 10, 10), False)]
        if kind == "battery":
            body = rrect(u, v, L, W, W * 0.9)
            return [(body, (40, 150, 70), True), (body & (u > L * 0.85), (205, 205, 210), True)]
        raise ValueError(kind)

    u, v = local(9, 9)
    shadow = np.zeros(xs.shape)
    for mask, _color, _shade in shapes(u, v):
        shadow = np.maximum(shadow, mask.astype(float))
    shadow = blur(np, shadow, 5)
    region = img[y0:y1, x0:x1]
    region *= (1 - 0.45 * shadow)[..., None]
    u, v = local()
    for mask, color, shade in shapes(u, v):
        if color is None:      # a hole shows the desk (already shadowed slightly)
            continue
        col = np.array(color, float)
        if shade:              # cylindrical shading across the width
            light = 1.0 + 0.18 * np.cos(np.clip(v / max(W, 1), -1.5, 1.5) * 1.2) - 0.1
            region[mask] = col * light[mask][:, None]
        else:
            region[mask] = col


def intrude_gripper(np, img, rng):
    """Grey two-finger gripper entering from one image edge (with its shadow)."""
    h, w = img.shape[:2]
    side = rng.choice(["top", "right"])
    ys, xs = np.mgrid[0:h, 0:w]
    if side == "top":
        cx = rng.uniform(0.3, 0.7) * w
        fingers = ((np.abs(xs - cx + 45) < 18) | (np.abs(xs - cx - 45) < 18)) & (ys < rng.uniform(90, 150))
        palm = (np.abs(xs - cx) < 80) & (ys < 40)
    else:
        cy = rng.uniform(0.3, 0.7) * h
        fingers = ((np.abs(ys - cy + 45) < 18) | (np.abs(ys - cy - 45) < 18)) & (xs > w - rng.uniform(90, 150))
        palm = (np.abs(ys - cy) < 80) & (xs > w - 40)
    mask = fingers | palm
    shadow = blur(np, np.roll(np.roll(mask, 14, axis=0), 14, axis=1).astype(float), 6)
    img *= (1 - 0.4 * shadow)[..., None]
    img[mask] = (150, 152, 158)
    img[palm] = (110, 112, 118)


# ---------------------------------------------------------------- calibration helpers

def parse_points(text):
    pixels, table = [], []
    for item in filter(None, (p.strip() for p in text.replace("\n", ";").split(";"))):
        left, right = item.split("=")
        pixels.append([float(v) for v in left.split(",")])
        table.append([float(v) for v in right.split(",")])
    return pixels, table


def write_pick_page(image_path):
    page = Path(str(image_path) + ".pick.html")
    page.write_text(f"""<!doctype html><meta charset="utf-8"><title>點選校正點</title>
<p>點影像上的校正點（桌面標記中心），下方會列出像素座標；把每點對應的手臂座標(mm)填進 --points。</p>
<img id="i" src="{html.escape(Path(image_path).name)}" style="cursor:crosshair;max-width:none">
<pre id="o"></pre><script>
const i=document.getElementById('i'),o=document.getElementById('o');
i.onclick=e=>{{const r=i.getBoundingClientRect(),x=(e.clientX-r.left)*i.naturalWidth/r.width,
y=(e.clientY-r.top)*i.naturalHeight/r.height;o.textContent+=x.toFixed(1)+','+y.toFixed(1)+'=X,Y; \\n';}};
</script>""", encoding="utf-8")
    return page


def calibrate(args):
    image = Path(args.calibrate)
    _mime, w, h = vision.sniff_image(image.read_bytes()) if image.is_file() else (None, 0, 0)
    if args.pick:
        print("open in a browser and click the desk markers:", write_pick_page(image))
        if not args.points:
            return 0
    if args.points:
        pixels, table = parse_points(args.points)
    else:
        print("type one point per line: px py X_mm Y_mm  (empty line to finish, at least 4)")
        pixels, table = [], []
        for line in sys.stdin:
            values = line.replace(",", " ").split()
            if not values:
                break
            pixels.append([float(values[0]), float(values[1])])
            table.append([float(values[2]), float(values[3])])
    try:
        cal = Calibration.from_points(pixels, table, image_size=[w, h] if w else None, note=args.note or "")
    except ValueError as error:
        print(f"calibration failed: {error} (got {len(pixels)} points; need 4+ that are not on one line)")
        return 2
    cal.save(args.out)
    print(f"saved {args.out}: {len(pixels)} points, image {w}x{h}, reprojection RMS {cal.rms_mm():.2f} mm")
    for p, t in zip(pixels, table):
        got = cal.to_table(*p)
        print(f"  px {p[0]:7.1f},{p[1]:7.1f} -> {got[0]:7.1f},{got[1]:7.1f} mm (given {t[0]:.1f},{t[1]:.1f})")
    return 0


# ---------------------------------------------------------------- main

def images_in(paths):
    for path in map(Path, paths):
        if path.is_dir():
            yield from sorted(p for p in path.iterdir() if p.suffix.lower() in IMAGE_EXT)
        elif path.is_file():
            yield path


def probe(args):
    from project_a_llm.llm_gemini import load_env
    load_env()
    cache = install_cache(not args.no_cache)
    if args.no_refine:
        vision.refine_all = lambda image, objects: "none"
    models = vision.model_order(args.models)
    known = json.loads(Path(args.known).read_text(encoding="utf-8")) if args.known else DEFAULT_KNOWN
    calibration = Calibration.load(args.calibration) if args.calibration else None
    totals = {m: dict(n=0, truth=0, found=0, name_ok=0, match_ok=0, extra=0, centre=[], angle=[], seconds=[],
                      fail=0) for m in models}
    method = "cv2" if vision.cv2 is not None else "numpy mask (PNG/BMP)" if vision.np is not None else "none"
    print(f"refinement: {'off (model axis / box only)' if args.no_refine else method}")
    print(f"{'image':22} {'model':32} {'sec':>5} {'n':>3}  objects")
    for path in images_in(args.paths):
        data = path.read_bytes()
        truth_path = Path(str(path) + ".truth.json")
        truth = json.loads(truth_path.read_text(encoding="utf-8")) if truth_path.is_file() else None
        for model in models:
            try:
                result = vision.detect(data, known=known, models=[model], timeout=args.timeout)
            except vision.VisionUnavailable as error:
                totals[model]["fail"] += 1
                print(f"{path.name:22} {model:32}  FAIL {str(error)[:150]}")
                continue
            seconds = cache.last_seconds
            result["elapsed_ms"] = int(seconds * 1000)   # model time (also when replayed from the cache)
            listing = ", ".join(f'{o["name"]}{"=" + o["match"] if o["match"] else ""}' for o in result["objects"])
            print(f"{path.name:22} {model:32} {seconds:5.1f} {len(result['objects']):3d}  {listing}")
            out_dir = Path(args.overlay_dir) if args.overlay_dir else path.parent
            out_dir.mkdir(parents=True, exist_ok=True)
            write_overlay(path, result, out_dir / f"{path.name}.{model}.overlay.svg", truth, calibration)
            if calibration is not None:
                for obj in result["objects"]:
                    plan = grasp_plan(obj, calibration)
                    print(f"{'':56}{obj['name']}: {plan}")
            t = totals[model]
            t["n"] += 1
            t["seconds"].append(seconds)
            if truth:
                s = score(result, truth)
                for key in ("truth", "found", "name_ok", "match_ok", "extra"):
                    t[key] += s[key]
                t["centre"] += s["centre"]
                t["angle"] += s["angle"]
    print()
    print(f"{'model':32} {'imgs':>4} {'fail':>4} {'recall':>7} {'name':>6} {'match':>6} {'extra':>5} "
          f"{'centre px med/max':>18} {'angle° med':>10} {'sec med/max':>12}")
    for model, t in totals.items():
        def med(values):
            return sorted(values)[len(values) // 2] if values else float("nan")
        found = max(1, t["found"])
        recall = f"{t['found']}/{t['truth']}" if t["truth"] else "-"
        print(f"{model:32} {t['n']:4d} {t['fail']:4d} {recall:>7} {t['name_ok'] / found:6.0%} "
              f"{t['match_ok'] / found:6.0%} {t['extra']:5d} "
              f"{med(t['centre']):8.1f}/{max(t['centre'] or [float('nan')]):<8.1f} {med(t['angle']):10.1f} "
              f"{med(t['seconds']):5.1f}/{max(t['seconds'] or [float('nan')]):<5.1f}")
    print(f"(cache hits: {cache.hits}; cache dir {CACHE_DIR})")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", help="images or folders")
    parser.add_argument("--models", help="comma list (default: PROJECT_A_VISION_MODELS or the built-in order)")
    parser.add_argument("--known", help="JSON list of {object_id,name,owner,location} (default: the 4 demo items)")
    parser.add_argument("--timeout", type=float, default=40.0)
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--overlay-dir", help="write the overlay SVGs here instead of next to each image")
    parser.add_argument("--no-refine", action="store_true", help="skip pixel refinement (as with JPEG and no cv2)")
    parser.add_argument("--calibration", help="calibration JSON: also print grasp plans")
    parser.add_argument("--synth", help="write a synthetic evaluation set into this folder")
    parser.add_argument("--count", type=int, default=8)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--calibrate", help="image taken from the photo pose")
    parser.add_argument("--points", help='"px,py=X,Y; ..." (robot base mm)')
    parser.add_argument("--pick", action="store_true", help="write a click-to-read-pixels HTML page")
    parser.add_argument("--out", default="desk_calibration.json")
    parser.add_argument("--note", default="")
    args = parser.parse_args(argv)
    if args.synth:
        synth(args.synth, args.count, args.seed)
        return 0
    if args.calibrate:
        return calibrate(args)
    if not args.paths:
        parser.error("give an image or folder (or --synth / --calibrate)")
    return probe(args)


if __name__ == "__main__":
    sys.exit(main())
