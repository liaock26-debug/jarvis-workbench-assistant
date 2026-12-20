"""ROS conversation and workbench action node with a local live monitoring console."""
import copy
import json
import os
import re
import threading
import time
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import rclpy
from rclpy.node import Node
from std_msgs.msg import String
from workbench_interfaces.srv import Inventory

from project_a_llm.chat_core import COORDINATOR_ACTIONS, Ollama, Rejected, ROBOT_CONTROL_ACTIONS, TOOLS, run_turn
from project_a_llm.chat_core import arm_error_text
from project_a_llm import desk_scan as scan
from project_a_llm import desk_act
from project_a_llm.coordinator import (
    Coordinator, GATED_ACTIONS, MockNotifier, classify_reply, notifier_from_env)
from project_a_llm.llm_gemini import PRIVATE_PARTS, build_model, load_env, save_env
from project_a_llm.chat_identity import DEFAULT_ASSISTANT_NAME, correct_self_introduction
from project_a_llm import voice_capture
from project_a_llm import demo_cues
from project_a_llm.chat_voice import VoiceLoop
from project_a_llm.speaker_identity import DIRECTION_TOPIC, RECOGNITION_TOPIC, IdentityCache, TOPIC, with_clock_age
from project_a_llm.inventory import robot_control_command, self_delivery_item, traditional
from project_a_llm.workbench_layout import (
    DELIVERY_GROUP, DELIVERY_LOCATIONS, RETIRED_USER_ID, apply_observed_delivery, delivery_mentions,
    lookup_scope, require_delivery_direction,
)


