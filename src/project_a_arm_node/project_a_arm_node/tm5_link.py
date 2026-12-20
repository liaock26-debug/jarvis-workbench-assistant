"""Thin transport to the Techman ROS 2 driver (tm2_ros2 / tmr_ros2 `tm_driver` node).

Primary interface (driver.interface = "send_script") -- the one hw3_team16 ran on the lab PC:
- /send_script  tm_msgs/srv/SendScript {string id, string script} -> {bool ok}.  TMscript strings,
  formatted like tm2_ros2's tm_command.cpp builds them (checked against the sources, not memory):
    PTP("CPP",x,y,z,rx,ry,rz,<speed %>,<acc ms>,<blend %>,false)      x..rz in mm / deg
    Line("CAP",x,y,z,rx,ry,rz,<speed mm/s>,<acc ms>,<blend %>,false)
    StopAndClearBuffer()   Pause()   Resume()   Vision_DoJob(job1)
  The reply `ok` only means the Listen node queued the script, NOT that the motion finished, so
  completion is always judged from the robot pose in /feedback_states (tool_pose: metres, radians).
- /set_io  tm_msgs/srv/SetIO: module 0 = control box, 1 = end effector; type 1 = digital out
  (hw3_team16: module=1, type=1, pin=0, state=1.0 close / 0.0 open).
Alternative (driver.interface = "set_positions", not proven on the lab PC): /set_positions with
positions in METRES / RADIANS, acc_time in SECONDS, PTP velocity -> percent = 100 * v / pi; /set_event
STOP=11 / PAUSE=12 / RESUME=13.
"""
import math
import threading
import time

PTP_T = 2
LINE_T = 4
MOTION_CODES = {"PTP_T": PTP_T, "LINE_T": LINE_T}
TYPE_DIGITAL_OUT = 1
EVENT_STOP = 11
EVENT_PAUSE = 12
EVENT_RESUME = 13


def pose_mmdeg_to_si(pose):
    return [v / 1000.0 for v in pose[:3]] + [math.radians(v) for v in pose[3:]]


def ptp_percent_to_velocity(percent):
    """The driver computes percent = int(100 * velocity / pi); invert it."""
    return float(percent) / 100.0 * math.pi


def _nums(pose):
    return ",".join(f"{v:.2f}" for v in pose)


def script_ptp(pose_mmdeg, percent, acc_ms, blend=0):
    return f'PTP("CPP",{_nums(pose_mmdeg)},{max(1, int(round(percent)))},{int(round(acc_ms))},{int(blend)},false)'


def script_line(pose_mmdeg, speed_mm_s, acc_ms, blend=0):
    return f'Line("CAP",{_nums(pose_mmdeg)},{max(1, int(round(speed_mm_s)))},{int(round(acc_ms))},{int(blend)},false)'


def script_stop(level=-1):
    return "StopAndClearBuffer()" if level < 0 else f"StopAndClearBuffer({int(level)})"


SCRIPT_EVENTS = {EVENT_PAUSE: "Pause()", EVENT_RESUME: "Resume()"}


def missing_tm_msgs_message(err=None):
    return ("tm_msgs (Techman ROS 2 messages) not found: source the Techman driver workspace first, "
            "e.g. `source ~/colcon_ws/install/setup.bash` (the workspace where tm_driver was built)"
            + (f" [{err}]" if err else ""))


