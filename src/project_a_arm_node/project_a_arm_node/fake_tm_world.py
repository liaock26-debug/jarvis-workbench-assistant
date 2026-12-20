"""A desk with objects for the fake Techman controller: the gripper really grasps, carries and drops
rectangles, and the eye-in-hand camera renders the desk from wherever the tool stands.

Grasp physics (deliberately strict, so a wrong yaw or offset fails like it would on the real arm):
the gripper closes at an object when the TCP is within `grasp_z_tol` of the object's grasp height, the
fingers' centre line lies within `across_tol` of the object's long axis (and inside its length), the
closing direction is within `yaw_tol` of the object's short axis (elongated objects), and the object is
not wider than the opening.  Released objects stay where the TCP let go.

Failure injection (`schedule(when, n, action, **kw)`; when = "before"/"after" the n-th camera picture,
or "grasp" = the n-th gripper close):
  remove(object_id)                 item taken away by a person
  shift(object_id, dx, dy, dyaw)    item nudged / rotated inside its area
  add(object_id, **shape)           foreign object appears
  slip()                            this grasp closes on nothing
  bad_photo()                       next picture is noise
  drop_in_transit()                 the held item falls once the TCP has carried it 60 mm
"""
import math
import time
from types import SimpleNamespace

from project_a_arm_node import tm5_perception as tp


