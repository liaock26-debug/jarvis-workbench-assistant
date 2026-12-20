"""On-site cue page: cue file loading/validation, operator override and the HTTP endpoints (no ROS spin)."""
import json
import socket
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from project_a_llm import demo_cues
from project_a_llm.coordinator import Coordinator, MockNotifier

REPO = Path(__file__).resolve().parents[3]
DEFAULT = REPO / "config" / "demo_cues.json"
TAPE = dict(object_id="CT01", name="立可帶", owner="U_B")
PICK = dict(action="pick", item="立可帶", location="", person="")


def write(tmp_path, data):
    path = tmp_path / "cues.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def minimal(**extra):
    data = dict(speakers={"U_A": "員工A", "U_B": "員工B"},
                acts=[dict(name="第一幕", cues=[dict(key="1", speaker="U_A", say="我的筆在哪裡", label="問筆")])])
    data.update(extra)
    return data


# ---- cue file -------------------------------------------------------------------------------------
def lines(result):
    return [c for act in result["acts"] for c in act["cues"]]


def test_default_cue_file_is_well_formed_for_any_script_length():
    """Holds whatever the script length (18 lines before 2026-12-19 night, 15 after): only structure is checked."""
    result = demo_cues.load(DEFAULT)
    assert result["ok"], result["errors"]
    cues = lines(result)
    assert result["acts"] and all(act["cues"] for act in result["acts"])
    assert [c["index"] for c in cues] == list(range(1, len(cues) + 1))
    keys = [c["key"] for c in cues] + [f["key"] for f in result["fallbacks"]]
    assert all(k for k in keys) and len(keys) == len(set(keys))           # every line has its own key
    assert not set(keys) & set(demo_cues.RESERVED_KEYS)
    for c in cues + result["fallbacks"]:
        assert c["type"] in demo_cues.TYPES
        if c["type"] in ("say", "owner_reply", "presence"):
            assert c["speaker"] in result["speakers"], c
        if c["type"] == "say":
            assert c["say"].strip()
    assert any(f["type"] == "say" for f in result["fallbacks"])          # a face-to-face fallback exists


def test_default_cue_lines_match_the_replayable_scenario():
    """The cue file and scenarios/demo/full_script.json must not drift apart."""
    scenario = json.loads((REPO / "scenarios/demo/full_script.json").read_text(encoding="utf-8"))
    said = [(s["speaker"], s["say"]) for s in scenario["steps"] if "say" in s]
    cues = [(c["speaker"], c["say"]) for act in demo_cues.load(DEFAULT)["acts"] for c in act["cues"]
            if c["type"] == "say"]
    assert set(said) - {("U_B", "清理桌面")} <= set(cues)


def test_missing_file_is_reported_not_raised(tmp_path):
    result = demo_cues.load(tmp_path / "nope.json")
    assert not result["ok"] and "找不到" in result["errors"][0] and result["acts"] == []


def test_bad_json_names_the_line(tmp_path):
    path = write(tmp_path, '{\n  "speakers": {"U_A": "員工A"},\n  "acts": [\n    {"name": "x" "cues": []}\n  ]\n}')
    result = demo_cues.load(path)
    assert not result["ok"]
    assert "第 4 行" in result["errors"][0] and "逗號" in result["errors"][0]


def test_duplicate_keys_are_rejected(tmp_path):
    data = minimal()
    data["acts"][0]["cues"].append(dict(key="1", speaker="U_B", say="我的立可帶在哪裡", label="問立可帶"))
    result = demo_cues.load(write(tmp_path, data))
    assert not result["ok"] and any("重複" in e for e in result["errors"])


def test_unknown_speaker_is_rejected_with_the_known_ones(tmp_path):
    data = minimal()
    data["acts"][0]["cues"][0]["speaker"] = "U_C"
    result = demo_cues.load(write(tmp_path, data))
    assert not result["ok"]
    assert any("U_C" in e and "U_A（員工A）" in e for e in result["errors"])


