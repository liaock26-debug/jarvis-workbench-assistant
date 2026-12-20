"""Ownership permissions, presence and owner-approval brokering (no ROS, no network)."""
import io
import json

import pytest

from project_a_llm import coordinator as coord
from project_a_llm.coordinator import (
    Coordinator, DiscordNotifier, MockNotifier, classify_reply, notifier_from_env,
)

PEN = dict(object_id="P01", name="筆", owner="U_A")
ERASER = dict(object_id="E01", name="橡皮擦", owner="U_A")
TAPE = dict(object_id="CT01", name="立可帶", owner="U_B")
LEAD = dict(object_id="LEAD01", name="筆芯盒", owner="U_B")
PICK = dict(action="pick", item="筆", location="", person="")


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class Unavailable(MockNotifier):
    def available(self, user_id):
        return False


@pytest.fixture(autouse=True)
def no_poll_throttle(monkeypatch):
    monkeypatch.setattr(coord.DiscordNotifier, "POLL_SECONDS", 0)


def make(notifier=None, **kwargs):
    clock = Clock()
    options = dict(presence_window=60, voice_timeout=20, grant_ttl=300, request_ttl=900)
    options.update(kwargs)
    broker = Coordinator(notifier or MockNotifier(), clock=clock, **options)
    broker.set_names([dict(user_id="U_A", name="員工A"), dict(user_id="U_B", name="員工B")])
    return broker, clock


@pytest.mark.parametrize("text,expected", [
    ("可以", "approve"), ("好啊", "approve"), ("OK!", "approve"), ("沒問題。", "approve"),
    ("嗯嗯", "approve"), ("✅", "approve"), ("借他吧", "approve"),
    ("不行", "deny"), ("不可以", "deny"), ("不", "deny"), ("No", "deny"), ("❌", "deny"),
    ("先不要", "deny"),
    ("", ""), ("可以嗎？", ""), ("好不好", ""), ("幫我拿筆", ""), (None, ""),
])
def test_classify_reply(text, expected):
    assert classify_reply(text) == expected


def test_presence_uses_window_and_away_flag():
    broker, clock = make()
    assert not broker.is_present("U_A")
    broker.heard("U_A")
    assert broker.is_present("U_A")
    clock.now += 60
    assert broker.is_present("U_A")
    clock.now += 0.1
    assert not broker.is_present("U_A")
    broker.heard("U_A")
    broker.set_away("U_A")
    assert not broker.is_present("U_A")
    broker.set_away("U_A", False)
    assert broker.is_present("U_A")
    broker.set_away("U_A")
    broker.heard("U_A")  # speaking again means the user is back
    assert broker.is_present("U_A")
    broker.heard("")
    assert "" not in broker.last_heard


def test_foreign_only_gates_taking_someone_elses_item():
    broker, _ = make()
    assert broker.foreign("U_B", "pick", [PEN, TAPE]) == [PEN]
    for action in ("grab", "place"):
        assert broker.foreign("U_B", action, [PEN]) == [PEN]
    # "move" only corrects the record ("the pen is on the desk"): nothing is taken from anybody
    for action in ("restore", "tidy", "objects", "set_home", "move"):
        assert broker.foreign("U_B", action, [PEN]) == []
    assert broker.foreign("U_A", "pick", [PEN, ERASER]) == []
    assert broker.foreign("", "pick", [PEN]) == []
    assert broker.foreign("U_B", "pick", [dict(PEN, owner="")]) == []
    broker.grants[("U_B", "P01")] = 2000.0
    assert broker.foreign("U_B", "pick", [PEN, ERASER]) == [ERASER]


