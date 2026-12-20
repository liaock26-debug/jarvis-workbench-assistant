"""Loopback web console for Project A on WSL."""
import json
import logging
import os
import signal
import sqlite3
import subprocess
import threading
import uuid
import time
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlsplit

import rclpy
from ament_index_python.packages import get_package_prefix
from rcl_interfaces.msg import Log
from rclpy.node import Node
from rclpy.parameter import Parameter
from rcl_interfaces.srv import SetParametersAtomically
from rclpy.qos import DurabilityPolicy, QoSProfile
from std_msgs.msg import String
from project_a_llm.speaker_identity import DIRECTION_TOPIC, RECOGNITION_TOPIC, IdentityCache, TOPIC, validate_identity
from project_a_llm.voice_detect_launch import (
    live_settings, voice_detect_command, voice_test_ui_command, windows_inputs, write_live_settings,
    write_profile_map,
)
from project_a_llm.jarvis_tts import (
    DEFAULT_TTS_SETTINGS, TtsSynthesizer, save_tts_settings,
)

NODES = {key: "workbench_" + name for key, name in [
    ("state", "state"), ("chat", "chat"), ("agent", "agent"), ("monitor", "monitor"), ("mock_speech", "mock_speech"), ("microphone", "microphone"), ("speaker", "speaker")]}
STATE = "/project_a/workbench/state"
NODES["mock_speaker"] = "mock_speaker_identity"
NODES["voice_detect"] = "speaker_identity"
NODES["arm_sim"] = "workbench_arm_sim"
NODES["arm_lan"] = "workbench_arm_lan_client"