@pytest.mark.parametrize("key,message", [("Z", "保留"), ("esc", "只能是"), ("12", "只能是"), ("", "缺少")])
def test_reserved_or_malformed_keys(tmp_path, key, message):
    data = minimal()
    data["acts"][0]["cues"][0]["key"] = key
    result = demo_cues.load(write(tmp_path, data))
    assert not result["ok"] and any(message in e for e in result["errors"]), result["errors"]


def test_lower_case_keys_are_accepted(tmp_path):
    data = minimal()
    data["acts"][0]["cues"][0]["key"] = "q"
    result = demo_cues.load(write(tmp_path, data))
    assert result["ok"] and result["acts"][0]["cues"][0]["key"] == "Q"


def test_typed_cue_fields(tmp_path):
    data = minimal()
    data["acts"][0]["cues"] += [dict(key="2", type="owner_reply", decision="maybe", speaker="U_B", label="x"),
                                dict(key="3", type="arm", command="fly", label="y"),
                                dict(key="4", type="dance", label="z")]
    errors = demo_cues.load(write(tmp_path, data))["errors"]
    assert any("approve 或 deny" in e for e in errors)
    assert any("stop / resume / abort" in e for e in errors)
    assert any("未知的 type" in e for e in errors)


def test_fallbacks_must_be_lines_and_keys_unique(tmp_path):
    data = minimal(fallbacks=[dict(key="1", speaker="U_B", say="我回來了", label="b"),
                              dict(key="2", type="arm", command="stop", label="c")])
    errors = demo_cues.load(write(tmp_path, data))["errors"]
    assert any("重複" in e for e in errors) and any("備援句只能是 say" in e for e in errors)


def test_shape_errors_do_not_crash(tmp_path):
    for data in ([], {"speakers": {}, "acts": "x"}, {"speakers": {"bad": ""}, "acts": [1]}):
        result = demo_cues.load(write(tmp_path, data))
        assert not result["ok"] and result["errors"]


def test_default_path_prefers_env(tmp_path, monkeypatch):
    monkeypatch.setenv("PROJECT_A_CUES_FILE", str(tmp_path / "x.json"))
    assert demo_cues.default_path() == tmp_path / "x.json"
    monkeypatch.delenv("PROJECT_A_CUES_FILE")
    monkeypatch.setenv("PROJECT_A_ROOT", str(tmp_path))
    assert demo_cues.default_path() == tmp_path / "config" / "demo_cues.json"


# ---- reset job ------------------------------------------------------------------------------------
def wait_done(job, timeout=5):
    deadline = time.monotonic() + timeout
    while job.status()["state"] == "running" and time.monotonic() < deadline:
        time.sleep(0.02)
    return job.status()


def test_reset_job_runs_once_and_reports():
    gate = threading.Event()

    def runner():
        gate.wait(5)
        return True, "已重設"
    job = demo_cues.ResetJob(runner=runner)
    assert job.start()["state"] == "running"
    with pytest.raises(ValueError):
        job.start()
    gate.set()
    status = wait_done(job)
    assert status["state"] == "done" and status["ok"] is True and status["output"] == "已重設"


def test_reset_job_failure_is_reported():
    def boom():
        raise OSError("no python")
    job = demo_cues.ResetJob(runner=boom)
    job.start()
    status = wait_done(job)
    assert status["ok"] is False and "no python" in status["output"]


# ---- operator override ----------------------------------------------------------------------------
def pending_request():
    broker = Coordinator(MockNotifier(), clock=lambda: 1000.0)
    broker.set_names([dict(user_id="U_A", name="員工A"), dict(user_id="U_B", name="員工B")])
    broker.set_away("U_B")
    [request] = broker.request_access("U_A", PICK, "把立可帶拿到桌面", [TAPE])
    return broker, request