def test_present_owner_is_asked_by_voice():
    notifier = MockNotifier()
    broker, clock = make(notifier)
    broker.heard("U_A")
    [request] = broker.request_access("U_B", PICK, "幫我拿筆", [PEN], sid="s1", turn_id="t1")
    assert request["channel"] == "voice" and request["asked_voice_at"] == clock.now
    assert request["state"] == "pending" and request["owner"] == "U_A"
    assert notifier.outbox == []
    denial = broker.denial("U_B", [request])
    assert denial["execution"] == "permission_denied" and denial["physical_completion"] is False
    assert denial["owner_present"] is True and denial["asked_via"] == "voice"
    assert denial["request_ids"] == [request["id"]]
    assert denial["objects"] == [dict(object_id="P01", name="筆")]
    assert "員工A" in denial["say"] and "可以嗎" in denial["say"] and "員工B" in denial["say"]


def test_absent_owner_is_asked_remotely_and_duplicates_are_reused():
    notifier = MockNotifier()
    broker, _ = make(notifier)
    [request] = broker.request_access("U_B", PICK, "幫我拿筆", [PEN])
    assert request["channel"] == "mock" and request["remote_id"] == "mock-" + request["id"]
    assert len(notifier.outbox) == 1 and notifier.outbox[0]["to"] == "U_A"
    assert "員工B想借用你的「筆」" in notifier.outbox[0]["text"]
    denial = broker.denial("U_B", [request])
    assert denial["owner_present"] is False and "傳訊息" in denial["say"]
    [again] = broker.request_access("U_B", PICK, "幫我拿筆", [PEN])
    assert again["id"] == request["id"] and len(notifier.outbox) == 1
    assert len(broker.requests) == 1


def test_one_request_per_owner_with_aligned_names():
    broker, _ = make()
    # Inventory returns objects in utterance order, not sorted by object_id.
    requests = broker.request_access("U_A", dict(PICK, item="筆芯盒和立可帶"), "", [LEAD, TAPE, PEN])
    assert [r["owner"] for r in requests] == ["U_B", "U_A"]
    assert requests[0]["object_ids"] == ["CT01", "LEAD01"]
    denial = broker.denial("U_A", requests[:1])
    assert denial["objects"] == [dict(object_id="CT01", name="立可帶"),
                                 dict(object_id="LEAD01", name="筆芯盒")]


def test_unreachable_owner_is_reported():
    broker, _ = make(Unavailable())
    [request] = broker.request_access("U_B", PICK, "", [PEN])
    assert request["remote_error"]
    assert "聯絡不上" in broker.denial("U_B", [request])["say"]


def test_only_the_owner_decides_by_voice_and_only_once():
    broker, clock = make()
    broker.heard("U_A")
    [request] = broker.request_access("U_B", PICK, "幫我拿筆", [PEN])
    with pytest.raises(ValueError, match="只有物主"):
        broker.resolve(request["id"], "approve", by="U_B")
    with pytest.raises(ValueError):
        broker.resolve(request["id"], "maybe", by="U_A")
    with pytest.raises(ValueError, match="找不到"):
        broker.resolve("nope", "approve", by="U_A")
    resolved = broker.resolve(request["id"], "approve", by="U_A", text="可以")
    assert resolved["state"] == "approved" and resolved["decided_by"] == "U_A"
    with pytest.raises(ValueError, match="已經處理過"):
        broker.resolve(request["id"], "deny", by="U_A")
    assert broker.foreign("U_B", "pick", [PEN]) == []
    clock.now += 300
    assert broker.has_grant("U_B", "P01")
    clock.now += 1
    assert not broker.has_grant("U_B", "P01")
    assert broker.foreign("U_B", "pick", [PEN]) == [PEN]


def test_deny_creates_no_grant():
    broker, _ = make()
    [request] = broker.request_access("U_B", PICK, "", [PEN])
    assert broker.resolve(request["id"], "deny", by="U_A")["state"] == "denied"
    assert broker.foreign("U_B", "pick", [PEN]) == [PEN]
    assert broker.pending_for("U_A") == []


