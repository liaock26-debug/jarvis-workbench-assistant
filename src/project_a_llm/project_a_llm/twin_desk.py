"""The 3D twin's desk as a camera sees it: poses and looks of what lies on the Workbrench.

The twin's world only knows WHERE each item is (a location name). The desk camera needs more: a
pose (mm, robot base frame) and a look (size, colour) for every item on the desk, plus "strangers" —
objects nobody registered yet (a demo performer "throws something on the desk"). ``render()`` turns that
into the PNG the twin's ``photo`` command posts to the chat node, so registration and the messy-desk
tidy can be rehearsed with local perception and no real arm.
"""
import math
import random

from project_a_llm import desk_local

WORKTOP = "Workbrench"
DEFAULT_LOOK = dict(length_mm=70.0, width_mm=34.0, color=(120, 200, 120))
# What a performer can drop on the twin desk by name (looks chosen to be graspable and distinct).
STRANGER_LOOKS = {
    "剪刀": dict(length_mm=130.0, width_mm=28.0, color=(205, 35, 35)),
    "膠帶": dict(length_mm=62.0, width_mm=40.0, color=(235, 215, 60)),
    "尺": dict(length_mm=180.0, width_mm=26.0, color=(90, 200, 200)),
    "螺絲起子": dict(length_mm=150.0, width_mm=22.0, color=(240, 140, 180)),
    "滑鼠": dict(length_mm=105.0, width_mm=60.0, color=(170, 170, 175)),
}
MARGIN_MM = 45.0


class TwinDesk:
    def __init__(self, seed=7):
        self.rng = random.Random(seed)
        self.poses = {}       # object_id -> {x_mm, y_mm, yaw_deg}
        self.looks = {}       # object_id -> {length_mm, width_mm, color}
        self.strangers = []   # [{id, label, x_mm, y_mm, yaw_deg, length_mm, width_mm, color}]
        self.serial = 0

    # ---- bookkeeping -----------------------------------------------------------------------
    def clear(self):
        self.poses.clear()
        self.strangers.clear()
        self.looks = {oid: look for oid, look in self.looks.items() if oid in desk_local.TWIN_LOOKS}

    def look_of(self, oid):
        return self.looks.get(oid) or desk_local.TWIN_LOOKS.get(oid) or DEFAULT_LOOK

    def _occupied(self):
        out = [dict(x_mm=p["x_mm"], y_mm=p["y_mm"], r=self.look_of(o)["length_mm"] / 2) for o, p in self.poses.items()]
        out += [dict(x_mm=s["x_mm"], y_mm=s["y_mm"], r=s["length_mm"] / 2) for s in self.strangers]
        return out

    def free_spot(self, length_mm):
        (x0, x1), (y_far, y_near) = desk_local.TWIN_VIEW["x_mm"], desk_local.TWIN_VIEW["y_mm"]
        lo_y, hi_y = min(y_far, y_near), max(y_far, y_near)
        taken, radius = self._occupied(), length_mm / 2
        candidates = [(x, y) for y in range(int(lo_y + MARGIN_MM + radius / 2), int(hi_y - MARGIN_MM), 40)
                      for x in range(int(x0 + MARGIN_MM + radius), int(x1 - MARGIN_MM - radius), 40)]
        self.rng.shuffle(candidates)
        for x, y in candidates:
            if all(math.hypot(x - t["x_mm"], y - t["y_mm"]) > radius + t["r"] + 15 for t in taken):
                return float(x), float(y)
        return None

    def sync(self, objects):
        """Follow the world: poses only for items on the desk; new desk items get a free spot."""
        for oid in [o for o in self.poses if objects.get(o) != WORKTOP]:
            self.poses.pop(oid)
        for oid, location in objects.items():
            if location == WORKTOP and oid not in self.poses:
                spot = self.free_spot(self.look_of(oid)["length_mm"])
                if spot:
                    yaw = float(self.rng.choice((0, 30, 60, 90, 120, 150)))
                    self.poses[oid] = dict(x_mm=spot[0], y_mm=spot[1], yaw_deg=yaw)

    # ---- what performers / scenarios do -------------------------------------------------------
    def drop(self, label="", look=None, x_mm=None, y_mm=None, yaw_deg=None):
        """Put an unregistered object on the desk; returns it (None if the desk is full)."""
        look = {**DEFAULT_LOOK, **STRANGER_LOOKS.get(label, {}), **(look or {})}
        if x_mm is None or y_mm is None:
            spot = self.free_spot(look["length_mm"])
            if spot is None:
                return None
            x_mm, y_mm = spot
        self.serial += 1
        stranger = dict(id=f"X{self.serial}", label=str(label or "")[:16], x_mm=float(x_mm), y_mm=float(y_mm),
                        yaw_deg=float(self.rng.choice((-40, -15, 20, 45, 70)) if yaw_deg is None else yaw_deg),
                        length_mm=float(look["length_mm"]), width_mm=float(look["width_mm"]),
                        color=tuple(int(c) for c in look["color"]))
        self.strangers.append(stranger)
        return stranger

    def scatter(self, objects, oids):
        """Lay items on the desk anywhere, in any orientation (world location becomes the desk)."""
        moved = []
        for oid in oids:
            if oid not in objects:
                continue
            self.poses.pop(oid, None)
            look = self.look_of(oid)
            spot = self.free_spot(look["length_mm"])
            if spot is None:
                break
            objects[oid] = WORKTOP
            self.poses[oid] = dict(x_mm=spot[0], y_mm=spot[1], yaw_deg=float(self.rng.uniform(-90, 90)))
            moved.append(oid)
        return moved

    def claim(self, oid, name=""):
        """A newly registered item at the desk takes over a stranger's pose and look (same name first)."""
        if not self.strangers:
            return None
        stranger = next((s for s in self.strangers if name and s["label"] == name), self.strangers[0])
        self.strangers.remove(stranger)
        self.looks[oid] = {key: stranger[key] for key in ("length_mm", "width_mm", "color")}
        self.poses[oid] = {key: stranger[key] for key in ("x_mm", "y_mm", "yaw_deg")}
        return stranger

    # ---- the camera -------------------------------------------------------------------------
    def scene(self):
        out = [dict(**pose, **{k: self.look_of(oid)[k] for k in ("length_mm", "width_mm", "color")})
               for oid, pose in self.poses.items()]
        keys = ("x_mm", "y_mm", "yaw_deg", "length_mm", "width_mm", "color")
        out += [{k: s[k] for k in keys} for s in self.strangers]
        return out

    def render(self):
        return desk_local.render_desk(self.scene(), seed=self.rng.randrange(1 << 30))

    def snapshot(self):
        return dict(poses=self.poses, strangers=[{k: (list(v) if k == "color" else v) for k, v in s.items()}
                                                 for s in self.strangers])
