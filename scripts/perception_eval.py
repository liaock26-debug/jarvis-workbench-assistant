#!/usr/bin/env python3
"""Measure the local perception library (no network): synthetic scenes with perturbations, and real photos.

  python3 scripts/perception_eval.py --scenes 200            # random synthetic scenes, summary table
  python3 scripts/perception_eval.py --scenes 50 --size 2592x1944
  python3 scripts/perception_eval.py --photos DIR [--truth truth.json] [--mm-per-px 0.35]
        photos without an empty-bench reference (fallback: distance from the table colour);
        truth.json = {"file.png": [{"name", "box_px": [x0, y0, x1, y1]}, ...]} (e.g. from Gemini boxes)

Synthetic truth is exact, so the numbers say how well segmentation + measurement work on renders. They do
NOT prove the real camera, lens, lighting or calibration: run the on-site check (perception_setup.py check).
"""
import argparse
import glob
import json
import math
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src", "project_a_arm_node"))

from project_a_arm_node import perception as pc  # noqa: E402
from project_a_arm_node import perception_sim as sim  # noqa: E402

DARK_KINDS = {"marker", "usb", "phone"}       # near-black on the dark bench: their shadow can merge
SMALL_KINDS = ["pen", "eraser", "tape", "lead", "key", "coin", "usb", "battery", "marker", "taperoll"]
BIG_KINDS = ["scissors", "notes", "stapler", "phone", "box"]


def random_scene(rng, n_min=2, n_max=6, gap_mm=12.0):
    """Objects at random spots of the bench (slots and workbench), not overlapping."""
    spots = list(sim.SIM_LOCATIONS.items())
    placed = []
    n = int(rng.integers(n_min, n_max + 1))
    tries = 0
    while len(placed) < n and tries < 400:
        tries += 1
        kind = str(rng.choice(SMALL_KINDS if rng.random() < 0.8 else BIG_KINDS))
        name, (x, y) = spots[int(rng.integers(len(spots)))]
        spread = 90.0 if name == "Workbrench" else 25.0
        cx, cy = x + rng.uniform(-spread, spread), y + rng.uniform(-spread, spread)
        axis = float(rng.uniform(-90, 90))
        long_mm, short_mm, _ = sim.KINDS[kind]
        radius = math.hypot(long_mm, short_mm) / 2
        if any(math.dist((cx, cy), p["xy_mm"]) < radius + p["_r"] + gap_mm for p in placed):
            continue
        placed.append({"kind": kind, "xy_mm": [round(cx, 1), round(cy, 1)], "axis_deg": round(axis, 1), "_r": radius})
    return [{k: v for k, v in p.items() if k != "_r"} for p in placed]


def random_perturb(rng):
    p = {"exposure": float(rng.uniform(0.75, 1.3)), "gradient": float(rng.uniform(0, 0.12)),
         "jitter_px": float(rng.uniform(0, 3)), "noise": float(rng.uniform(1, 4)), "blur": int(rng.integers(1, 3))}
    if rng.random() < 0.3:
        x, y = sim.SIM_LOCATIONS[str(rng.choice(list(sim.SIM_LOCATIONS)))]
        p["glare"] = [x + rng.uniform(-40, 40), y + rng.uniform(-40, 40), float(rng.uniform(20, 50)),
                      float(rng.uniform(30, 90))]
    if rng.random() < 0.2:
        p["gripper"] = True
    return p


def pct(values, q):
    return round(float(np.percentile(values, q)), 2) if values else None


