"""Hardware-free model of a Techman controller as seen through the TM ROS 2 driver.

It accepts the same requests as /send_script (TMscript strings: PTP("CPP",..) / Line("CAP",..) in
mm/deg, StopAndClearBuffer(), Pause(), Resume(), Vision_DoJob(job)), /set_io, and the alternative
/set_positions + /set_event (SI units as the real driver expects), moves a simulated TCP at the
commanded speed, publishes FeedbackState-shaped snapshots and
CHECKS every request: pose length, metres vs millimetres, radians vs degrees, the workspace box,
IO pin numbers, acc_time in seconds (not ms), speed ceilings.  Problems are recorded in
`violations` (a test fails if any appear).  It can be told to misbehave with `set_fault(name)`:

  service_timeout  services never answer        reject        services answer ok=false
  motion_error     controller error mid-motion   never_arrive  motion silently stops at 70 %
  feedback_stop    /feedback_states stops        estop         e-stop pressed (motion halts)
  project_stop     TMflow project stops          drop_object   grasp sensor never sees the item
  no_image         Vision_DoJob runs but no camera frame arrives

Used by `fake_tm_driver` (ROS node with the real tm_msgs types) and by in-process unit tests.
"""
import math
import re
import threading
import time
from types import SimpleNamespace

FAULTS = ("none", "service_timeout", "reject", "motion_error", "never_arrive", "feedback_stop",
          "estop", "project_stop", "drop_object", "no_image")
PTP_T, LINE_T = 2, 4
_SCRIPT_MOVE = re.compile(r'^(PTP|Line)\("(CPP|CAP)",([^)]*)\)$')
MAX_PTP_MPS_AT_100 = 1.0  # rough TCP speed of a TM5 PTP move at 100 %