def test_countdown_to_escalation_stands_still_while_the_floor_is_busy():
    """Jarvis still speaking the question, or the owner's answer in flight, is not silence."""
    notifier = MockNotifier()
    broker, clock = make(notifier)
    broker.heard("U_A")
    [request] = broker.request_access("U_B", PICK, "", [PEN])
    assert broker.tick(hold_voice=True) == []
    for _ in range(20):  # 30 s during which Jarvis talks and the owner's reply is recognised
        clock.now += 1.5
        assert broker.tick(hold_voice=True) == []
    assert not notifier.outbox and request["id"] in broker.requests
    clock.now += 19  # the floor is free: the usual 20 s of real silence now counts
    assert broker.tick() == []
    clock.now += 2
    [event] = broker.tick()
    assert event["kind"] == "escalated" and len(notifier.outbox) == 1
    # A long gap between ticks is never credited as more than 5 s of pause.
    broker2, clock2 = make(MockNotifier())
    broker2.heard("U_A")
    broker2.request_access("U_B", PICK, "", [PEN])
    broker2.tick()
    clock2.now += 60
    [event] = broker2.tick(hold_voice=True)
    assert event["kind"] == "escalated"


def test_tick_escalates_unanswered_voice_question():
    notifier = MockNotifier()
    broker, clock = make(notifier)
    broker.heard("U_A")
    [request] = broker.request_access("U_B", PICK, "", [PEN])
    clock.now += 20
    assert broker.tick() == []
    clock.now += 1
    [event] = broker.tick()
    assert event["kind"] == "escalated" and event["request"]["channel"] == "mock"
    assert len(notifier.outbox) == 1
    assert broker.tick() == []  # not escalated twice
    notifier.inject(request["id"], "approve", "可以")
    [event] = broker.tick()
    assert event["kind"] == "remote_decision" and event["request"]["state"] == "approved"
    assert event["request"]["decision_channel"] == "mock"
    assert broker.has_grant("U_B", "P01")


def test_tick_remote_reply_for_resolved_request_is_ignored_and_ttl_expires():
    notifier = MockNotifier()
    broker, clock = make(notifier)
    [first] = broker.request_access("U_B", PICK, "", [PEN])
    broker.resolve(first["id"], "deny", by="U_A")
    notifier.inject(first["id"], "approve")
    assert broker.tick() == []
    [second] = broker.request_access("U_B", PICK, "", [ERASER])
    clock.now += 901
    [event] = broker.tick()
    assert event["kind"] == "expired" and event["request"]["id"] == second["id"]
    notifier.inject(second["id"], "approve")
    assert broker.tick() == []
    assert not broker.has_grant("U_B", "E01")


def test_context_for_lists_pending_decisions_and_own_requests():
    broker, _ = make()
    assert broker.context_for("") == ""
    assert broker.context_for("U_A") == ""
    [request] = broker.request_access("U_B", PICK, "", [PEN])
    owner_view = broker.context_for("U_A")
    assert "request_id=" + request["id"] in owner_view and "permission_reply" in owner_view
    assert "尚未當面問過" in owner_view
    assert "等待物主回覆" in broker.context_for("U_B")
    broker.resolve(request["id"], "approve", by="U_A")
    assert "物主已同意，正在搬運中" in broker.context_for("U_B")
    broker.mark_executed(request["id"], dict(execution="completed"))
    owner_view = broker.context_for("U_A")
    assert "permission_reply" not in owner_view and "已決定過" in owner_view
    requester_view = broker.context_for("U_B")
    assert "物主已同意，已搬運完成" in requester_view and "以這份紀錄為準" in requester_view


def test_plain_answer_covers_every_open_request_unless_items_are_named():
    broker, _ = make()
    broker.heard("U_B")
    tape = dict(object_id="CT01", name="立可帶", owner="U_B")
    lead = dict(object_id="LEAD01", name="筆芯盒", owner="U_B")
    first = broker.request_access("U_A", PICK, "借立可帶", [tape])[0]
    second = broker.request_access("U_A", PICK, "借筆芯盒", [lead])[0]
    assert {r["id"] for r in broker.reply_targets("U_B", "可以")} == {first["id"], second["id"]}
    assert [r["id"] for r in broker.reply_targets("U_B", "立可帶可以")] == [first["id"]]
    assert broker.reply_targets("U_A", "可以") == []