def evaluate_synthetic(n_scenes, size, seed):
    w, h = size
    camera = sim.SimCamera(size=(w, h), mm_per_px=0.62 * 1280 / w)
    site = sim.default_site(camera)
    rng = np.random.default_rng(seed)
    stats = {"centre_light": [], "objects": 0, "found": 0, "false": 0, "false_edge": 0, "bad_photo": 0, "centre": [],
             "yaw": [],
             "long": [], "short": [], "area_ok": 0, "area_n": 0, "ms": [], "by_kind": {}, "by_perturb": {},
             "graspable_ok": 0, "graspable_n": 0, "merged": 0}
    worst = []
    for i in range(n_scenes):
        items = random_scene(rng)
        perturb = random_perturb(rng)
        rgb, truth = sim.render(site, items, perturb, seed=seed * 1000 + i)
        try:
            res = site.analyze(rgb, "desk")
        except pc.BadPhoto as err:
            stats["bad_photo"] += 1
            worst.append((999, i, f"bad photo: {err}", perturb))
            continue
        stats["ms"].append(res["elapsed_ms"])
        dets = res["detections"]
        used = set()
        tags = [k for k in ("glare", "gripper") if perturb.get(k)] + (["jitter"] if perturb["jitter_px"] > 1.5 else [])
        for t in truth:
            stats["objects"] += 1
            k = stats["by_kind"].setdefault(t["kind"], {"n": 0, "found": 0, "centre": []})
            k["n"] += 1
            tol = max(15.0, 0.35 * t["long_mm"])
            cand = [(math.dist(d["xy_mm"], t["xy_mm"]), j) for j, d in enumerate(dets) if j not in used]
            cand = [c for c in cand if c[0] <= tol]
            for tag in tags or ["clean"]:
                b = stats["by_perturb"].setdefault(tag, {"n": 0, "found": 0, "centre": []})
                b["n"] += 1
            if not cand:
                worst.append((100, i, f"missed {t['kind']} at {t['xy_mm']}", perturb))
                continue
            err, j = min(cand)
            used.add(j)
            d = dets[j]
            if d["long_mm"] > 1.35 * t["long_mm"] or d["short_mm"] > t["short_mm"] + 25:
                stats["merged"] += 1
                worst.append((50, i, f"{t['kind']} merged/oversized {d['long_mm']}x{d['short_mm']}", perturb))
            stats["found"] += 1
            k["found"] += 1
            k["centre"].append(err)
            for tag in tags or ["clean"]:
                stats["by_perturb"][tag]["found"] += 1
                stats["by_perturb"][tag]["centre"].append(err)
            stats["centre"].append(err)
            if t["kind"] not in DARK_KINDS:
                stats["centre_light"].append(err)
            if err > 5:
                worst.append((err, i, f"{t['kind']} centre off {err:.1f} mm", perturb))
            if t["long_mm"] > 1.6 * t["short_mm"] and t["kind"] not in ("coin", "taperoll"):
                da = abs(pc._norm_angle(d["axis_deg"] - t["axis_deg"]))
                stats["yaw"].append(min(da, 180 - da))
            stats["long"].append(d["long_mm"] - t["long_mm"])
            stats["short"].append(d["short_mm"] - t["short_mm"])
            want = next((name for name, a in site.areas.items() if a.contains(*t["xy_mm"])), None)
            stats["area_n"] += 1
            stats["area_ok"] += int(want == d["area"])
            if t["short_mm"] + 6 <= site.params()["gripper_max_mm"]:
                stats["graspable_n"] += 1
                stats["graspable_ok"] += int(bool(d["graspable"]))
        for j, d in enumerate(dets):
            if j in used:
                continue
            if d["reason"] == "touches_image_edge":
                stats["false_edge"] += 1
            else:
                stats["false"] += 1
                worst.append((80, i, f"false detection {d['long_mm']}x{d['short_mm']} at {d['xy_mm']}", perturb))
    return stats, sorted(worst, key=lambda t: -t[0])


def print_synthetic(stats, worst, n, size, show=12, grep=None):
    c = stats["centre"]
    print(f"synthetic scenes: {n}  frame {size[0]}x{size[1]}  objects {stats['objects']}")
    print(f"  detected          {stats['found']}/{stats['objects']} ({stats['found'] / max(1, stats['objects']):.1%})"
          f"  merged/oversized {stats['merged']}  bad-photo refusals {stats['bad_photo']}")
    print(f"  false detections  {stats['false']} (+ {stats['false_edge']} touching the image edge, e.g. the gripper:"
          " reported but never graspable)")
    print(f"  centre error mm   median {pct(c, 50)}  p90 {pct(c, 90)}  p99 {pct(c, 99)}  max {pct(c, 100)}")
    y, lo, sh = stats["yaw"], stats["long"], stats["short"]
    cl = stats["centre_light"]
    print(f"  centre, not black mm  median {pct(cl, 50)}  p90 {pct(cl, 90)}  p99 {pct(cl, 99)}  max {pct(cl, 100)}"
          f"  (without {', '.join(sorted(DARK_KINDS))})")
    print(f"  axis error deg    median {pct(y, 50)}  p90 {pct(y, 90)}  max {pct(y, 100)}  (elongated objects)")
    print(f"  length err mm     median {pct(lo, 50)}  p10..p90 {pct(lo, 10)}..{pct(lo, 90)}")
    print(f"  width err mm      median {pct(sh, 50)}  p10..p90 {pct(sh, 10)}..{pct(sh, 90)}")
    print(f"  area assignment   {stats['area_ok']}/{stats['area_n']}   graspable when it should be "
          f"{stats['graspable_ok']}/{stats['graspable_n']} (others are blocked by close neighbours)")
    print(f"  analyze ms        median {pct(stats['ms'], 50)}  max {pct(stats['ms'], 100)}")
    print("  by kind:  " + "  ".join(f"{k} {v['found']}/{v['n']} ({pct(v['centre'], 50)}mm)"
                                     for k, v in sorted(stats["by_kind"].items())))
    print("  by perturbation:  " + "  ".join(f"{k} {v['found']}/{v['n']} (p90 {pct(v['centre'], 90)}mm)"
                                             for k, v in sorted(stats["by_perturb"].items())))
    if grep:
        worst = [w for w in worst if grep in w[2]]
    if worst:
        print("  worst cases:")
        for _score, i, what, perturb in worst[:show]:
            short = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in perturb.items()}
            print(f"    scene {i}: {what}  {short}")