class ChatNode(Node):
    def __init__(self):
        super().__init__("workbench_chat")
        load_env()
        self.model_name = self.declare_parameter("model", os.getenv("PROJECT_A_CHAT_MODEL", "gemini")).value
        self.port = self.declare_parameter("port", 8767).value
        self.model = build_model(self.model_name, TOOLS, Ollama)
        self.cloud_model = not isinstance(self.model, Ollama)
        if self.cloud_model:
            self.model_name = self.model.model
        # Cloud models have a large context window; the local 8K model keeps the original budget.
        self.history_groups = int(os.getenv("PROJECT_A_HISTORY_TURNS", "40" if self.cloud_model else "10"))
        self.history_chars = int(os.getenv("PROJECT_A_HISTORY_CHARS", "60000" if self.cloud_model else "10000"))
        self.coordinator = Coordinator(notifier_from_env())
        self.announcements = deque(maxlen=50)
        self.inventory = self.create_client(Inventory, "/project_a/workbench/inventory")
        self.trace = self.create_publisher(String, "/project_a/chat/trace", 100)
        self.arm = self.create_publisher(String, "/project_a/arm/command", 10)
        from project_a_llm.chat_arm import ChatArm
        self.arm_v1 = ChatArm(self)
        self.results = self.create_publisher(String, "/project_a/agent/result", 10)
        self.legacy_speech = self.create_publisher(String, "/project_a/speech/command", 10)
        self.sessions = {}
        self.lock = threading.RLock()
        self.use_speaker_identity = self.declare_parameter("use_speaker_identity", False).value
        self.declare_parameter('speaker_source', 'auto' if self.use_speaker_identity else 'manual')
        self.declare_parameter('arm_enabled', True)
        self.speaker_identity = IdentityCache()
        self.create_subscription(String, TOPIC, self.receive_identity, 10)
        self.create_subscription(String, RECOGNITION_TOPIC,
                                 lambda msg: self.receive_identity(msg, 'recognition'), 10)
        self.create_subscription(String, DIRECTION_TOPIC,
                                 lambda msg: self.receive_identity(msg, 'direction'), 10)
        self.capacity = threading.BoundedSemaphore(1)
        self.preload_voice = True  # load the speech model at start-up so voice starts at once
        self.voice = VoiceLoop(self)
        self.legacy_sessions = {}
        self.recent_inputs = {}
        # Desk photos from the robot camera (POST /api/camera) and the one-time planar calibration.
        self.camera_inbox = scan.make_inbox()
        self.calibration = scan.CalibrationCache()
        self.desk_pending = {}  # actor -> the object seen while asking 「它叫什麼」 (registration follow-up)
        self.desk_offers = {}  # actor -> when a tidy offered to register an unknown desk object
        self.arm_offers = {}  # actor -> {kind: retry|find, args, object_id, name, at} after a failed carry
        self.create_subscription(String, "/project_a/agent/input", self.receive, 10)
        threading.Thread(target=self.coordinator_loop, daemon=True).start()
        if self.cloud_model:
            threading.Thread(target=self.keep_model_connection_warm, daemon=True).start()

    def keep_model_connection_warm(self):
        """Keep one HTTPS connection to the model open so the first reply is not delayed."""
        from project_a_llm.llm_gemini import warm_up
        while rclpy.ok():
            warm_up()
            time.sleep(20)

    # ---- coordinator: permissions, owner approval and announcements --------------------------
    def coordinator_loop(self):
        """Poll timers and the remote notifier off the ROS executor (network calls may block)."""
        while rclpy.ok():
            time.sleep(1.5)
            try:
                for event in self.coordinator.tick(hold_voice=self.voice_floor_busy()):
                    self.handle_coordinator_event(event)
            except Exception as error:  # keep the broker alive; a failed poll is retried
                self.get_logger().warning("Coordinator: " + str(error))

    def voice_floor_busy(self):
        """True while a present owner could not be answering a spoken question: a turn is being
        processed, Jarvis is speaking, or a sentence is being recorded or recognised."""
        try:
            with self.lock:
                if any(session.get("busy") for session in self.sessions.values()):
                    return True
            return bool(self.voice.floor_busy())  # the voice loop knows its own phases and playback
        except Exception:  # a status glitch must never stop the coordinator timers
            return False

    def request_pending(self, request_id):
        """Is this borrow request still waiting for the owner? (Stale notices are not spoken.)"""
        try:
            with self.coordinator.lock:
                request = self.coordinator.requests.get(request_id)
                return bool(request and request["state"] == "pending")
        except Exception:
            return True

    def discord_settings(self, data=None):
        """Status of, or one change to, the Discord notifier. The token is never returned."""
        result = None
        if data:
            action = data.get("action")
            if action == "save":
                token = str(data.get("token", "")).strip() or os.getenv("DISCORD_BOT_TOKEN", "").strip()
                channel = str(data.get("channel_id", "")).strip()
                users = {user: str(value).strip() for user, value in (data.get("users") or {}).items()
                         if re.fullmatch(r"U_[A-Z]", str(user))}
                if not re.fullmatch(r"[A-Za-z0-9_\-\.]{50,120}", token):
                    raise ValueError("Bot Token 格式不正確（應為一長串英數字與點，沒有空白）")
                if any(value and not re.fullmatch(r"\d{15,22}", value) for value in (channel, *users.values())):
                    raise ValueError("頻道 ID 與使用者 ID 都是 17～20 位的純數字")
                if not channel:
                    raise ValueError("請填頻道 ID")
                save_env({"DISCORD_BOT_TOKEN": token, "DISCORD_CHANNEL_ID": channel,
                          **{"DISCORD_USER_" + user: value for user, value in users.items()}})
                self.coordinator.notifier = notifier_from_env()
                self.discord_check = self.coordinator.notifier.verify()
            elif action == "clear":
                save_env({"DISCORD_BOT_TOKEN": "", "DISCORD_CHANNEL_ID": ""})
                self.coordinator.notifier = notifier_from_env()
                self.discord_check = None
            elif action in ("verify", "test"):
                if self.coordinator.notifier.name != "discord":
                    self.coordinator.notifier = notifier_from_env()  # e.g. after a regression run
                notifier = self.coordinator.notifier
                if notifier.name != "discord":
                    raise ValueError("還沒有設定 Discord")
                self.discord_check = notifier.verify()
                if action == "test" and self.discord_check["ok"]:
                    result = notifier.send_test("這是智慧工作台助理的測試訊息：看到就代表連線成功。") or "sent"
            else:
                raise ValueError("未知的動作")
        notifier = self.coordinator.notifier
        check = getattr(self, "discord_check", None)
        if check is None and notifier.name == "discord":
            check = self.discord_check = notifier.verify()
        return dict(active=notifier.name == "discord", token_set=bool(os.getenv("DISCORD_BOT_TOKEN", "").strip()),
                    channel_id=os.getenv("DISCORD_CHANNEL_ID", "").strip(),
                    users={user: os.getenv("DISCORD_USER_" + user, "") for user in ("U_A", "U_B")},
                    names=dict(self.coordinator.names), check=check, result=result,
                    last_error=getattr(notifier, "last_error", ""))

    def tell_owner(self, request, text):
        """Confirm the outcome in the owner's channel (best effort; never blocks the hand-over)."""
        try:
            self.coordinator.notifier.tell(request["owner"], text)
        except Exception as error:
            self.get_logger().warning("Notifier: " + str(error))

    def key_summary(self):
        keys = getattr(self.model, "keys", None)
        if keys is None:
            return None
        status = keys.snapshot([m.model for m in self.model.models])
        loaded = next((k["label"] for k in status["keys"] if k["loaded"]), "")
        return dict(total=status["total"], usable=status["usable"], loaded=loaded,
                    last_rotation=status["rotations"][-1] if status["rotations"] else None)

    def key_magazine(self, data=None):
        """Status of, or one change to, the Gemini key magazine (keys are never returned unmasked)."""
        keys = getattr(self.model, "keys", None)
        if keys is None:
            raise ValueError("目前不是 Gemini 模式，沒有金鑰彈夾")
        models = [m.model for m in self.model.models]
        result = None
        if data:
            action = data.get("action")
            if action == "add":
                entry = keys.add(str(data.get("key", "")), str(data.get("label", "")))
                result = keys.check(entry["id"])
            elif action == "remove":
                keys.remove(str(data.get("id", "")))
            elif action == "check":
                result = keys.check(str(data.get("id", "")))
            elif action in ("enable", "disable", "select", "reset", "up", "down", "rename"):
                keys.update(str(data.get("id", "")),
                            enabled={"enable": True, "disable": False}.get(action),
                            select=action == "select", reset=action == "reset",
                            move={"up": -1, "down": 1}.get(action, 0),
                            label=str(data.get("label", "")) if action == "rename" else None)
            else:
                raise ValueError("未知的動作")
            self.model.reset()
        return dict(keys.snapshot(models), models=models, backend=self.model.last_backend, result=result)

    def reset_runtime(self, mock_notifier=False):
        """Demo / regression reset: forget approval requests, grants, presence, notices and sessions.

        The database and the 3D world are reset separately (scripts/scenario_test.py --reset-only).
        """
        with self.lock:
            if any(session["busy"] for session in self.sessions.values()):
                raise ValueError("仍有對話在處理中，請等本輪結束再重設")
            if self.voice.status.get("active"):
                raise ValueError("語音對話進行中，請先停止語音再重設")
            # Regression runs pass mock_notifier so a test never messages real people on Discord.
            self.coordinator = Coordinator(MockNotifier() if mock_notifier else notifier_from_env())
            self.discord_check = None
            self.announcements.clear()
            self.sessions.clear()
            self.legacy_sessions.clear()
            self.recent_inputs.clear()
            self.camera_inbox = scan.make_inbox()  # a rehearsal never reuses the previous desk photo
            self.desk_pending = {}
            self.desk_offers = {}
            self.arm_offers = {}
        return dict(ok=True)

    def operator_override(self, request_id, decision):
        """Guarded cue-page key: the operator records the absent owner's answer by hand.

        Only for when the messaging channel failed. Never posts anything to Discord; the request is
        stored as decided by "operator" and then finished exactly like a remote reply.
        """
        request = self.coordinator.override(request_id, decision)
        self.get_logger().warning(f"Manual override by operator: {request_id} -> {request['state']}")
        self.handle_coordinator_event(dict(kind="remote_decision", request=request))
        return dict(ok=True, request=request)

    def announce(self, text, sid="", kind="announcement", still_valid=None, **fields):
        """A robot-initiated message: shown on the monitor and spoken when voice is active.

        still_valid: checked again just before a queued message is spoken; a notice that events
        have overtaken (the owner answered meanwhile) is then dropped instead of said late.
        """
        entry = dict(timestamp=time.time(), text=text, kind=kind, **fields)
        self.announcements.append(entry)
        with self.lock:
            targets = [sid] if sid in self.sessions else []
            if self.voice.sid in self.sessions and self.voice.sid not in targets:
                targets.append(self.voice.sid)
            for target in targets:
                session = self.sessions[target]
                session["seq"] += 1
                event = dict(seq=session["seq"], session_id=target, **entry)
                session["events"].append(event)
                if rclpy.ok():
                    self.trace.publish(String(data=json.dumps(event, ensure_ascii=False)))
        if still_valid is None:
            self.voice.announce(text)
            return
        try:
            self.voice.announce(text, valid=still_valid)
        except TypeError:  # a voice loop without the validity hook: say it as before
            self.voice.announce(text)

    def remember_notice(self, sid, user_id, note, text):
        """Keep a robot-initiated message in that user's own conversation memory."""
        group = [dict(role="user", content="（系統通知，非使用者發話）" + note),
                 dict(role="assistant", content=text)]
        with self.lock:
            session = self.sessions.get(sid)
            if session is None:
                return
            if session.get("actor") == user_id and "speaker_groups" not in session:
                session["groups"] = (session["groups"] + [group])[-self.history_groups:]
            else:
                memories = session.setdefault("speaker_groups", {})
                memories[user_id] = (memories.get(user_id, []) + [group])[-self.history_groups:]

    def handle_coordinator_event(self, event):
        request, kind = event["request"], event["kind"]
        owner, requester = self.coordinator.name(request["owner"]), self.coordinator.name(request["requester"])
        items = "、".join(request["object_names"])
        if kind == "escalated":
            sent = not request.get("remote_error")
            text = (f"{owner}沒有回應，我改傳訊息問他，{requester}請稍等。" if sent
                    else f"{owner}沒有回應，我也暫時聯絡不上他，{requester}請稍後再試。")
            self.announce(text, request["sid"], request_id=request["id"],
                          requester=request["requester"], owner=request["owner"],
                          still_valid=lambda request_id=request["id"]: self.request_pending(request_id))
        elif kind == "expired":
            self.announce(f"{requester}，{owner}一直沒有回覆借用{items}的請求，這次先取消。",
                          request["sid"], request_id=request["id"],
                          requester=request["requester"], owner=request["owner"])
        elif kind == "remote_decision":
            threading.Thread(target=self.finish_remote_decision, args=(request,), daemon=True).start()

    def inventory_brief(self, actor):
        """The current inventory as prompt context, so a "where is X" question needs one model call.

        The workbench holds a handful of items; larger inventories fall back to the lookup tool.
        """
        if os.getenv("PROJECT_A_INVENTORY_BRIEF", "1") == "0":
            return ""
        try:
            objects = self.inventory_lookup("", "", actor)
        except Exception:
            return ""
        if not objects or len(objects) > 40:
            return ""
        lines = [f"- {o.get('name')}（{o.get('object_id')}）：物主 {self.coordinator.name(o.get('owner', ''))}"
                 f"（{o.get('owner', '')}），現在在 {o.get('location')}，預設位置 {o.get('home_location', '')}"
                 for o in objects]
        return ("本輪開始時的庫存快照（剛從資料庫讀出，Workbrench 是桌面）。只是要回答物品在哪裡、是誰的、"
                "桌上有什麼這類問題時，直接依此回答，不必再呼叫 inventory。執行任何動作後，以工具回傳結果為準。"
                "預設位置只供你回答問題：歸位 restore 與清理 tidy 一律不要填 location，系統會自己放回預設位置。\n"
                + "\n".join(lines))

    def object_labels(self, actor):
        """object_id -> spoken name, for results said aloud. Empty when the lookup fails."""
        try:
            return {obj["object_id"]: obj["name"] for obj in self.inventory_lookup("", "", actor)
                    if obj.get("object_id") and obj.get("name")}
        except Exception:
            return {}

    @staticmethod
    def acknowledgement(action, item, tasks):
        """What the robot says the moment it starts moving, so the user is not left in silence."""
        item = (item or "").removeprefix("我的")
        if re.fullmatch(r"[A-Za-z]+\d+", item):  # never read an internal id aloud
            item = ""
        if action == "tidy":
            return "好的，我來整理桌面。"
        if len(tasks) > 1:
            return f"好的，我現在處理這{len(tasks)}樣東西。"
        target = tasks[0].get("target_location", "") if tasks else ""
        if action == "restore":
            return f"好的，我把{item or '東西'}放回去。"
        if re.fullmatch(r"[AB][1-4]", target):
            return f"好的，我把{item or '東西'}放到 {target}。"
        return f"好的，我現在去拿{item or '東西'}。"

    def execute_granted(self, request, turn_id, emit):
        """Run the borrower's original action now that the owner approved it."""
        try:
            receipt = self.query(request["args"], request["requester"], request["text"], turn_id, emit,
                                 sid=request["sid"], ack=False)
        except Exception as error:
            receipt = dict(execution="incomplete", error=str(error), physical_completion=False)
        self.coordinator.mark_executed(request["id"], receipt)
        return receipt

    def finish_remote_decision(self, request):
        owner, requester = self.coordinator.name(request["owner"]), self.coordinator.name(request["requester"])
        items, sid = "、".join(request["object_names"]), request["sid"]
        if request["state"] != "approved":
            self.tell_owner(request, f"收到，我會告訴{requester}這次不方便出借{items}。")
            text = f"{requester}，{owner}回覆說不方便出借{items}。"
            self.remember_notice(sid, request["requester"], f"{owner}透過訊息拒絕出借{items}。", text)
            return self.announce(text, sid, request_id=request["id"],
                          requester=request["requester"], owner=request["owner"])
        self.tell_owner(request, f"收到，謝謝{owner}。我現在把{items}拿給{requester}。")
        self.announce(f"{requester}，{owner}回覆同意了，我現在幫你拿{items}。", sid, request_id=request["id"],
                          requester=request["requester"], owner=request["owner"])
        if not self.capacity.acquire(timeout=120):
            return self.announce(f"{owner}已同意出借{items}，但我正在忙，請{requester}等一下再說一次。", sid,
                                 request_id=request["id"], requester=request["requester"], owner=request["owner"])
        tid = "grant-" + request["id"]
        def emit(kind, **fields):
            with self.lock:
                session = self.sessions.get(sid)
                if session is None:
                    return
                session["seq"] += 1
                event = dict(seq=session["seq"], timestamp=time.time(), session_id=sid, turn_id=tid, kind=kind, **fields)
                session["events"].append(event)
                if rclpy.ok():
                    self.trace.publish(String(data=json.dumps(event, ensure_ascii=False)))
        try:
            receipt = self.execute_granted(request, tid, emit)
        finally:
            self.capacity.release()
        # Never announce success for a carry the arm failed or the camera did not confirm (desk_act).
        done = (receipt.get("execution") in ("completed", "simulated", "simulated_completed", "noop")
                and not receipt.get("failure_say"))
        text = (f"{requester}，{items}已經幫你拿好了，用完記得還給{owner}。" if done else
                f"{requester}，{owner}同意了，但{receipt['failure_say']}" if receipt.get("failure_say") else
                f"{requester}，{owner}同意了，但搬運{items}沒有完成："
                f"{receipt.get('error') or receipt.get('clarification') or receipt.get('execution')}。")
        self.remember_notice(sid, request["requester"],
                             f"{owner}透過訊息同意出借{items}；系統代為執行，結果：{receipt.get('execution')}。", text)
        self.announce(text, sid, request_id=request["id"],
                          requester=request["requester"], owner=request["owner"])

    def decide_request(self, args, actor, turn_id, emit):
        """The owner answered aloud about one or more pending requests (comma-separated ids)."""
        ids = [i.strip() for i in args["item"].split(",") if i.strip()]
        if len(ids) == 1:
            return self.decide_one(dict(args, item=ids[0]), actor, turn_id, emit)
        results, errors = [], []
        for request_id in ids:
            try:
                results.append(self.decide_one(dict(args, item=request_id), actor, turn_id, emit))
            except ValueError as error:
                errors.append(str(error))
        if not results:
            raise ValueError("；".join(errors) or "沒有可處理的授權請求")
        merged = dict(decision=args["decision"] == "approve" and "approved" or "denied",
                      decisions=[{k: r.get(k) for k in ("decision", "requester_name", "objects", "execution")}
                                 for r in results],
                      receipts=[c for r in results for c in r.get("receipts", [])],
                      tasks=[t for r in results for t in r.get("tasks", [])],
                      physical_completion=any(r.get("physical_completion") for r in results))
        failed = [r for r in results if r.get("execution") not in
                  ("completed", "simulated", "simulated_completed", "noop")]
        merged["execution"] = failed[0].get("execution") if failed else results[0].get("execution", "noop")
        if failed and failed[0].get("error"):
            merged["error"] = failed[0]["error"]
        merged["spoken"] = "".join(r.get("spoken", "") for r in results)
        if all(r.get("say") for r in results):
            merged["say"] = "".join(r["say"] for r in results)
        if errors:
            merged["note"] = "部分請求無法處理：" + "；".join(errors)
        return merged

    def decide_one(self, args, actor, turn_id, emit):
        request = self.coordinator.resolve(args["item"], args["decision"], by=actor, channel="voice")
        requester = self.coordinator.name(request["requester"])
        items = "、".join(request["object_names"])
        emit("permission_decision", request_id=request["id"], decision=request["state"],
             owner=request["owner"], requester=request["requester"])
        if request["state"] != "approved":
            self.remember_notice(request["sid"], request["requester"],
                                 f"{self.coordinator.name(actor)}當面拒絕出借{items}。",
                                 f"{self.coordinator.name(actor)}說不方便出借{items}。")
            return dict(decision="denied", requester=request["requester"], requester_name=requester,
                        objects=request["object_names"], execution="noop", physical_completion=False,
                        say=f"好的，我會告訴{requester}這次不方便出借{items}。")
        owner_name = self.coordinator.name(actor)
        opening = f"好的，謝謝{owner_name}，我現在把{items}拿給{requester}。"
        emit("delta", field="content", text=opening)  # spoken at once, while the arm starts moving
        receipt = self.execute_granted(request, turn_id, emit)
        done = (receipt.get("execution") in ("completed", "simulated", "simulated_completed", "noop")
                and not receipt.get("failure_say"))  # failed or camera-unconfirmed carry: never "已經拿給"
        self.remember_notice(
            request["sid"], request["requester"],
            f"{self.coordinator.name(actor)}當面同意出借{items}；系統已代為執行原本的搬運，結果：{receipt.get('execution')}。",
            f"{self.coordinator.name(actor)}同意了，{items}" + ("已經拿給你了。" if done else "的搬運沒有完成。"))
        result = dict(decision="approved", requester=request["requester"], requester_name=requester,
                      objects=request["object_names"],
                      note="已替借用人執行他原本要求的搬運；請把結果告訴兩位使用者。",
                      **{key: receipt[key] for key in ("execution", "receipts", "error", "clarification",
                                                       "physical_completion", "store_result", "tasks",
                                                       "commands")
                         if key in receipt})
        result["spoken"] = opening
        if done:
            closing = f"{items}已經拿給{requester}了。"
            emit("delta", field="content", text=closing)
            result["say"] = result["spoken"] = opening + closing
        elif receipt.get("failure_say"):
            emit("delta", field="content", text=receipt["failure_say"])
            result["failure_say"] = receipt["failure_say"]
            result["say"] = result["spoken"] = opening + receipt["failure_say"]
        return result

    def speaker_context(self, speech_ended_at=None, speech_ended_mono=None):
        source = self.get_parameter('speaker_source').value
        if source == 'manual':
            return None
        context = self.speaker_identity.snapshot(speech_ended_at=speech_ended_at, speech_ended_mono=speech_ended_mono,
                                                 source=None if source == 'auto' else source,
                                                 require_live_match=True)
        # Per-profile similarities are for monitoring, not model input.
        context.pop('scores', None)
        return context

    def receive_identity(self, msg, feature=None):
        try:
            with self.lock:
                data = json.loads(msg.data)
                if feature:
                    self.speaker_identity.update_feature(data, direction=feature == 'direction')
                else:
                    self.speaker_identity.update(data)
        except (ValueError, TypeError) as error:
            self.get_logger().warning("Invalid speaker identity: " + str(error))

    def receive(self, msg):
        # The control room prevents coexistence; also fail closed for manual starts.
        if "workbench_agent" in self.get_node_names():
            self.get_logger().warning("舊版 Agent 正在運行，Jarvis 不重複處理正式輸入")
            return
        event_id = ""
        try:
            event = json.loads(msg.data)
            if not isinstance(event, dict):
                raise ValueError("輸入須為 JSON 物件")
            event_id, text = event.get("utterance_id"), event.get("text")
            actor = event.get("user_id", "")
            if not isinstance(event_id, str) or not event_id.strip() or len(event_id) > 128:
                raise ValueError("無效 utterance_id")
            if not isinstance(actor, str) or len(actor) > 64:
                raise ValueError("無效 user_id")
            fingerprint = json.dumps(event, sort_keys=True, ensure_ascii=False)
            if event_id in self.recent_inputs:
                previous, result = self.recent_inputs[event_id]
                if previous != fingerprint:
                    raise ValueError("ID_CONFLICT")
                if result:
                    self.results.publish(String(data=json.dumps(result, ensure_ascii=False)))
                return
            with self.lock:
                context = self.speaker_context()
                if context is not None:
                    actor = context['user_id']
            sid = self.legacy_sessions.get(actor)
            if sid not in self.sessions:
                sid = self.new_session(actor)
                self.legacy_sessions[actor] = sid
            self.recent_inputs[event_id] = (fingerprint, None)
            try:
                self.submit(sid, text, False, event_id=event_id, legacy=True)
            except Exception:
                self.recent_inputs.pop(event_id, None)
                raise
        except (ValueError, TypeError, KeyError) as error:
            self.results.publish(String(data=json.dumps(dict(utterance_id=event_id, status="error",
                message=str(error), error=str(error)), ensure_ascii=False)))

    def voice_event(self, sid, phase, **fields):
        if not rclpy.ok():
            return
        with self.lock:
            session = self.sessions.get(sid)
            if session is None:
                return
            session["seq"] += 1
            event = dict(seq=session["seq"], timestamp=time.time(), session_id=sid,
                         kind="voice_" + phase, mono=round(time.monotonic(), 3), **fields)
            session["events"].append(event)
            self.trace.publish(String(data=json.dumps(event, ensure_ascii=False)))

    def new_session(self, actor):
        if not isinstance(actor, str) or len(actor) > 64:
            raise ValueError("user_id 格式錯誤")
        if actor.strip() == RETIRED_USER_ID:
            raise ValueError("此使用者已移除，請改用目前登記的身分。")
        with self.lock:
            # Bounded RAM; evict only inactive sessions.
            if len(self.sessions) >= 32:
                oldest = next((k for k, v in self.sessions.items()
                               if not v["busy"] and k != self.voice.sid), None)
                if oldest is None:
                    raise ValueError("會話已滿")
                del self.sessions[oldest]
                self.legacy_sessions = {k: v for k, v in self.legacy_sessions.items() if v != oldest}
            sid = str(uuid.uuid4())
            self.sessions[sid] = dict(actor=actor, groups=[], turns=deque(maxlen=20),
                                      busy=False, phase="idle", events=deque(maxlen=300), seq=0,
                                      bypass_speaker_identity=False, assistant_name=DEFAULT_ASSISTANT_NAME,
                                      pending_action_text="")
            return sid

    def set_identity_override(self, sid, enabled, actor):
        if not isinstance(enabled, bool) or not isinstance(actor, str):
            raise ValueError('身分開關格式錯誤')
        if enabled:
            data = self.query(dict(action='users', item='', location='', person=''), '')
            if not actor or actor not in [u['user_id'] for u in data['users']]:
                raise ValueError('請選擇資料庫中存在的測試使用者')
        with self.lock:
            session = self.sessions[sid]
            if session['busy']:
                raise ValueError('請等待本輪結束再切換身分來源')
            changed = session['bypass_speaker_identity'] != enabled or (enabled and actor != session['actor'])
            if changed:
                # Never carry a previous person's task/history into another identity.
                session['groups'] = []
                session['speaker_groups'] = {}
                session['pending_action_text'] = ''
            session['bypass_speaker_identity'] = enabled
            if enabled:
                session['actor'] = actor
        return dict(ok=True, bypass_speaker_identity=enabled, user_id=actor if enabled else None)

    def emit(self, sid, tid, kind, **fields):
        with self.lock:
            session = self.sessions[sid]
            turn = session["turns"][-1]
            if kind == "delta":
                turn[fields["field"]] += fields["text"]
            else:
                session["seq"] += 1
                event = dict(seq=session["seq"], timestamp=time.time(), session_id=sid,
                             turn_id=tid, kind=kind, mono=round(time.monotonic(), 3), **fields)
                session["events"].append(event)
                if rclpy.ok():
                    self.trace.publish(String(data=json.dumps(event, ensure_ascii=False)))
            phases = {"model_start": "等待模型", "tool_start": "等待 Inventory Service",
                      "tool_end": "工具已回覆", "tool_error": "工具失敗", "tool_refused": "無法執行", "model_end": "模型已回覆",
                      "turn_end": "idle", "turn_error": "error",
                      "arm_dispatch": "等待手臂搬運", "arm_progress": "等待手臂與資料庫回報",
                      "vision_start": "拍照辨識桌面", "vision_result": "辨識完成",
                      "object_registered": "登記新物品"}
            session["phase"] = phases.get(kind, session["phase"])

    def inventory_lookup(self, item, person, actor):
        """Read-only object lookup used to learn who owns the items an action would touch."""
        req = Inventory.Request()
        req.action, req.item, req.location, req.person, req.user_id = "objects", item, "", person, actor
        req.text = "我 " + item + " " + person
        if not self.inventory.wait_for_service(timeout_sec=2):
            raise RuntimeError("Inventory Service 尚未啟動")
        future = self.inventory.call_async(req)
        ready = threading.Event()
        future.add_done_callback(lambda _: ready.set())
        if not ready.wait(10):
            self.inventory.remove_pending_request(future)
            raise TimeoutError("Inventory Service 等待超過 10 秒")
        response = future.result()
        if not response.ok:
            # Fail closed: an unreadable ownership lookup must never skip the permission check.
            raise Rejected(response.error or "無法確認物品擁有者")
        return json.loads(response.result_json).get("objects", [])

    def query(self, args, actor, text="", turn_id="", emit=None, sid="", ack=True):
        emit_fn = emit or (lambda *a, **k: None)
        arm_on = bool(self.get_parameter("arm_enabled").value)
        action_name = args.get("action", "")
        if action_name == "presence_update":
            away = args.get("status") == "away"
            self.coordinator.set_away(actor, away)
            emit_fn("presence", user_id=actor, away=away)
            return dict(execution="updated_presence", user_id=actor, away=away)
        if action_name == "permission_reply":
            receipt = self.decide_request(args, actor, turn_id, emit_fn)
            emit_fn("action_result", action=action_name, result=receipt)
            return receipt
        if action_name == "desk_scan" and args.get("location") == "find":
            receipt = self.desk_find(actor, turn_id, emit_fn, args.get("item", ""))
            emit_fn("action_result", action=action_name, result=receipt)
            return receipt
        if action_name == "desk_scan":
            receipt = self.desk_scan(actor, turn_id, emit_fn, args.get("item", ""))
            emit_fn("action_result", action=action_name, result=receipt)
            return receipt
        args = {key: args.get(key, "") for key in ("action", "item", "location", "person")}
        if action_name in (*GATED_ACTIONS, "restore") and args["item"].strip():
            # Ownership is decided here, before anything is dispatched, never by the model.
            try:
                found = self.inventory_lookup(args["item"], args["person"], actor)
            except Rejected:
                if not args["person"]:
                    raise
                found = []
            if not found and args["person"]:
                # Models sometimes put the requester in the owner filter ("拿給 U_A"). When nothing
                # matches, look the item up by name alone so the ownership check still applies.
                found = self.inventory_lookup(args["item"], "", actor)
                args["person"] = ""
            if action_name == "restore" and args["location"]:
                # A named destination is accepted only when it is the item's own home slot.
                if {obj.get("home_location") for obj in found} != {args["location"]}:
                    raise Rejected("歸位只能放回物品自己的預設位置；要放到別的位置請用 place，要改預設位置請用 set_home")
                args["location"] = ""
            foreign = self.coordinator.foreign(actor, action_name, found)
            if foreign:
                requests = self.coordinator.request_access(actor, args, text, foreign, sid, turn_id)
                receipt = self.coordinator.denial(actor, requests)
                emit_fn("permission_denied", requester=actor, owner=receipt["owner"],
                        objects=receipt["objects"], asked_via=receipt["asked_via"],
                        request_ids=receipt["request_ids"])
                emit_fn("action_result", action=action_name, result=receipt)
                return receipt
        if action_name in ROBOT_CONTROL_ACTIONS:
            if not arm_on:
                receipt = {
                    "execution": "arm_disabled",
                    "action": action_name,
                    "physical_completion": False,
                    "message": "目前機械手臂串聯尚未開啟（預設關閉），未執行機械手臂指令。請先於主控台確認單節點連線後開啟「機械手臂串聯」。",
                }
                emit_fn("action_result", action=action_name, result=receipt)
                return receipt
            if action_name == "home":
                receipt = self.arm_v1.execute([{"command": "home"}], actor, turn_id, emit_fn)
            else:
                receipt = self.arm_v1.execute_control(action_name, actor, turn_id, emit_fn)
            emit_fn("action_result", action=action_name, result=receipt)
            return receipt

        req = Inventory.Request()
        for key, value in args.items():
            setattr(req, key, value)
        req.user_id = actor
        if req.action in ("pick", "grab", "place", "move", "objects"):
            scope = lookup_scope(traditional(req.location))
            utterance = traditional(text)
            if req.action in ("pick", "place", "move"):
                require_delivery_direction(scope, utterance)
            elif req.action == "objects" and scope in (DELIVERY_GROUP, *DELIVERY_LOCATIONS):
                mentions = delivery_mentions(utterance)
                if mentions and scope not in mentions:
                    raise ValueError("請確認要查詢的交付區。")
        # Structured arguments may resolve pronouns from conversation history.
        # Preserve the explicit-rule check for home edits and registration intent.
        req.text = "我 " + " ".join(args.values())
        if req.action == "set_home":
            mine = args["person"] in ("@me", actor) or "我的" in text
            req.person = "@me" if mine else ""  # inventory.execute still enforces owner-only edits
            req.item = args["item"].removeprefix("我的")
            req.text = "把" + ("我的" if mine else "") + req.item + "的預設位置改為" + args["location"]
        if req.action == "move":
            if not any(word in text for word in ("登記", "記錄", "紀錄")):
                raise ValueError("move 只用於位置登記；實際搬運請使用 place")
        if req.action in ("pick", "grab"):
            req.text = "我 拿取 " + args["item"] + " " + args["person"]
        look = None
        if req.action == "tidy" and arm_on and desk_act.tidy_look_wanted(self.arm_v1.snapshot()):
            # Messy desk: look first, so the record follows what the camera sees (never moves anything).
            look = self.tidy_look(actor, turn_id, emit_fn)
        if not self.inventory.wait_for_service(timeout_sec=2):
            raise RuntimeError("Inventory Service 尚未啟動")
        future = self.inventory.call_async(req)
        ready = threading.Event()
        future.add_done_callback(lambda _: ready.set())
        if not ready.wait(10):
            self.inventory.remove_pending_request(future)
            raise TimeoutError("Inventory Service 等待超過 10 秒")
        response = future.result()
        if not response.ok:
            if req.action == "set_home":
                receipt = {"execution": "rejected", "action": "set_home", "error": response.error}
                emit_fn("action_result", action=req.action, result=receipt)
                return receipt
            raise Rejected(response.error)  # refused while planning: nothing was dispatched
        data = json.loads(response.result_json)
        if req.action in ("pick", "grab", "place", "restore", "tidy", "set_home", "move"):
            if req.action in ("pick", "grab", "place", "restore", "tidy") and not arm_on and not data.get("simulated"):
                receipt = {
                    **data,
                    "execution": "arm_disabled",
                    "physical_completion": False,
                    "message": "目前機械手臂串聯尚未開啟（預設關閉），未派送機械手臂搬運指令。請先於主控台確認單節點連線後開啟「機械手臂串聯」。",
                }
                emit_fn("action_result", action=req.action, result=receipt)
                return receipt
            from project_a_llm.chat_actions import finish_action
            tasks, spoken = data.get("tasks") or [], ""
            moving = req.action in ("pick", "grab", "place", "restore", "tidy") and tasks and not data.get("simulated")
            if look and look.get("spoken"):
                spoken = look["spoken"]  # already streamed: 「好的，我先看一下桌面。」+ corrections
            elif moving and ack:
                spoken = self.acknowledgement(req.action, args["item"], tasks)
                emit_fn("delta", field="content", text=spoken)
            receipt = finish_action(args, actor, turn_id, data,
                lambda task: self.arm.publish(String(data=json.dumps(task, ensure_ascii=False))),
                emit_fn, self.arm_v1.execute)
            if isinstance(receipt, dict) and look:
                receipt.update(look_offer=look.get("offer", ""), look_corrections=look.get("corrections", []),
                               gemini_calls=look.get("gemini_calls", 0))
                if look.get("offer"):
                    self.desk_offers[actor] = time.time()
            if isinstance(receipt, dict) and moving:
                receipt["spoken"] = spoken
                labels = self.object_labels(actor)
                receipt["labels"] = {t["object_id"]: labels[t["object_id"]] for t in tasks
                                     if t.get("object_id") in labels}
                self.attach_failure(receipt, args, actor, labels)
            return receipt
        snapshot = self.arm_v1.snapshot()
        return {**data, 'arm': {'arm_enabled': arm_on, **{key: snapshot.get(key) for key in (
            'online', 'state', 'phase', 'held_object', 'active_request_id', 'progress', 'error')}}}

    # ---- desk scan: photo from the arm camera, vision, registration -----------------------------
    def inventory_call(self, action, item, text, actor):
        """One Inventory service request outside the model's tool whitelist (register, vision_hints)."""
        req = Inventory.Request()
        req.action, req.item, req.location, req.person, req.user_id, req.text = action, item, "", "", actor, text
        if not self.inventory.wait_for_service(timeout_sec=2):
            raise RuntimeError("Inventory Service 尚未啟動")
        future = self.inventory.call_async(req)
        ready = threading.Event()
        future.add_done_callback(lambda _: ready.set())
        if not ready.wait(10):
            self.inventory.remove_pending_request(future)
            raise TimeoutError("Inventory Service 等待超過 10 秒")
        response = future.result()
        if not response.ok:
            raise Rejected(response.error or "資料庫拒絕這個請求")
        return json.loads(response.result_json)

    def desk_photo(self, actor, turn_id, emit, requested):
        """(entry, how, reason): a picture newer than the request, or a fresh inbox fallback."""
        wait = float(os.getenv("PROJECT_A_CAMERA_WAIT", "15"))
        max_age = float(os.getenv("PROJECT_A_CAMERA_MAX_AGE", "30"))
        if bool(self.get_parameter("arm_enabled").value):
            receipt = self.arm_v1.photo(actor, turn_id, emit)
            if receipt.get("execution") in ("completed", "simulated_completed"):
                shot = receipt.get("photo_event") or {}
                # The twin says when it could not deliver a picture; do not wait the full timeout then.
                budget = 1.0 if shot.get("delivered") is False else max(0.5, wait - (time.time() - requested))
                entry = self.camera_inbox.wait_newer(requested, budget)
                if entry:
                    return entry, "arm_photo", ""
                detail = shot.get("reason") if shot.get("delivered") is False else ""
                return None, "", "手臂拍了照，但照片沒有傳過來" + (f"（{detail}）" if detail else "")
            failed = (receipt.get("receipts") or [{}])[-1]
            reason = "手臂沒有完成拍照：" + arm_error_text(failed.get("error") or failed.get("execution") or "未知原因")
        else:
            reason = "手臂串聯沒有開啟"
        entry = self.camera_inbox.latest(max_age_sec=max_age)
        if entry:
            emit("vision_photo_fallback", reason=reason, age_sec=round(time.time() - entry["received_at"], 1))
            return entry, "inbox_latest", ""
        return None, "", reason + "，也沒有最近傳來的照片"

    def attach_failure(self, receipt, args, actor, labels):
        """A failed (or camera-unconfirmed) carry gets one fixed sentence and a voice follow-up offer."""
        try:
            rows = self.inventory_lookup("", "", actor)
        except Exception:
            rows = []
        owners = {row.get("object_id"): row.get("owner") for row in rows}
        sentence, offer = desk_act.failure_reply(args, receipt, labels, owners, actor, dict(self.coordinator.names))
        if not sentence and receipt.get("execution") in ("completed", "simulated_completed"):
            sentence = desk_act.unverified_note(receipt) or None
        if sentence:
            receipt["failure_say"] = sentence
        if offer:
            self.arm_offers[actor] = {**offer, "at": time.time()}
        else:
            self.arm_offers.pop(actor, None)

    def desk_find(self, actor, turn_id, emit, name):
        """「找找看」: the arm looks at every area (or the desk only) and locates the item by signature."""
        name = (name or "").removeprefix("我的")
        try:
            found = self.inventory_lookup(name, "", actor)
        except Exception:
            found = []
        if len(found) != 1:
            return dict(execution="find_unavailable", say=f"我不確定你要找哪一個{name or '東西'}，請說完整的名稱。",
                        spoken="", physical_completion=False, gemini_calls=0)
        row = found[0]
        hints = {h["object_id"]: h for h in self.inventory_call("vision_hints", "", "", actor).get("objects", [])}
        signature = (hints.get(row["object_id"]) or {}).get("signature")
        arm_on = bool(self.get_parameter("arm_enabled").value)
        if not signature and self.arm_v1.snapshot().get("simulated"):
            signature = desk_act.desk_local.twin_seed_signature(row["object_id"])  # the twin knows its looks

        def look_all():
            if not arm_on:
                return None
            hint = dict(signature=list(signature))
            if len(signature) == 8:
                hint["signature_version"] = "rgb8"  # so the arm matches it with its own detector
            receipt = self.arm_v1.look(actor, turn_id, emit, hints={row["object_id"]: hint})
            return receipt.get("look") if receipt.get("execution") in ("completed", "simulated_completed") else None
        vision = scan.load_vision()
        owner = row.get("owner")
        owner_word = "你的" if owner == actor else f"{dict(self.coordinator.names).get(owner, '別人')}的"
        receipt = desk_act.run_find(
            actor, emit, oid=row["object_id"], name=row.get("name") or name, owner_word=owner_word,
            signature=signature, look_all=look_all,
            desk_photo=lambda: self.desk_photo(actor, turn_id, emit, time.time()),
            calibration=self.calibration.get(vision),
            observe=lambda payload: self.inventory_call("observe", "", payload, actor))
        emit("vision_calls", count=0, mode="find")
        return receipt

    def tidy_look(self, actor, turn_id, emit):
        """The look before a tidy: photo, local match, record corrections. Returns what to say."""
        # The pre-look line costs stage time: speak it only when the look is slow (real arm photo pose).
        line, state, guard = desk_act.TIDY_LOOK_LINE, dict(done=False, said=False), threading.Lock()

        def say_line():
            with guard:
                if not state["done"]:
                    state["said"] = True
                    emit("delta", field="content", text=line)
        timer = threading.Timer(desk_act.tidy_look_say_after(), say_line)
        timer.daemon = True
        timer.start()
        emit("vision_start", user_id=actor, mode="tidy_look")
        try:
            entry, how, why = self.desk_photo(actor, turn_id, emit, time.time())
            vision = scan.load_vision()
            result = desk_act.tidy_look(
                actor, emit, entry=entry, calibration=self.calibration.get(vision), how=how,
                lookup_known=lambda: self.inventory_lookup("", "", actor),
                lookup_signed=lambda: self.inventory_call("vision_hints", "", "", actor).get("objects", []),
                observe=lambda payload: self.inventory_call("observe", "", payload, actor))
        finally:
            timer.cancel()
            with guard:
                state["done"] = True
        spoken = line if state["said"] else ""
        if result.get("note"):
            emit("delta", field="content", text=result["note"])
        result["spoken"] = spoken + result.get("note", "")
        emit("vision_calls", count=0, mode="tidy_look")
        return result

    def desk_scan(self, actor, turn_id, emit, given_name=""):
        requested = time.time()
        vision = scan.load_vision()
        # Local perception first (desk_act); the whole-frame Gemini scan stays as the fallback.
        receipt = desk_act.desk_scan_turn(
            actor, emit,
            take_photo=lambda: self.desk_photo(actor, turn_id, emit, requested),
            lookup_known=lambda: self.inventory_lookup("", "", actor),
            lookup_signed=lambda: self.inventory_call("vision_hints", "", "", actor).get("objects", []),
            register=lambda name, payload: self.inventory_call("register", name, payload, actor),
            observe=lambda payload: self.inventory_call("observe", "", payload, actor),
            vision=vision, calibration=self.calibration.get(vision), owner_names=dict(self.coordinator.names),
            given_name=given_name, pending=self.desk_pending.get(actor))
        pending = receipt.pop("pending", None)
        if pending:
            self.desk_pending[actor] = pending
        elif receipt.get("registered") or receipt.get("execution") == "scanned":
            self.desk_pending.pop(actor, None)
        emit("vision_calls", count=receipt.get("gemini_calls", 0), mode=receipt.get("mode", ""))
        return receipt

    def camera_status(self):
        """GET /api/camera: what the inbox holds (never the bytes) and how vision is configured."""
        entry = self.camera_inbox.latest()
        vision = scan.load_vision()
        calibration_path = os.getenv("PROJECT_A_VISION_CALIBRATION", "").strip()
        loaded = self.calibration.get(vision) is not None
        status = dict(available=bool(entry), vision=dict(
            module="vision.py" if vision is not scan.StandInVision else "stand-in (fake mode only)",
            fake=bool(os.getenv("PROJECT_A_VISION_FAKE", "").strip()),
            fake_path=os.getenv("PROJECT_A_VISION_FAKE", "").strip(),
            calibration_path=calibration_path, calibrated=loaded, calibration_error=self.calibration.error,
            sim_camera_image=os.getenv("PROJECT_A_SIM_CAMERA_IMAGE", "").strip()))
        if entry:
            status.update(age_sec=round(time.time() - entry["received_at"], 1), source=entry.get("source"),
                          mime=entry.get("mime"), size=len(entry.get("image") or b""),
                          received_at=entry["received_at"])
        return status

    def direct_arm_control(self, sid, command):
        """Out-of-band arm control (stop / resume / abort / reset_fault) even while a turn is moving the arm."""
        if command not in ("stop", "resume", "abort", "reset_fault"):
            raise ValueError("不支援的即時手臂控制指令")
        if not bool(self.get_parameter("arm_enabled").value):
            raise ValueError("目前機械手臂串聯尚未開啟，請先從主控台啟用")
        with self.lock:
            session = self.sessions[sid]
            actor = session.get("actor", "")
            session["seq"] += 1
            tid = f"ctrl-{session['seq']}"
        def emit_ctrl(kind, **fields):
            with self.lock:
                sess = self.sessions.get(sid)
                if not sess:
                    return
                sess["seq"] += 1
                ev = dict(seq=sess["seq"], timestamp=time.time(), session_id=sid, turn_id=tid, kind=kind, **fields)
                sess["events"].append(ev)
                if rclpy.ok():
                    self.trace.publish(String(data=json.dumps(ev, ensure_ascii=False)))
        return self.arm_v1.execute_control(command, actor, tid, emit_ctrl)

    def submit(self, sid, text, think, from_voice=False, event_id=None, legacy=False, speech_ended_at=None,
               speaker=None, location="", speech_ended_mono=None):
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise ValueError("請輸入 1–2000 字")
        if not isinstance(think, bool):
            raise ValueError("think 必須為布林值")
        if speaker is not None and (not isinstance(speaker, str) or len(speaker) > 64
                                    or location not in ("", "A", "B")):
            raise ValueError("speaker 或 location 格式錯誤")
        if not from_voice and self.voice.status["active"] and not self.voice.muted:
            raise ValueError("語音對話進行中；請先停止語音（或靜音）再輸入文字")
        urgent_ctrl = robot_control_command(text.strip())
        voice_name = self.voice.snapshot(sid).get("wake_name") if from_voice else None
        with self.lock:
            session = self.sessions[sid]
            if not self.capacity.acquire(blocking=False):
                # Allow urgent stop / resume / abort while an active turn is waiting on the robot arm!
                if (
                    urgent_ctrl
                    and urgent_ctrl["action"] in ("stop", "resume", "abort")
                    and bool(self.get_parameter("arm_enabled").value)
                    and self.arm_v1.has_active_task()
                ):
                    ctrl_action = urgent_ctrl["action"]
                    tid = str(uuid.uuid4())
                    threading.Thread(
                        target=self.direct_arm_control,
                        args=(sid, ctrl_action),
                        daemon=True,
                    ).start()
                    return tid
                raise ValueError("模型正在處理上一輪，請等待完成")
            tid = str(uuid.uuid4())
            session["busy"] = True
            session["phase"] = "準備中"
            session["turns"].append(dict(turn_id=tid, timestamp=time.time(), user=text.strip(), content="", thinking="",
                error="", assistant_name=voice_name or session["assistant_name"]))
            context = None if session['bypass_speaker_identity'] else (
                self.speaker_context(speech_ended_at, speech_ended_mono) if speech_ended_mono is not None
                else self.speaker_context(speech_ended_at))
            if speaker is not None:
                # Typed stand-in for a voiceprint: lets one text session play several speakers.
                context = dict(user_id=speaker, status="recognized" if speaker else "unknown", source="typed",
                               location=location, azimuth_deg=None, timestamp=time.time(),
                               delivery_location={"A": "Place_L", "B": "Place_R"}.get(location, ""))
            session["turns"][-1]["speaker_context"] = context
            session["turns"][-1]["actor"] = context["user_id"] if context is not None else session["actor"]
            session['turns'][-1]['identity_source'] = ('typed_speaker' if speaker is not None else
                'manual_override' if session['bypass_speaker_identity'] else
                'speaker' if context is not None else 'manual')
        threading.Thread(target=self.process, args=(sid, tid, text.strip(), think, from_voice, event_id, legacy), daemon=True).start()
        return tid

    def process(self, sid, tid, text, think, from_voice=False, event_id=None, legacy=False):
        emit = lambda kind, **fields: self.emit(sid, tid, kind, **fields)
        try:
            with self.lock:
                session = self.sessions[sid]
                turn = session["turns"][-1]
                actor, context = turn["actor"], turn["speaker_context"]
            if actor and context and context.get('source') == 'voice_detect':
                from project_a_llm.voice_detect_launch import mapped_profile
                profile = actor
                actor = mapped_profile(profile)
                users = self.query(dict(action='users', item='', location='', person=actor), '')['users']
                if not any(user['user_id'] == actor for user in users):
                    context = dict(context, status='unregistered')
                    actor = ''
                context = dict(context, user_id=actor, profile_id=profile)
                with self.lock:
                    turn.update(actor=actor, speaker_context=context)
            if actor == RETIRED_USER_ID:
                actor = ""
                if context is not None:
                    context = dict(context, user_id="", status="unregistered")
                with self.lock:
                    turn.update(actor=actor, speaker_context=context)
            from project_a_llm.chat_identity import resolve, split_declaration_and_task
            name, inline_task = split_declaration_and_task(text)
            effective_text = text
            identity_reply = None
            if context is not None and not actor and context.get('status') == 'unavailable':
                # Voiceprint mode, but the voiceprint node delivers nothing (not running, microphones
                # unplugged, or a PC without it): without this the conversation loops on "who are you?"
                # because a spoken 「我是員工A」 is ignored in voiceprint mode. Fall back to the spoken
                # declaration, remembered until someone else declares; each person keeps their own history.
                if name:
                    data = self.query(dict(action='users', item='', location='', person=''), '', name)
                    resolved = resolve(name, data['users'])
                    if resolved:
                        with self.lock:
                            session['declared_actor'] = resolved
                            pending_task = session.get('pending_action_text', '')
                            session['pending_action_text'] = ''
                        emit('identity_resolved', user_id=resolved, name=name,
                             source='spoken_declaration_no_voiceprint')
                        effective_text = inline_task or pending_task or text
                    else:
                        identity_reply = '找不到唯一符合「' + name + '」的使用者。請說「我是」加上已登記姓名；目前未執行搬運。'
                with self.lock:
                    actor = session.get('declared_actor', '')
                    if actor:
                        context = dict(context, user_id=actor, status='recognized', source='declared')
                        turn.update(actor=actor, speaker_context=context)
            if name and context is None:
                if actor:
                    if inline_task and resolve(name, [{'user_id': actor, 'name': ''}]) == actor:
                        effective_text = inline_task
                    elif not inline_task:
                        identity_reply = '目前對話已使用身分 ' + actor + '。如要切換使用者，請開始新對話並選擇身分。'
                else:
                    data = self.query(dict(action='users', item='', location='', person=''), '', name)
                    resolved = resolve(name, data['users'])
                    if resolved:
                        with self.lock:
                            session['actor'] = turn['actor'] = actor = resolved
                            pending_task = session.get('pending_action_text', '')
                            session['pending_action_text'] = ''
                        emit('identity_resolved', user_id=actor, name=name, source='explicit_manual_declaration')
                        if inline_task:
                            effective_text = inline_task
                        elif pending_task:
                            effective_text = pending_task
                    else:
                        identity_reply = '找不到唯一符合「' + name + '」的使用者。請說「我是」加上已登記姓名，或在頁面選擇身分；目前未執行搬運。'
            if context is not None and not identity_reply:
                target = context.get("delivery_location", "")
                normalized = traditional(effective_text)
                routed = apply_observed_delivery(normalized, target) if actor else normalized
                item, owned = (self_delivery_item(normalized) if not delivery_mentions(normalized) else ("", False))
                if item and self.query(dict(action='objects', item=item, location='', person=''), actor)['objects']:
                    if not actor:
                        identity_reply = '這一輪尚未確認聲紋身分，請再說一次。'
                        emit('identity_required', source='speaker')
                    else:
                        side = {'Place_L': '左交付區', 'Place_R': '右交付區'}.get(target, '交付區')
                        routed = '把' + ('我的' if owned else '') + item + '放到' + side
                if routed != normalized:
                    effective_text = routed
                    if target:
                        emit("delivery_direction", area=context.get("location", ""), target_location=target,
                             source=context.get("source", "voice_detect"))
            with self.lock:
                # Freeze identity at submission; never mix speakers' histories.
                if context is not None:
                    groups = copy.deepcopy(session.setdefault("speaker_groups", {}).get(actor, [])) if actor else []
                else:
                    groups = copy.deepcopy(session["groups"])
                # Keep whole tool exchanges; compact bulky fields in older turns to speed up prefill.
                compacted = []
                for idx, grp in enumerate(groups):
                    if idx < len(groups) - 2:
                        slim_grp = []
                        for msg in grp:
                            if msg.get("role") == "tool":
                                try:
                                    parsed = json.loads(msg.get("content", "{}"))
                                    if isinstance(parsed, dict):
                                        parsed.pop("locations", None)
                                        parsed.pop("arm", None)
                                        msg = {**msg, "content": json.dumps(parsed, ensure_ascii=False)}
                                except ValueError:
                                    pass
                            slim_grp.append(msg)
                        compacted.append(slim_grp)
                    else:
                        compacted.append(grp)
                groups = compacted
                def visible_size(items):
                    return len(json.dumps([[{k: v for k, v in m.items() if k != PRIVATE_PARTS} for m in g]
                                           for g in items], ensure_ascii=False))
                while groups and visible_size(groups) > self.history_chars:
                    groups.pop(0)
                history = [message for group in groups for message in group]
            emit("turn_start", model=self.model_name, history_turns=len(groups), actor=actor)
            extra_system, forced_call = "", None
            if actor:
                if not self.coordinator.names:
                    try:
                        self.coordinator.set_names(
                            self.query(dict(action='users', item='', location='', person=''), '')['users'])
                    except Exception:
                        pass
                self.coordinator.heard(actor)
                extra_system = "\n".join(part for part in (
                    self.inventory_brief(actor), self.coordinator.context_for(actor)) if part)
                targets = self.coordinator.reply_targets(actor, effective_text)
                decision = classify_reply(effective_text) if targets else ""
                if decision:
                    # A plain yes/no from the owner is resolved deterministically, without the model,
                    # and covers every open question unless specific items were named.
                    forced_call = dict(name="permission_reply", arguments=dict(
                        request_id=",".join(r["id"] for r in targets), decision=decision))
                pending_scan = self.desk_pending.get(actor)
                if (forced_call is None and pending_scan and desk_act.name_answer(effective_text)
                        and time.time() - pending_scan.get("asked_at", 0) <= desk_act.PENDING_TTL_SEC):
                    # 「它叫剪刀」 answers the scan's 「它叫什麼」: register what was seen, no model call.
                    forced_call = dict(name="desk_scan", arguments=dict(name=desk_act.name_answer(effective_text)))
                offered = self.desk_offers.get(actor)
                if (forced_call is None and offered and time.time() - offered <= desk_act.OFFER_TTL_SEC
                        and desk_act.accepts_offer(effective_text)):
                    # 「好，登記起來」 accepts the tidy's 「要登記成你的嗎？」: run the registration act.
                    self.desk_offers.pop(actor, None)
                    forced_call = dict(name="desk_scan", arguments={})
                arm_offer = self.arm_offers.get(actor)
                if forced_call is None and arm_offer and time.time() - arm_offer["at"] <= desk_act.FOLLOW_UP_TTL_SEC:
                    kind = desk_act.follow_up_kind(effective_text, arm_offer.get("kind"))
                    if kind:
                        # 「再試一次」/「找找看」 accepts the failed carry's offer: no model call.
                        self.arm_offers.pop(actor, None)
                        forced_call = (dict(name="workbench_action", arguments=arm_offer["args"]) if kind == "retry"
                                       else dict(name="desk_scan", arguments=dict(find=arm_offer.get("name", ""))))
            timing = dict(started=time.monotonic(), first_reply_ms=None, model_ms=0, model_calls=0,
                          first_token_ms=None, tool_ms=0, cached_tokens=0, prompt_tokens=0, templated=False)

            def turn_emit(kind, **fields):
                if kind == 'identity_required' and context is None:
                    with self.lock:
                        session['pending_action_text'] = effective_text
                # Per-turn latency budget, shown on the dashboard (where the time actually went).
                if kind == "delta" and fields.get("field") == "content" and timing["first_reply_ms"] is None:
                    timing["first_reply_ms"] = round((time.monotonic() - timing["started"]) * 1000)
                elif kind == "model_metrics":
                    timing["model_calls"] += 1
                    timing["model_ms"] += round((fields.get("total_duration") or 0) / 1e6)
                    timing["cached_tokens"] += fields.get("cached_tokens") or 0
                    timing["prompt_tokens"] += fields.get("prompt_eval_count") or 0
                    if timing["first_token_ms"] is None:
                        timing["first_token_ms"] = fields.get("first_token_ms")
                elif kind == "tool_end":
                    timing["tool_ms"] += fields.get("duration_ms") or 0
                elif kind == "reply_templated":
                    timing["templated"] = True
                emit(kind, **fields)
            if identity_reply:
                group = [dict(role='user', content=text), dict(role='assistant', content=identity_reply)]
            else:
                group = run_turn(self.model, history, effective_text, actor, think,
                    lambda args, actor: self.query(args, actor, effective_text, event_id or tid, turn_emit, sid=sid),
                    turn_emit, voice=from_voice, speaker_context=context, assistant_name=turn["assistant_name"],
                    extra_system=extra_system, forced_call=forced_call)
                if effective_text != text and group and group[0].get("role") == "user":
                    group[0]["content"] = text
            # Thinking is visible in the monitor but is not replayed as memory.
            end_voice = group[-1].pop("end_voice_conversation", False)
            for message in group:
                message.pop("thinking", None)
                message.pop("degraded", None)
            with self.lock:
                # Re-read: a robot-initiated notice may have been appended while this turn ran.
                if context is None:
                    session["groups"] = (session["groups"] + [group])[-self.history_groups:]
                elif actor:
                    memories = session.setdefault("speaker_groups", {})
                    if actor not in memories and len(memories) >= 32:
                        del memories[next(iter(memories))]
                    memories[actor] = (memories.get(actor, []) + [group])[-self.history_groups:]
                session["turns"][-1]["final"] = group[-1]["content"]
                if not identity_reply:
                    session["turns"][-1]["timing"] = dict(
                        {key: value for key, value in timing.items() if key != "started"},
                        total_ms=round((time.monotonic() - timing["started"]) * 1000))
                if end_voice:
                    session["turns"][-1]["end_voice_conversation"] = True
            emit("turn_end")
        except Exception as error:
            with self.lock:
                self.sessions[sid]["turns"][-1]["error"] = str(error)
            emit("turn_error", error=str(error))
        finally:
            with self.lock:
                turn = self.sessions[sid]["turns"][-1]
                result = dict(utterance_id=event_id or tid, session_id=sid, turn_id=tid,
                    status="error" if turn["error"] else "ok", tool="chat",
                    message=turn["error"] or turn.get("final", turn["content"]))
                self.sessions[sid]["busy"] = False
                if event_id in self.recent_inputs:
                    fingerprint, _ = self.recent_inputs[event_id]
                    self.recent_inputs[event_id] = (fingerprint, result)
                    if len(self.recent_inputs) > 512:
                        del self.recent_inputs[next(iter(self.recent_inputs))]
            if rclpy.ok():
                self.results.publish(String(data=json.dumps(result, ensure_ascii=False)))
            if legacy and rclpy.ok():
                self.legacy_speech.publish(String(data=json.dumps(
                    {"utterance_id": event_id, "text": result["message"]}, ensure_ascii=False)))
            self.capacity.release()

    def start_voice(self, sid, think, threshold, keyword, microphone, always_listen=False):
        self.voice.start(sid, think, threshold, keyword, microphone, always_listen=always_listen)
        with self.lock:
            self.sessions[sid]["assistant_name"] = keyword

    def voice_session_id(self):
        return self.voice.sid or "" if self.voice.status.get("active") else ""

    def active_session(self):
        """The session a dashboard should follow: the live voice session, else the latest turn's."""
        voice_sid = self.voice_session_id()
        if voice_sid:
            return dict(session_id=voice_sid, voice_active=True)
        with self.lock:
            latest = max(((s["turns"][-1].get("timestamp", 0), sid) for sid, s in self.sessions.items()
                          if s["turns"]), default=(0, ""))
        return dict(session_id=latest[1], voice_active=False)

    def snapshot(self, sid):
        voice = self.voice.snapshot(sid)
        arm_snap = self.arm_v1.snapshot()
        arm_on = bool(self.get_parameter("arm_enabled").value)
        with self.lock:
            session = self.sessions[sid]
            turns = [{**turn, "content": correct_self_introduction(turn["content"], turn["assistant_name"])}
                     for turn in session["turns"]]
            return copy.deepcopy(dict(session_id=sid, model=self.model_name, actor=session["actor"],
                assistant_name=session["assistant_name"],
                bypass_speaker_identity=session['bypass_speaker_identity'],
                speaker_observation=self.speaker_context(),
                speaker_diagnostics=with_clock_age(self.speaker_identity.snapshot(source='voice_detect', diagnostic=True)),
                identity_source='manual_override' if session['bypass_speaker_identity'] else
                    'speaker' if self.get_parameter('speaker_source').value != 'manual' else 'manual',
                arm_enabled=arm_on,
                arm={key: arm_snap.get(key) for key in (
                    'online', 'state', 'phase', 'held_object', 'active_request_id', 'progress', 'error', 'simulated', 'physical_driver')},
                voice_session_id=self.voice_session_id(),
                coordinator=self.coordinator.snapshot(), announcements=list(self.announcements)[-10:],
                memory={user: len(items) for user, items in session.get("speaker_groups", {}).items()},
                backend=getattr(self.model, "last_backend", "") or self.model_name,
                keys=self.key_summary(),
                busy=session["busy"], phase=session["phase"], turns=turns,
                events=list(session["events"]), service_ready=self.inventory.service_is_ready(), voice=voice))