class Console(Node):
    def __init__(self):
        super().__init__("workbench_admin")
        self.port = self.declare_parameter("port", 8765).value
        self.chat_model = os.getenv("PROJECT_A_CHAT_MODEL", "qwen3.5:4b")
        self.chat_port = self.declare_parameter("chat_port", 8767).value
        self.arm_port = self.declare_parameter("arm_port", 8768).value
        self.lock = threading.RLock()
        self.speaker_operation = threading.Lock()
        self.voice_test_ui_lock = threading.Lock()
        self.voice_test_ui = None
        self.voice_test_ui_url = None
        self.arm_operation = threading.Lock()
        self.db_path = Path(os.getenv("PROJECT_A_DB", "/mnt/d/Robotics/project_a_ws/data/workbench.sqlite3"))
        self.speaker_source = 'manual'
        self.voice_calibration = ""
        self.voice_worker_status = None
        self.voice_active_microphones = []
        self.voice_live_features = None
        self.voice_live_seen = 0.0
        self.children = {}
        self.modes = {}
        self.speaker_config = dict(user_id="", location="", azimuth_deg=0.0)
        self.arm_state = {}
        self.arm_state_seen = 0.0
        self.tts = TtsSynthesizer()
        self.identity = IdentityCache()
        self.identity_parameters = self.create_client(SetParametersAtomically,
            "/mock_speaker_identity/set_parameters_atomically")
        self.chat_parameters = self.create_client(SetParametersAtomically,
            "/workbench_chat/set_parameters_atomically")
        self.create_subscription(String, TOPIC, self.receive_identity, 10)
        self.create_subscription(String, RECOGNITION_TOPIC,
                                 lambda msg: self.receive_identity(msg, 'recognition'), 10)
        self.create_subscription(String, DIRECTION_TOPIC,
                                 lambda msg: self.receive_identity(msg, 'direction'), 10)
        self.mic = {"phase": "offline", "text": ""}
        self.snapshot = None
        self.received = None
        self.events = deque(maxlen=40)
        self.directory = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "project_a/logs"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.arm_bridge_file = self.directory.parent / "arm_bridge.json"
        saved_bridge = {}
        if self.arm_bridge_file.is_file():
            try:
                saved_bridge = json.loads(self.arm_bridge_file.read_text(encoding="utf-8"))
            except Exception:
                saved_bridge = {}
        endpoint_file = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config") / "project_a/arm_endpoint.json"
        try:
            endpoint = json.loads(endpoint_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            endpoint = {}
        remote_url = str(os.getenv("PROJECT_A_ARM_URL") or saved_bridge.get("remote_url")
                         or endpoint.get("remote_url") or "http://127.0.0.1:8769").rstrip("/")
        endpoint_token = endpoint.get("auth_token") if endpoint.get("remote_url") == remote_url else ""
        # Arm linkage is always OFF by default on console startup until explicitly enabled!
        self.arm_bridge = {
            "enabled": False,
            "backend": saved_bridge.get("backend") if saved_bridge.get("backend") in ("lan", "sim_3d") else "lan",
            "remote_url": remote_url,
            "auth_token": str(os.getenv("PROJECT_A_ARM_TOKEN") or endpoint_token or ""),
            "active_url": "",
            "active_token": "",
        }
        self.logs = {}
        for key in NODES:
            logger = logging.getLogger("workbench." + key)
            handler = RotatingFileHandler(self.directory / (key + ".log"), maxBytes=1048576,
                                          backupCount=2, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
            logger.addHandler(handler)
            logger.setLevel(logging.INFO)
            logger.propagate = False
            self.logs[key] = logger
        self.test = self.create_publisher(String, "/project_a/test/utterance", 10)
        self.arm_cmd_pub = self.create_publisher(String, "/project_a/arm/v1/command", 10)
        self.arm_ctrl_pub = self.create_publisher(String, "/project_a/arm/v1/control", 10)
        self.create_subscription(String, STATE, self.update_snapshot, QoSProfile(
            depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL))
        self.create_subscription(String, "/project_a/arm/v1/state", self.receive_arm_state, QoSProfile(
            depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL))
        self.create_subscription(String, "/project_a/agent/result", self.result, 10)
        self.create_subscription(String, "/project_a/chat/trace",
                                 lambda msg: self.logs["chat"].info("TRACE %s", msg.data), 100)
        self.create_subscription(Log, "/rosout", self.roslog, 100)

    def receive_identity(self, msg, feature=None):
        try:
            with self.lock:
                data = json.loads(msg.data)
                if feature:
                    self.identity.update_feature(data, direction=feature == 'direction')
                else:
                    self.identity.update(data)
        except (ValueError, TypeError) as error:
            self.get_logger().warning(str(error))

    def configure_speaker(self, data):
        values = {key: data.get(key) for key in ("user_id", "location", "azimuth_deg")}
        validate_identity(dict(values, timestamp=time.time(), source="mock"))
        values["azimuth_deg"] = float(values["azimuth_deg"])
        with self.lock:
            child = self.children.get("mock_speaker")
            running = child is not None and child.poll() is None
            if not running and NODES["mock_speaker"] in self.get_node_names():
                raise ValueError("外部聲紋節點請由原終端設定")
        if running:
            if not self.identity_parameters.wait_for_service(timeout_sec=2):
                raise ValueError("聲紋參數服務尚未就緒")
            request = SetParametersAtomically.Request()
            request.parameters = [Parameter(key, value=value).to_parameter_msg() for key, value in values.items()]
            future = self.identity_parameters.call_async(request)
            ready = threading.Event()
            future.add_done_callback(lambda _: ready.set())
            if not ready.wait(5):
                self.identity_parameters.remove_pending_request(future)
                raise ValueError("聲紋設定逾時，請核對目前觀測後再操作")
            response = future.result()
            if not response.result.successful:
                raise ValueError(response.result.reason)
        with self.lock:
            self.speaker_config = values
        return dict(ok=True, config=values)

    def update_snapshot(self, msg):
        data = json.loads(msg.data)
        with self.lock:
            self.snapshot = data
            self.received = datetime.now().astimezone().isoformat(timespec="seconds")

    def voice_detect_settings(self):
        _, settings = live_settings()
        with self.lock:
            users = (self.snapshot or {}).get('users', [])
        if not users:
            # The mapping picker must work before the state node publishes a snapshot.
            try:
                with sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True) as db:
                    users = [dict(user_id=row[0], name=row[1])
                             for row in db.execute("SELECT user_id, name FROM users ORDER BY user_id")]
            except sqlite3.Error:
                users = []
        return dict(settings, users=[dict(user_id=u['user_id'], name=u['name']) for u in users])

    def save_profile_map(self, data):
        users = {u['user_id'] for u in self.voice_detect_settings()['users']}
        return write_profile_map(data.get('profile_map'), users)

    def open_voice_test_ui(self):
        with self.voice_test_ui_lock:
            _, settings = live_settings()
            profile_path = subprocess.check_output(
                ["wslpath", "-w", settings["profile_path"]], text=True).strip()
            if self.voice_test_ui and self.voice_test_ui.poll() is None and self.voice_test_ui_url:
                return {"url": self.voice_test_ui_url, "profile_path": profile_path}
            process = subprocess.Popen(voice_test_ui_command(), stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                       errors="replace", start_new_session=True)
            ready = threading.Event()
            address = []
            latest = deque(maxlen=3)
            def read_output():
                with process.stdout:
                    for line in process.stdout:
                        latest.append(line.strip())
                        if line.startswith("麥克風測試台 "):
                            url = urlsplit(line.removeprefix("麥克風測試台 ").strip())
                            if url.scheme == "http" and url.hostname == "127.0.0.1" and url.port:
                                address.append(f"http://127.0.0.1:{url.port}/")
                                ready.set()
                ready.set()
            threading.Thread(target=read_output, daemon=True).start()
            self.voice_test_ui = process
            self.voice_test_ui_url = None
            ready.wait(timeout=30)
            if address and process.poll() is None:
                self.voice_test_ui_url = address[0]
                return {"url": address[0], "profile_path": profile_path}
            self.stop_voice_test_ui()
            raise ValueError("open_test_ui 啟動失敗。 " + " ".join(latest))

    def stop_voice_test_ui(self):
        process = self.voice_test_ui
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def save_voice_detect(self, data):
        with self.speaker_operation:
            restart = data.get('restart', False)
            if not isinstance(restart, bool):
                raise ValueError('restart 須為布林值')
            node = self.report()['nodes']['voice_detect']
            if restart and node['online'] and not node['managed']:
                raise ValueError('外部啟動的聲紋節點請由原終端重啟')
            if restart and node['managed'] and not (data.get('devices') or data.get('device') is not None):
                raise ValueError('套用執行中設定前請指定 Windows 麥克風')
            users = self.voice_detect_settings()['users']
            settings = write_live_settings(data, {u['user_id'] for u in users})
            result = dict(settings, users=users, apply_status='saved')
            if restart and node['managed']:
                try:
                    self.control('voice_detect', 'stop', None)
                    deadline = time.monotonic() + 5
                    while NODES['voice_detect'] in self.get_node_names() and time.monotonic() < deadline:
                        time.sleep(.1)
                    self.control('voice_detect', 'start', None)
                    result['apply_status'] = 'starting'
                except (ValueError, OSError, subprocess.SubprocessError) as error:
                    result.update(apply_status='error', apply_error=str(error))
            return result

    def set_speaker_source(self, source):
        if source not in ('manual', 'mock', 'voice_detect', 'auto'):
            raise ValueError('未知 Jarvis 身分來源')
        with self.speaker_operation:
            chat = self.report()['nodes']['chat']
            chat_running = chat['online'] or chat['managed']
            if chat_running and not chat['managed']:
                raise ValueError('外部啟動的 Jarvis 請從原終端設定 speaker_source')
            if source == 'voice_detect':
                nodes = self.report()['nodes']
                if nodes['mock_speaker']['online'] or nodes['mock_speaker']['managed']:
                    raise ValueError('請先停止模擬聲紋節點')
                if not nodes['voice_detect']['online'] and not nodes['voice_detect']['managed']:
                    config = self.voice_detect_settings()
                    if config['profile_error'] or not config['profile_ids']:
                        raise ValueError(config['profile_error'] or '聲紋 profile 沒有使用者')
                    if config['device'] is None:
                        raise ValueError('請先設定 Windows WASAPI 麥克風編號並儲存')
                    self.control('voice_detect', 'start', None)
            if chat_running:
                if not self.chat_parameters.wait_for_service(timeout_sec=2):
                    raise ValueError('Jarvis 身分參數服務未就緒')
                request = SetParametersAtomically.Request()
                request.parameters = [Parameter('speaker_source', value=source).to_parameter_msg()]
                future = self.chat_parameters.call_async(request)
                ready = threading.Event()
                future.add_done_callback(lambda _: ready.set())
                if not ready.wait(5):
                    self.chat_parameters.remove_pending_request(future)
                    raise ValueError('切換逾時，請查看 Jarvis 狀態')
                response = future.result()
                if response is None or not response.result.successful:
                    raise ValueError('Jarvis 未接受來源切換，請確認已重啟至新版')
            with self.lock:
                self.speaker_source = source
                if chat_running:
                    self.modes['chat'] = 'manual' if source == 'manual' else 'speaker'
        return dict(ok=True, source=source)

    def result(self, msg):
        event = json.loads(msg.data)
        with self.lock:
            self.events.appendleft(event)
        self.logs["agent"].info("RESULT %s", msg.data)

    def receive_arm_state(self, msg):
        try:
            data = json.loads(msg.data)
            if isinstance(data, dict):
                with self.lock:
                    self.arm_state = data
                    self.arm_state_seen = time.monotonic()
        except (ValueError, TypeError):
            pass

    def _any_arm_online_locked(self, names=None):
        if names is not None:
            active_names = names
        else:
            try:
                active_names = set(self.get_node_names())
            except Exception:
                active_names = set()
        for k in ("arm_sim", "arm_lan"):
            ch = self.children.get(k)
            if (ch is not None and ch.poll() is None) or NODES[k] in active_names:
                return True
        return False

    def _save_arm_bridge_prefs(self):
        try:
            payload = {
                "backend": self.arm_bridge["backend"],
                "remote_url": self.arm_bridge["remote_url"],
            }
            self.arm_bridge_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _set_chat_arm_enabled(self, enabled):
        chat = self.report()["nodes"]["chat"]
        if not (chat["online"] or chat["managed"]):
            return
        if not self.chat_parameters.wait_for_service(timeout_sec=2.5):
            return
        req = SetParametersAtomically.Request()
        req.parameters = [Parameter("arm_enabled", value=bool(enabled)).to_parameter_msg()]
        future = self.chat_parameters.call_async(req)
        ready = threading.Event()
        future.add_done_callback(lambda _: ready.set())
        if not ready.wait(4.0):
            self.chat_parameters.remove_pending_request(future)

    def arm_bridge_status(self):
        with self.lock:
            online = (time.monotonic() - self.arm_state_seen) < 3.0 and bool(self.arm_state)
            return {
                "enabled": bool(self.arm_bridge["enabled"]),
                "backend": self.arm_bridge["backend"],
                "remote_url": self.arm_bridge["remote_url"],
                "has_token": bool(self.arm_bridge["auth_token"]),
                "arm": {
                    "online": online,
                    "state": self.arm_state.get("state") if online else None,
                    "phase": self.arm_state.get("phase") if online else None,
                    "held_object": self.arm_state.get("held_object") if online else None,
                    "gripper": self.arm_state.get("gripper") if online else None,
                    "simulated": self.arm_state.get("simulated") if online else None,
                    "physical_driver": self.arm_state.get("physical_driver") if online else None,
                    "error": self.arm_state.get("error") if online else None,
                },
            }

    def probe_arm(self, client):
        from project_a_arm_node.local_panel import read_inventory
        from project_a_arm_node.workbench_link import OBJECT_FIELDS

        now = time.time()
        try:
            status = client.state()
        except Exception as error:
            raise ValueError(f"單節點連線測試失敗（{client.base_url}）：{error}") from error
        snap = status.get("state_snapshot") or {}
        inv_count = None
        inv_match = "unknown"
        try:
            remote = sorted(
                [{field: row[field] for field in OBJECT_FIELDS} for row in client.inventory().get("objects", [])],
                key=lambda row: row["object_id"],
            )
            inv_count = len(remote)
            local = read_inventory(self.db_path)["objects"]
            if not remote:
                inv_match = "remote_empty"
            elif remote == local:
                inv_match = "match"
            else:
                inv_match = "diff"
        except Exception:
            pass
        return {
            "ok": True,
            "remote_url": client.base_url,
            "mode": status.get("mode"),
            "executor_online": bool(status.get("executor_online")),
            "clock_skew_sec": round(float(status.get("server_time", now)) - now, 3),
            "state": snap.get("state"),
            "phase": snap.get("phase"),
            "held_object": snap.get("held_object"),
            "active_request_id": snap.get("active_request_id"),
            "simulated": snap.get("simulated"),
            "remote_inventory_count": inv_count,
            "inventory_match": inv_match,
        }

    @staticmethod
    def _describe_inventory_diff(local, remote, identity_fields):
        local_ids = {r["object_id"]: r for r in local}
        remote_ids = {r["object_id"]: r for r in remote}
        if set(local_ids) != set(remote_ids):
            only_local = sorted(set(local_ids) - set(remote_ids))
            only_remote = sorted(set(remote_ids) - set(local_ids))
            parts = []
            if only_local:
                parts.append("僅主控台有 " + "、".join(only_local))
            if only_remote:
                parts.append("僅 TM5 有 " + "、".join(only_remote))
            return "；".join(parts)
        diffs = []
        for oid in sorted(local_ids):
            l_row, r_row = local_ids[oid], remote_ids[oid]
            if any(l_row[f] != r_row[f] for f in identity_fields):
                diffs.append(
                    f"{oid} 主控台=({l_row['name']},{l_row['owner']}) / TM5=({r_row['name']},{r_row['owner']})"
                )
            elif l_row != r_row:
                diffs.append(
                    f"{oid} 主控台={l_row['location']}(歸位 {l_row['home_location']}) / TM5={r_row['location']}(歸位 {r_row['home_location']})"
                )
        return "；".join(diffs)

    def remote_arm_inventory(self, client, probe, *, pull=False, push=False):
        from project_a_arm_node.local_panel import read_inventory, save_inventory_positions
        from project_a_arm_node.workbench_link import OBJECT_FIELDS

        if (not probe["executor_online"] or probe["state"] != "IDLE"
                or probe["active_request_id"] or probe["held_object"]):
            raise ValueError("等遠端手臂上線、待命且空爪後再同步庫存")
        try:
            local = read_inventory(self.db_path)["objects"]
            if push:
                if not local:
                    raise ValueError("主控台 SQLite 目前沒有任何物品可發布")
                self.publish_arm_inventory(client, local)
                return len(local)
            remote = self.read_arm_inventory(client)
            identity = OBJECT_FIELDS[:3]
            if pull:
                if not remote:
                    raise ValueError("TM5 閘道庫存目前為空（0 件物品），請核對桌面實物後按「將主控台庫存發布至 TM5」")
                if ([tuple(row[field] for field in identity) for row in remote]
                        != [tuple(row[field] for field in identity) for row in local]):
                    diff_text = self._describe_inventory_diff(local, remote, identity)
                    raise ValueError(f"兩端物品 ID、名稱或擁有者不同（{diff_text}），請先核對庫存")
                return save_inventory_positions(self.db_path, remote, entire_snapshot=True)
        except (OSError, KeyError, TypeError, sqlite3.Error) as error:
            raise ValueError(f"庫存同步失敗：{error}") from error
        if not remote:
            raise ValueError("TM5 閘道尚未初始化庫存（遠端為 0 件物品）。核對實物後按「將主控台庫存發布至 TM5」")
        if remote != local:
            diff_text = self._describe_inventory_diff(local, remote, OBJECT_FIELDS[:3])
            raise ValueError(
                f"主控台 SQLite 與 TM5 庫存不同（{diff_text}）。核對實物後按「將 TM5 庫存寫入主控台」或「將主控台庫存發布至 TM5」"
            )

    @staticmethod
    def publish_arm_inventory(client, rows):
        from project_a_arm_node.workbench_link import PATH

        status, reply = client.post(PATH, {"objects": rows, "sync_world": True})
        if status != 200:
            raise ValueError(f"TM5 拒絕庫存快照（HTTP {status}）：{reply.get('error') or '請檢查閘道狀態'}")
        if Console.read_arm_inventory(client) != rows:
            raise ValueError("TM5 的讀回庫存與已發布快照不同")

    @staticmethod
    def read_arm_inventory(client):
        from project_a_arm_node.workbench_link import OBJECT_FIELDS

        data = client.inventory()
        return sorted(
            [{field: row[field] for field in OBJECT_FIELDS} for row in data["objects"]],
            key=lambda row: row["object_id"],
        )

    def edit_workbench_inventory(self, data):
        from project_a_arm_node.local_panel import inventory_revision, read_inventory, save_inventory_positions
        from project_a_arm_node.protocol import STORAGE_SLOTS, TEAM_LOCATIONS
        from project_a_arm_node.remote_cli import RemoteArmClient
        from project_a_arm_node.workbench_link import OBJECT_FIELDS

        action = data.get("action")
        with self.arm_operation:
            local = read_inventory(self.db_path)["objects"]
            with self.lock:
                url = self.arm_bridge["remote_url"]
                token = self.arm_bridge["auth_token"]
                linked = self.arm_bridge["enabled"]
            nodes = self.report()["nodes"]
            linked = linked or any(nodes[key]["online"] or nodes[key]["managed"] for key in ("arm_lan", "arm_sim"))
            client = RemoteArmClient(url, token=token, timeout=3.0)
            if action == "read":
                remote, error = None, ""
                if data.get("compare_remote"):
                    try:
                        remote = self.read_arm_inventory(client)
                    except (OSError, ValueError, TypeError, KeyError) as exc:
                        error = str(exc)
                return {
                    "local": local, "remote": remote, "remote_url": url, "remote_error": error,
                    "local_revision": inventory_revision(local),
                    "remote_revision": inventory_revision(remote) if remote is not None else None,
                    "locations": (*TEAM_LOCATIONS, "UNKNOWN"), "storage_slots": STORAGE_SLOTS,
                    "editable": not linked, "database": str(self.db_path),
                }
            if action not in ("save", "save_and_sync"):
                raise ValueError("未知的庫存校正操作")
            if linked:
                raise ValueError("請等手臂待命、關閉串聯後，再依實物校正庫存")
            revision, changes = data.get("local_revision"), data.get("objects")
            if not isinstance(revision, str) or not isinstance(changes, list):
                raise ValueError("請先重新讀取庫存")
            if any(not isinstance(row, dict) or not {"object_id", "location", "home_location"}.issubset(row)
                   or row["location"] not in (*TEAM_LOCATIONS, "UNKNOWN") for row in changes):
                raise ValueError("請使用有效的收納格、桌面、交付區或未知位置")
            if action == "save_and_sync":
                corrected_ids = {row["object_id"] for row in changes if isinstance(row["object_id"], str)}
                if any(row["location"] == "GRIPPER" and row["object_id"] not in corrected_ids for row in local):
                    raise ValueError("主控台仍有物品登記在夾爪，請依實物校正後重試")
                probe = self.probe_arm(client)
                if (not probe["executor_online"] or probe["state"] != "IDLE"
                        or probe["active_request_id"] or probe["held_object"]):
                    raise ValueError("TM5 必須上線、待命且空爪才能校正庫存")
                remote = self.read_arm_inventory(client)
                if url != data.get("remote_url") or inventory_revision(remote) != data.get("remote_revision"):
                    raise ValueError("遠端設定或庫存剛有變動，請重新讀取再校正")
                fields = OBJECT_FIELDS[:3]
                if remote and [tuple(row[k] for k in fields) for row in remote] != [
                        tuple(row[k] for k in fields) for row in local]:
                    raise ValueError("兩端物品 ID、名稱或擁有者不同，請先核對物品清單")
            if changes:
                saved = save_inventory_positions(self.db_path, changes, expected_revision=revision)
            else:
                if inventory_revision(local) != revision:
                    raise ValueError("主控台庫存剛有變動，請重新讀取再校正")
                saved = 0
            if action == "save":
                return {"saved": saved, "synced": False}
            try:
                updated = read_inventory(self.db_path)["objects"]
                if any(row["location"] == "GRIPPER" for row in updated):
                    raise ValueError("主控台仍有物品登記在夾爪，請依實物校正後重試")
                self.publish_arm_inventory(client, updated)
                if read_inventory(self.db_path)["objects"] != updated:
                    raise ValueError("發布時主控台庫存又有變動，請重新讀取兩端後再同步")
            except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                return {"saved": saved, "synced": False, "sync_error": str(exc)}
            return {"saved": saved, "synced": True}

    def handle_arm_bridge(self, data):
        from project_a_arm_node.protocol import build_command, build_control
        from project_a_arm_node.remote_cli import RemoteArmClient

        action = data.get("action", "")
        if action in ("probe", "pull_inventory", "push_inventory", "set_linkage"):
            with self.arm_operation:
                return self.configure_arm_bridge(action, data, RemoteArmClient)

        if action == "arm_control":
            cmd = data.get("command", "")
            if not self.arm_bridge_status()["enabled"]:
                raise ValueError("尚未開啟機械手臂串聯")
            if cmd == "home":
                payload = build_command("home")
                self.arm_cmd_pub.publish(String(data=json.dumps(payload, ensure_ascii=False)))
            elif cmd in ("stop", "resume", "abort", "reset_fault", "reset_stop", "emergency_stop"):
                payload = build_control(cmd)
                self.arm_ctrl_pub.publish(String(data=json.dumps(payload, ensure_ascii=False)))
            else:
                raise ValueError("不支援的手臂控制指令")
            return {"ok": True, "command": cmd}
        raise ValueError("未知機械手臂串聯操作")

    def configure_arm_bridge(self, action, data, client_class):
        with self.lock:
            original_url = self.arm_bridge["remote_url"]
            url = str(data.get("remote_url", original_url)).strip().rstrip("/")
            parsed = urlsplit(url)
            if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username
                    or parsed.password or parsed.path or parsed.query or parsed.fragment):
                raise ValueError("請輸入手臂的 HTTP(S) 網址與埠")
            token = data.get("auth_token")
            if token is None:
                token = self.arm_bridge["auth_token"] if url == original_url else ""
            token = str(token).strip()
            backend = data.get("backend", self.arm_bridge["backend"])
            if backend not in ("lan", "sim_3d"):
                raise ValueError("未知的手臂串聯目標")
            if self.arm_bridge["enabled"] and (url, token, backend) != (
                    original_url, self.arm_bridge["auth_token"], self.arm_bridge["backend"]):
                raise ValueError("請先關閉機械手臂串聯再更改連線設定")
            self.arm_bridge.update(remote_url=url, auth_token=token, backend=backend)
        self._save_arm_bridge_prefs()
        client = client_class(url, token=token, timeout=3.0)
        if action == "probe":
            return self.probe_arm(client)
        if action == "pull_inventory":
            if self.arm_bridge_status()["enabled"] or self.report()["nodes"]["arm_lan"]["online"]:
                raise ValueError("請先關閉跨機串聯，再把 TM5 庫存寫入主控台")
            probe = self.probe_arm(client)
            if probe["simulated"] is not False:
                raise ValueError("TM5 實機上線後才能匯入實機庫存")
            return {"saved": self.remote_arm_inventory(client, probe, pull=True)}
        if action == "push_inventory":
            if self.arm_bridge_status()["enabled"] or self.report()["nodes"]["arm_lan"]["online"]:
                raise ValueError("請先關閉跨機串聯，再將主控台庫存發布至 TM5")
            probe = self.probe_arm(client)
            return {"pushed": self.remote_arm_inventory(client, probe, push=True)}
        if action == "set_linkage":
            enabled = data.get("enabled")
            if not isinstance(enabled, bool):
                raise ValueError("enabled 須為布林值")
            with self.lock:
                backend = self.arm_bridge["backend"]
                url = self.arm_bridge["remote_url"]
                tok = self.arm_bridge["auth_token"]
            if enabled:
                if backend == "lan":
                    probe = self.probe_arm(client)
                    if not probe["executor_online"]:
                        raise ValueError("遠端 ROS 手臂執行器尚未上線")
                    if probe["simulated"] is False:
                        self.remote_arm_inventory(client, probe)
                    elif probe["simulated"] is not True:
                        raise ValueError("遠端未回報實機或模擬模式")
                state_node = self.report()["nodes"]["state"]
                if state_node["online"] and not state_node["managed"]:
                    raise ValueError("請先停止外部資料庫狀態節點，再由主控台開啟回執追蹤")
                other = "arm_sim" if backend == "lan" else "arm_lan"
                target = "arm_lan" if backend == "lan" else "arm_sim"
                rep = self.report()["nodes"]
                if rep[other]["managed"]:
                    self.control(other, "stop", None)
                    end_t = time.monotonic() + 4.0
                    while NODES[other] in self.get_node_names() and time.monotonic() < end_t:
                        time.sleep(0.1)
                elif rep[other]["online"]:
                    raise ValueError(f"請先於原終端停止 {NODES[other]}，避免兩個手臂節點衝突")

                # Ensure state node tracks arm v1 milestones into SQLite
                rep = self.report()["nodes"]
                st_node = rep["state"]
                if st_node["managed"] and self.modes.get("state") != "arm_simulation":
                    self.control("state", "stop", None)
                    end_t = time.monotonic() + 5.0
                    while NODES["state"] in self.get_node_names() and time.monotonic() < end_t:
                        time.sleep(0.1)
                    self.control("state", "start", "arm_simulation")
                elif not st_node["online"] and not st_node["managed"]:
                    self.control("state", "start", "arm_simulation")

                rep = self.report()["nodes"]
                need_restart = (
                    target == "arm_lan"
                    and rep["arm_lan"]["managed"]
                    and (self.arm_bridge["active_url"] != url or self.arm_bridge["active_token"] != tok)
                )
                if need_restart:
                    self.control("arm_lan", "stop", None)
                    end_t = time.monotonic() + 4.0
                    while NODES["arm_lan"] in self.get_node_names() and time.monotonic() < end_t:
                        time.sleep(0.1)
                    rep = self.report()["nodes"]

                if not rep[target]["online"] and not rep[target]["managed"]:
                    self.control(target, "start", "arm_simulation")

                with self.lock:
                    self.arm_bridge["enabled"] = True
                self._set_chat_arm_enabled(True)
            else:
                with self.lock:
                    self.arm_bridge["enabled"] = False
                self._set_chat_arm_enabled(False)
                rep = self.report()["nodes"]
                for k in ("arm_lan", "arm_sim"):
                    if rep[k]["managed"]:
                        self.control(k, "stop", None)
                rep = self.report()["nodes"]
                if rep["state"]["managed"] and self.modes.get("state") == "arm_simulation":
                    self.control("state", "stop", None)
                    end_t = time.monotonic() + 5.0
                    while NODES["state"] in self.get_node_names() and time.monotonic() < end_t:
                        time.sleep(0.1)
                    self.control("state", "start", "normal")
            return self.arm_bridge_status()
    def roslog(self, msg):
        for key, name in NODES.items():
            if msg.name == name:
                self.logs[key].info("ROS %s %s", msg.level, msg.msg)

    def report(self):
        with self.lock:
            names = set(self.get_node_names())
            nodes = {}
            for key, name in NODES.items():
                child = self.children.get(key)
                running = child is not None and child.poll() is None
                nodes[key] = dict(name=name, online=name in names, managed=running,
                                  exit_code=child.poll() if child else None,
                                  mode=self.modes.get(key) if running else None)
            managed_voice = nodes["voice_detect"]["managed"]
            fresh_live = (self.voice_live_features
                          if managed_voice and self.voice_live_features and (time.monotonic() - self.voice_live_seen) <= 3.5
                          else None)
            return dict(nodes=nodes, microphone=self.mic.copy(), snapshot=self.snapshot, received=self.received,
                        results=list(self.events), admin=self.get_name(), logs=str(self.directory), chat_port=self.chat_port,
                        speaker=dict(config=self.speaker_config.copy(), observation=self.identity.snapshot(diagnostic=True),
                                     source=self.speaker_source, last_scored=self.identity.last_scored(),
                                     calibration=self.voice_calibration if managed_voice else "",
                                     worker_status=self.voice_worker_status if managed_voice else None,
                                     active_microphones=self.voice_active_microphones if managed_voice else [],
                                     live_features=fresh_live),
                        arm_port=self.arm_port, arm_bridge=self.arm_bridge_status())

    def _ingest_voice_worker_event(self, payload):
        kind = payload.get("kind")
        if kind == "status":
            phase = payload.get("phase", "")
            msg = payload.get("message", "")
            if phase == "level_reference_applied" and msg:
                self.voice_calibration = msg
            if phase == "capture_started" and isinstance(payload.get("microphones"), list):
                self.voice_active_microphones = payload["microphones"]
            self.voice_worker_status = dict(
                phase=phase,
                message=msg,
                speaker_error=payload.get("speaker_error"),
                localization_error=payload.get("localization_error"),
                updated_at=time.time(),
            )
        elif kind == "error":
            self.voice_active_microphones = []
            self.voice_worker_status = dict(
                phase="error",
                message=payload.get("error", "Worker failed"),
                updated_at=time.time(),
            )
        elif kind == "features" and isinstance(payload.get("data"), dict):
            data = payload["data"]
            direction = data.get("direction") if isinstance(data.get("direction"), dict) else {}
            recognition = data.get("recognition") if isinstance(data.get("recognition"), dict) else {}
            area = direction.get("work_area", "")
            if area == "C":
                area = "A"
            stamp, sent = data.get("timestamp"), payload.get("emitted_at")
            if all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (stamp, sent)):
                stamp = time.time() - max(0.0, min(30.0, sent - stamp))  # Windows clock -> this clock, age kept
            elif isinstance(stamp, (int, float)):
                stamp = time.time()  # no send time: treat as just observed rather than mix clocks
            self.voice_live_features = dict(
                timestamp=stamp,
                direction=dict(
                    status=direction.get("status"),
                    azimuth_deg=direction.get("azimuth_deg"),
                    zone=direction.get("zone"),
                    work_area=area if area in ("A", "B") else "",
                    delivery_location={"A": "Place_L", "B": "Place_R"}.get(area, ""),
                    level_dbfs=direction.get("level_dbfs"),
                    detected_speech_seconds=direction.get("detected_speech_seconds"),
                    robot_yaw_deg=direction.get("robot_yaw_deg"),
                    reason=direction.get("reason"),
                ),
                recognition=dict(
                    status=recognition.get("status"),
                    user_id=recognition.get("user_id", ""),
                    microphone=recognition.get("microphone"),
                    input_rms_dbfs=recognition.get("input_rms_dbfs"),
                    detected_speech_seconds=recognition.get("detected_speech_seconds"),
                    required_speech_seconds=recognition.get("required_speech_seconds"),
                    score=recognition.get("score"),
                    threshold=recognition.get("threshold"),
                    reason=recognition.get("reason"),
                ),
            )
            self.voice_live_seen = time.monotonic()

    def capture(self, key, process):
        with process.stdout:
            for line in process.stdout:
                if key == "microphone" and line.startswith("MIC_STATUS "):
                    phase, text = json.loads(line.removeprefix("MIC_STATUS "))
                    with self.lock:
                        if self.children.get(key) is process:
                            self.mic["phase"] = phase
                            if text:
                                self.mic["text"] = text
                if key == "voice_detect" and line.startswith("VOICE_DETECT_EVENT "):
                    try:
                        event = json.loads(line.removeprefix("VOICE_DETECT_EVENT "))
                    except ValueError:
                        event = None
                    if isinstance(event, dict):
                        with self.lock:
                            if self.children.get(key) is process:
                                self._ingest_voice_worker_event(event)
                        if event.get("kind") == "features":
                            continue
                if key == "voice_detect" and "已套用逐支同點校準" in line:
                    with self.lock:
                        if self.children.get(key) is process:
                            self.voice_calibration = line[line.index("已套用逐支同點校準"):].strip()
                self.logs[key].info("PROCESS %s", line.rstrip())
        self.logs[key].info("EXIT %s", process.wait())

    def control(self, key, action, mode, use_speaker_identity=None, accept_legacy=False):
        if key not in NODES or action not in ("start", "stop"):
            raise ValueError("未知節點操作")
        if use_speaker_identity is not None and not isinstance(use_speaker_identity, bool):
            raise ValueError("use_speaker_identity 必須為布林值")
        if not isinstance(accept_legacy, bool):
            raise ValueError("accept_legacy 必須為布林值")
        sync_chat_arm = None
        with self.lock:
            proc = self.children.get(key)
            if action == "stop":
                if proc is None or proc.poll() is not None:
                    raise ValueError("僅能停止由此管理介面啟動的程序")
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=9 if key == 'voice_detect' else 4)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                if key in ("arm_sim", "arm_lan") and not self._any_arm_online_locked():
                    self.arm_bridge["enabled"] = False
                    sync_chat_arm = False
                if sync_chat_arm is None:
                    return
            else:
                if (proc and proc.poll() is None) or NODES[key] in self.get_node_names():
                    raise ValueError("節點已啟動")
                if key in ('voice_detect', 'mock_speaker'):
                    other = 'mock_speaker' if key == 'voice_detect' else 'voice_detect'
                    child = self.children.get(other)
                    if (child and child.poll() is None) or NODES[other] in self.get_node_names():
                        raise ValueError('請先停止另一個聲紋節點，再切換辨識來源')
                if key in ('arm_sim', 'arm_lan'):
                    other_arm = 'arm_lan' if key == 'arm_sim' else 'arm_sim'
                    child_arm = self.children.get(other_arm)
                    if (child_arm and child_arm.poll() is None) or NODES[other_arm] in self.get_node_names():
                        raise ValueError('請先停止另一個手臂節點（3D 模擬與跨機橋接不可同時開啟）')
                if key in ("agent", "chat"):
                    other = "chat" if key == "agent" else "agent"
                    other_proc = self.children.get(other)
                    if other_proc and other_proc.poll() is None:
                        self.control(other, "stop", None)
                    elif NODES[other] in self.get_node_names():
                        raise ValueError("請先在原終端停止另一個 Agent，再切換版本")
                exe = Path(get_package_prefix("project_a_llm")) / "lib/project_a_llm" / key
                args = [str(exe)]
                if key == 'voice_detect':
                    args = voice_detect_command()
                    self.voice_calibration = ""
                    self.voice_active_microphones = []
                    self.voice_worker_status = dict(phase="starting", message="正在啟動 Windows 收音與推論程序…", updated_at=time.time())
                    self.voice_live_features = None
                    self.voice_live_seen = 0.0
                if key == "arm_lan":
                    lan_exe = Path(get_package_prefix("project_a_arm_node")) / "lib/project_a_arm_node/lan_client"
                    args = [str(lan_exe)] + lan_client_ros_args(
                        self.arm_bridge["remote_url"], self.arm_bridge["auth_token"])
                    self.arm_bridge["active_url"] = self.arm_bridge["remote_url"]
                    self.arm_bridge["active_token"] = self.arm_bridge["auth_token"]
                    self.arm_bridge["backend"] = "lan"
                    self.arm_bridge["enabled"] = True
                    self.modes[key] = self.arm_bridge["remote_url"]
                    sync_chat_arm = True
                if key == "arm_sim":
                    args += ["--ros-args", "-p", f"port:={self.arm_port}",
                             "-p", "accept_legacy:=" + str(accept_legacy).lower()]
                    self.arm_bridge["backend"] = "sim_3d"
                    self.arm_bridge["enabled"] = True
                    self.modes[key] = "legacy" if accept_legacy else "isolated"
                    sync_chat_arm = True
                if key == "chat":
                    source = self.speaker_source
                    if use_speaker_identity is not None:
                        source = 'auto' if use_speaker_identity else 'manual'
                    arm_on = bool(
                        self.arm_bridge["enabled"]
                        or mode == "arm_simulation"
                        or self._any_arm_online_locked()
                    )
                    if arm_on:
                        self.arm_bridge["enabled"] = True
                    args += ["--ros-args", "-p", f"port:={self.chat_port}",
                             "-p", "use_speaker_identity:=" + str(source != 'manual').lower(),
                             '-p', 'speaker_source:=' + source,
                             '-p', 'arm_enabled:=' + str(arm_on).lower()]
                    self.speaker_source = source
                    self.modes[key] = 'manual' if source == 'manual' else 'speaker'
                if key == "mock_speaker":
                    args += ["--ros-args"]
                    for name, value in self.speaker_config.items():
                        args += ["-p", name + ":=" + json.dumps(value, ensure_ascii=False)]
                if key == "state":
                    if mode not in ("simulation", "normal", "arm_simulation"):
                        raise ValueError("請選擇運行模式")
                    args += ["--ros-args", "-p", "simulate_motion:=" + str(mode == "simulation").lower()]
                    args += ['-p', 'arm_tracking:=' + str(mode == 'arm_simulation').lower()]
                    self.modes[key] = mode
                env = dict(os.environ, PYTHONUNBUFFERED="1")
                if key == "chat":
                    env["PROJECT_A_CHAT_MODEL"] = self.chat_model
                if key == "microphone":
                    env.setdefault("PROJECT_A_ASR_PYTHON",
                                   "/home/ktliu/MakeNTU/emotion_robot_controller/voice_stt_remote/"
                                   "windows_desktop_server_bundle/.venv/bin/python")
                    if not os.access(env["PROJECT_A_ASR_PYTHON"], os.X_OK):
                        raise ValueError("請在啟動 admin 前設定 PROJECT_A_ASR_PYTHON")
                    args += ["--ros-args", "-p", "web_control:=true"]
                    self.mic = {"phase": "loading", "text": ""}
                proc = subprocess.Popen(args, stdin=subprocess.PIPE if key == "microphone" else None,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, errors="replace", env=env)
                self.children[key] = proc
                self.logs[key].info("START pid=%s", proc.pid)
                threading.Thread(target=self.capture, args=(key, proc), daemon=True).start()
        if sync_chat_arm is True:
            rep_st = self.report()["nodes"]["state"]
            if rep_st["managed"] and self.modes.get("state") != "arm_simulation":
                self.control("state", "stop", None)
                end_t = time.monotonic() + 5.0
                while NODES["state"] in self.get_node_names() and time.monotonic() < end_t:
                    time.sleep(0.1)
                self.control("state", "start", "arm_simulation")
        if sync_chat_arm is not None and rclpy.ok():
            self._set_chat_arm_enabled(sync_chat_arm)

    def record(self, data):
        user = data.get("user_id", "")
        if not isinstance(user, str):
            raise ValueError("使用者須為字串")
        with self.lock:
            proc = self.children.get("microphone")
            if not proc or proc.poll() is not None or self.mic["phase"] != "ready":
                raise ValueError("請先從管理頁啟動麥克風並等待錄音就緒")
            proc.stdin.write(json.dumps({"user_id": user.strip()}) + "\n")
            proc.stdin.flush()
            self.mic = {"phase": "requested", "text": ""}

    def send(self, data):
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("請輸入發話文字")
        if not self.test.get_subscription_count() or not self.count_subscribers("/project_a/agent/input"):
            raise ValueError("請先啟動測試語音與 Agent 節點")
        event = dict(utterance_id=str(uuid.uuid4()), text=text.strip())
        for key in ("user_id", "target_zone"):
            value = data.get(key, "")
            if not isinstance(value, str):
                raise ValueError("身分與方位須為字串")
            event[key] = value
        self.test.publish(String(data=json.dumps(event, ensure_ascii=False)))
        self.logs["mock_speech"].info("SEND %s", json.dumps(event, ensure_ascii=False))
        return event

    def _chat_tts_request(self, payload=None, timeout=45):
        from urllib.request import ProxyHandler, Request, build_opener
        req = Request(
            f"http://127.0.0.1:{self.chat_port}/api/tts",
            data=None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Host": f"127.0.0.1:{self.chat_port}"},
        )
        with build_opener(ProxyHandler({})).open(req, timeout=timeout) as resp:
            ctype = resp.headers.get("Content-Type", "")
            raw = resp.read()
            return raw if "audio/" in ctype else json.loads(raw)

    def tts_status(self):
        if NODES["chat"] in self.get_node_names():
            try:
                return self._chat_tts_request(timeout=3)
            except OSError:
                pass
        return self.tts.status()

    def handle_tts(self, data):
        action = data.get("action", "save")
        if action in ("save", "reset"):
            saved = save_tts_settings(
                DEFAULT_TTS_SETTINGS if action == "reset" else data.get("settings", {})
            )
            if NODES["chat"] in self.get_node_names():
                try:
                    return self._chat_tts_request({"action": action, "settings": saved}, timeout=5)
                except OSError:
                    pass
            return self.tts.status()
        if action == "preview":
            if NODES["chat"] in self.get_node_names():
                try:
                    return self._chat_tts_request(
                        {"action": "preview", "text": data.get("text", ""), "settings": data.get("settings")},
                        timeout=60,
                    )
                except OSError:
                    pass
            return self.tts.preview_wav_bytes(data.get("text", ""), data.get("settings") or None)
        if action == "speak_device":
            import shutil, tempfile
            wav_bytes = self.handle_tts({
                "action": "preview",
                "text": data.get("text", ""),
                "settings": data.get("settings"),
            })
            with tempfile.TemporaryDirectory(prefix="console-tts-") as tmpdir:
                wav = Path(tmpdir) / "test.wav"
                wav.write_bytes(wav_bytes)
                if not shutil.which("paplay"):
                    raise ValueError("系統未安裝 paplay，請改用瀏覽器試聽")
                cmd = ["paplay"]
                if os.getenv("PROJECT_A_TTS_SINK"):
                    cmd += ["--device", os.environ["PROJECT_A_TTS_SINK"]]
                subprocess.run(cmd + [str(wav)], check=True, timeout=60)
            return self.tts_status()
        raise ValueError("未知 TTS 操作")