def test_mock_notifier_inject_and_poll():
    notifier = MockNotifier()
    notifier.inject("r1", "approve", "好")
    assert notifier.poll([]) == [("r1", "approve", "好")]
    assert notifier.poll([]) == []
    notifier.tell("U_A", "hi")
    assert notifier.snapshot()["outbox"][-1]["kind"] == "tell"


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeDiscord:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, request, timeout):
        path = request.full_url.split("/api/v10", 1)[1]
        body = json.loads(request.data) if request.data else None
        self.calls.append((request.get_method(), path, body))
        assert request.headers["Authorization"] == "Bot tok"
        value = self.routes.get((request.get_method(), path))
        return FakeResponse(b"" if value is None else json.dumps(value).encode())


REACT = "/channels/C1/messages/M1/reactions/"
OK, NG = "%E2%9C%85", "%E2%9D%8C"


def discord(monkeypatch, routes, users=None):
    monkeypatch.setattr(coord.time, "sleep", lambda s: None)
    routes.setdefault(("POST", "/channels/C1/messages"), {"id": "M1", "author": {"id": "BOT"}})
    opener = FakeDiscord(routes)
    return DiscordNotifier("tok", {"U_A": "C1"}, users, opener=opener), opener


def remote_request(notifier):
    broker, clock = make(notifier)
    [request] = broker.request_access("U_B", PICK, "", [PEN])
    return broker, request


def test_discord_ask_posts_question_and_reactions(monkeypatch):
    notifier, opener = discord(monkeypatch, {})
    broker, request = remote_request(notifier)
    assert request["channel"] == "discord" and request["remote_id"] == "M1"
    method, path, body = opener.calls[0]
    assert (method, path) == ("POST", "/channels/C1/messages") and "立可帶" not in body["content"]
    assert "筆" in body["content"]
    assert [c[:2] for c in opener.calls[1:]] == [("PUT", REACT + OK + "/@me"), ("PUT", REACT + NG + "/@me")]
    assert notifier.bot_id == "BOT"
    assert not notifier.available("U_B")


def test_discord_reaction_from_owner_resolves_but_bot_reaction_does_not(monkeypatch):
    routes = {("GET", REACT + OK): [{"id": "BOT"}], ("GET", REACT + NG): [{"id": "BOT"}],
              ("GET", "/channels/C1/messages?after=M1&limit=10"): []}
    notifier, _ = discord(monkeypatch, routes)
    broker, request = remote_request(notifier)
    assert broker.tick() == []
    routes[("GET", REACT + NG)] = [{"id": "BOT"}, {"id": "OWNER"}]
    [event] = broker.tick()
    assert event["request"]["state"] == "denied" and event["request"]["decision_channel"] == "discord"


def test_discord_text_reply_and_user_restriction(monkeypatch):
    routes = {("GET", "/channels/C1/messages?after=M1&limit=10"): [
        {"author": {"id": "STRANGER"}, "content": "可以"},
        {"author": {"id": "BOT"}, "content": "可以"}]}
    notifier, _ = discord(monkeypatch, routes, users={"U_A": "OWNER"})
    broker, request = remote_request(notifier)
    assert broker.tick() == []
    routes[("GET", "/channels/C1/messages?after=M1&limit=10")].insert(
        0, {"author": {"id": "OWNER"}, "content": "好啊"})
    [event] = broker.tick()
    assert event["request"]["state"] == "approved" and event["request"]["decision_text"] == "好啊"