CAMERA_TYPES = ("image/jpeg", "image/png", "image/webp")


def make_server(node):
    page_path = Path(__file__).with_name("chat.html")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, status, value, content_type="application/json; charset=utf-8"):
            body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def allowed(self):
            host = self.headers.get("Host", "")
            valid = {f"localhost:{node.port}", f"127.0.0.1:{node.port}"}
            origin = self.headers.get("Origin")
            return host in valid and (not origin or origin in {"http://" + h for h in valid})

        def do_GET(self):
            if not self.allowed():
                return self.respond(403, {"error": "僅允許同源本機請求"})
            url = urlsplit(self.path)
            if url.path == "/":
                return self.respond(200, page_path.read_bytes(), "text/html; charset=utf-8")
            if url.path == "/demo":
                demo_path = page_path.with_name("demo.html")
                if not demo_path.is_file():
                    return self.respond(404, {"error": "demo.html 尚未安裝"})
                return self.respond(200, demo_path.read_bytes(), "text/html; charset=utf-8")
            if url.path == "/keys":
                return self.respond(200, page_path.with_name("keys.html").read_bytes(), "text/html; charset=utf-8")
            if url.path == "/stage":  # audience-facing stage view; read per request so edits show on refresh
                stage_path = page_path.with_name("stage.html")
                if not stage_path.is_file():
                    return self.respond(404, {"error": "stage.html 尚未安裝"})
                return self.respond(200, stage_path.read_bytes(), "text/html; charset=utf-8")
            if url.path == "/cue":  # operator cue page (keyboard backup); read per request
                cue_path = page_path.with_name("cue.html")
                if not cue_path.is_file():
                    cue_path = Path(__file__).resolve().with_name("cue.html")
                if not cue_path.is_file():
                    return self.respond(404, {"error": "cue.html 尚未安裝"})
                return self.respond(200, cue_path.read_bytes(), "text/html; charset=utf-8")
            if url.path == "/api/cues":  # config/demo_cues.json, re-read every time; errors are listed, never raised
                return self.respond(200, demo_cues.load(cue_set=parse_qs(url.query).get("set", [""])[0]))
            if url.path == "/api/demo/reset":  # progress of the cue page's workbench reset
                return self.respond(200, demo_cues.RESET.status())
            if url.path == "/api/objects":  # read-only item list for the stage view's shelf map
                try:
                    objects = node.inventory_lookup("", "", "")
                except Exception as error:
                    return self.respond(503, {"error": str(error), "objects": []})
                return self.respond(200, {"objects": [
                    {key: o.get(key) for key in ("object_id", "name", "owner", "location", "home_location")}
                    for o in objects or []]})
            if url.path == "/api/camera":  # status only: age, source, size; never the picture
                return self.respond(200, node.camera_status())
            if url.path == "/api/discord":
                return self.respond(200, node.discord_settings())
            if url.path == "/api/keys":
                try:
                    return self.respond(200, node.key_magazine())
                except ValueError as error:
                    return self.respond(400, {"error": str(error)})
            if url.path == "/api/state":
                try:
                    sid = parse_qs(url.query).get("session_id", [""])[0]
                    return self.respond(200, node.snapshot(sid))
                except KeyError:
                    return self.respond(404, {"error": "會話不存在，請開始新對話"})
            if url.path == '/api/active-session':
                return self.respond(200, node.active_session())
            if url.path == '/api/coordinator':
                return self.respond(200, dict(node.coordinator.snapshot(), announcements=list(node.announcements)))
            if url.path == '/api/voice/capture':
                return self.respond(200, dict(settings=voice_capture.load_settings(), defaults=voice_capture.DEFAULTS))
            if url.path == '/api/voice/devices':
                from project_a_llm.jarvis_microphones import microphone_options
                return self.respond(200, microphone_options())
            if url.path == '/api/tts':
                return self.respond(200, node.voice.tts.status())
            self.respond(404, {"error": "Not found"})

        def receive_camera(self):
            """POST /api/camera: one raw picture from the robot camera receiver (or the arm twin)."""
            mime = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if mime not in CAMERA_TYPES:
                return self.respond(415, {"error": "需要 image/jpeg、image/png 或 image/webp 的原始影像"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                size = 0
            limit = int(os.getenv("PROJECT_A_CAMERA_MAX_BYTES", str(8 * 1024 * 1024)))
            if not 0 < size <= limit:
                return self.respond(413, {"error": f"影像大小需在 1 到 {limit} bytes 之間"})
            image = self.rfile.read(size)
            if len(image) != size:
                return self.respond(400, {"error": "影像資料不完整"})
            source = re.sub(r"[^A-Za-z0-9_.\-]", "", self.headers.get("X-Camera-Source") or "receiver")[:32] or "receiver"
            node.camera_inbox.put(image, mime, source)
            return self.respond(200, {"ok": True, "size": size, "mime": mime, "source": source})

        def do_POST(self):
            if not self.allowed():
                return self.respond(403, {"error": "僅允許同源本機請求"})
            if urlsplit(self.path).path == "/api/camera":
                return self.receive_camera()
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 16000:
                    raise ValueError("請求大小錯誤")
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError("需要 JSON 物件")
                if self.path == "/api/session":
                    return self.respond(200, {"session_id": node.new_session(data.get("user_id", ""))})
                if self.path == "/api/chat":
                    tid = node.submit(data["session_id"], data.get("text"), data.get("think", False),
                                      speaker=data.get("speaker"), location=data.get("location", ""))
                    if data.get("speak") is True:  # `/cue` keys: say the reply on the robot's speakers
                        node.voice.say_reply(data["session_id"], tid)
                    return self.respond(202, {"turn_id": tid})
                if self.path == '/api/discord':
                    return self.respond(200, node.discord_settings(data))
                if self.path == '/api/keys':
                    return self.respond(200, node.key_magazine(data))
                if self.path == '/api/coordinator/reply':
                    # The on-screen stand-in for the owner answering in the messaging app.
                    if data.get("decision") not in ("approve", "deny") or not isinstance(data.get("request_id"), str):
                        raise ValueError("需要 request_id 與 decision")
                    node.coordinator.notifier.inject(data["request_id"], data["decision"], str(data.get("text", ""))[:200])
                    return self.respond(200, {"ok": True})
                if self.path == '/api/coordinator/override':
                    # Cue page manual override (Discord failed): recorded as the operator's action.
                    if data.get("confirm") is not True:
                        raise ValueError("手動覆寫需要 confirm: true")
                    if data.get("decision") not in ("approve", "deny") or not isinstance(data.get("request_id"), str):
                        raise ValueError("需要 request_id 與 decision")
                    return self.respond(200, node.operator_override(data["request_id"], data["decision"]))
                if self.path == '/api/demo/reset':
                    # Cue page key Z (pressed twice): same reset as `run_demo.sh reset`, in the background.
                    if data.get("confirm") is not True:
                        raise ValueError("重設需要 confirm: true")
                    if node.voice.status.get("active"):
                        raise ValueError("語音對話進行中（靜音也算）：先停止語音再重設（/cue 的兩下 Z 會自動停止）")
                    if any(session["busy"] for session in node.sessions.values()):
                        raise ValueError("Jarvis 還在處理上一句，等它說完再重設")
                    arm = getattr(node, "arm_v1", None)
                    if arm is not None and arm.snapshot().get("state") in ("PAUSED", "BUSY"):
                        raise ValueError("手臂正在動或暫停中：先按 C（繼續）或兩下 X（放棄並放回），等它停好再重設")
                    return self.respond(202, demo_cues.RESET.start())
                if self.path == '/api/demo/twin-drop':
                    # Cue page, 3D version of the vision act: put the new object on the twin desk.
                    # Does nothing unless Jarvis is using that very twin (never with the real arm).
                    arm = getattr(node, "arm_v1", None)
                    snap = arm.snapshot() if arm is not None else {}
                    return self.respond(200, demo_cues.twin_drop(snap, data.get("drop"),
                                                                 data.get("only_if_missing") is True))
                if self.path == '/api/demo/twin-scatter':
                    # Cue page: move registered items onto the twin desk (never with the real arm).
                    arm = getattr(node, "arm_v1", None)
                    return self.respond(200, demo_cues.twin_scatter(arm.snapshot() if arm is not None else {},
                                                                    data.get("scatter")))
                if self.path == '/api/reset':
                    return self.respond(200, node.reset_runtime(bool(data.get("mock_notifier"))))
                if self.path == '/api/coordinator/presence':
                    node.coordinator.set_away(str(data.get("user_id", ""))[:64], bool(data.get("away", True)))
                    return self.respond(200, node.coordinator.snapshot())
                if self.path == '/api/identity':
                    return self.respond(200, node.set_identity_override(data['session_id'],
                        data.get('bypass_speaker_identity'), data.get('user_id', '')))
                if self.path == '/api/arm-control':
                    if data.get('command') in ('stop', 'abort'):
                        node.voice.speaker.cancel()  # Esc also cuts a reply being said aloud
                    sid = data['session_id']
                    if sid not in node.sessions:
                        raise ValueError('會話不存在')
                    return self.respond(200, node.direct_arm_control(sid, data.get('command', '')))
                if self.path == '/api/tts':
                    from project_a_llm.jarvis_tts import DEFAULT_TTS_SETTINGS, save_tts_settings
                    action = data.get('action', 'save')
                    if action == 'save':
                        save_tts_settings(data.get('settings', {}))
                        threading.Thread(target=node.voice.tts.warm_up, daemon=True).start()
                        return self.respond(200, node.voice.tts.status())
                    if action == 'reset':
                        save_tts_settings(DEFAULT_TTS_SETTINGS)
                        threading.Thread(target=node.voice.tts.warm_up, daemon=True).start()
                        return self.respond(200, node.voice.tts.status())
                    if action == 'preview':
                        wav_bytes = node.voice.tts.preview_wav_bytes(
                            data.get('text', ''), data.get('settings') or None)
                        return self.respond(200, wav_bytes, 'audio/wav')
                    raise ValueError('未知 TTS 操作')
                if self.path == '/api/voice/capture':
                    return self.respond(200, dict(settings=voice_capture.save_settings(data.get('settings'))))
                if self.path == '/api/voice/test':
                    if node.voice.status.get('active'):
                        raise ValueError('請先關閉進行中的語音對話，再測試麥克風')
                    from project_a_llm.jarvis_microphones import test_microphone
                    return self.respond(200, test_microphone(
                        data.get('microphone', ''), data.get('duration_sec', 3.0)))
                if self.path == "/api/voice":
                    sid = data["session_id"]
                    if sid not in node.sessions:
                        raise ValueError("會話不存在")
                    if data.get("action") == "stop":
                        node.voice.stop(sid)
                    elif data.get("action") == "wake":
                        node.voice.manual_wake(sid)
                    elif data.get("action") in ("mute", "unmute"):
                        node.voice.set_muted(sid, data["action"] == "mute")
                    elif data.get("action") == "say":
                        text = data.get("text")
                        if not isinstance(text, str) or not text.strip() or len(text) > 500:
                            raise ValueError("say 需要 1–500 字的 text")
                        node.voice.say(text, sid)
                    elif data.get("action") == "announce" and os.getenv("PROJECT_A_VOICE_TEST") == "1":
                        # Test hook (voice test mode only): queue a notice as the coordinator would.
                        text = data.get("text")
                        if not isinstance(text, str) or not text.strip() or len(text) > 500:
                            raise ValueError("announce 需要 1–500 字的 text")
                        node.voice.announce(text)
                    elif data.get("action") == "hush":
                        node.voice.speaker.cancel()
                    elif data.get("action") == "threshold":  # wake threshold, live and kept for next start
                        node.voice.set_wake_threshold(data.get("wake_threshold"))
                    elif data.get("action") == "start":
                        if node.sessions[sid]["busy"]:
                            raise ValueError("請等待當前回覆完成")
                        think = data.get("think", False)
                        if not isinstance(think, bool):
                            raise ValueError("think 必須為布林值")
                        always_listen = bool(data.get("always_listen", False))
                        node.start_voice(sid, think, data.get('wake_threshold'),
                                         data.get('wake_name', DEFAULT_ASSISTANT_NAME),
                                         data.get('microphone', ''),
                                         always_listen=always_listen)
                    else:
                        raise ValueError("未知語音操作")
                    return self.respond(200, {"ok": True})
                self.respond(404, {"error": "Not found"})
            except (ValueError, KeyError) as error:
                self.respond(400, {"error": str(error)})
            except (RuntimeError, TimeoutError) as error:
                self.respond(503, {"error": str(error)})

    return ThreadingHTTPServer(("127.0.0.1", node.port), Handler)


def main():
    rclpy.init()
    node = ChatNode()
    server = make_server(node)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    node.get_logger().info(f"Chat monitor: http://localhost:{node.port} model={node.model_name}")
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.voice.stop_event.set()
        if node.voice.thread:
            node.voice.thread.join(timeout=5)
        node.voice.tts.close()
        server.shutdown()
        server.server_close()
        node.destroy_node()
        rclpy.try_shutdown()
