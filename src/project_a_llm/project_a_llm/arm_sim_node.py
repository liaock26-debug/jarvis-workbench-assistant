"""ROS arm API simulator plus an offline local 3D dashboard. Never drives hardware."""
import json
import os
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from urllib.request import ProxyHandler, Request, build_opener
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, DurabilityPolicy
from std_msgs.msg import String

from project_a_arm_node.protocol import DEFAULT_ACTION_TIMEOUT_SEC
from project_a_llm.arm_sim_core import ArmSimulator, PREFIX, ProtocolError
from project_a_llm import desk_local
from project_a_llm.twin_desk import TwinDesk

CAMERA_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}


def stack_chat_port():
    """The chat port the launcher actually chose (run_demo.sh --camera exports PROJECT_A_STACK_INFO)."""
    try:
        with open(os.getenv("PROJECT_A_STACK_INFO", ""), encoding="utf-8") as handle:
            return int(json.load(handle)["chat_port"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def deliver_sim_photo(path=None, port=None, opener=None):
    """Send the configured simulated camera image to the chat node, like the real receiver does.

    PROJECT_A_SIM_CAMERA_IMAGE names an image file and is re-read on every photo, so a scenario
    can swap the picture between scans.
    """
    path = path if path is not None else os.getenv("PROJECT_A_SIM_CAMERA_IMAGE", "").strip()
    if not path:
        return dict(delivered=False, reason="PROJECT_A_SIM_CAMERA_IMAGE is not set")
    mime = CAMERA_TYPES.get(os.path.splitext(path)[1].lower())
    if mime is None:
        return dict(delivered=False, reason="simulated camera image must be .jpg, .png or .webp")
    try:
        with open(path, "rb") as handle:
            image = handle.read(8 * 1024 * 1024 + 1)
    except OSError as error:
        return dict(delivered=False, reason=f"cannot read simulated camera image: {error.strerror}")
    if not image or len(image) > 8 * 1024 * 1024:
        return dict(delivered=False, reason="simulated camera image is empty or larger than 8 MB")
    port = port or int(os.getenv("PROJECT_A_CHAT_PORT") or os.getenv("CHAT_PORT") or stack_chat_port() or 8767)
    request = Request(f"http://127.0.0.1:{port}/api/camera", data=image, method="POST",
                      headers={"Content-Type": mime, "X-Camera-Source": "arm_sim"})
    try:
        with (opener or build_opener(ProxyHandler({}))).open(request, timeout=4) as response:
            return dict(delivered=response.status == 200, size=len(image), port=port)
    except OSError as error:
        return dict(delivered=False, size=len(image), reason=f"chat node did not accept the image: {error}")


def deliver_twin_photo(image, port=None, opener=None):
    """Post the twin desk camera's rendered PNG to the chat node (source "arm_sim_twin")."""
    port = port or int(os.getenv("PROJECT_A_CHAT_PORT") or os.getenv("CHAT_PORT") or stack_chat_port() or 8767)
    request = Request(f"http://127.0.0.1:{port}/api/camera", data=image, method="POST",
                      headers={"Content-Type": "image/png", "X-Camera-Source": "arm_sim_twin"})
    try:
        with (opener or build_opener(ProxyHandler({}))).open(request, timeout=4) as response:
            return dict(delivered=response.status == 200, size=len(image), port=port, source="arm_sim_twin")
    except OSError as error:
        return dict(delivered=False, size=len(image), reason=f"chat node did not accept the image: {error}")


class ArmSimNode(Node):
    def __init__(self):
        super().__init__("workbench_arm_sim")
        self.port = self.declare_parameter("port", 8768).value
        self.accept_legacy = self.declare_parameter("accept_legacy", False).value
        self.lock = threading.RLock()
        self.events_pub = self.create_publisher(String, PREFIX + "/event", 100)
        self.state_pub = self.create_publisher(String, PREFIX + "/state",
            QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL))
        self.camera_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sim_camera")
        self.desk = TwinDesk()
        self.engine = ArmSimulator(self.publish_event, camera=self.take_photo)
        self.latest_snapshot = None
        self.legacy = OrderedDict()
        self.create_subscription(String, PREFIX + "/command", lambda m: self.receive(m, False), 10)
        self.create_subscription(String, PREFIX + "/control", lambda m: self.receive(m, True), 10)
        self.create_subscription(String, "/project_a/workbench/state", self.receive_world,
            QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL))
        if self.accept_legacy:
            self.create_subscription(String, "/project_a/arm/command", self.receive_legacy, 10)
        self.create_timer(0.02, self.tick)
        self.create_timer(0.1, self.publish_state)

    def take_photo(self, request):
        """A configured picture file wins (scenarios); otherwise the twin desk camera renders the world."""
        if os.getenv("PROJECT_A_SIM_CAMERA_IMAGE", "").strip() or not desk_local.available():
            return self.camera_pool.submit(deliver_sim_photo)
        with self.lock:
            self.desk.sync(self.engine.objects)
            image = self.desk.render()
        return self.camera_pool.submit(deliver_twin_photo, image)

    def mirror_strangers(self):
        """The arm's own store scan reports unregistered desk objects too (same list as the camera's)."""
        self.engine.unknown_worktop_objects = [
            {"label": s["label"] or s["id"], "location": "Workbrench"} for s in self.desk.strangers]

    def desk_action(self, data):
        if "drop" in data:
            spec = data["drop"] if isinstance(data["drop"], dict) else {"label": str(data["drop"])}
            stranger = self.desk.drop(spec.get("label", ""), spec.get("look"), spec.get("x_mm"), spec.get("y_mm"),
                                      spec.get("yaw_deg"))
            if stranger is None:
                raise ValueError("desk is full")
            self.mirror_strangers()
            return dict(ok=True, dropped=stranger)
        if "scatter" in data:
            if self.engine.active or self.engine.held_object:
                raise ValueError("scatter only while the arm is idle with an empty gripper")
            moved = self.desk.scatter(self.engine.objects, [str(o) for o in data["scatter"]][:12])
            self.engine.world_used = True
            return dict(ok=True, scattered=moved)
        if data.get("clear"):
            self.desk.clear()
            self.mirror_strangers()
            return dict(ok=True)
        raise ValueError("desk action must be drop, scatter or clear")

    def publish_event(self, event):
        self.events_pub.publish(String(data=json.dumps(event, ensure_ascii=False)))

    def receive(self, message, control):
        with self.lock:
            try:
                self.engine.submit(json.loads(message.data), control)
            except (ValueError, TypeError) as error:
                self.engine.reject("", "INVALID_JSON", str(error))

    def receive_world(self, message):
        try:
            data = json.loads(message.data)
            objects = {o["object_id"]: o["location"] for o in data["objects"]}
            with self.lock:
                self.engine.update_catalog(data["objects"])
                self.latest_snapshot = objects
                # Only initialize an unused world; later snapshots never teleport objects.
                if not self.engine.world_used and not self.engine.active:
                    self.engine.reset_world(objects)
                else:
                    # Newly registered items (e.g. from a desk photo) appear where the DB says.
                    added = self.engine.adopt_objects(data["objects"])
                    names = {o["object_id"]: o.get("name", "") for o in data["objects"]}
                    for oid in added:
                        if self.engine.objects.get(oid) == "Workbrench" and self.desk.claim(oid, names.get(oid)):
                            self.mirror_strangers()
        except (ValueError, TypeError, KeyError) as error:
            self.get_logger().warning("World snapshot not imported: " + str(error))

    def receive_legacy(self, message):
        with self.lock:
            try:
                data = json.loads(message.data)
                if data["api"] not in ("place_object", "return_object"):
                    raise ValueError("Unsupported legacy API")
                rid = data["task_id"]
                if not isinstance(rid, str):
                    raise ValueError("task_id must be a string")
                fingerprint = json.dumps(data, sort_keys=True, ensure_ascii=False)
                if rid in self.legacy and self.legacy[rid][0] == fingerprint:
                    command = self.legacy[rid][1]
                else:
                    if data["api"] == "return_object":
                        command = dict(
                            schema_version="1.0",
                            request_id=rid,
                            command="store",
                            sent_at=time.time(),
                            timeout_sec=DEFAULT_ACTION_TIMEOUT_SEC,
                            user_id=data.get("user_id", ""),
                            object_ids=[data["args"]["object_id"]],
                        )
                    else:
                        command = dict(
                            schema_version="1.0",
                            request_id=rid,
                            command="handover",
                            sent_at=time.time(),
                            timeout_sec=DEFAULT_ACTION_TIMEOUT_SEC,
                            user_id=data.get("user_id", ""),
                            object_id=data["args"]["object_id"],
                            source_location=data["args"]["source_location"],
                            target_location=data["args"]["target_location"],
                        )
                    if rid not in self.legacy:
                        self.legacy[rid] = (fingerprint, command)
                    if len(self.legacy) > 1024:
                        self.legacy.popitem(last=False)
                self.engine.submit(command)
            except (ValueError, TypeError, KeyError) as error:
                self.engine.reject("", "INVALID_LEGACY_COMMAND", str(error))

    def tick(self):
        with self.lock:
            self.engine.tick()
            self.desk.sync(self.engine.objects)

    def publish_state(self):
        with self.lock:
            self.state_pub.publish(String(data=json.dumps(self.engine.snapshot(), ensure_ascii=False)))

    def snapshot(self):
        with self.lock:
            return dict(**self.engine.snapshot(), events=list(self.engine.events), desk=self.desk.snapshot(),
                        accept_legacy=self.accept_legacy, snapshot_available=self.latest_snapshot is not None)


