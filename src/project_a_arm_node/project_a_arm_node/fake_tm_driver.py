"""Fake Techman `tm_driver` ROS 2 node: same services/topic names and tm_msgs types, no robot.

  ros2 run project_a_arm_node fake_tm_driver --ros-args -p config:=/path/tm5_site.json [-p speed_scale:=5.0]

Offers /send_script (TMscript), /set_io, /set_positions, /set_event, publishes /feedback_states and
/tool_pose (20 Hz) using FakeTmCore, which checks units, limits, pins and records the motion log; a
`Vision_DoJob(job1)` script publishes a small test picture on /techman_image like the TA camera node.
Make it misbehave at runtime:
  ros2 topic pub --once /fake_tm/control std_msgs/msg/String '{data: "{\\"fault\\": \\"feedback_stop\\"}"}'
Faults: none, service_timeout, reject, motion_error, never_arrive, feedback_stop, estop, project_stop,
drop_object, no_image.  `{"report": true}` publishes the violation list and motion log on /fake_tm/report.
With `-p world:=<json>` (fake_tm_world.FakeWorld: {"calibration": {"pixels", "table_mm", "pose"},
"objects": {id: {x, y, z, length, width, yaw, color}}, "yaw_offset_deg"}) the gripper really grasps and
carries objects and every Vision_DoJob publishes the rendered desk (rgb8).  `{"world_schedule":
[[when, n, action, {kw}], ...]}` injects failures (see fake_tm_world); the report then includes the world.
Requires tm_msgs (the real driver workspace, or the copy built for tests).
"""
import json
import time

import rclpy
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from rcl_interfaces.msg import ParameterDescriptor
from rclpy.node import Node
from std_msgs.msg import String

from project_a_arm_node.fake_tm_core import FakeTmCore
from project_a_arm_node.tm5_config import MODULES, load_config