class FakeTmCore:
    def __init__(self, start_pose_mmdeg=(406, -164, 288, 180, 0, 90), limits_mm=None,
                 speed_scale=1.0, gripper=None, rate_hz=100.0):
        self._lock = threading.RLock()
        self.pose = [v / 1000.0 for v in start_pose_mmdeg[:3]] + [math.radians(v) for v in start_pose_mmdeg[3:]]
        self.limits_mm = limits_mm
        self.speed_scale = float(speed_scale)
        self.gripper = gripper or {"module": 1, "pin": 0, "close_state": 1, "sensor_pin": None}
        self.queue = []
        self.current = None
        self.paused = False
        self.e_stop = False
        self.robot_error = False
        self.error_code = 0
        self.project_run = True
        self.svr = True
        self.sct = True
        self.ee_do = [0] * 8
        self.ee_di = [0] * 8
        self.cb_do = [0] * 16
        self.cb_di = [0] * 16
        self.fault = "none"
        self.violations = []
        self.log = []
        self.vision_jobs = []
        self.on_vision_job = None
        self.on_image = None  # called with each world-rendered frame (fake_tm_driver publishes it)
        self.last_image = None
        self.world = None  # optional fake_tm_world.FakeWorld: objects, grasp physics, rendered camera
        self.velocity_fields = True  # False: tcp_speed / joint_vel arrive empty (Ethernet Slave table without them)
        self.moving = False
        self._speed = [0.0] * 6
        self._fb_time = time.monotonic()
        self._dt = 1.0 / rate_hz
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="fake-tm", daemon=True)
        self._thread.start()

    # ---------------------------------------------------------------- faults
    def set_fault(self, name):
        if name not in FAULTS:
            raise ValueError(f"unknown fault {name}; choose {FAULTS}")
        with self._lock:
            self.fault = name
            self.e_stop = name == "estop"
            self.project_run = name != "project_stop"
            self.sct = name != "project_stop"  # stopping the project drops the Listen node connection
            if name == "estop":
                self.queue.clear()
                self.current = None
            if name == "none":
                self.robot_error = False
                self.error_code = 0
            self.log.append(("fault", name))

    def clear_error(self):
        with self._lock:
            self.robot_error = False
            self.error_code = 0

    def shutdown(self):
        self._running = False

    # ---------------------------------------------------------------- requests (driver services)
    def _violation(self, text):
        self.violations.append(text)
        self.log.append(("violation", text))

    def positions(self, motion_type, positions, velocity, acc_time, blend, fine_goal, _from_script=False):
        """Return True/False like the driver, or None when the service would not answer."""
        with self._lock:
            if not _from_script:
                if self.fault == "service_timeout":
                    return None
                if self.fault == "reject" or not self.sct:
                    return False
            if not self.project_run:
                return False
            p = list(positions)
            if motion_type not in (PTP_T, LINE_T):
                self._violation(f"unsupported motion_type {motion_type}")
                return False
            if len(p) != 6 or not all(math.isfinite(v) for v in p):
                self._violation(f"pose must be 6 finite values, got {p}")
                return False
            if any(abs(v) > 1.5 for v in p[:3]):
                self._violation(f"xyz {p[:3]} looks like millimetres; the driver wants metres")
                return False
            if any(abs(v) > 2 * math.pi + 1e-6 for v in p[3:]):
                self._violation(f"angles {p[3:]} look like degrees; the driver wants radians")
                return False
            mm = [v * 1000 for v in p[:3]]
            if self.limits_mm and not all(
                    self.limits_mm[a][0] - 1e-6 <= mm[i] <= self.limits_mm[a][1] + 1e-6 for i, a in enumerate("xyz")):
                self._violation(f"target {mm} mm outside the workspace box {self.limits_mm}")
                return False
            if not 0.05 <= acc_time <= 5.0:
                self._violation(f"acc_time {acc_time} must be seconds (0.05..5); ms sent by mistake?")
            if motion_type == LINE_T and not 0 < velocity <= 1.0:
                self._violation(f"LINE_T velocity {velocity} m/s out of range")
            if motion_type == PTP_T and not 0 < 100 * velocity / math.pi <= 100:
                self._violation(f"PTP_T velocity {velocity} gives {100 * velocity / math.pi:.0f}% (> 100)")
            if self.e_stop:
                return True  # the driver queues the script; the controller will not move
            self.queue.append({"type": motion_type, "target": p, "vel": float(velocity), "start": None})
            self.log.append(("move", "LINE_T" if motion_type == LINE_T else "PTP_T", [round(v, 1) for v in mm]))
            return True

    def script(self, text):
        """/send_script: parse the TMscript string the way the Listen node would accept it."""
        with self._lock:
            if self.fault == "service_timeout":
                return None
            if self.fault == "reject" or not self.sct:
                return False
            text = str(text).strip()
            self.log.append(("script", text))
            if text.startswith("StopAndClearBuffer("):
                return self.event(11)
            if text == "Pause()":
                return self.event(12)
            if text == "Resume()":
                return self.event(13)
            job = re.fullmatch(r"Vision_DoJob\((\w+)\)", text)
            if job:
                self.vision_jobs.append(job.group(1))
                self.log.append(("vision_job", job.group(1)))
                if self.world is not None and self.fault != "no_image":
                    frame = self.world.capture(self)
                    threading.Timer(0.15, lambda: self._deliver(frame)).start()
                elif self.on_vision_job:
                    self.on_vision_job(job.group(1))
                elif self.fault != "no_image":
                    threading.Timer(0.2, self._publish_test_image).start()
                return True
            m = _SCRIPT_MOVE.match(text)
            if not m:
                self._violation(f"unexpected TMscript {text!r}")
                return False
            func, frame, args = m.groups()
            parts = [a.strip() for a in args.split(",")]
            if ((func, frame) not in (("PTP", "CPP"), ("Line", "CAP")) or len(parts) != 10
                    or parts[9] not in ("true", "false")):
                self._violation(f"malformed motion script {text!r}")
                return False
            try:
                vals = [float(v) for v in parts[:9]]
            except ValueError:
                self._violation(f"non-numeric motion script {text!r}")
                return False
            pose, speed, acc_ms, blend = vals[:6], vals[6], vals[7], vals[8]
            if func == "PTP" and (speed != int(speed) or not 1 <= speed <= 100):
                self._violation(f"PTP speed {speed} must be an integer percent 1..100")
            if func == "Line" and not 1 <= speed <= 1000:
                self._violation(f"Line speed {speed} must be mm/s (1..1000)")
            if not 20 <= acc_ms <= 5000:
                self._violation(f"acc time {acc_ms} must be milliseconds in TMscript (20..5000)")
            if not 0 <= blend <= 100:
                self._violation(f"blend {blend} must be 0..100 %")
            if all(abs(v) < 2.0 for v in pose[:3]) and any(pose[:3]):
                self._violation(f"pose {pose[:3]} looks like metres; TMscript wants millimetres")
                return False
            si = [v / 1000.0 for v in pose[:3]] + [math.radians(v) for v in pose[3:]]
            if func == "Line":
                vel = speed / 1000.0
            else:
                vel = speed / 100.0 * math.pi
            return self.positions(LINE_T if func == "Line" else PTP_T, si, vel, acc_ms / 1000.0, int(blend), False,
                                  _from_script=True)

    def io(self, module, io_type, pin, state):
        with self._lock:
            if self.fault == "service_timeout":
                return None
            if self.fault == "reject":
                return False
            if module not in (0, 1):
                self._violation(f"IO module {module} must be 0 (control box) or 1 (end effector)")
                return False
            if io_type != 1:
                self._violation(f"IO type {io_type}: only digital out (1) is expected from the arm node")
            outs = self.ee_do if module == 1 else self.cb_do
            if not 0 <= pin < len(outs):
                self._violation(f"IO pin {pin} does not exist on module {module}")
                return False
            if state not in (0.0, 1.0):
                self._violation(f"digital IO state {state} must be 0 or 1")
            outs[pin] = 1 if state else 0
            self.log.append(("io", module, pin, outs[pin]))
            if self.world is not None and module == self.gripper["module"] and pin == self.gripper["pin"]:
                self.world.on_gripper(self)
            self._update_sensor()
            return True

    def event(self, func, arg0=0, arg1=0):
        with self._lock:
            if self.fault == "service_timeout":
                return None
            if self.fault == "reject":
                return False
            if func == 11:
                self.queue.clear()
                self.current = None
                self.paused = False
                self.log.append(("event", "stop"))
            elif func == 12:
                self.paused = True
                self.log.append(("event", "pause"))
            elif func == 13:
                self.paused = False
                self.log.append(("event", "resume"))
            else:
                self._violation(f"unexpected set_event func {func}")
                return False
            return True

    def _deliver(self, frame):
        self.last_image = (time.monotonic(), frame)
        if self.on_image:
            self.on_image(frame)

    def _publish_test_image(self):
        self.last_image = (time.monotonic(), make_test_image())

    # ---------------------------------------------------------------- simulation
    def gripper_closed(self):
        g = self.gripper
        outs = self.ee_do if g["module"] == 1 else self.cb_do
        return outs[g["pin"]] == g["close_state"]

    def _update_sensor(self):
        pin = self.gripper.get("sensor_pin")
        if pin is not None:
            if self.world is not None:
                held = self.world.sensor_holding()
            else:
                held = self.gripper_closed()
            self.ee_di[pin] = 1 if (held and self.fault != "drop_object") else 0

    def _loop(self):
        last = time.monotonic()
        while self._running:
            time.sleep(self._dt)
            now = time.monotonic()
            self.step(now - last)
            last = now

    def step(self, dt):
        with self._lock:
            self._update_sensor()
            if self.fault != "feedback_stop":
                self._fb_time = time.monotonic()
            self._speed = [0.0] * 6
            if self.current is None and self.queue:
                self.current = self.queue.pop(0)
                self.current["origin"] = list(self.pose)
                self.current["done"] = 0.0
            cur = self.current
            if cur is None or self.paused or self.e_stop or self.robot_error or not self.project_run:
                self.moving = False
                return
            dist = math.dist(cur["origin"][:3], cur["target"][:3])
            mps = cur["vel"] if cur["type"] == LINE_T else cur["vel"] / math.pi * MAX_PTP_MPS_AT_100
            mps = max(mps, 1e-4) * self.speed_scale
            frac_step = 1.0 if dist < 1e-6 else (mps * dt) / dist
            frac_step = max(frac_step, dt * self.speed_scale / 5.0) if dist < 1e-3 else frac_step
            new_done = min(1.0, cur["done"] + frac_step)
            if self.fault == "never_arrive" and new_done >= 0.7:
                new_done = 0.7
                self.current = None
                self.queue.clear()
            if self.fault == "motion_error" and new_done >= 0.4:
                self.robot_error = True
                self.error_code = 0x0000_9A01
                self.log.append(("controller_error", self.error_code))
            prev = list(self.pose)
            self.pose = [o + (t - o) * new_done for o, t in zip(cur["origin"], cur["target"])]
            self._speed = [(a - b) / max(dt, 1e-6) for a, b in zip(self.pose, prev)]
            self.moving = new_done < 1.0
            if self.current is cur:
                cur["done"] = new_done
                if new_done >= 1.0:
                    self.current = None
            if self.world is not None:
                self.world.on_step(self)

    def feedback(self):
        """FeedbackState-shaped snapshot plus its timestamp; timestamp freezes on feedback_stop."""
        with self._lock:
            msg = SimpleNamespace(
                is_svr_connected=self.svr, is_sct_connected=self.sct,
                tool_pose=list(self.pose), tool0_pose=list(self.pose),
                tcp_speed=list(self._speed) if self.velocity_fields else [],
                joint_vel=list(self._speed) if self.velocity_fields else [],
                joint_pos=[0.0] * 6,
                robot_link=True, is_data_table_correct=True, robot_error=self.robot_error,
                project_run=self.project_run, project_pause=self.paused, safetyguard_a=False,
                e_stop=self.e_stop, error_code=self.error_code,
                error_content="fake controller error" if self.robot_error else "",
                ee_digital_output=list(self.ee_do), ee_digital_input=list(self.ee_di),
                cb_digital_output=list(self.cb_do), cb_digital_input=list(self.cb_di),
            )
            return self._fb_time, msg

    def pose_mmdeg(self):
        with self._lock:
            return [v * 1000 for v in self.pose[:3]] + [math.degrees(v) for v in self.pose[3:]]


