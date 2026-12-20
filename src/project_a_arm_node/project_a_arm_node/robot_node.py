"""Standalone ROS 2 robot arm node speaking Arm API v1 + embedded LAN API + SQLite sync."""
from contextlib import closing
import importlib
import json
from pathlib import Path
import sqlite3
import threading
import time
from collections import OrderedDict

import rclpy
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile
from std_msgs.msg import String

from project_a_arm_node.driver_base import ArmHardwareDriver, DryRunDriver
from project_a_arm_node.lan_http import LanEventHub, create_lan_http_server
from project_a_arm_node.protocol import DEFAULT_ACTION_TIMEOUT_SEC, LEGACY_COMMAND_TOPIC, PREFIX
from project_a_arm_node.robot_executor import ArmExecutor
from project_a_arm_node.workbench_link import OBJECT_FIELDS, TOPIC as WORKBENCH_STATE_TOPIC


def load_driver(spec, logger, config_path="", driver_kwargs=None):
    """Load `module.path:ClassName` custom TM5 driver or fall back to DryRunDriver."""
    if not spec or spec == "dry_run":
        return DryRunDriver(logger=logger)
    if spec in ("tm5", "real"):
        spec = "project_a_arm_node.tm5_driver:Tm5Driver"
    if ":" not in spec:
        raise ValueError("driver_class must be 'dry_run' or 'package.module:ClassName'")
    mod_name, cls_name = spec.split(":", 1)
    module = importlib.import_module(mod_name)
    cls = getattr(module, cls_name)
    if not isinstance(cls, type) or not issubclass(cls, ArmHardwareDriver):
        raise TypeError(f"{spec} must subclass ArmHardwareDriver")
    if config_path:
        return cls(config_path=config_path, logger=logger, **(driver_kwargs or {}))
    return cls()


def read_sqlite_inventory(db_path):
    """Read current objects + dynamic home_location directly from a SQLite file."""
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        return []
    cols = ", ".join(OBJECT_FIELDS)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(f"SELECT {cols} FROM objects ORDER BY object_id").fetchall()
        return [dict(r) for r in rows]