def make_server(node):
    page = Path(__file__).with_name("arm_sim.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, status, data, content_type="application/json; charset=utf-8"):
            body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def allowed(self):
            hosts = {f"localhost:{node.port}", f"127.0.0.1:{node.port}"}
            return self.headers.get("Host") in hosts and self.headers.get("Origin") in (None, *["http://" + h for h in hosts])

        def do_GET(self):
            if not self.allowed():
                return self.respond(403, {"error": "Local access only"})
            path = urlsplit(self.path).path
            if path == "/":
                return self.respond(200, page, "text/html; charset=utf-8")
            if path == "/api/state":
                return self.respond(200, node.snapshot())
            if path == "/api/desk/photo" and desk_local.available():
                with node.lock:
                    node.desk.sync(node.engine.objects)
                    return self.respond(200, node.desk.render(), "image/png")
            self.respond(404, {"error": "Not found"})

        def do_POST(self):
            if not self.allowed() or self.headers.get("X-Arm-Sim") != "1":
                return self.respond(403, {"error": "Local simulation UI required"})
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 16384:
                    raise ValueError("Invalid request size")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Object required")
                with node.lock:
                    if self.path in ("/api/command", "/api/control"):
                        event = node.engine.submit(data, self.path == "/api/control")
                        return self.respond(409 if event["event"] == "rejected" else 202, event)
                    if self.path == "/api/config":
                        return self.respond(200, dict(config=node.engine.configure(data)))
                    if self.path == "/api/world":
                        if set(data) != {"source"} or data["source"] not in ("demo", "snapshot"):
                            raise ValueError("source must be demo or snapshot")
                        if data["source"] == "snapshot" and node.latest_snapshot is None:
                            raise ValueError("No workbench snapshot received")
                        node.engine.reset_world(node.latest_snapshot if data["source"] == "snapshot" else None)
                        node.desk.clear()
                        node.mirror_strangers()
                        return self.respond(200, {"ok": True})
                    if self.path == "/api/desk":
                        return self.respond(200, node.desk_action(data))
                self.respond(404, {"error": "Not found"})
            except (ValueError, TypeError) as error:
                self.respond(400, dict(error=str(error), code=getattr(error, "code", "INVALID_REQUEST")))

    return ThreadingHTTPServer(("127.0.0.1", node.port), Handler)


def main():
    rclpy.init()
    node = ArmSimNode()
    server = make_server(node)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    node.get_logger().info(f"SIMULATION ONLY: http://localhost:{node.port}; legacy bridge={node.accept_legacy}")
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        node.destroy_node()
        rclpy.try_shutdown()
