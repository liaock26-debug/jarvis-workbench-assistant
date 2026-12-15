"""Main-PC ROS 2 bridge client mirroring remote LAN Arm API v1 & SQLite inventory."""
import json
import threading
import time
import urllib.error
import urllib.request

import rclpy
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile
from std_msgs.msg import String

from project_a_arm_node.protocol import IMMEDIATE_STOP_CONTROLS, LAN_TOKEN_HEADER, PREFIX
from project_a_arm_node.remote_cli import RemoteArmClient
from project_a_arm_node.workbench_link import (
    OBJECT_FIELDS,
    PATH as INVENTORY_PATH,
    TOPIC as WORKBENCH_STATE_TOPIC,
)


class ArmLanClientNode(Node):
    """Bridges local WSL2 `/project_a/arm/v1/*` & SQLite inventory <-> remote Robot PC LAN API.

    Drop-in replacement for `workbench_arm_sim` on the Main Control PC so `workbench_chat`
    and `workbench_state` drive the remote robot across WSL2 NAT / Wi-Fi LAN seamlessly while
    keeping `home_location` and object states synchronized in real time.
    """

    def __init__(self):
        super().__init__("workbench_arm_lan_client")
        self.remote_url = str(
            self.declare_parameter("remote_url", "http://127.0.0.1:8769").value
        ).rstrip("/")
        self.auth_token = str(self.declare_parameter("auth_token", "").value)
        self.poll_interval_sec = float(
            self.declare_parameter("poll_interval_sec", 0.5).value
        )
        self.sync_inventory = bool(
            self.declare_parameter("sync_inventory", True).value
        )

        self.http = RemoteArmClient(self.remote_url, token=self.auth_token, timeout=5.0)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._tx_queue = []
        self._tx_cond = threading.Condition()
        self._cursor_initialized = False
        self._cursor_id = 0
        self._remote_boot_id = None
        self._remote_skew_sec = 0.0
        self._latest_inventory = None
        self._pending_inventory_push = False
        self._inventory_retry_at = 0.0
        self._remote_world_synced = False

        self.events_pub = self.create_publisher(String, PREFIX + "/event", 100)
        self.state_pub = self.create_publisher(
            String,
            PREFIX + "/state",
            QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL),
        )
        self.create_subscription(
            String, PREFIX + "/command", lambda msg: self._enqueue(msg, False), 10
        )
        self.create_subscription(
            String, PREFIX + "/control", lambda msg: self._enqueue(msg, True), 10
        )
        if self.sync_inventory:
            self.create_subscription(
                String,
                WORKBENCH_STATE_TOPIC,
                self._on_workbench_state,
                QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL),
            )

        self._sync_initial()
        self._tx_thread = threading.Thread(target=self._tx_loop, daemon=True)
        self._sse_thread = threading.Thread(target=self._sse_loop, daemon=True)
        self._poll_thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._tx_thread.start()
        self._sse_thread.start()
        self._poll_thread.start()

    def close(self):
        self._stop.set()
        with self._tx_cond:
            self._tx_cond.notify_all()

    def _on_workbench_state(self, msg):
        try:
            data = json.loads(msg.data)
            raw_objs = data.get("objects")
            if not isinstance(raw_objs, list) or not raw_objs:
                return
            cleaned = [
                {k: row.get(k) for k in OBJECT_FIELDS}
                for row in raw_objs
                if isinstance(row, dict) and row.get("object_id")
            ]
            if not cleaned:
                return
            with self._tx_cond:
                self._latest_inventory = cleaned
                self._pending_inventory_push = True
                self._tx_cond.notify()
        except Exception as err:
            self.get_logger().warning(f"Ignored invalid local workbench state: {err}")

    def _push_inventory_if_needed(self):
        with self._tx_cond:
            if not self._pending_inventory_push or not self._latest_inventory:
                return
            rows = list(self._latest_inventory)
            sync_world = not self._remote_world_synced
            self._pending_inventory_push = False
        try:
            status, response = self.http.post(
                INVENTORY_PATH,
                {"objects": rows, "sync_world": sync_world},
            )
            if status == 200:
                with self._tx_cond:
                    self._remote_world_synced = True
                    self._inventory_retry_at = 0.0
                return
            retry = status in (409, 503) or response.get("error") == "Wait for the current task before replacing inventory"
            if not retry:
                self.get_logger().warning(f"Remote inventory update rejected (HTTP {status}): {response.get('error')}")
        except urllib.error.HTTPError as err:
            retry = err.code >= 500
            if not retry and err.code != 404:
                self.get_logger().warning(f"Remote inventory update rejected: {err}")
        except (OSError, ValueError):
            retry = True
        if retry:
            with self._tx_cond:
                self._pending_inventory_push = True
                self._inventory_retry_at = time.monotonic() + max(0.1, self.poll_interval_sec)

    def _emit_stream_wrapper(self, wrapper):
        sid = int(wrapper.get("stream_id", 0))
        ev = wrapper.get("event")
        if not isinstance(ev, dict):
            return
        with self._lock:
            if sid <= self._cursor_id:
                return
            self.events_pub.publish(String(data=json.dumps(ev, ensure_ascii=False)))
            self._cursor_id = sid

    def _emit_state(self, state_dict):
        if not isinstance(state_dict, dict):
            return
        boot = state_dict.get("boot_id")
        if boot and boot != self._remote_boot_id:
            self._remote_boot_id = boot
            with self._tx_cond:
                self._remote_world_synced = False
                if self._latest_inventory is not None:
                    self._pending_inventory_push = True
                    self._tx_cond.notify()
        self.state_pub.publish(String(data=json.dumps(state_dict, ensure_ascii=False)))

    def _sync_initial(self):
        try:
            st = self.http.state(after_stream_id=0)
            with self._lock:
                self._cursor_id = int(st.get("latest_stream_id", 0))
                self._cursor_initialized = True
                self._remote_skew_sec = float(st.get("server_time", time.time())) - time.time()
            if st.get("executor_online") and st.get("state_snapshot"):
                self._emit_state(st["state_snapshot"])
            if abs(self._remote_skew_sec) > 5.0:
                self.get_logger().warning(
                    f"Clock skew between Main PC and Robot PC is {self._remote_skew_sec:+.2f}s! "
                    "Bridge will compensate sent_at automatically, or sync NTP/chrony."
                )
        except Exception as err:
            self.get_logger().warning(f"Initial sync to {self.remote_url} pending: {err}")

    def _catch_up(self):
        with self._lock:
            init = self._cursor_initialized
            cur = self._cursor_id
        st = self.http.state(after_stream_id=cur if init else 0)
        latest_sid = int(st.get("latest_stream_id", 0))
        with self._lock:
            self._remote_skew_sec = float(st.get("server_time", time.time())) - time.time()
        if not init:
            with self._lock:
                self._cursor_id = latest_sid
                self._cursor_initialized = True
        else:
            if latest_sid < cur:
                with self._lock:
                    self._cursor_id = 0
                st = self.http.state(after_stream_id=0)
            for wrapper in st.get("events", []):
                self._emit_stream_wrapper(wrapper)

        if st.get("executor_online") and st.get("state_snapshot"):
            self._emit_state(st["state_snapshot"])

    def _poll_loop(self):
        while not self._stop.is_set():
            try:
                self._catch_up()
            except Exception:
                pass
            self._stop.wait(self.poll_interval_sec)

    def _sse_loop(self):
        while not self._stop.is_set():
            try:
                with self._lock:
                    init = self._cursor_initialized
                if not init:
                    self._catch_up()
                with self._lock:
                    cur = self._cursor_id

                hdrs = {"Accept": "text/event-stream"}
                if self.auth_token:
                    hdrs[LAN_TOKEN_HEADER] = self.auth_token
                req = urllib.request.Request(
                    f"{self.remote_url}/api/arm/v1/stream?after_stream_id={cur}",
                    headers=hdrs,
                )
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    ev_type = None
                    for raw_line in resp:
                        if self._stop.is_set():
                            return
                        line = raw_line.decode("utf-8").rstrip("\r\n")
                        if line.startswith("event:"):
                            ev_type = line[6:].strip()
                        elif line.startswith("data:"):
                            payload = json.loads(line[5:].strip())
                            if ev_type == "arm_event":
                                self._emit_stream_wrapper(payload)
                            elif ev_type == "arm_state":
                                self._emit_state(payload)
            except Exception:
                self._stop.wait(0.4)

    def _enqueue(self, msg, control):
        with self._tx_cond:
            self._tx_queue.append((msg.data, control))
            self._tx_cond.notify()

    def _tx_loop(self):
        while not self._stop.is_set():
            with self._tx_cond:
                if self._stop.is_set():
                    return
                retry_in = self._inventory_retry_at - time.monotonic()
                need_inv = self._pending_inventory_push and retry_in <= 0
                if not self._tx_queue and not need_inv:
                    self._tx_cond.wait(timeout=max(0.1, retry_in) if self._pending_inventory_push else None)
                    continue
                item = self._tx_queue.pop(0) if self._tx_queue else None
            if need_inv:
                self._push_inventory_if_needed()
            if item is not None:
                self._forward_raw(*item)

    def _forward_raw(self, raw_data, control):
        try:
            payload = json.loads(raw_data)
        except (ValueError, TypeError) as err:
            self.get_logger().error(f"Invalid local JSON on {PREFIX}: {err}")
            return

        with self._lock:
            skew = self._remote_skew_sec
        if (
            isinstance(payload, dict)
            and payload.get("command") not in IMMEDIATE_STOP_CONTROLS
            and abs(skew) > 4.0
            and isinstance(payload.get("sent_at"), (int, float))
        ):
            payload = dict(payload, sent_at=float(payload["sent_at"]) + skew)

        path = "/api/arm/v1/control" if control else "/api/arm/v1/command"
        try:
            status, ans = self.http.post(path, payload)
            self._catch_up()
            if status == 503:
                self.get_logger().warning(f"Remote robot executor offline: {ans}")
            elif status == 409 and isinstance(ans, dict) and "boot_id" not in ans:
                self.get_logger().warning(f"Gateway rejected malformed request: {ans}")
        except urllib.error.URLError as err:
            self.get_logger().error(f"Failed forwarding to {self.remote_url}{path}: {err}")
        except Exception as err:
            self.get_logger().error(f"Unexpected bridge error: {err}")


def main():
    rclpy.init()
    node = ArmLanClientNode()
    node.get_logger().info(
        f"Arm LAN Bridge Client active -> {node.remote_url} (mirroring {PREFIX}/* + SQLite inventory)"
    )
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.close()
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == "__main__":
    main()