class StandaloneRobotNode(Node):
    """Robot-side ROS 2 node executing pick/place/handover/store/home over Arm API v1."""

    def __init__(self):
        super().__init__("workbench_arm_robot")
        self.enable_lan_api = bool(self.declare_parameter("enable_lan_api", True).value)
        self.lan_host = str(self.declare_parameter("lan_host", "0.0.0.0").value)
        self.lan_port = int(self.declare_parameter("lan_port", 8769).value)
        self.auth_token = str(self.declare_parameter("auth_token", "").value)
        self.allow_public_ip = bool(self.declare_parameter("allow_public_ip", False).value)
        self.accept_legacy = bool(self.declare_parameter("accept_legacy", False).value)
        requested_simulation = bool(self.declare_parameter("simulated", False).value)
        self.strict_world = bool(self.declare_parameter("strict_world", False).value)
        self.max_past_skew_sec = float(self.declare_parameter("max_past_skew_sec", 10.0).value)
        self.max_future_skew_sec = float(self.declare_parameter("max_future_skew_sec", 2.0).value)
        self.db_path = str(self.declare_parameter("db_path", "").value).strip()
        driver_spec = str(self.declare_parameter("driver_class", "dry_run").value)
        driver_config = str(self.declare_parameter("driver_config", "").value).strip()
        allow_unverified = bool(self.declare_parameter("tm5_allow_unverified", False).value)
        start_armed = bool(self.declare_parameter("tm5_armed", False).value)
        allow_photo = bool(self.declare_parameter("allow_photo", False).value)
        allow_look = bool(self.declare_parameter("allow_look", False).value)
        kwargs = {"allow_unverified": allow_unverified} if driver_config else None
        if driver_config and start_armed:
            kwargs["armed"] = True

        driver = load_driver(
            driver_spec, logger=lambda m: self.get_logger().info(m), config_path=driver_config, driver_kwargs=kwargs
        )
        self.simulated = not driver.is_physical
        if requested_simulation and driver.is_physical:
            raise ValueError("simulated:=true requires a non-physical driver")
        if isinstance(driver, DryRunDriver):
            driver.configure({"strict_world": self.strict_world})

        provider = (lambda: read_sqlite_inventory(self.db_path)) if self.db_path else None
        self.hub = LanEventHub()
        self.events_pub = self.create_publisher(String, PREFIX + "/event", 100)
        self.state_pub = self.create_publisher(
            String,
            PREFIX + "/state",
            QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL),
        )
        self.arm_executor = ArmExecutor(
            driver=driver,
            publish_event=self._on_executor_event,
            simulated=self.simulated,
            max_past_skew_sec=self.max_past_skew_sec,
            max_future_skew_sec=self.max_future_skew_sec,
            inventory_provider=provider,
            allow_photo=allow_photo,
            allow_look=allow_look,
        )
        if hasattr(driver, "on_operator_message"):
            from project_a_arm_node.tm5_driver import OPERATOR_TOPIC
            self.create_subscription(String, OPERATOR_TOPIC, lambda msg: driver.on_operator_message(msg.data), 10)
            self.get_logger().warning(
                f"Real TM5 driver loaded. armed={driver.armed}. Nothing moves until an operator publishes "
                f'{{"action":"arm"}} on {OPERATOR_TOPIC} (scripts/arm_check.sh arm).'
            )
        self._world_initialized = False
        if provider is not None:
            initial_rows = provider()
            if initial_rows:
                self.arm_executor.update_inventory(initial_rows, sync_driver_world=True)
                self._world_initialized = True

        self._legacy_cache = OrderedDict()

        self.create_subscription(
            String, PREFIX + "/command", lambda msg: self._on_ros_msg(msg, False), 10
        )
        self.create_subscription(
            String, PREFIX + "/control", lambda msg: self._on_ros_msg(msg, True), 10
        )
        self.create_subscription(
            String,
            WORKBENCH_STATE_TOPIC,
            self._on_workbench_state,
            QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL),
        )
        if self.accept_legacy:
            self.create_subscription(String, LEGACY_COMMAND_TOPIC, self._on_legacy_msg, 10)

        self.publish_state()
        self.create_timer(0.1, self.publish_state)

    def _on_workbench_state(self, msg):
        try:
            data = json.loads(msg.data)
            objects = data.get("objects")
            if isinstance(objects, list) and objects:
                sync_world = not self._world_initialized
                self.arm_executor.update_inventory(objects, sync_driver_world=sync_world)
                self._world_initialized = True
        except Exception as err:
            self.get_logger().warning(f"Ignored invalid workbench state snapshot: {err}")

    def replace_inventory(self, body):
        objects = body.get("objects")
        if not isinstance(objects, list) or not objects:
            raise ValueError("objects must be a non-empty list")
        sync_world = bool(body.get("sync_world", not self._world_initialized))
        rows = self.arm_executor.update_inventory(objects, sync_driver_world=sync_world)
        self._world_initialized = True
        return {"objects": rows, "received_at": time.time()}

    def _on_executor_event(self, event_dict):
        self.events_pub.publish(String(data=json.dumps(event_dict, ensure_ascii=False)))
        self.hub.record_event(event_dict)

    def _on_ros_msg(self, msg, control):
        try:
            payload = json.loads(msg.data)
        except (ValueError, TypeError) as err:
            self.arm_executor.reject("", "INVALID_JSON", str(err))
            return
        self.arm_executor.submit(payload, control=control)

    def _on_legacy_msg(self, msg):
        try:
            data = json.loads(msg.data)
            api = data.get("api")
            if api not in ("place_object", "return_object"):
                raise ValueError("Unsupported legacy API")
            rid = data["task_id"]
            if not isinstance(rid, str) or not rid.strip():
                raise ValueError("task_id must be non-empty string")
            fp = json.dumps(data, sort_keys=True, ensure_ascii=False)
            if rid in self._legacy_cache and self._legacy_cache[rid][0] == fp:
                cmd = self._legacy_cache[rid][1]
            else:
                args = data["args"]
                if api == "return_object":
                    cmd = {
                        "schema_version": "1.0",
                        "request_id": rid,
                        "command": "store",
                        "sent_at": time.time(),
                        "timeout_sec": DEFAULT_ACTION_TIMEOUT_SEC,
                        "user_id": data.get("user_id", ""),
                        "object_ids": [args["object_id"]],
                    }
                else:
                    cmd = {
                        "schema_version": "1.0",
                        "request_id": rid,
                        "command": "handover",
                        "sent_at": time.time(),
                        "timeout_sec": DEFAULT_ACTION_TIMEOUT_SEC,
                        "user_id": data.get("user_id", ""),
                        "object_id": args["object_id"],
                        "source_location": args["source_location"],
                        "target_location": args["target_location"],
                    }
                if rid not in self._legacy_cache:
                    self._legacy_cache[rid] = (fp, cmd)
                if len(self._legacy_cache) > 1024:
                    self._legacy_cache.popitem(last=False)
            self.arm_executor.submit(cmd, control=False)
        except (ValueError, TypeError, KeyError) as err:
            self.arm_executor.reject("", "INVALID_LEGACY_COMMAND", str(err))

    def publish_state(self):
        snap = self.arm_executor.snapshot()
        self.hub.record_state(snap)
        self.state_pub.publish(String(data=json.dumps(snap, ensure_ascii=False)))

    def submit_from_lan(self, raw, control=False):
        event = self.arm_executor.submit(raw, control=control)
        status = 409 if event.get("event") == "rejected" else 202
        return status, event

    def configure_driver(self, patch):
        with self.arm_executor.lock:
            if self.arm_executor.active is not None:
                raise ValueError("Cannot reconfigure while task is active")
            if not hasattr(self.arm_executor.driver, "configure"):
                raise ValueError("Active hardware driver does not support runtime config")
            return self.arm_executor.driver.configure(patch)

    def reset_driver_world(self, body):
        with self.arm_executor.lock:
            if self.arm_executor.mode != "IDLE" or self.arm_executor.held_object:
                raise ValueError("Reset requires IDLE state and empty gripper")
            if not hasattr(self.arm_executor.driver, "reset_world"):
                raise ValueError("Active hardware driver does not support world reset")
            mapping = body.get("objects")
            if mapping is not None and not isinstance(mapping, dict):
                raise ValueError("objects must be a mapping")
            unknowns = body.get("unknown_worktop_objects")
            res = self.arm_executor.driver.reset_world(mapping, unknown_worktop_objects=unknowns)
            for oid, loc in res.items():
                self.arm_executor.known_locations[oid] = loc
                if oid in self.arm_executor.inventory_catalog:
                    self.arm_executor.inventory_catalog[oid]["location"] = loc
            return res