class TmRosLink:
    """rclpy implementation; owns a private node + executor thread (robot_node spins its own)."""

    def __init__(self, names, service_timeout_sec, node_name="project_a_tm5_link"):
        import rclpy
        from rclpy.executors import SingleThreadedExecutor
        from rclpy.node import Node
        try:
            from tm_msgs.msg import FeedbackState
            from tm_msgs.srv import SetIO
        except ImportError as err:  # pragma: no cover - depends on the site workspace
            raise RuntimeError(missing_tm_msgs_message(err)) from err
        self.interface = names.get("interface", "send_script")
        self.timeout = float(service_timeout_sec)
        if not rclpy.ok():
            rclpy.init()
        self.node = Node(node_name)
        self._clients = {}
        self._types = {"set_io": SetIO}
        self._clients["set_io"] = self.node.create_client(SetIO, names["set_io"])
        try:
            from tm_msgs.srv import SendScript
            self._types["send_script"] = SendScript
            self._clients["send_script"] = self.node.create_client(SendScript, names["send_script"])
        except ImportError as err:  # pragma: no cover
            if self.interface == "send_script":
                raise RuntimeError(missing_tm_msgs_message(f"SendScript missing: {err}")) from err
        try:
            from tm_msgs.srv import SetEvent, SetPositions
            self._types.update(set_positions=SetPositions, set_event=SetEvent)
            self._clients["set_positions"] = self.node.create_client(SetPositions, names["set_positions"])
            self._clients["set_event"] = self.node.create_client(SetEvent, names["set_event"])
        except ImportError as err:  # pragma: no cover
            if self.interface == "set_positions":
                raise RuntimeError(missing_tm_msgs_message(err)) from err
        self.required = (["send_script", "set_io"] if self.interface == "send_script"
                         else ["set_positions", "set_io", "set_event"])
        self._fb_lock = threading.Lock()
        self._fb = None
        self._img = None
        self._img_sub = None
        # The driver publishes reliable depth 1; a reliable depth-10 subscription matches it.
        self.node.create_subscription(FeedbackState, names["feedback"], self._on_feedback, 10)
        self._executor = SingleThreadedExecutor()
        self._executor.add_node(self.node)
        self._thread = threading.Thread(target=self._spin, name="tm5-link", daemon=True)
        self._thread.start()

    def _spin(self):
        try:
            self._executor.spin()
        except Exception:  # pragma: no cover - shutdown race
            pass

    def _on_feedback(self, msg):
        with self._fb_lock:
            self._fb = (time.monotonic(), msg)

    def feedback(self):
        with self._fb_lock:
            return self._fb

    # ---------------------------------------------------------------- camera image (photo command)
    def enable_images(self, topic):
        if self._img_sub is not None:
            return
        from sensor_msgs.msg import Image
        self._img_sub = self.node.create_subscription(Image, topic, self._on_image, 2)

    def _on_image(self, msg):
        with self._fb_lock:
            self._img = (time.monotonic(), msg)

    def latest_image(self):
        with self._fb_lock:
            return self._img

    # ---------------------------------------------------------------- services
    def services_ready(self):
        return not self.missing_services()

    def missing_services(self):
        return [n for n in self.required if n not in self._clients or not self._clients[n].service_is_ready()]

    def _call(self, name, request, timeout=None):
        client = self._clients.get(name)
        if client is None or not client.service_is_ready():
            return None
        future = client.call_async(request)
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while not future.done() and time.monotonic() < deadline:
            time.sleep(0.005)
        if not future.done():
            future.cancel()
            return None
        if future.exception() is not None:
            return False
        return bool(future.result().ok)

    def script(self, text, script_id=""):
        req = self._types["send_script"].Request()
        req.id = str(script_id)  # hw3_team16 left id empty; that is what ran on the lab PC
        req.script = str(text)
        return self._call("send_script", req)

    def positions(self, motion_type, positions_si, velocity, acc_time_s, blend, fine_goal):
        req = self._types["set_positions"].Request()
        req.motion_type = MOTION_CODES[motion_type]
        req.positions = [float(v) for v in positions_si]
        req.velocity = float(velocity)
        req.acc_time = float(acc_time_s)
        req.blend_percentage = int(blend)
        req.fine_goal = bool(fine_goal)
        return self._call("set_positions", req)

    def io(self, module, io_type, pin, state):
        req = self._types["set_io"].Request()
        req.module = int(module)
        req.type = int(io_type)
        req.pin = int(pin)
        req.state = float(state)
        return self._call("set_io", req)

    def event(self, func, arg0=0, arg1=0):
        req = self._types["set_event"].Request()
        req.func = int(func)
        req.arg0 = int(arg0)
        req.arg1 = int(arg1)
        return self._call("set_event", req)

    def close(self):
        try:
            self._executor.shutdown(timeout_sec=1.0)
            self._thread.join(timeout=2.0)
            self.node.destroy_node()
        except Exception:  # pragma: no cover
            pass