def test_discord_plain_text_reply_does_not_approve_two_requests(monkeypatch):
    monkeypatch.setattr(coord.time, "sleep", lambda s: None)
    posted = iter(["M1", "M2"])
    routes = {}

    class Opener(FakeDiscord):
        def __call__(self, request, timeout):
            if request.get_method() == "POST":
                return FakeResponse(json.dumps({"id": next(posted), "author": {"id": "BOT"}}).encode())
            return super().__call__(request, timeout)

    reply = {"author": {"id": "OWNER"}, "content": "可以"}
    routes[("GET", "/channels/C1/messages?after=M1&limit=10")] = [reply]
    routes[("GET", "/channels/C1/messages?after=M2&limit=10")] = [reply]
    notifier = DiscordNotifier("tok", {"*": "C1"}, opener=Opener(routes))
    broker, _ = make(notifier)
    first = broker.request_access("U_B", PICK, "", [PEN])[0]
    second = broker.request_access("U_A", PICK, "", [TAPE])[0]
    assert (first["remote_id"], second["remote_id"]) == ("M1", "M2")
    assert broker.tick() == []  # ambiguous: which request does "可以" answer?
    routes[("GET", "/channels/C1/messages?after=M1&limit=10")] = [
        dict(reply, message_reference={"message_id": "M1"})]
    [event] = broker.tick()
    assert event["request"]["id"] == first["id"] and event["request"]["state"] == "approved"


def test_discord_network_failure_is_retried_later(monkeypatch):
    notifier, opener = discord(monkeypatch, {})
    broker, request = remote_request(notifier)

    def broken(request, timeout):
        raise OSError("offline")

    notifier.opener = broken
    assert broker.tick() == []
    assert broker.pending_for("U_A")[0]["id"] == request["id"]


def test_notifier_from_env():
    assert isinstance(notifier_from_env({}), MockNotifier)
    assert not isinstance(notifier_from_env({"DISCORD_BOT_TOKEN": "t"}), DiscordNotifier)
    notifier = notifier_from_env({"DISCORD_BOT_TOKEN": " t ", "DISCORD_CHANNEL_ID": "9",
                                  "DISCORD_CHANNEL_U_A": "1", "DISCORD_CHANNEL_U_B": " ",
                                  "DISCORD_USER_U_A": "42"})
    assert isinstance(notifier, DiscordNotifier) and notifier.token == "t"
    assert notifier.channels == {"U_A": "1", "*": "9"}
    assert notifier.users == {"U_A": "42"}
    assert notifier.channel("U_B") == "9"


def test_approval_is_single_use_after_a_completed_handover():
    clock = [1000.0]
    c = Coordinator(MockNotifier(), clock=lambda: clock[0])
    c.heard("U_B")
    obj = dict(object_id="CT01", name="立可帶", owner="U_B")
    request = c.request_access("U_A", dict(action="place", item="立可帶", location="Workbrench", person=""),
                               "把立可帶拿到桌面", [obj])[0]
    c.resolve(request["id"], "approve", by="U_B", channel="voice")
    assert c.foreign("U_A", "place", [obj]) == []
    c.mark_executed(request["id"], dict(execution="incomplete"))
    assert c.foreign("U_A", "place", [obj]) == []  # a failed move keeps the approval
    c.mark_executed(request["id"], dict(execution="completed"))
    assert c.foreign("U_A", "place", [obj]) == [obj]  # borrowing again means asking again


def test_remote_question_is_sent_without_holding_the_lock():
    import threading

    class Probe(MockNotifier):
        def ask(self, request, text):
            seen = []

            def other_thread():
                got = coordinator.lock.acquire(timeout=1)
                seen.append(got)
                if got:
                    coordinator.lock.release()
            worker = threading.Thread(target=other_thread)
            worker.start()
            worker.join()
            self.free = seen[0]
            return super().ask(request, text)
    notifier = Probe()
    coordinator = Coordinator(notifier, clock=lambda: 1000.0)
    obj = dict(object_id="CT01", name="立可帶", owner="U_B")
    request = coordinator.request_access("U_A", dict(action="place", item="立可帶"), "借", [obj])[0]
    assert notifier.free is True
    assert request["channel"] == "mock" and request["remote_id"]