def main():
    rclpy.init()
    node = StandaloneRobotNode()
    server = None
    if node.enable_lan_api and node.lan_port > 0:
        is_dry_run = isinstance(node.arm_executor.driver, DryRunDriver)
        server = create_lan_http_server(
            host=node.lan_host,
            port=node.lan_port,
            hub=node.hub,
            submit_fn=node.submit_from_lan,
            mode_label="robot_node:dry_run" if is_dry_run else (
                "robot_node:tm5" if node.arm_executor.driver.__class__.__name__ == "Tm5Driver"
                else "robot_node:hardware"
            ),
            auth_token=node.auth_token,
            allow_public_ip=node.allow_public_ip,
            configure_fn=node.configure_driver if is_dry_run else None,
            reset_world_fn=node.reset_driver_world if is_dry_run else None,
            inventory_get=node.arm_executor.get_inventory_rows,
            inventory_put=node.replace_inventory,
            extra_health_fn=lambda: {
                "simulated": node.simulated,
                "physical_driver": bool(node.arm_executor.driver.is_physical),
            },
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        actual_port = server.server_address[1]
        node.get_logger().info(
            f"Standalone Robot Node ready | LAN API http://{node.lan_host}:{actual_port} "
            f"| simulated={node.simulated} | physical={node.arm_executor.driver.is_physical}"
        )
    else:
        node.get_logger().info("Standalone Robot Node ready (ROS 2 topics only)")

    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    except Exception as err:  # Ctrl+C can also surface as rclpy ExternalShutdownException
        if type(err).__name__ != "ExternalShutdownException":
            raise
    finally:
        node.hub.close()
        if server is not None:
            server.shutdown()
            server.server_close()
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == "__main__":
    main()
