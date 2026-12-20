"""Serve and publish the registered workbench state."""

import json
import os
from contextlib import closing
from pathlib import Path
import sqlite3
import time

import rclpy
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile
from std_msgs.msg import String
from workbench_interfaces.srv import Inventory

from project_a_llm.inventory import execute, initialize, rows, settle

CARRIES = ("pick", "grab", "place", "restore", "tidy")  # these wait for a running arm task; corrections do not
WRITES = (*CARRIES, "move", "set_home", "register", "observe", "remove", "set_owner")


class StateNode(Node):
    def __init__(self):
        super().__init__("workbench_state")
        path = Path(self.declare_parameter("db_path", os.getenv(
            "PROJECT_A_DB", "/mnt/d/Robotics/project_a_ws/data/workbench.sqlite3")).value)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = path.resolve()
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        initialize(self.db)
        self.simulate_motion = self.declare_parameter("simulate_motion", False).value
        self.arm_tracking = self.declare_parameter("arm_tracking", False).value
        self.tracker = None
        self.arm_seen, self.arm_boot = time.monotonic(), None
        self.idle_hold = None  # (held object, since when) while the arm reports IDLE
        if self.arm_tracking:
            if self.simulate_motion:
                raise ValueError('arm_tracking 與 simulate_motion 不可同時開啟')
            from project_a_llm.arm_tracking import ArmTracking
            self.tracker = ArmTracking(self.db)
            self.arm_result = self.create_publisher(String, '/project_a/workbench/arm_result', 100)
            self.create_subscription(String, '/project_a/arm/v1/event', self.track_arm, 100)
            self.create_subscription(String, '/project_a/arm/v1/state', self.arm_heartbeat,
                QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL))
            self.create_timer(1.0, self.arm_watchdog)
        self.publisher = self.create_publisher(
            String, "/project_a/workbench/state",
            QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL))
        self.create_service(Inventory, "/project_a/workbench/inventory", self.handle_request)
        self.version = None
        self.refresh()
        self.create_timer(1.0, self.refresh)

    def arm_heartbeat(self, msg):
        data = json.loads(msg.data)
        if self.arm_boot and self.arm_boot != data['boot_id']:
            self.abandon_arm('ARM_RESTARTED')
        self.arm_seen, self.arm_boot = time.monotonic(), data['boot_id']
        self.follow_gripper(data)

    def follow_gripper(self, data):
        """What an idle arm holds (or not) for 2 s replaces the record of the gripper."""
        if data.get('state') != 'IDLE' or data.get('active_request_id') or self.tracker.busy():
            self.idle_hold = None
            return
        held = data.get('held_object') or None
        if self.idle_hold is None or self.idle_hold[0] != held:
            self.idle_hold = (held, time.monotonic())
        elif time.monotonic() - self.idle_hold[1] >= 2 and self.tracker.reconcile_gripper(held):
            self.refresh(force=True)

    def abandon_arm(self, reason):
        for receipt in self.tracker.abandon(reason):
            self.arm_result.publish(String(data=json.dumps(receipt)))
        self.refresh(force=True)

    def arm_watchdog(self):
        if self.tracker.busy() and time.monotonic()-self.arm_seen > 3:
            self.abandon_arm('ARM_OFFLINE')

    def track_arm(self, msg):
        try:
            receipt = self.tracker.consume(json.loads(msg.data))
            if receipt:
                self.refresh(force=True)
                self.arm_result.publish(String(data=json.dumps(receipt, ensure_ascii=False)))
        except (ValueError, KeyError, TypeError, sqlite3.Error) as error:
            self.get_logger().error('Arm tracking: ' + str(error))

    def refresh(self, force=False):
        version = self.db.execute("PRAGMA data_version").fetchone()[0]
        if force or version != self.version:
            with self.db:
                self.db.execute("BEGIN")
                snapshot = {table: rows(self.db.execute(f"SELECT * FROM {table} ORDER BY 1"))
                            for table in ("objects", "users", "locations")}
                snapshot["database"] = str(self.db_path)
            self.publisher.publish(String(data=json.dumps(snapshot, ensure_ascii=False)))
            self.version = version

    def handle_request(self, req, res):
        try:
            command = {key: getattr(req, key) for key in ("action", "item", "location", "person")}
            if self.tracker and self.tracker.busy() and req.action in CARRIES:
                raise ValueError('手臂正在執行，請等待完成回報；目前可以查詢或更正紀錄。')
            with self.db:
                data = execute(self.db, command, req.text, req.user_id)
                if self.tracker and 'tasks' in data:
                    data['arm_backend'] = 'v1_sim'
                if self.simulate_motion and "tasks" in data:
                    for task in data["tasks"]:
                        settle(self.db, task["object_id"], task["target_location"])
                    data["simulated"] = True
            if req.action in WRITES:
                self.refresh(force=True)  # also before a carry: the arm needs a slot assigned just now
            res.result_json = json.dumps(data, ensure_ascii=False)
            res.ok = True
        except (ValueError, sqlite3.Error) as error:
            res.error = str(error)
        return res


def main():
    rclpy.init()
    node = StateNode()
    try:
        with closing(node.db):
            rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.try_shutdown()