def test_override_is_recorded_as_operator_not_as_the_messaging_app():
    broker, request = pending_request()
    resolved = broker.override(request["id"], "approve")
    assert resolved["state"] == "approved"
    assert resolved["decided_by"] == "operator" and resolved["decision_channel"] == "operator"
    assert broker.has_grant("U_A", "CT01")
    assert "操作員代為記錄" in broker.context_for("U_A")
    with pytest.raises(ValueError):
        broker.override(request["id"], "deny")  # already decided


def test_override_deny_and_bad_decision():
    broker, request = pending_request()
    with pytest.raises(ValueError):
        broker.override(request["id"], "maybe")
    assert broker.override(request["id"], "deny")["state"] == "denied"


# ---- HTTP endpoints (make_server with a stand-in node) --------------------------------------------
def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(monkeypatch, tmp_path):
    from project_a_llm import chat_node
    broker, request = pending_request()
    handled = []
    node = SimpleNamespace(port=free_port(), coordinator=broker, sessions={}, voice=SimpleNamespace(status={}),
                           handle_coordinator_event=handled.append,
                           get_logger=lambda: SimpleNamespace(warning=lambda *a: None))
    node.operator_override = lambda rid, decision: chat_node.ChatNode.operator_override(node, rid, decision)
    monkeypatch.setattr(demo_cues, "RESET", demo_cues.ResetJob(runner=lambda: (True, "ok")))
    monkeypatch.setenv("PROJECT_A_CUES_FILE", str(DEFAULT))
    httpd = chat_node.make_server(node)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield SimpleNamespace(node=node, request=request, handled=handled, base=f"http://localhost:{node.port}")
    httpd.shutdown()
    httpd.server_close()


def call(base, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, method="GET" if body is None else "POST",
                                 headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5) as response:
            raw = response.read()
            return response.status, raw if path == "/cue" else json.loads(raw)
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_cue_page_and_cue_file_are_served(server):
    status, page = call(server.base, "/cue")
    assert status == 200 and b"/api/cues" in page and b"/api/coordinator/override" in page
    status, cues = call(server.base, "/api/cues")
    assert status == 200 and cues["ok"] and len(cues["acts"]) == 5


def test_broken_cue_file_still_answers_200_with_errors(server, monkeypatch, tmp_path):
    monkeypatch.setenv("PROJECT_A_CUES_FILE", str(write(tmp_path, "{oops")))
    status, cues = call(server.base, "/api/cues")
    assert status == 200 and not cues["ok"] and "JSON" in cues["errors"][0]


def test_override_endpoint_requires_confirm_and_finishes_like_a_remote_reply(server):
    rid, outbox = server.request["id"], server.node.coordinator.notifier.outbox
    asked = list(outbox)  # the original question to the owner
    status, error = call(server.base, "/api/coordinator/override", dict(request_id=rid, decision="approve"))
    assert status == 400 and "confirm" in error["error"]
    status, error = call(server.base, "/api/coordinator/override", dict(request_id=rid, decision="yes", confirm=True))
    assert status == 400
    body = dict(request_id=rid, decision="approve", confirm=True)
    status, result = call(server.base, "/api/coordinator/override", body)
    assert status == 200 and result["request"]["decision_channel"] == "operator"
    assert server.handled[0]["kind"] == "remote_decision"
    assert outbox == asked  # nothing new was sent to the messaging app
    status, error = call(server.base, "/api/coordinator/override", dict(request_id=rid, decision="deny", confirm=True))
    assert status == 400 and "處理過" in error["error"]


