"""ROS conversation and workbench action node with a local live monitoring console."""
import copy
import json
import os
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

from project_a_llm.chat_core import Ollama, ROBOT_CONTROL_ACTIONS, run_turn
from project_a_llm.chat_identity import DEFAULT_ASSISTANT_NAME, correct_self_introduction
from project_a_llm import voice_capture
from project_a_llm.chat_voice import VoiceLoop
from project_a_llm.speaker_identity import DIRECTION_TOPIC, RECOGNITION_TOPIC, IdentityCache, TOPIC
from project_a_llm.inventory import robot_control_command, self_delivery_item, traditional
from project_a_llm.workbench_layout import (
    DELIVERY_GROUP, DELIVERY_LOCATIONS, RETIRED_USER_ID, apply_observed_delivery, delivery_mentions,
    lookup_scope, require_delivery_direction,
)


class ChatNode(Node):
    def __init__(self):
        super().__init__("workbench_chat")
        self.model_name = self.declare_parameter("model", os.getenv("PROJECT_A_CHAT_MODEL", "qwen3.5:4b")).value
        self.port = self.declare_parameter("port", 8767).value
        self.model = Ollama(self.model_name)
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
        self.voice = VoiceLoop(self)
        self.legacy_sessions = {}
        self.recent_inputs = {}
        self.create_subscription(String, "/project_a/agent/input", self.receive, 10)

    def speaker_context(self, speech_ended_at=None):
        source = self.get_parameter('speaker_source').value
        if source == 'manual':
            return None
        context = self.speaker_identity.snapshot(speech_ended_at=speech_ended_at,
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
                         kind="voice_" + phase, **fields)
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
                             turn_id=tid, kind=kind, **fields)
                session["events"].append(event)
                if rclpy.ok():
                    self.trace.publish(String(data=json.dumps(event, ensure_ascii=False)))
            phases = {"model_start": "等待模型", "tool_start": "等待 Inventory Service",
                      "tool_end": "工具已回覆", "tool_error": "工具失敗", "model_end": "模型已回覆",
                      "turn_end": "idle", "turn_error": "error",
                      "arm_dispatch": "等待手臂搬運", "arm_progress": "等待手臂與資料庫回報"}
            session["phase"] = phases.get(kind, session["phase"])

    def query(self, args, actor, text="", turn_id="", emit=None):
        emit_fn = emit or (lambda *a, **k: None)
        arm_on = bool(self.get_parameter("arm_enabled").value)
        action_name = args.get("action", "")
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
            req.text = text
        if req.action == "move":
            if not any(word in text for word in ("登記", "記錄", "紀錄")):
                raise ValueError("move 只用於位置登記；實際搬運請使用 place")
        if req.action in ("pick", "grab"):
            req.text = "我 拿取 " + args["item"] + " " + args["person"]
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
            raise RuntimeError(response.error)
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
            return finish_action(args, actor, turn_id, data,
                lambda task: self.arm.publish(String(data=json.dumps(task, ensure_ascii=False))),
                emit_fn, self.arm_v1.execute)
        snapshot = self.arm_v1.snapshot()
        return {**data, 'arm': {'arm_enabled': arm_on, **{key: snapshot.get(key) for key in (
            'online', 'state', 'phase', 'held_object', 'active_request_id', 'progress', 'error')}}}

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

    def submit(self, sid, text, think, from_voice=False, event_id=None, legacy=False, speech_ended_at=None):
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise ValueError("請輸入 1–2000 字")
        if not isinstance(think, bool):
            raise ValueError("think 必須為布林值")
        if not from_voice and self.voice.status["active"]:
            raise ValueError("語音對話進行中；請先停止語音再輸入文字")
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
            session["turns"].append(dict(turn_id=tid, user=text.strip(), content="", thinking="",
                error="", assistant_name=voice_name or session["assistant_name"]))
            context = None if session['bypass_speaker_identity'] else self.speaker_context(speech_ended_at)
            session["turns"][-1]["speaker_context"] = context
            session["turns"][-1]["actor"] = context["user_id"] if context is not None else session["actor"]
            session['turns'][-1]['identity_source'] = ('manual_override' if session['bypass_speaker_identity'] else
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
                while groups and len(json.dumps(groups, ensure_ascii=False)) > 10000:
                    groups.pop(0)
                history = [message for group in groups for message in group]
            emit("turn_start", model=self.model_name, history_turns=len(groups))
            def turn_emit(kind, **fields):
                if kind == 'identity_required' and context is None:
                    with self.lock:
                        session['pending_action_text'] = effective_text
                emit(kind, **fields)
            if identity_reply:
                group = [dict(role='user', content=text), dict(role='assistant', content=identity_reply)]
            else:
                group = run_turn(self.model, history, effective_text, actor, think,
                    lambda args, actor: self.query(args, actor, effective_text, event_id or tid, turn_emit),
                    turn_emit, voice=from_voice, speaker_context=context, assistant_name=turn["assistant_name"])
                if effective_text != text and group and group[0].get("role") == "user":
                    group[0]["content"] = text
            # Thinking is visible in the monitor but is not replayed as memory.
            end_voice = group[-1].pop("end_voice_conversation", False)
            for message in group:
                message.pop("thinking", None)
            with self.lock:
                if context is None:
                    session["groups"] = (groups + [group])[-10:]
                elif actor:
                    memories = session["speaker_groups"]
                    if actor not in memories and len(memories) >= 32:
                        del memories[next(iter(memories))]
                    memories[actor] = (groups + [group])[-10:]
                session["turns"][-1]["final"] = group[-1]["content"]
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
                speaker_diagnostics=self.speaker_identity.snapshot(source='voice_detect', diagnostic=True),
                identity_source='manual_override' if session['bypass_speaker_identity'] else
                    'speaker' if self.get_parameter('speaker_source').value != 'manual' else 'manual',
                arm_enabled=arm_on,
                arm={key: arm_snap.get(key) for key in (
                    'online', 'state', 'phase', 'held_object', 'active_request_id', 'progress', 'error', 'simulated', 'physical_driver')},
                busy=session["busy"], phase=session["phase"], turns=turns,
                events=list(session["events"]), service_ready=self.inventory.service_is_ready(), voice=voice))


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
            if url.path == "/api/state":
                try:
                    sid = parse_qs(url.query).get("session_id", [""])[0]
                    return self.respond(200, node.snapshot(sid))
                except KeyError:
                    return self.respond(404, {"error": "會話不存在，請開始新對話"})
            if url.path == '/api/voice/capture':
                return self.respond(200, dict(settings=voice_capture.load_settings(), defaults=voice_capture.DEFAULTS))
            if url.path == '/api/voice/devices':
                from project_a_llm.jarvis_microphones import microphone_options
                return self.respond(200, microphone_options())
            if url.path == '/api/tts':
                return self.respond(200, node.voice.tts.status())
            self.respond(404, {"error": "Not found"})

        def do_POST(self):
            if not self.allowed():
                return self.respond(403, {"error": "僅允許同源本機請求"})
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
                    tid = node.submit(data["session_id"], data.get("text"), data.get("think", False))
                    return self.respond(202, {"turn_id": tid})
                if self.path == '/api/identity':
                    return self.respond(200, node.set_identity_override(data['session_id'],
                        data.get('bypass_speaker_identity'), data.get('user_id', '')))
                if self.path == '/api/arm-control':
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