def evaluate_photos(folder, truth_path, mm_per_px):
    truth = json.load(open(truth_path, encoding="utf-8")) if truth_path else {}
    rows = []
    for path in sorted(glob.glob(os.path.join(folder, "*.png")) + glob.glob(os.path.join(folder, "*.bmp"))):
        rgb = pc.as_rgb(path)
        h, w = rgb.shape[:2]
        cal = pc.Calibration.from_points([(0, 0), (w, 0), (w, h), (0, h)],
                                         [(0, 0), (w * mm_per_px, 0), (w * mm_per_px, h * mm_per_px),
                                          (0, h * mm_per_px)], [w, h])
        site = pc.Site([pc.View("desk", cal)], {})
        t0 = time.perf_counter()
        try:
            res = site.analyze(rgb, "desk")
        except pc.BadPhoto as err:
            print(f"{os.path.basename(path)}: bad photo: {err}")
            continue
        ms = (time.perf_counter() - t0) * 1000
        dets = res["detections"]
        expected = truth.get(os.path.basename(path), [])
        hit, used = [], set()
        for t in expected:
            x0, y0, x1, y1 = t["box_px"]
            inside = [j for j, d in enumerate(dets) if j not in used
                      and x0 <= d["center_px"][0] <= x1 and y0 <= d["center_px"][1] <= y1]
            if inside:
                j = max(inside, key=lambda j: dets[j]["area_mm2"])
                used.add(j)
                d = dets[j]
                cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
                hit.append((t["name"], round(math.dist(d["center_px"], (cx, cy)), 1), d["long_mm"], d["short_mm"],
                            d["graspable"], d["reason"]))
            else:
                hit.append((t["name"], None, None, None, None, "MISSED"))
        extra = [d for j, d in enumerate(dets) if j not in used]
        rows.append((os.path.basename(path), len(expected), sum(1 for h_ in hit if h_[1] is not None), len(extra)))
        print(f"== {os.path.basename(path)}  method {res['method']}  thr {res['threshold']}  {ms:.0f} ms  "
              f"detections {len(dets)}  expected {len(expected)}")
        for name, off, lo, sh, ok, why in hit:
            print(f"   {name:10} " + ("MISSED" if off is None else
                                      f"centre vs box centre {off:5.1f}px  {lo}x{sh}mm  {'graspable' if ok else why}"))
        for d in extra:
            print(f"   extra      {d['long_mm']}x{d['short_mm']}mm at px {d['center_px']}  {d['reason']}")
    if rows:
        found = sum(r[2] for r in rows)
        total = sum(r[1] for r in rows)
        print(f"photos: {len(rows)}  found {found}/{total}  extra detections {sum(r[3] for r in rows)}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--scenes", type=int, default=0)
    ap.add_argument("--size", default="1280x960")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--show", type=int, default=12, help="how many worst cases to list")
    ap.add_argument("--grep", help="list only worst cases containing this text (e.g. 'false')")
    ap.add_argument("--photos")
    ap.add_argument("--truth")
    ap.add_argument("--mm-per-px", type=float, default=0.35)
    args = ap.parse_args(argv)
    if args.scenes:
        size = tuple(int(v) for v in args.size.lower().split("x"))
        stats, worst = evaluate_synthetic(args.scenes, size, args.seed)
        print_synthetic(stats, worst, args.scenes, size, args.show, args.grep)
    if args.photos:
        evaluate_photos(args.photos, args.truth, args.mm_per_px)
    if not args.scenes and not args.photos:
        ap.print_help()
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
