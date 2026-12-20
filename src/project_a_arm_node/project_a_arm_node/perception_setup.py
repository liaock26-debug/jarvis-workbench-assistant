#!/usr/bin/env python3
"""On-site setup of the local perception (minutes, no network). Photos are PNG/BMP files from the arm camera.

  python3 -m project_a_arm_node.perception_setup pick photo.png
        -> photo.png.pick.html: open it, click each desk marker, copy the pixel list
  python3 -m project_a_arm_node.perception_setup calibrate --site site.json --image photo.png \\
        --points "412,233=520,230; 980,240=520,-230; 975,770=300,-230; 405,760=300,230; 690,500=410,0"
        -> fits pixel -> arm mm, prints the residual and (with 5+ points) the leave-one-out error
  python3 -m project_a_arm_node.perception_setup reference --site site.json --image empty_bench.png
  python3 -m project_a_arm_node.perception_setup areas --site site.json --config config/tm5_site.lab.json
  python3 -m project_a_arm_node.perception_setup check --site site.json --image coin_on_mark.png --expect 420,130
  python3 -m project_a_arm_node.perception_setup analyze --site site.json --image desk.png --svg desk.svg

Accuracy needed for a top-down pen grasp (fingers open ``width + 2 x clearance`` = about 26 mm for a 10 mm pen):
centre error across the pen <= 5 mm, yaw <= 10 deg (5 deg comfortable). Calibration leave-one-out RMS should
be <= 2 mm and the ``check`` error <= 3 mm; otherwise re-click the points or add more of them.
"""
import argparse
import html
import json
import math
import sys
from pathlib import Path

from project_a_arm_node import perception as pc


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
<p>依序點每個桌面標記的中心，下方會列出像素座標。把每行的 X,Y 換成該標記的手臂座標(mm)，整段貼到 --points。</p>
<img id="i" src="{html.escape(Path(image_path).name)}" style="cursor:crosshair;max-width:none">
<pre id="o"></pre><script>
const i=document.getElementById('i'),o=document.getElementById('o');
i.onclick=e=>{{const r=i.getBoundingClientRect(),x=(e.clientX-r.left)*i.naturalWidth/r.width,
y=(e.clientY-r.top)*i.naturalHeight/r.height;o.textContent+=x.toFixed(1)+','+y.toFixed(1)+'=X,Y; \\n';}};
</script>""", encoding="utf-8")
    return page


def residual_report(pixels, table, image_size=None):
    """Fit, per-point residuals and leave-one-out errors (the honest accuracy estimate)."""
    cal = pc.Calibration.from_points(pixels, table, image_size)
    rows = []
    for i, (p, t) in enumerate(zip(pixels, table)):
        fit = cal.to_table(*p)
        loo = None
        if len(pixels) >= 5:
            rest_p = [q for j, q in enumerate(pixels) if j != i]
            rest_t = [q for j, q in enumerate(table) if j != i]
            try:
                loo = math.dist(pc.Calibration.from_points(rest_p, rest_t).to_table(*p), t)
            except ValueError:
                loo = None
        rows.append({"px": p, "mm": t, "fit_mm": [round(fit[0], 2), round(fit[1], 2)],
                     "residual_mm": round(math.dist(fit, t), 2),
                     "leave_one_out_mm": None if loo is None else round(loo, 2)})
    loos = [r["leave_one_out_mm"] for r in rows if r["leave_one_out_mm"] is not None]
    loo_rms = math.sqrt(sum(v * v for v in loos) / len(loos)) if loos else None
    return cal, rows, loo_rms


def load_site(path, create=False):
    """A perception site file, or the arm's tm5 site config (then its perception looks and areas are used)."""
    path = Path(path)
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        if "perception" in data and "views" not in data:
            try:
                from project_a_arm_node.tm5_config import load_config
                cfg = load_config(path)                  # validated: default areas around taught locations
            except Exception as error:  # noqa: BLE001 - fall back to the raw file, but say why
                print(f"(tm5 config not validated: {error}; using it as written)")
                cfg = dict(data, _path=str(path.resolve()))
            try:
                return pc.site_from_tm5_config(cfg)
            except FileNotFoundError as error:
                raise SystemExit(f"{path}: {error}")
        return pc.Site.load(path)
    if create:
        return pc.Site([], {})
    raise SystemExit(f"no site file {path}: run 'calibrate' first")


