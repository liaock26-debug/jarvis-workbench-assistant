"""Perception for the real TM5: where the camera looks from, what it found, and how that may change a move.

Levels (site config perception.level, switchable at runtime through the operator topic):
  off     taught points only; this module is not consulted at all.
  verify  taught points + looks: something there before the pick, source empty after the pick,
          item present at the destination after the place.
  areas   a location is an AREA: grasp at the detected centre / yaw anywhere inside the source area,
          place at a free spot inside the target area.

Safety rule: a detection can only change x, y and the tool's rz of a taught move, never its height,
rx or ry, and only to a point inside the area polygon (minus a keep-out border) -- so the arm cannot
reach further than the area it was taught.  Geometry the gripper cannot handle is refused with a
sentence Jarvis can read out (GraspRefused), before anything descends.
"""
import json
import math
import time
from pathlib import Path

from project_a_arm_node import tm5_perception as tp

LEVELS = ("off", "verify", "areas")
SIGNATURE_VERSION = "rgb8"  # mean R,G,B, std R,G,B, length_mm, width_mm -- what tm5_perception.detect emits
FINGER_THICKNESS_MM = 12.0  # each finger's extent beyond the opening, along the closing direction
FINGER_DEPTH_MM = 20.0      # finger size across the closing direction


class PerceptionNotReady(Exception):
    pass


class GraspRefused(Exception):
    pass


def summary(det):
    if not det:
        return None
    out = {k: det.get(k) for k in ("center_mm", "yaw_deg", "length_mm", "width_mm", "signature", "confidence")}
    out["signature_version"] = SIGNATURE_VERSION
    if det.get("signature_vector") and tp.hue_version():
        out["signature_" + tp.hue_version()] = list(det["signature_vector"])
    return out


def usable_signature(hint):
    """The hint's signature as a comparable tp.make_sig() dict if its version is understood here
    ("rgb8", none given, or the desk_vision backend's version), else None."""
    return tp.make_sig((hint or {}).get("signature"), (hint or {}).get("signature_version"))


class LookResult:
    def __init__(self, name, pose, image, detections, matrix, saved=None):
        self.name = name
        self.pose = pose
        self.image = image
        self.detections = detections
        self.matrix = matrix
        self.saved = saved
        self.t = time.time()