def lan_client_ros_args(remote_url, auth_token):
    """ROS args for lan_client; an empty token is left out because `-p auth_token:=` makes rcl refuse to start."""
    args = ["--ros-args", "-p", f"remote_url:={remote_url}"]
    if str(auth_token or "").strip():
        args += ["-p", f"auth_token:={str(auth_token).strip()}"]
    return args


def serve(node):
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener

    from project_a_llm.launch_profiles import Profiles
    profiles = Profiles(node)
    html_path = Path(__file__).with_name("console.html")
    local_opener = build_opener(ProxyHandler({}))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, status, data, kind="application/json; charset=utf-8"):
            if not isinstance(data, bytes):
                data = json.dumps(data, ensure_ascii=False).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def proxy_subservice(self, prefix, target_port, post, host):
            parsed = urlsplit(self.path)
            if parsed.path == prefix.rstrip("/"):
                try:
                    self.send_response(302)
                    self.send_header("Location", prefix + (("?" + parsed.query) if parsed.query else ""))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            raw_body = None
            if post:
                if self.headers.get("Origin") not in (None, "http://" + host):
                    return self.respond(403, {"error": "僅允許同源本機請求"})
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 16384:
                    return self.respond(400, {"error": "請求大小無效"})
                raw_body = self.rfile.read(length)
            subpath = "/" + parsed.path[len(prefix):]
            target_url = f"http://127.0.0.1:{target_port}{subpath}"
            if parsed.query:
                target_url += "?" + parsed.query
            fwd_headers = {"Host": f"127.0.0.1:{target_port}"}
            if self.headers.get("Content-Type"):
                fwd_headers["Content-Type"] = self.headers["Content-Type"]
            if self.headers.get("X-Arm-Sim"):
                fwd_headers["X-Arm-Sim"] = self.headers["X-Arm-Sim"]
            req = Request(target_url, data=raw_body, headers=fwd_headers, method="POST" if post else "GET")
            try:
                with local_opener.open(req, timeout=65) as resp:
                    ctype = resp.headers.get("Content-Type", "application/json; charset=utf-8")
                    return self.respond(resp.status, resp.read(), ctype)
            except HTTPError as err:
                ctype = err.headers.get("Content-Type", "application/json; charset=utf-8")
                return self.respond(err.code, err.read(), ctype)
            except OSError:
                return self.respond(503, {"error": "子節點網頁服務啟動中或尚未就緒，請稍候…"})

        def route(self, post=False):
            host = self.headers.get("Host", "")
            if host not in {f"localhost:{node.port}", f"127.0.0.1:{node.port}"}:
                return self.respond(403, {"error": "僅提供本機連線"})
            path = urlsplit(self.path).path
            if path == "/ui/chat" or path.startswith("/ui/chat/"):
                return self.proxy_subservice("/ui/chat/", node.chat_port, post, host)
            if path == "/ui/arm" or path.startswith("/ui/arm/"):
                return self.proxy_subservice("/ui/arm/", node.arm_port, post, host)
            try:
                if post:
                    if (self.headers.get("Origin") not in (None, "http://" + host)
                            or self.headers.get("X-Workbench") != "1"):
                        return self.respond(403, {"error": "請從本機管理介面操作"})
                    length = int(self.headers.get("Content-Length", 0))
                    if not 0 < length <= 16384:
                        raise ValueError("請求大小無效")
                    data = json.loads(self.rfile.read(length))
                    if not isinstance(data, dict):
                        raise ValueError("預期 JSON 物件")
                    if path == "/api/profiles/save":
                        return self.respond(200, profiles.save(data))
                    if path == "/api/profiles/launch":
                        return self.respond(200, profiles.apply(data))
                    if path == "/api/control":
                        if data.get("node") == "arm_lan" and data.get("action") == "start":
                            node.handle_arm_bridge({"action": "set_linkage", "enabled": True, "backend": "lan"})
                            return self.respond(200, {"ok": True})
                        node.control(data.get("node"), data.get("action"), data.get("mode", "simulation"),
                                     data.get("use_speaker_identity"), data.get("accept_legacy", False))
                        return self.respond(200, {"ok": True})
                    if path == "/api/speaker":
                        return self.respond(200, node.configure_speaker(data))
                    if path == '/api/voice-detect':
                        return self.respond(200, node.save_voice_detect(data))
                    if path == '/api/voice-detect/profile-map':
                        return self.respond(200, node.save_profile_map(data))
                    if path == '/api/voice-detect/test-ui':
                        if data.get("action") == "stop":
                            with node.voice_test_ui_lock:
                                node.stop_voice_test_ui()
                            return self.respond(200, {"ok": True})
                        return self.respond(200, node.open_voice_test_ui())
                    if path == '/api/speaker-source':
                        return self.respond(200, node.set_speaker_source(data.get('source')))
                    if path == "/api/record":
                        node.record(data)
                        return self.respond(200, {"ok": True})
                    if path == "/api/send":
                        return self.respond(200, node.send(data))
                    if path == "/api/arm-bridge":
                        return self.respond(200, node.handle_arm_bridge(data))
                    if path == "/api/workbench-inventory":
                        return self.respond(200, node.edit_workbench_inventory(data))
                    if path == "/api/tts":
                        out = node.handle_tts(data)
                        if isinstance(out, bytes):
                            return self.respond(200, out, "audio/wav")
                        return self.respond(200, out)
                elif path == "/face":
                    return self.respond(200, html_path.with_name("face.html").read_bytes(), "text/html; charset=utf-8")
                elif path == "/quick":
                    return self.respond(200, html_path.with_name("quick.html").read_bytes(), "text/html; charset=utf-8")
                elif path == "/api/profiles":
                    return self.respond(200, profiles.list())
                elif path == "/":
                    return self.respond(200, html_path.read_bytes(), "text/html; charset=utf-8")
                elif path == "/api/state":
                    return self.respond(200, node.report())
                elif path == "/api/arm-bridge":
                    return self.respond(200, node.arm_bridge_status())
                elif path == '/api/tts':
                    return self.respond(200, node.tts_status())
                elif path == '/api/voice-detect':
                    return self.respond(200, node.voice_detect_settings())
                elif path == '/api/voice-detect/devices':
                    return self.respond(200, {'devices': windows_inputs()})
                elif path.startswith("/logs/"):
                    key = path.removeprefix("/logs/")
                    if key in NODES:
                        return self.respond(200, (node.directory / (key + ".log")).read_bytes(),
                                            "text/plain; charset=utf-8")
                return self.respond(404, {"error": "找不到資源"})
            except (ValueError, OSError, TypeError, KeyError, sqlite3.Error, RuntimeError, subprocess.SubprocessError) as error:
                self.respond(400, {"error": str(error)})

        do_GET = route

        def do_POST(self):
            self.route(post=True)

    return ThreadingHTTPServer(("127.0.0.1", node.port), Handler)


def main():
    rclpy.init()
    node = Console()
    server = serve(node)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    node.get_logger().info(f"http://localhost:{node.port}")
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        for key, process in node.children.items():
            if process.poll() is None:
                node.control(key, "stop", None)
        node.stop_voice_test_ui()
        node.tts.close()
        node.destroy_node()
        rclpy.try_shutdown()