def cmd_pick(args):
    print("open in a browser and click the desk markers:", write_pick_page(args.image))
    return 0


def cmd_calibrate(args):
    pixels, table = parse_points(args.points)
    image_size = None
    if args.image:
        rgb = pc.as_rgb(args.image)
        image_size = [rgb.shape[1], rgb.shape[0]]
    try:
        cal, rows, loo_rms = residual_report(pixels, table, image_size)
    except ValueError as error:
        print(f"calibration failed: {error} (got {len(pixels)} points; need 4+ not on one line)")
        return 2
    site = load_site(args.site, create=True)
    old = site.views.get(args.view)
    look = [float(v) for v in args.look_pose.split(",")] if args.look_pose else (old.look_pose if old else None)
    site.views[args.view] = pc.View(args.view, cal, old.reference if old else None, look,
                                    old.ignore_px if old else None)
    site.save(args.site)
    print(f"saved {args.site} view {args.view!r}: {len(pixels)} points, image {image_size}, "
          f"fit RMS {cal.rms_mm():.2f} mm")
    for r in rows:
        loo = "" if r["leave_one_out_mm"] is None else f"  leave-one-out {r['leave_one_out_mm']:.2f} mm"
        print(f"  px {r['px'][0]:7.1f},{r['px'][1]:7.1f} -> {r['fit_mm'][0]:7.1f},{r['fit_mm'][1]:7.1f} mm "
              f"(given {r['mm'][0]:.1f},{r['mm'][1]:.1f})  residual {r['residual_mm']:.2f} mm{loo}")
    if loo_rms is None:
        print("  4 points fit exactly, so the error cannot be measured: add 1-4 more points (e.g. the centre).")
    else:
        verdict = "OK" if loo_rms <= 2.0 else "TOO LARGE: re-click the points or check the arm coordinates"
        print(f"  leave-one-out RMS {loo_rms:.2f} mm -> {verdict} (target <= 2 mm for pen grasps)")
    if old is not None and old.reference is not None and image_size and list(old.reference.shape[1::-1]) != image_size:
        print("  WARNING: the saved empty-bench reference has another size: capture it again ('reference').")
    return 0 if loo_rms is None or loo_rms <= 2.0 else 1


def cmd_report(args):
    """Residuals and leave-one-out error of every view's saved calibration (also the arm's vision-calib files)."""
    site = load_site(args.site)
    worst = 0.0
    for name, view in site.views.items():
        cal = view.calibration
        ref = "none" if view.reference is None else f"{view.reference.shape[1]}x{view.reference.shape[0]}"
        print(f"view {name!r}: {len(cal.pixels)} points, image {cal.image_size}, reference {ref}, "
              f"look pose {view.look_pose}")
        if len(cal.pixels) < 4:
            print("  (matrix only: no points saved, error cannot be checked)")
            continue
        _cal, rows, loo_rms = residual_report(cal.pixels, cal.table_mm, cal.image_size)
        for r in rows:
            loo = "" if r["leave_one_out_mm"] is None else f"  leave-one-out {r['leave_one_out_mm']:.2f} mm"
            print(f"  px {r['px'][0]:7.1f},{r['px'][1]:7.1f}  given {r['mm'][0]:.1f},{r['mm'][1]:.1f}  "
                  f"residual {r['residual_mm']:.2f} mm{loo}")
        if loo_rms is None:
            print("  4 points fit exactly: the error cannot be measured (use 5+ points)")
        else:
            worst = max(worst, loo_rms)
            print(f"  leave-one-out RMS {loo_rms:.2f} mm -> {'OK' if loo_rms <= 2.0 else 'TOO LARGE (target <= 2 mm)'}")
        if view.reference is not None and cal.image_size and list(view.reference.shape[1::-1]) != list(cal.image_size):
            print("  WARNING: reference photo size differs from the calibration image: retake the reference")
    print(f"areas: {', '.join(sorted(site.areas)) or 'none'}")
    return 0 if worst <= 2.0 else 1