class Perception:
    def __init__(self, cfg, log=None):
        self.cfg = cfg
        self.per = cfg["perception"]
        self.level = self.per["level"]
        self._log = log or (lambda m: None)
        self._cache = {}
        path = cfg.get("_path")
        self.base = Path(path).parent if path else Path.cwd()

    # ------------------------------------------------------------------ setup / files
    def set_level(self, level):
        if level not in LEVELS:
            raise ValueError(f"perception level must be one of {LEVELS}")
        self.level = level

    def path(self, value):
        if not value:
            return None
        p = Path(value).expanduser()
        return p if p.is_absolute() else self.base / p

    def look_names_for(self, locations):
        return sorted({self.cfg["areas"][loc]["look"] for loc in locations if loc in self.cfg["areas"]})

    def look_pose(self, name):
        spec = self.per["looks"][name]["pose"]
        if spec == "photo":
            if not self.cfg.get("photo_pose"):
                raise PerceptionNotReady(f"視角 {name} 用拍照姿態，但還沒教 photo_pose（arm_teach photo）")
            return list(self.cfg["photo_pose"])
        if spec == "home":
            return list(self.cfg["home"])
        return list(spec)

    def problems(self, locations=None):
        """Everything missing for the current level (empty list = ready)."""
        locs = list(locations) if locations else sorted(self.cfg["areas"])
        out = []
        if not locs:
            out.append("還沒有任何區域：先教點位（start.sh teach）")
        for loc in locs:
            if loc not in self.cfg["areas"]:
                out.append(f"{loc} 沒有區域（先教點位或在 areas 設多邊形）")
        names = self.look_names_for(locs) if locations or locs else [self.per["default_look"]]
        for name in names or [self.per["default_look"]]:
            look = self.per["looks"][name]
            try:
                self.look_pose(name)
            except PerceptionNotReady as err:
                out.append(str(err))
            cal = self.path(look.get("calibration"))
            if cal is None or not cal.is_file():
                out.append(f"視角 {name} 還沒校正（start.sh vision-calib）：缺 {cal}")
            ref = self.path(look.get("reference_image"))
            if ref is None or not ref.is_file():
                out.append(f"視角 {name} 沒有空桌參考照（start.sh vision-reference）：缺 {ref}")
        return out

    def require_ready(self, locations):
        missing = self.problems(locations)
        if missing:
            raise PerceptionNotReady("視覺還沒準備好：" + "；".join(missing))

    def assets(self, name):
        look = self.per["looks"][name]
        cal_p, ref_p = self.path(look.get("calibration")), self.path(look.get("reference_image"))
        key = (str(cal_p), cal_p.stat().st_mtime if cal_p and cal_p.is_file() else None,
               str(ref_p), ref_p.stat().st_mtime if ref_p and ref_p.is_file() else None)
        if self._cache.get(name, (None,))[0] != key:
            if not cal_p or not cal_p.is_file():
                raise PerceptionNotReady(f"視角 {name} 還沒校正")
            data = json.loads(cal_p.read_text(encoding="utf-8"))
            homo = tp.Homography.load(data)
            ref = tp.load_rgb_image(ref_p) if ref_p and ref_p.is_file() else None
            self._cache[name] = (key, homo, ref, data.get("pose"), data.get("ignore_px") or look.get("ignore_px") or [])
        return self._cache[name][1:]

    # ------------------------------------------------------------------ seeing
    def detect(self, name, image, actual_pose=None):
        homo, ref, cal_pose, ignore = self.assets(name)
        matrix = homo.H
        if cal_pose and actual_pose:
            off = math.dist(cal_pose[:2], actual_pose[:2])
            if off > 2.0 or tp.angle_gap(cal_pose[5], actual_pose[5]) > 0.5:
                if abs(cal_pose[2] - actual_pose[2]) > 5.0:
                    self._log(f"[TM5] look {name}: camera height differs from calibration by "
                              f"{actual_pose[2] - cal_pose[2]:.0f} mm; detections may be off")
                matrix = tp.planar_motion(homo.H, cal_pose, actual_pose, self.per.get("rz_sign", 1.0))
        calib = tp.Homography(matrix, homo.image_size)
        if ref is not None and ref.shape != image.shape:
            self._log(f"[TM5] look {name}: reference photo size {ref.shape} != picture {image.shape}; ignoring it")
            ref = None
        dets = tp.detect(image, calib, ref, min_area_mm2=self.per["min_area_mm2"], threshold=self.per["threshold"])
        if ignore:
            dets = [d for d in dets if not any(tp.in_polygon(d["center_px"], poly) for poly in ignore)]
        return dets, matrix

    @staticmethod
    def without_held(detections, matrix, image_shape):
        """Drop what hangs in the closed fingers: it comes into the picture across the bottom edge."""
        inv, out = tp.np.linalg.inv(matrix), []
        for d in detections:
            low = 0.0
            for x, y in d.get("polygon_mm") or []:
                q = inv @ tp.np.array([x, y, 1.0])
                low = max(low, float(q[1] / q[2]))
            if low < 0.97 * image_shape[0]:
                out.append(d)
        return out

    def area_dets(self, detections, loc):
        return tp.occupancy(detections, self.cfg["areas"][loc]["polygon"])

    def present(self, detections, xy, signature=None, radius=None):
        radius = self.per["present_radius_mm"] if radius is None else radius
        near = [d for d in detections if math.dist(d["center_mm"], xy) <= radius]
        if not near:
            return None
        if signature:
            best, _dist = tp.match(near, signature, self.per["match_max_distance"])
            return best
        return min(near, key=lambda d: math.dist(d["center_mm"], xy))

    def choose(self, detections, signature=None, prefer_xy=None):
        """The detection to grasp inside an area: by appearance if a signature is known, else the one nearest
        the taught point.  Returns (det, why_not)."""
        if not detections:
            return None, "這個區域裡什麼都沒看到"
        if signature:
            best, dist = tp.match(detections, signature, self.per["match_max_distance"])
            if best is None:
                return None, f"區域裡有 {len(detections)} 樣東西，但外觀都不像要找的物品"
            return best, None
        if prefer_xy is None:
            return detections[0], None
        return min(detections, key=lambda d: math.dist(d["center_mm"], prefer_xy)), None

    # ------------------------------------------------------------------ geometry
    def tool_rz(self, closing_yaw, ref_rz):
        """Tool rz that closes the fingers along closing_yaw, picked among the 180-degree-symmetric choices
        closest to the taught rz (no wrist wind-up)."""
        base = closing_yaw + self.per["grasp"]["yaw_offset_deg"]
        best = min((base + k * 180.0 for k in range(-3, 4)), key=lambda v: abs(tp.angle_signed(v - ref_rz)))
        return ref_rz + tp.angle_signed(best - ref_rz)

    def closing_from_rz(self, rz):
        return tp.norm_yaw(rz - self.per["grasp"]["yaw_offset_deg"])

    def grasp_pose(self, det, loc, ref_pose, others=()):
        """[x, y, z, rx, ry, rz] to grasp `det`; z / rx / ry come from the taught ref_pose.  GraspRefused otherwise."""
        g = self.per["grasp"]
        poly = self.cfg["areas"][loc]["polygon"]
        cx, cy = det["center_mm"]
        if not tp.in_polygon((cx, cy), poly):
            raise GraspRefused(f"物品中心不在{loc}的範圍裡，不夾")
        if tp.distance_to_edges((cx, cy), poly) < g["border_keepout_mm"]:
            raise GraspRefused(f"物品太靠近{loc}區域的邊緣，夾爪可能碰到旁邊，不夾")
        width = det["width_mm"]
        if width > g["max_width_mm"]:
            raise GraspRefused(f"物品約 {width:.0f} mm 寬，超過夾爪能張開的 {g['max_width_mm']:.0f} mm")
        if width < g["min_width_mm"]:
            raise GraspRefused(f"物品只有約 {width:.0f} mm 寬，太細，夾不穩")
        closing = det.get("yaw_deg")
        if closing is None:
            if det["length_mm"] > g["max_width_mm"]:
                raise GraspRefused("看不出物品的方向（太接近正方形或圓形），又比夾爪寬，不夾")
            closing = self.closing_from_rz(ref_pose[5])
        rz = self.tool_rz(closing, ref_pose[5])
        span = g["max_width_mm"] + 2 * FINGER_THICKNESS_MM
        fingers = tp._rect(cx, cy, closing, span, FINGER_DEPTH_MM)  # long side along the closing direction
        for other in (others if g["neighbour_clearance_mm"] > 0 else ()):  # 0 = operator switched this check off
            outline = other.get("polygon_mm")
            if not outline:
                continue
            grown = tp.grow(outline, g["neighbour_clearance_mm"])
            if tp.polygons_overlap(fingers, grown):
                raise GraspRefused("旁邊的東西離太近，夾爪張開會碰到，不夾")
        pose = [round(cx, 1), round(cy, 1), ref_pose[2], ref_pose[3], ref_pose[4], round(rz, 2)]
        lo, hi = g["height_band_mm"]
        if not lo <= pose[2] - ref_pose[2] <= hi:  # pragma: no cover - z always comes from the taught pose today
            raise GraspRefused("夾取高度超出教點允許的範圍")
        return pose

    def place_pose_unseen(self, loc, remembered, size_mm, ref_pose):
        """Like place_pose() without a picture: the taught spot, or beside the items this arm put there itself.
        Closer together than place_pose() when needed; the item and the opening fingers still clear every neighbour."""
        pose = self.place_pose(loc, remembered, size_mm, ref_pose, prefer_xy=ref_pose[:2])
        if pose is not None:
            return pose
        g, lim = self.per["grasp"], self.cfg["workspace_limits_mm"]
        poly, others = self.cfg["areas"][loc]["polygon"], [p["polygon_mm"] for p in remembered]
        span, gap = g["max_width_mm"] + 2 * FINGER_THICKNESS_MM, 3.0
        length, width = max(size_mm), min(size_mm)
        closing, best = self.closing_from_rz(ref_pose[5]), None
        for turn in (0.0, 90.0, 45.0, -45.0):
            for x in tp.np.arange(min(p[0] for p in poly), max(p[0] for p in poly), 5.0):
                for y in tp.np.arange(min(p[1] for p in poly), max(p[1] for p in poly), 5.0):
                    cost = math.dist((x, y), ref_pose[:2]) + abs(turn) / 10.0
                    if (best and cost >= best[0]) or not tp.in_polygon((x, y), poly) \
                            or tp.distance_to_edges((x, y), poly) < g["border_keepout_mm"]:
                        continue
                    yaw = closing + turn
                    item = tp._rect(x, y, yaw, width + 2 * gap, length + 2 * gap)
                    fingers = tp._rect(x, y, yaw, span + 2 * gap, FINGER_DEPTH_MM + 2 * gap)
                    if any(tp.polygons_overlap(shape, o) for shape in (item, fingers) for o in others):
                        continue
                    if all(lim["x"][0] <= c[0] <= lim["x"][1] and lim["y"][0] <= c[1] <= lim["y"][1]
                           for c in fingers):  # the tool stays inside the box; an item's end may hang over
                        best = (cost, float(x), float(y), yaw)
        if best is None:
            return None
        rz = self.tool_rz(tp.norm_yaw(best[3]), ref_pose[5])
        return [round(best[1], 1), round(best[2], 1), ref_pose[2], ref_pose[3], ref_pose[4], round(rz, 2)]

    def place_pose(self, loc, detections, size_mm, ref_pose, prefer_xy=None):
        """Free spot inside the area as [x, y, z, rx, ry, rz] (z etc. from ref_pose), or None if full."""
        g = self.per["grasp"]
        lim = self.cfg["workspace_limits_mm"]
        long_ref = self.closing_from_rz(ref_pose[5]) + 90.0
        # Keep the spot graspable later: reserve room for the open fingers around the new item (along its short
        # axis), and keep out of every neighbour's finger sweep -- the same geometry grasp_pose() checks.
        span = g["max_width_mm"] + 2 * FINGER_THICKNESS_MM
        length, width = max(size_mm), min(size_mm)
        footprint = (max(length, FINGER_DEPTH_MM), max(width, span))
        keep_out = list(detections)
        for d in detections:
            if d.get("yaw_deg") is not None:
                keep_out.append({"center_mm": d["center_mm"], "length_mm": span, "width_mm": FINGER_DEPTH_MM,
                                 "polygon_mm": tp._rect(d["center_mm"][0], d["center_mm"][1], d["yaw_deg"],
                                                        span, FINGER_DEPTH_MM)})
        spot = tp.free_spot(self.cfg["areas"][loc]["polygon"], keep_out, footprint,
                            clearance_mm=max(self.per["place_clearance_mm"], g["neighbour_clearance_mm"]),
                            border_mm=g["border_keepout_mm"], prefer=prefer_xy, yaw_long_deg=long_ref,
                            inside="centre", bounds=lim, ordered=True)
        if spot is None:
            return None
        rz = self.tool_rz(tp.norm_yaw(spot[2] + 90.0), ref_pose[5])
        return [spot[0], spot[1], ref_pose[2], ref_pose[3], ref_pose[4], round(rz, 2)]