def test_discord_polling_is_throttled(monkeypatch):
    monkeypatch.setattr(coord.DiscordNotifier, "POLL_SECONDS", 60)
    notifier, opener = discord(monkeypatch, {("GET", REACT + OK): [{"id": "OWNER"}]})
    request = dict(id="r1", owner="U_A", remote_id=notifier.ask(dict(id="r1", owner="U_A"), "可以嗎"))
    before = len(opener.calls)
    assert notifier.poll([request]) == [("r1", "approve", "")]
    polled = len(opener.calls)
    assert polled > before and notifier.poll([request]) == [] and len(opener.calls) == polled


def test_discord_question_mentions_the_owner_and_verify_explains_problems(monkeypatch):
    from urllib.error import HTTPError
    routes = {("GET", "/users/@me"): {"id": "42", "username": "workbench-bot"},
              ("GET", "/channels/C1"): {"id": "C1", "name": "robot"}}
    notifier, opener = discord(monkeypatch, routes, users={"U_A": "777"})
    notifier.ask(dict(id="r1", owner="U_A"), "員工B想借你的筆，可以嗎？")
    body = next(body for method, path, body in opener.calls if method == "POST")
    assert body["content"].startswith("<@777> 員工B想借你的筆") and body["allowed_mentions"] == {"users": ["777"]}
    check = notifier.verify("U_A")
    assert check["ok"] and check["bot_name"] == "workbench-bot" and check["channel_name"] == "robot"
    assert check["invite"].endswith("client_id=42&scope=bot&permissions=68672") and notifier.bot_id == "42"

    def refuse(code, only=""):
        def opener(request, timeout):
            if only in request.full_url:
                raise HTTPError(request.full_url, code, "no", {}, io.BytesIO(b"{}"))
            return FakeDiscord(routes)(request, timeout)
        return DiscordNotifier("tok", {"*": "C1"}, opener=opener)
    assert "401" in refuse(401).verify()["error"]
    missing = refuse(403, "/channels/").verify()
    assert not missing["ok"] and "邀請連結" in missing["error"] and missing["invite"]
    assert "發言權限" in refuse(403, "/messages").send_test("測試")
    assert DiscordNotifier("tok", {}, opener=FakeDiscord(routes)).verify()["error"] == "還沒有填頻道 ID"


def test_save_env_keeps_other_lines_and_blanks_cleared_values(tmp_path, monkeypatch):
    from project_a_llm.llm_gemini import save_env
    env = tmp_path / ".env"
    env.write_text("# note\nGEMINI_API_KEYS=k1\nDISCORD_BOT_TOKEN=\n", encoding="utf-8")
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.delenv("DISCORD_USER_U_B", raising=False)
    assert save_env({"DISCORD_BOT_TOKEN": "tok", "DISCORD_USER_U_B": "777", "DISCORD_USER_U_A": ""}, str(env))
    assert env.read_text(encoding="utf-8") == "# note\nGEMINI_API_KEYS=k1\nDISCORD_BOT_TOKEN=tok\nDISCORD_USER_U_B=777\n"
    assert coord.os.environ["DISCORD_BOT_TOKEN"] == "tok"
    monkeypatch.setenv("PROJECT_A_ENV_FILE", str(env))
    monkeypatch.setenv("GEMINI_API_KEYS", "preset")  # so load_env leaves nothing behind after the test
    save_env({"DISCORD_BOT_TOKEN": ""})  # located through load_env, which must not bring the old value back
    assert "DISCORD_BOT_TOKEN=\n" in env.read_text(encoding="utf-8") and "DISCORD_BOT_TOKEN" not in coord.os.environ
    monkeypatch.delenv("DISCORD_USER_U_B", raising=False)