def test_reset_endpoint_is_guarded(server):
    assert call(server.base, "/api/demo/reset", dict())[0] == 400
    server.node.voice.status["active"] = True
    status, error = call(server.base, "/api/demo/reset", dict(confirm=True))
    assert status == 400 and "語音" in error["error"]
    server.node.voice.status["active"] = False
    server.node.sessions["s"] = dict(busy=True)
    assert call(server.base, "/api/demo/reset", dict(confirm=True))[0] == 400
    server.node.sessions["s"]["busy"] = False
    server.node.arm_v1 = SimpleNamespace(snapshot=lambda: dict(state="PAUSED"))
    status, error = call(server.base, "/api/demo/reset", dict(confirm=True))
    assert status == 400 and "暫停" in error["error"]
    server.node.arm_v1 = SimpleNamespace(snapshot=lambda: dict(state="IDLE"))
    status, started = call(server.base, "/api/demo/reset", dict(confirm=True))
    assert status == 202 and started["state"] in ("running", "done")
    status = wait_done(demo_cues.RESET)
    assert status["ok"] and call(server.base, "/api/demo/reset")[1]["state"] == "done"


def test_offline_set_is_valid_and_aligned_with_the_main_set():
    """Every normal line has an offline counterpart on the same key and position, or says why not in its note."""
    main = demo_cues.load(DEFAULT)
    offline = demo_cues.load(DEFAULT.with_name("demo_cues_offline.json"))
    assert offline["ok"], offline["errors"]
    off_by_key = {c["key"]: c for c in lines(offline)}
    for cue in lines(main):
        twin = off_by_key.get(cue["key"])
        assert (twin is not None and twin["index"] == cue["index"]) or "離線" in (cue.get("note") or ""), cue
    assert set(off_by_key) <= {c["key"] for c in lines(main)}             # no offline-only keys to learn


def test_cue_set_names_are_restricted(monkeypatch):
    monkeypatch.setenv("PROJECT_A_CUES_FILE", str(DEFAULT))
    assert demo_cues.set_path("offline") == DEFAULT.with_name("demo_cues_offline.json")
    result = demo_cues.load(cue_set="../../etc/passwd")
    assert not result["ok"] and "台詞組" in result["errors"][0]


def test_presence_cue_needs_a_boolean(tmp_path):
    data = minimal()
    data["acts"][0]["cues"].append(dict(key="2", type="presence", speaker="U_B", away="yes", label="b"))
    assert any("away" in e for e in demo_cues.load(write(tmp_path, data))["errors"])
    data["acts"][0]["cues"][-1]["away"] = True
    assert demo_cues.load(write(tmp_path, data))["ok"]


def test_cues_endpoint_selects_a_set(server):
    status, cues = call(server.base, "/api/cues?set=offline")
    assert status == 200 and cues["ok"] and cues["set"] == "offline" and "離線" in cues["title"]


def test_cue_page_speaks_through_the_server_and_mutes_instead_of_unloading():
    page = (Path(demo_cues.__file__).parent / "cue.html").read_text(encoding="utf-8")
    assert "speak:!!(ui.speak&&serverSpeech)" in page          # cue keys ask the server to say the reply
    assert "action:'mute'" in page and "action:'unmute'" in page  # V mutes while a voice session exists
    assert "action:'say'" in page                               # one short line arms announcements
    assert "voice_say_error" in page and "browserSpeak" in page  # browser playback only as a fallback


# ---- 3D version of the vision act: put the new object on the twin desk ---------------------------
def test_twin_drop_cues_are_validated(tmp_path):
    data = minimal(fallbacks=[dict(key="P", type="twin_drop", drop="剪刀", label="3D 桌面放剪刀")])
    data["acts"][0]["cues"][0]["drop"] = "剪刀"
    result = demo_cues.load(write(tmp_path, data))
    assert result["ok"], result["errors"]
    assert result["fallbacks"][0] == dict(result["fallbacks"][0], type="twin_drop", drop="剪刀", key="P")
    assert lines(result)[0]["drop"] == "剪刀"
    bad = minimal(fallbacks=[dict(key="P", type="twin_drop", label="x"),
                             dict(key="K", type="arm", command="stop", label="y")])
    bad["acts"][0]["cues"][0]["drop"] = "一" * 21
    errors = demo_cues.load(write(tmp_path, bad))["errors"]
    assert sum("「drop」" in e for e in errors) == 2 and any("備援句只能是" in e for e in errors)