def cmd_reference(args):
    site = load_site(args.site)
    view = site.view_for(args.view)
    rgb = pc.as_rgb(args.image)
    site.set_reference(view.name, rgb)
    try:
        res = site.analyze(rgb, view.name)
    except pc.BadPhoto as error:
        print(f"refused: {error}")
        return 2
    site.save(args.site)
    print(f"saved the empty-bench reference for view {view.name!r} ({rgb.shape[1]}x{rgb.shape[0]}).")
    if res["detections"]:
        print(f"  note: {len(res['detections'])} object(s) still differ from it (should be 0 right after capture)")
    print("  Retake it whenever the lighting, the bench mat or the look pose changes.")
    return 0


def cmd_areas(args):
    site = load_site(args.site)
    view = args.view or next(iter(site.views))
    if args.config:
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
        areas = {name: pc.Area(name, a["polygon"], view) for name, a in (cfg.get("areas") or {}).items()
                 if a.get("polygon")}
        if not areas:
            locations = {}
            for name, loc in (cfg.get("locations") or {}).items():
                if isinstance(loc, dict):
                    loc = loc.get("pose") or (loc.get("poses") or [None])[0]
                locations[name] = loc
            areas = pc.default_areas({k: v for k, v in locations.items() if v}, view=view)
    else:
        locations = json.loads(Path(args.locations).read_text(encoding="utf-8")) if args.locations else {}
        areas = pc.default_areas(locations, view=view)
    if not areas:
        print("no areas found (need 'areas' polygons or taught 'locations')")
        return 2
    site.areas = areas
    site.save(args.site)
    cal = site.views[view].calibration
    for name, a in areas.items():
        outside = [p for p in a.polygon_mm if not cal.contains(*p)]
        note = f"  ({len(outside)} corner(s) outside the calibrated region)" if outside else ""
        print(f"  {name:10} {a.polygon_mm}{note}")
    print(f"saved {len(areas)} areas to {args.site}")
    return 0


def cmd_check(args):
    site = load_site(args.site)
    expect = [float(v) for v in args.expect.split(",")]
    res = site.check_point(args.image, args.view, expect, args.tol)
    print(json.dumps({k: v for k, v in res.items() if k != "detection"}, ensure_ascii=False))
    if res.get("error_mm") is not None:
        verdict = "OK" if res["ok"] else "NOT OK: recalibrate (or check that the object sits on the mark)"
        print(f"centre error {res['error_mm']} mm (tolerance {args.tol} mm): {verdict}")
    return 0 if res["ok"] else 1


def write_svg(image_path, result, calibration, out_path):
    w, h = result["image_size"]
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">',
             f'<image href="{html.escape(Path(image_path).name)}" x="0" y="0" width="{w}" height="{h}"/>']
    font = max(14, int(w / 60))
    for d in result["detections"]:
        color = "#2ecc71" if d["graspable"] else "#e74c3c"
        a = math.radians(d["axis_deg"])
        u, v = (math.cos(a), math.sin(a)), (-math.sin(a), math.cos(a))
        corners = []
        for sl, sw in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
            x = d["xy_mm"][0] + u[0] * sl * d["long_mm"] / 2 + v[0] * sw * d["short_mm"] / 2
            y = d["xy_mm"][1] + u[1] * sl * d["long_mm"] / 2 + v[1] * sw * d["short_mm"] / 2
            corners.append(calibration.to_pixel(x, y))
        parts.append('<polygon points="' + " ".join(f"{px:.1f},{py:.1f}" for px, py in corners)
                     + f'" fill="none" stroke="{color}" stroke-width="3"/>')
        cx, cy = d["center_px"]
        b = math.radians(d["yaw_deg"])
        hx, hy = math.cos(b) * d["open_mm"] / 2, math.sin(b) * d["open_mm"] / 2
        f0 = calibration.to_pixel(d["xy_mm"][0] - hx, d["xy_mm"][1] - hy)
        f1 = calibration.to_pixel(d["xy_mm"][0] + hx, d["xy_mm"][1] + hy)
        parts.append(f'<line x1="{f0[0]:.1f}" y1="{f0[1]:.1f}" x2="{f1[0]:.1f}" y2="{f1[1]:.1f}" stroke="yellow" '
                     'stroke-width="2"/>')
        label = (f'{d["area"] or "-"} {d["xy_mm"][0]:.0f},{d["xy_mm"][1]:.0f} {d["long_mm"]:.0f}x{d["short_mm"]:.0f}mm '
                 + ("" if d["graspable"] else d["reason"]))
        parts.append(f'<text x="{cx:.1f}" y="{cy - 8:.1f}" font-size="{font}" font-family="sans-serif" fill="{color}" '
                     f'stroke="black" stroke-width="3" paint-order="stroke">{html.escape(label)}</text>')
    parts.append("</svg>")
    Path(out_path).write_text("\n".join(parts), encoding="utf-8")