class FakeWorld:
    def __init__(self, calib_matrix, calib_pose, objects=None, size=(640, 480), yaw_offset_deg=0.0, rz_sign=1.0,
                 opening_mm=60.0, grasp_z_tol=12.0, across_tol=7.0, yaw_tol=22.0, background=(40, 40, 46)):
        self.H = calib_matrix
        self.cal_pose = list(calib_pose)
        self.size = size
        self.yaw_offset = yaw_offset_deg
        self.rz_sign = rz_sign
        self.opening = opening_mm
        self.grasp_z_tol = grasp_z_tol
        self.across_tol = across_tol
        self.yaw_tol = yaw_tol
        self.background = background
        self.objects = {}
        for oid, o in (objects or {}).items():
            self.add(oid, **o)
        self.held = None
        self._grip_rel = None
        self._carry_from = None
        self._was_closed = False
        self._captures = 0
        self._grasps = 0
        self._sched = []
        self._drop_armed = False
        self._bad_photo = False
        self.events = []

    # ------------------------------------------------------------------ setup
    def add(self, oid, x, y, z, length, width, yaw=0.0, color=(220, 200, 40)):
        """yaw = direction of the object's LONG axis (deg, base frame)."""
        self.objects[oid] = {"x": float(x), "y": float(y), "z": float(z), "length": float(length),
                             "width": float(width), "yaw": float(yaw), "color": tuple(color)}

    def schedule(self, when, n, action, **kw):
        """n = absolute count since start, or "+k" = the k-th picture / grasp from now."""
        if isinstance(n, str) and n.startswith("+"):
            n = (self._grasps if when == "grasp" else self._captures) + int(n[1:])
        self._sched.append((when, int(n), action, kw))

    def where(self, oid):
        if oid == self.held:
            return "GRIPPER"
        o = self.objects.get(oid)
        return None if o is None else (round(o["x"], 1), round(o["y"], 1))

    def _run(self, when, n):
        for item in [s for s in self._sched if s[0] == when and s[1] == n]:
            self._sched.remove(item)
            _w, _n, action, kw = item
            self.events.append((when, n, action, kw))
            if action == "remove":
                self.objects.pop(kw["object_id"], None)
            elif action == "shift":
                o = self.objects[kw["object_id"]]
                o["x"] += kw.get("dx", 0.0)
                o["y"] += kw.get("dy", 0.0)
                o["yaw"] += kw.get("dyaw", 0.0)
            elif action == "add":
                kw = dict(kw)
                self.add(kw.pop("object_id"), **kw)
            elif action == "slip":
                return "slip"
            elif action == "bad_photo":
                self._bad_photo = True
            elif action == "drop_in_transit":
                self._drop_armed = True
        return None

    # ------------------------------------------------------------------ physics hooks (called by FakeTmCore)
    @staticmethod
    def _tcp(core):
        return core.pose_mmdeg()

    def on_gripper(self, core):
        closed = core.gripper_closed()
        if closed and not self._was_closed:
            self._grasps += 1
            slip = self._run("grasp", self._grasps) == "slip"
            if self.held is None and not slip:
                self._try_grasp(self._tcp(core))
        elif not closed and self._was_closed and self.held is not None:
            self._release(self._tcp(core))
        self._was_closed = closed

    def _try_grasp(self, tcp):
        closing = tp.norm_yaw(tcp[5] - self.yaw_offset)
        for oid, o in self.objects.items():
            if abs(tcp[2] - o["z"]) > self.grasp_z_tol:
                continue
            a = math.radians(o["yaw"])
            dx, dy = tcp[0] - o["x"], tcp[1] - o["y"]
            along = dx * math.cos(a) + dy * math.sin(a)
            across = -dx * math.sin(a) + dy * math.cos(a)
            elongated = o["length"] > 1.5 * o["width"]
            if elongated:
                if abs(across) > self.across_tol or abs(along) > o["length"] / 2 - 5:
                    continue
                gap = tp.angle_gap(tp.norm_yaw(o["yaw"] + 90.0), closing) % 180
                if min(gap, 180 - gap) > self.yaw_tol:
                    continue
                grip_width = o["width"]
            else:
                if math.hypot(dx, dy) > self.across_tol:
                    continue
                short_gap = tp.angle_gap(tp.norm_yaw(o["yaw"] + 90.0), closing) % 180
                short_gap = min(short_gap, 180 - short_gap)
                if short_gap <= self.yaw_tol:
                    grip_width = o["width"]
                elif short_gap >= 90 - self.yaw_tol:
                    grip_width = o["length"]
                else:
                    grip_width = math.hypot(o["length"], o["width"])
            if grip_width > self.opening:
                continue
            self.held = oid
            self._grip_rel = (o["x"] - tcp[0], o["y"] - tcp[1], o["yaw"] - tcp[5], o["z"] - tcp[2])
            self._carry_from = tcp[:2]
            self.events.append(("grasped", oid))
            return

    def _release(self, tcp, dropped=False):
        o = self.objects[self.held]
        rx, ry, ryaw, rz = self._grip_rel
        o["x"], o["y"], o["yaw"] = tcp[0] + rx, tcp[1] + ry, tcp[5] + ryaw
        o["z"] = tcp[2] + rz if not dropped else o["z"]
        self.events.append(("dropped" if dropped else "released", self.held, round(o["x"]), round(o["y"])))
        self.held = None
        self._drop_armed = False

    def on_step(self, core):
        if self.held is None:
            return
        tcp = self._tcp(core)
        if self._drop_armed and math.dist(tcp[:2], self._carry_from) > 60.0:
            # falls straight down, off any area: put it outside the camera's interest
            self._release(tcp, dropped=True)
        else:
            o = self.objects[self.held]
            rx, ry, ryaw, _rz = self._grip_rel
            o["x"], o["y"], o["yaw"] = tcp[0] + rx, tcp[1] + ry, tcp[5] + ryaw

    def sensor_holding(self):
        return self.held is not None

    # ------------------------------------------------------------------ camera
    def capture(self, core):
        self._captures += 1
        self._run("before", self._captures)
        tcp = self._tcp(core)
        if self._bad_photo:
            self._bad_photo = False
            import numpy as np
            rng = np.random.default_rng(self._captures)
            img = rng.integers(0, 255, (self.size[1], self.size[0], 3)).astype("uint8")
        else:
            matrix = tp.planar_motion(self.H, self.cal_pose, tcp, self.rz_sign)
            calib = tp.Homography(matrix, self.size)
            shapes = [{"x_mm": o["x"], "y_mm": o["y"], "yaw_deg": o["yaw"], "length_mm": o["length"],
                       "width_mm": o["width"], "color": o["color"]}
                      for oid, o in self.objects.items() if oid != self.held]  # the held item is out of view
            img = tp.render(calib, shapes, size=self.size, background=self.background, seed=self._captures)
        self._run("after", self._captures)
        return rgb_to_msg(img)

    def reference(self):
        calib = tp.Homography(self.H, self.size)
        return tp.render(calib, [], size=self.size, background=self.background, seed=999)


def rgb_to_msg(img):
    h, w = img.shape[:2]
    return SimpleNamespace(width=w, height=h, step=w * 3, encoding="rgb8", data=img.tobytes(), stamp=time.monotonic())