class FakeTmDriverNode(Node):
    def __init__(self):
        super().__init__("tm_driver")
        from tm_msgs.msg import FeedbackState
        from tm_msgs.srv import SendScript, SetEvent, SetIO, SetPositions
        from geometry_msgs.msg import PoseStamped
        from sensor_msgs.msg import Image
        self._FeedbackState = FeedbackState
        self._PoseStamped = PoseStamped
        self._Image = Image
        config_path = str(self.declare_parameter("config", "").value)
        anytype = ParameterDescriptor(dynamic_typing=True)
        speed_scale = float(self.declare_parameter("speed_scale", 1.0, anytype).value)
        self.hang_sec = float(self.declare_parameter("hang_sec", 5.0, anytype).value)
        world_path = str(self.declare_parameter("world", "").value)
        start, limits, gripper = [406, -164, 288, 180, 0, 90], None, None
        if config_path:
            cfg = load_config(config_path)
            start, limits = cfg["home"], cfg["workspace_limits_mm"]
            g = cfg["gripper"]
            sensor = g["grasp_sensor"]
            gripper = {"module": MODULES[g["module"]], "pin": g["pin"], "close_state": g["close_state"],
                       "sensor_pin": sensor["pin"] if sensor else None}
        self.core = FakeTmCore(start_pose_mmdeg=start, limits_mm=limits, speed_scale=speed_scale, gripper=gripper)
        group = ReentrantCallbackGroup()
        self.create_service(SendScript, "send_script", self._script, callback_group=group)
        self.create_service(SetPositions, "set_positions", self._positions, callback_group=group)
        self.create_service(SetIO, "set_io", self._io, callback_group=group)
        self.create_service(SetEvent, "set_event", self._event, callback_group=group)
        self.fb_pub = self.create_publisher(FeedbackState, "feedback_states", 1)
        self.pose_pub = self.create_publisher(PoseStamped, "tool_pose", 1)
        self.image_pub = self.create_publisher(Image, "techman_image", 2)
        self.core.on_vision_job = self._vision_job
        if world_path:
            self.core.world = self._load_world(world_path)
            self.core.on_image = self._publish_frame
        self.report_pub = self.create_publisher(String, "/fake_tm/report", 10)
        self.create_subscription(String, "/fake_tm/control", self._control, 10, callback_group=group)
        self.create_timer(0.05, self._publish, callback_group=group)
        self.get_logger().info(f"FAKE tm_driver up (no robot). config={config_path or 'none'} speed x{speed_scale}")

    def _answer(self, result, response):
        if result is None:  # simulate a driver that never answers
            time.sleep(self.hang_sec)
            result = False
        response.ok = bool(result)
        return response

    def _positions(self, req, res):
        return self._answer(self.core.positions(req.motion_type, list(req.positions), req.velocity,
                                                req.acc_time, req.blend_percentage, req.fine_goal), res)

    def _script(self, req, res):
        return self._answer(self.core.script(req.script), res)

    def _vision_job(self, job):
        if self.core.fault == "no_image":
            return
        from project_a_arm_node.fake_tm_core import make_test_image
        import threading

        def publish():
            pic = make_test_image(160, 120)
            m = self._Image()
            m.header.stamp = self.get_clock().now().to_msg()
            m.header.frame_id = "tm_camera"
            m.width, m.height, m.step, m.encoding = pic.width, pic.height, pic.step, pic.encoding
            m.data = pic.data
            self.image_pub.publish(m)
            self.core.last_image = (time.monotonic(), pic)
        threading.Timer(0.3, publish).start()

    @staticmethod
    def _load_world(path):
        from project_a_arm_node import tm5_perception as tp
        from project_a_arm_node.fake_tm_world import FakeWorld
        with open(path, encoding="utf-8") as fh:
            spec = json.load(fh)
        cal = spec["calibration"]
        matrix = tp.Homography.load(cal).H
        return FakeWorld(matrix, cal["pose"], spec.get("objects") or {},
                         size=tuple(cal.get("image_size") or (640, 480)),
                         yaw_offset_deg=float(spec.get("yaw_offset_deg", 0.0)))

    def _publish_frame(self, pic):
        m = self._Image()
        m.header.stamp = self.get_clock().now().to_msg()
        m.header.frame_id = "tm_camera"
        m.width, m.height, m.step, m.encoding = pic.width, pic.height, pic.step, pic.encoding
        m.data = pic.data
        self.image_pub.publish(m)

    def _io(self, req, res):
        return self._answer(self.core.io(req.module, req.type, req.pin, req.state), res)

    def _event(self, req, res):
        return self._answer(self.core.event(req.func, req.arg0, req.arg1), res)

    def _control(self, msg):
        try:
            data = json.loads(msg.data)
            if "fault" in data:
                self.core.set_fault(data["fault"])
                self.get_logger().warning(f"fault -> {data['fault']}")
            if data.get("clear_error"):
                self.core.clear_error()
            if data.get("clear_log"):
                self.core.log.clear()
                self.core.violations.clear()
            world = self.core.world
            for item in data.get("world_schedule") or []:
                when, n, action = item[:3]
                world.schedule(when, n, action, **(item[3] if len(item) > 3 else {}))
            if "world_objects" in data and world is not None:
                world.objects.clear()
                world.held = None
                for oid, o in data["world_objects"].items():
                    world.add(oid, **o)
            if data.get("report"):
                rep = {"violations": self.core.violations, "log": self.core.log, "pose_mmdeg": self.core.pose_mmdeg()}
                if world is not None:
                    rep["world"] = {"objects": world.objects, "held": world.held,
                                    "events": [list(map(str, e)) for e in world.events]}
                self.report_pub.publish(String(data=json.dumps(rep)))
        except (ValueError, TypeError, AttributeError) as err:
            self.get_logger().error(f"bad /fake_tm/control message: {err}")

    def _publish(self):
        if self.core.fault == "feedback_stop":
            return
        _t, f = self.core.feedback()
        m = self._FeedbackState()
        m.header.stamp = self.get_clock().now().to_msg()
        for name in ("is_svr_connected", "is_sct_connected", "robot_link", "is_data_table_correct", "robot_error",
                     "project_run", "project_pause", "safetyguard_a", "e_stop"):
            setattr(m, name, bool(getattr(f, name)))
        m.error_code = int(f.error_code)
        m.error_content = f.error_content
        m.tool_pose, m.tool0_pose = list(f.tool_pose), list(f.tool0_pose)
        m.tcp_speed, m.joint_vel, m.joint_pos = list(f.tcp_speed), list(f.joint_vel), list(f.joint_pos)
        m.ee_digital_output = list(f.ee_digital_output)
        m.ee_digital_input = list(f.ee_digital_input)
        m.cb_digital_output = list(f.cb_digital_output)
        m.cb_digital_input = list(f.cb_digital_input)
        self.fb_pub.publish(m)
        p = self._PoseStamped()
        p.header.stamp = m.header.stamp
        p.header.frame_id = "base"
        p.pose.position.x, p.pose.position.y, p.pose.position.z = (float(v) for v in f.tool_pose[:3])
        p.pose.orientation.w = 1.0  # orientation not modelled
        self.pose_pub.publish(p)


def main():
    rclpy.init()
    node = FakeTmDriverNode()
    executor = MultiThreadedExecutor(num_threads=4)
    executor.add_node(node)
    try:
        executor.spin()
    except KeyboardInterrupt:
        pass
    finally:
        node.core.shutdown()
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == "__main__":
    main()
