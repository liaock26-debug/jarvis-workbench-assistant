"""Deterministic tool boundary and multi-turn protocol checks."""
import time
import pytest
from project_a_llm.chat_core import run_turn, validate_tool


def call(**args):
    return {"function": {"name": "inventory", "arguments": args}}


@pytest.mark.parametrize("args", [
    {"action": "move"}, {"action": "pick"}, {"action": "objects", "sql": "DELETE"},
    {"action": "objects", "item": 123}, {"action": "objects", "person": "@me"}])
def test_invalid_tools_never_execute(args):
    with pytest.raises(ValueError):
        validate_tool(call(**args), "")


def test_followup_includes_history_and_tool_result():
    seen = []
    class Model:
        def stream(self, messages, think, emit, deadline):
            assert deadline > time.monotonic()
            seen.append(list(messages))
            if len(seen) == 1:
                return {"role": "assistant", "content": "", "tool_calls": [call(action="objects", item="P01")]}
            assert messages[-1]["role"] == "tool"
            assert "A" in messages[-1]["content"]
            return {"role": "assistant", "content": "它在 A。"}
    history = [{"role": "user", "content": "我的筆是 P01"}, {"role": "assistant", "content": "了解"}]
    events = []
    result = run_turn(Model(), history, "它在哪", "U_A", False,
                      lambda args, actor: {"location": "A"},
                      lambda kind, **fields: events.append(kind))
    assert seen[0][1:3] == history
    assert result[0]["content"] == "它在哪"
    assert result[-1]["content"] == "它在 A。"
    assert events.index("tool_start") < events.index("tool_end") < events.index("model_end", events.index("tool_end"))


def test_failed_tool_is_returned_to_model():
    calls = []
    class Model:
        def stream(self, messages, think, emit, deadline):
            if messages[-1]["role"] == "tool":
                assert "禁止" in messages[-1]["content"]
                return {"role": "assistant", "content": "不能修改"}
            return {"role": "assistant", "content": "", "tool_calls": [call(action="move")]}
    run_turn(Model(), [], "移動", "U_A", False, lambda *a: calls.append(a), lambda *a, **k: None)
    assert not calls


def test_tool_loop_is_bounded():
    class Model:
        def stream(self, *args):
            return {"role": "assistant", "content": "", "tool_calls": [call(action="status")]}
    with pytest.raises(RuntimeError, match="6 次"):
        run_turn(Model(), [], "查詢", "", False, lambda *a: {}, lambda *a, **k: None)


def test_my_query_keeps_actor_scope_when_model_omits_it():
    seen = []
    class Model:
        def stream(self, messages, *args):
            if messages[-1]["role"] == "tool":
                return {"role": "assistant", "content": "已查詢"}
            return {"role": "assistant", "content": "", "tool_calls": [call(action="objects", item="筆")]}
    def query(args, actor):
        seen.append((args, actor))
        return {}
    run_turn(Model(), [], "幫我查一下我的筆放在哪一格比較好找", "U_A", False, query, lambda *a, **k: None)
    assert seen[0][0]["person"] == "@me"
    assert seen[0][1] == "U_A"


def test_service_failure_is_visible_and_recoverable():
    events = []
    class Model:
        def stream(self, messages, *args):
            if messages[-1]["role"] == "tool":
                assert "offline" in messages[-1]["content"]
                return {"role": "assistant", "content": "目前無法查詢"}
            return {"role": "assistant", "content": "", "tool_calls": [call(action="status")]}
    def query(*args):
        raise TimeoutError("offline")
    result = run_turn(Model(), [], "查詢", "", False, query,
                      lambda kind, **fields: events.append(kind))
    assert "tool_error" in events and "tool_end" not in events
    assert result[-1]["content"] == "目前無法查詢"


def test_wrong_registration_tool_can_correct_before_dispatch():
    actions = iter(['move', 'place'])
    executed = []
    class Model:
        def stream(self, *args):
            action = next(actions, None)
            if action:
                return dict(role='assistant', content='', tool_calls=[dict(function=dict(
                    name='workbench_action', arguments=dict(action=action, item='筆', location='工作檯桌面')))])
            return dict(role='assistant', content='完成')
    def tool(args, actor):
        executed.append(args['action'])
        return dict(execution='simulated_completed', receipts=[])
    run_turn(Model(), [], '把我的筆拿到桌面', 'U_A', False, tool, lambda *a, **k: None)
    assert executed == ['place']


def test_clear_delivery_request_executes_before_model_guesses_source():
    class Model:
        def stream(self, messages, *args):
            assert messages[-1]["role"] == "tool"
            return dict(role="assistant", content="收到。")

    executed = []

    def tool(args, actor):
        executed.append((args, actor))
        return dict(execution="simulated_completed", receipts=[])

    run_turn(Model(), [], "請把我的筆芯盒拿到右交付區。", "U_B", False, tool, lambda *a, **k: None)
    assert executed == [(dict(action="place", item="筆芯盒", location="Place_R", person="@me"), "U_B")]


def test_generic_delivery_asks_for_a_direction():
    def unexpected(*args):
        pytest.fail("ambiguous destination reached Inventory")

    result = run_turn(None, [], "把筆送到交付區。", "U_A", False, unexpected, lambda *a, **k: None)
    assert result[-1]["content"] == "請問要送到左交付區還是右交付區？"


@pytest.mark.parametrize(("actor", "name"), [("U_A", "Jarvis"), ("U_B", "Computer")])
def test_assistant_name_comes_from_wake_word(actor, name):
    def unexpected(*args):
        pytest.fail("A name question does not need tools")

    reply = run_turn(None, [], "請問你叫什麼名字？", actor, False, unexpected, unexpected,
                     voice=True, assistant_name=name)
    assert reply[-1]["content"] == f"我是 {name}，你的智慧工作台助理。"


def test_chatter_does_not_use_user_account_as_assistant_name():
    class Model:
        def stream(self, messages, *args):
            assert "助理是 Computer" in messages[0]["content"]
            assert "本輪使用者 user_id：U_A" in messages[0]["content"]
            return dict(role="assistant", content="你好！我是員工A，歡迎。你可以說「我是員工A」。")

    reply = run_turn(Model(), [], "啦啦啦。", "U_A", False, None, lambda *a, **k: None,
                     voice=True, assistant_name="Computer")
    assert reply[-1]["content"] == "你好！我是 Computer，歡迎。你可以說「我是員工A」。"