def cmd_analyze(args):
    site = load_site(args.site)
    try:
        res = site.analyze(args.image, args.view)
    except pc.BadPhoto as error:
        print(f"bad photo: {error}")
        return 2
    dets = res["detections"]
    if args.area:
        dets = site.objects_in(None, args.area, res)
    print(f"{res['method']} threshold {res['threshold']} gain {res.get('gain')} shift {res.get('shift_px')} "
          f"{res['elapsed_ms']} ms: {len(dets)} object(s)")
    for d in dets:
        print(f"  {d['area'] or '-':10} xy {d['xy_mm'][0]:7.1f},{d['xy_mm'][1]:7.1f} mm  yaw {d['yaw_deg']:6.1f}  "
              f"{d['long_mm']:.0f}x{d['short_mm']:.0f} mm  open {d['open_mm']} mm  "
              + ("graspable" if d["graspable"] else d["reason"]))
    if args.svg:
        write_svg(args.image, res, site.view_for(args.view).calibration, args.svg)
        print(f"overlay: {args.svg} (open it next to the photo; green = graspable, yellow = finger line)")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Set up and check the local perception on site.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pick", help="write a click-to-read-pixels page for a photo")
    p.add_argument("image")
    p.set_defaults(fn=cmd_pick)
    p = sub.add_parser("calibrate", help="fit pixel -> arm mm from 4+ marked points")
    p.add_argument("--site", required=True)
    p.add_argument("--image")
    p.add_argument("--points", required=True, help='"u,v=x,y; ..." pixel=arm mm, 4+ points (5+ to measure error)')
    p.add_argument("--view", default="main", help="look name (the arm config calls its first look 'main')")
    p.add_argument("--look-pose", help="x,y,z,rx,ry,rz of the arm when the photo was taken")
    p.set_defaults(fn=cmd_calibrate)
    p = sub.add_parser("report", help="residuals / leave-one-out error of the saved calibration(s)")
    p.add_argument("--site", required=True, help="perception site json, or the arm's tm5 site config")
    p.set_defaults(fn=cmd_report)
    p = sub.add_parser("reference", help="save a photo of the EMPTY bench from the look pose")
    p.add_argument("--site", required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--view")
    p.set_defaults(fn=cmd_reference)
    p = sub.add_parser("areas", help="areas from the site config (polygons, else taught locations)")
    p.add_argument("--site", required=True)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--config", help="tm5 site json with 'areas' polygons or 'locations'")
    g.add_argument("--locations", help='json {"A1": [x, y], ...}')
    p.add_argument("--view")
    p.set_defaults(fn=cmd_areas)
    p = sub.add_parser("check", help="sanity check: one object placed on a known point")
    p.add_argument("--site", required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--expect", required=True, help="x,y in arm mm")
    p.add_argument("--tol", type=float, default=3.0)
    p.add_argument("--view")
    p.set_defaults(fn=cmd_check)
    p = sub.add_parser("analyze", help="list objects in a photo (+ SVG overlay)")
    p.add_argument("--site", required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--view")
    p.add_argument("--area")
    p.add_argument("--svg")
    p.set_defaults(fn=cmd_analyze)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