@pytest.fixture
def fake_twin():
    """A stand-in for arm_sim's HTTP API: GET /api/state and POST /api/desk (needs X-Arm-Sim: 1)."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    seen = SimpleNamespace(state=dict(boot_id="twin-1", desk=dict(strangers=[]), object_info={},
                                      objects={"E01": "A4", "P01": "A1"}), posts=[])

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, body):
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            self.reply(200, seen.state)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.posts.append((self.headers.get("X-Arm-Sim"), body))
            if "scatter" in body:
                for oid in body["scatter"]:
                    seen.state["objects"][oid] = "Workbrench"
                return self.reply(200, dict(ok=True, scattered=body["scatter"]))
            seen.state["desk"]["strangers"].append(dict(label=body["drop"]["label"]))
            self.reply(200, dict(ok=True, dropped=dict(label=body["drop"]["label"])))

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    seen.port = httpd.server_address[1]
    yield seen
    httpd.shutdown()
    httpd.server_close()


def test_twin_drop_never_touches_a_real_arm_or_a_foreign_twin(fake_twin):
    twin = dict(online=True, simulated=True, boot_id="twin-1")
    real = demo_cues.twin_drop(dict(twin, simulated=False), "剪刀", port=fake_twin.port)
    assert real == dict(real, ok=True, dropped=False, reason="real_arm")
    assert demo_cues.twin_drop(dict(twin, online=False), "剪刀", port=fake_twin.port)["reason"] == "arm_offline"
    assert demo_cues.twin_drop(dict(twin, boot_id="other"), "剪刀", port=fake_twin.port)["reason"] == "twin_mismatch"
    assert fake_twin.posts == []                                       # nothing was put on any desk
    with pytest.raises(ValueError):
        demo_cues.twin_drop(twin, "", port=fake_twin.port)


def test_twin_drop_puts_the_object_once(fake_twin):
    twin = dict(online=True, simulated=True, boot_id="twin-1")
    first = demo_cues.twin_drop(twin, "剪刀", only_if_missing=True, port=fake_twin.port)
    assert first["ok"] and first["dropped"] and fake_twin.posts == [("1", {"drop": {"label": "剪刀"}})]
    again = demo_cues.twin_drop(twin, "剪刀", only_if_missing=True, port=fake_twin.port)
    assert again == dict(again, ok=True, dropped=False, reason="already") and len(fake_twin.posts) == 1
    fake_twin.state["desk"]["strangers"].clear()
    fake_twin.state["object_info"] = {"N01": {"name": "剪刀", "owner": "U_A"}}   # registered meanwhile
    assert demo_cues.twin_drop(twin, "剪刀", only_if_missing=True, port=fake_twin.port)["reason"] == "already"
    assert demo_cues.twin_drop(twin, "剪刀", port=fake_twin.port)["dropped"]      # the P key always drops


def test_twin_drop_endpoint_and_page(server):
    status, body = call(server.base, "/api/demo/twin-drop", {"drop": "剪刀"})
    assert status == 200 and body["reason"] == "arm_offline" and not body["dropped"]   # stand-in node: no arm
    status, body = call(server.base, "/api/demo/twin-drop", {"drop": ""})
    assert status == 400
    page = (Path(demo_cues.__file__).parent / "cue.html").read_text(encoding="utf-8")
    assert "/api/demo/twin-drop" in page and "only_if_missing" in page


# ---- showcase cut: move a registered item onto the twin desk; pick the cut on /cue ----------------
def test_twin_scatter_cues_are_validated(tmp_path):
    data = minimal(fallbacks=[dict(key="G", type="twin_scatter", scatter=["E01"], label="3D：橡皮擦移到桌上")])
    data["acts"][0]["cues"][0]["scatter"] = ["E01", "P01"]
    result = demo_cues.load(write(tmp_path, data))
    assert result["ok"], result["errors"]
    assert result["fallbacks"][0]["scatter"] == ["E01"] and lines(result)[0]["scatter"] == ["E01", "P01"]
    bad = minimal(fallbacks=[dict(key="G", type="twin_scatter", scatter="E01", label="x"),
                             dict(key="K", type="twin_scatter", scatter=["e01"], label="y")])
    bad["acts"][0]["cues"][0]["scatter"] = []
    errors = demo_cues.load(write(tmp_path, bad))["errors"]
    assert sum("「scatter」" in e for e in errors) == 3


def test_twin_scatter_moves_once_and_never_touches_a_real_arm(fake_twin):
    twin = dict(online=True, simulated=True, boot_id="twin-1")
    assert demo_cues.twin_scatter(dict(twin, simulated=False), ["E01"], port=fake_twin.port)["reason"] == "real_arm"
    assert demo_cues.twin_scatter(dict(twin, boot_id="x"), ["E01"], port=fake_twin.port)["reason"] == "twin_mismatch"
    assert demo_cues.twin_scatter(twin, ["Z99"], port=fake_twin.port)["reason"] == "unknown"
    assert fake_twin.posts == []
    first = demo_cues.twin_scatter(twin, ["E01"], port=fake_twin.port)
    assert first["ok"] and first["moved"] == ["E01"] and fake_twin.posts == [("1", {"scatter": ["E01"]})]
    again = demo_cues.twin_scatter(twin, ["E01"], port=fake_twin.port)
    assert again == dict(again, ok=True, moved=[], already=["E01"], reason="already") and len(fake_twin.posts) == 1
    fake_twin.state["held_object"] = "P01"
    assert demo_cues.twin_scatter(twin, ["P01"], port=fake_twin.port)["reason"] == "arm_busy"
    with pytest.raises(ValueError):
        demo_cues.twin_scatter(twin, "E01", port=fake_twin.port)


def test_twin_scatter_endpoint_and_cut_switch(server, tmp_path, monkeypatch):
    status, body = call(server.base, "/api/demo/twin-scatter", {"scatter": ["E01"]})
    assert status == 200 and body["reason"] == "arm_offline" and body["moved"] == []
    assert call(server.base, "/api/demo/twin-scatter", {"scatter": "E01"})[0] == 400
    base = tmp_path / "demo_cues.json"
    base.write_text(json.dumps(minimal()), encoding="utf-8")
    showcase = minimal()
    showcase["title"] = "showcase"
    (tmp_path / "demo_cues_showcase.json").write_text(json.dumps(showcase), encoding="utf-8")
    offline = json.dumps(dict(showcase, title="sc-off"))
    (tmp_path / "demo_cues_showcase_offline.json").write_text(offline, encoding="utf-8")
    monkeypatch.setenv("PROJECT_A_CUES_FILE", str(base))
    assert call(server.base, "/api/cues?set=showcase")[1]["title"] == "showcase"
    assert call(server.base, "/api/cues?set=showcase_offline")[1]["title"] == "sc-off"
    page = (Path(demo_cues.__file__).parent / "cue.html").read_text(encoding="utf-8")
    assert "/api/demo/twin-scatter" in page and "cutBadge" in page and "showcase" in page


@pytest.mark.parametrize("name", ["cue.html", "stage.html"])
def test_pages_have_a_typed_prompt_row(name):
    page = (Path(demo_cues.__file__).parent / name).read_text(encoding="utf-8")
    assert 'id="typedText"' in page and 'data-u="U_A"' in page and 'data-u="U_B"' in page
    assert "isComposing" in page and "keyCode===229" in page   # Enter in the Chinese input method never sends
    assert page.index("action:'mute'});muted=true") < page.index("if(muted)try{await api('/api/voice'")  # mic comes back