def make_test_image(width=64, height=48):
    """A sensor_msgs/Image-shaped bgr8 test pattern (blue-green gradient with a red square)."""
    data = bytearray()
    for y in range(height):
        for x in range(width):
            red = 255 if width // 3 < x < width // 2 and height // 3 < y < height // 2 else 0
            data += bytes((int(255 * x / width), int(255 * y / height), red))  # B, G, R
    return SimpleNamespace(width=width, height=height, step=width * 3, encoding="bgr8", data=bytes(data))


class FakeLink:
    """In-process stand-in for TmRosLink (same methods), backed by a FakeTmCore."""

    def __init__(self, core):
        self.core = core

    def feedback(self):
        t, msg = self.core.feedback()
        return t, msg

    def services_ready(self):
        return True

    def missing_services(self):
        return []

    def positions(self, motion_type, positions_si, velocity, acc_time_s, blend, fine_goal):
        return self.core.positions(PTP_T if motion_type == "PTP_T" else LINE_T, positions_si, velocity,
                                   acc_time_s, blend, fine_goal)

    def io(self, module, io_type, pin, state):
        return self.core.io(module, io_type, pin, state)

    def script(self, text, script_id=""):
        return self.core.script(text)

    def enable_images(self, topic):
        self.image_topic = topic

    def latest_image(self):
        return getattr(self.core, "last_image", None)

    def event(self, func, arg0=0, arg1=0):
        return self.core.event(func, arg0, arg1)

    def close(self):
        self.core.shutdown()


def check_motion_order(log, gripper_pin, close_state=1):
    """Assert the physical order approach -> descend -> close -> lift -> move -> descend -> open -> retreat.

    Returns a list of problems (empty = fine).  The gripper closes only right after a straight-down move
    (XY unchanged, PTP or Line) and opens on an item only right after a straight-down move.
    """
    problems = []
    last_move = None
    prev_target = None
    closed = False
    for entry in log:
        if entry[0] == "move":
            _kind, kind, target = entry
            last_move = (kind, prev_target, target)
            prev_target = target
        elif entry[0] == "io" and entry[2] == gripper_pin:
            going_down = (last_move is not None and last_move[1] is not None
                          and math.dist(last_move[2][:2], last_move[1][:2]) < 1.0
                          and last_move[2][2] < last_move[1][2] - 1)
            want_close = entry[3] == close_state
            if want_close and not going_down:
                problems.append(f"gripper closed without a preceding descend (last move {last_move})")
            if want_close:
                closed = True
            elif closed and not going_down:
                problems.append(f"gripper opened while not lowered onto a place pose (last move {last_move})")
            elif not want_close:
                closed = False
    return problems
