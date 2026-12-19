"""Gemini backend: message conversion, SSE parsing, fallback chain (fake network, no API key)."""
import io
import json
import time
from urllib.error import HTTPError

import pytest

from project_a_llm import llm_gemini
from project_a_llm.chat_core import TOOLS
from project_a_llm.llm_gemini import (
    DUMMY_SIGNATURE, PRIVATE_PARTS, Gemini, ModelChain, ModelUnavailable, _clean_schema,
    build_model, load_env, local_summary, to_gemini_contents, to_gemini_tools,
)


def tool_call(name, **args):
    return {"function": {"name": name, "arguments": args}}


def test_contents_extract_system_and_pair_tool_responses():
    messages = [
        {"role": "system", "content": "規則一"},
        {"role": "system", "content": "規則二"},
        {"role": "user", "content": "我的筆在哪"},
        {"role": "assistant", "content": "查一下", "tool_calls": [
            tool_call("inventory", action="objects", item="筆"),
            tool_call("robot_control", command="home")]},
        {"role": "tool", "tool_name": "inventory", "content": json.dumps({"objects": []})},
        {"role": "tool", "tool_name": "robot_control", "content": "[1, 2]"},
        {"role": "user", "content": "謝謝"},
        {"role": "user", "content": ""},
    ]
    system, contents = to_gemini_contents(messages)
    assert system == "規則一\n規則二"
    assert [c["role"] for c in contents] == ["user", "model", "user"]
    model_parts = contents[1]["parts"]
    assert model_parts[0] == {"text": "查一下"}
    assert model_parts[1]["functionCall"] == {"name": "inventory",
                                              "args": {"action": "objects", "item": "筆"}}
    assert model_parts[1]["thoughtSignature"] == DUMMY_SIGNATURE
    assert "thoughtSignature" not in model_parts[2]
    responses = contents[2]["parts"]
    assert responses[0] == {"functionResponse": {"name": "inventory", "response": {"objects": []}}}
    assert responses[1]["functionResponse"] == {"name": "robot_control", "response": {"result": [1, 2]}}
    # Consecutive user turns are merged; an empty user text is never sent as "".
    assert responses[2:] == [{"text": "謝謝"}, {"text": " "}]


def test_contents_prepend_user_turn_and_replay_private_parts():
    raw = [{"text": "好的", "thoughtSignature": "sig-1"},
           {"functionCall": {"name": "inventory", "args": {"action": "status"}, "id": "c1"}}]
    messages = [
        {"role": "assistant", "content": "好的", PRIVATE_PARTS: raw,
         "tool_calls": [tool_call("inventory", action="status")]},
        {"role": "tool", "content": "not json"},
    ]
    system, contents = to_gemini_contents(messages)
    assert system == ""
    assert contents[0] == {"role": "user", "parts": [{"text": "（對話開始）"}]}
    assert contents[1]["parts"] == raw and contents[1]["parts"] is not raw
    assert contents[2]["parts"] == [{"functionResponse": {
        "name": "inventory", "id": "c1", "response": {"text": "not json"}}}]
    _, plain = to_gemini_contents(messages, keep_signatures=False)
    assert plain[1]["parts"][0] == {"text": "好的"}
    assert plain[1]["parts"][1]["thoughtSignature"] == DUMMY_SIGNATURE


def test_tool_schema_is_cleaned():
    schema = {"type": "object", "additionalProperties": False, "properties": {
        "location": {"type": "string", "enum": ["", "A1"]},
        "list": [{"additionalProperties": True, "x": 1}]}}
    assert _clean_schema(schema) == {"type": "object", "properties": {
        "location": {"type": "string", "enum": ["A1"]}, "list": [{"x": 1}]}}
    [declarations] = to_gemini_tools(TOOLS)
    names = [d["name"] for d in declarations["functionDeclarations"]]
    assert names == ["inventory", "workbench_action", "robot_control", "permission_reply",
                     "presence_update", "desk_scan"]
    assert "additionalProperties" not in json.dumps(declarations)
    assert to_gemini_tools([]) == []


class Stream(io.BytesIO):
    def __init__(self, chunks):
        super().__init__("".join("data: " + json.dumps(c) + "\n\n" for c in chunks).encode())

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code, detail):
    return HTTPError("https://example.invalid", code, "error", {}, io.BytesIO(detail.encode()))


class FakeUrlopen:
    def __init__(self, *results):
        self.results, self.bodies = list(results), []

    def __call__(self, request, timeout):
        self.bodies.append(json.loads(request.data))
        assert request.headers["X-goog-api-key"] == "test-key"
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def run(monkeypatch, *results, model="gemini-3.6-flash", messages=None, **kwargs):
    opener = FakeUrlopen(*results)
    monkeypatch.setattr(llm_gemini, "urlopen", opener)
    events = []
    gemini = Gemini(model, key="test-key", tools=TOOLS)
    reply = gemini.stream(messages or [{"role": "system", "content": "S"},
                                       {"role": "user", "content": "嗨"}],
                          False, lambda kind, **f: events.append((kind, f)),
                          time.monotonic() + 30, **kwargs)
    return reply, events, opener, gemini


def candidate(*parts, finish=None):
    content = {"candidates": [{"content": {"parts": list(parts)}}]}
    if finish:
        content["candidates"][0]["finishReason"] = finish
    return content


def test_stream_parses_text_thoughts_calls_and_usage(monkeypatch):
    chunks = [candidate({"text": "想一下", "thought": True}),
              candidate({"text": "你"}), candidate({"text": "好"}),
              candidate({"functionCall": {"name": "inventory", "args": {"action": "status"}},
                         "thoughtSignature": "sig"}, finish="STOP"),
              {"usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 3}}]
    reply, events, opener, _ = run(monkeypatch, Stream(chunks))
    assert reply["content"] == "你好" and reply["thinking"] == "想一下"
    assert reply["tool_calls"] == [{"function": {"name": "inventory", "arguments": {"action": "status"}}}]
    assert {"text": "想一下", "thought": True} not in reply[PRIVATE_PARTS]
    assert reply[PRIVATE_PARTS][-1]["thoughtSignature"] == "sig"
    assert [f["text"] for k, f in events if k == "delta"] == ["想一下", "你", "好"]
    [metrics] = [f for k, f in events if k == "model_metrics"]
    assert metrics["prompt_eval_count"] == 11 and metrics["eval_count"] == 3
    assert metrics["done_reason"] == "STOP" and metrics["backend"] == "gemini"
    body = opener.bodies[0]
    assert body["systemInstruction"] == {"parts": [{"text": "S"}]}
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}
    assert body["tools"][0]["functionDeclarations"]
    reply, _, opener, _ = run(monkeypatch, Stream([candidate({"text": "ok"})]), allow_tools=False)
    assert "tools" not in opener.bodies[0]


def test_stream_failures_are_recoverable(monkeypatch):
    with pytest.raises(ModelUnavailable, match="未產生內容"):
        run(monkeypatch, Stream([candidate({"text": " "}, finish="SAFETY")]))
    with pytest.raises(ModelUnavailable, match="429"):
        run(monkeypatch, http_error(429, "RESOURCE_EXHAUSTED"))
    with pytest.raises(ModelUnavailable, match="格式錯誤"):
        run(monkeypatch, Stream([candidate({"text": "x"}, finish="MALFORMED_FUNCTION_CALL")]))
    with pytest.raises(ModelUnavailable, match="拒絕"):
        run(monkeypatch, Stream([{"promptFeedback": {"blockReason": "SAFETY"}}]))
    with pytest.raises(ModelUnavailable, match="400"):
        run(monkeypatch, http_error(400, "bad request"))


def test_stream_read_failure_falls_back_instead_of_crashing(monkeypatch):
    class Broken(Stream):
        def __iter__(self):
            yield b'data: {"candidates": [{"content": {"parts": [{"text": "a"}]}}]}\n'
            raise TimeoutError("The read operation timed out")

    with pytest.raises(ModelUnavailable):
        run(monkeypatch, Broken([]))


def test_thinking_config_rejection_is_retried_without_it(monkeypatch):
    reply, _, opener, gemini = run(
        monkeypatch, http_error(400, "thinking_level is not supported for this model"),
        Stream([candidate({"text": "好"})]), model="gemini-4-hydrogen")
    assert reply["content"] == "好"
    assert opener.bodies[0]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
    assert "thinkingConfig" not in opener.bodies[1]["generationConfig"]
    assert gemini.use_thinking_config is False


def test_bad_signature_is_replayed_as_plain_parts(monkeypatch):
    messages = [{"role": "user", "content": "拿筆"},
                {"role": "assistant", "content": "", "tool_calls": [tool_call("inventory")],
                 PRIVATE_PARTS: [{"functionCall": {"name": "inventory", "args": {}},
                                  "thoughtSignature": "old"}]},
                {"role": "tool", "content": "{}"}]
    reply, _, opener, _ = run(monkeypatch, http_error(400, "Thought signature is not valid"),
                              Stream([candidate({"text": "好"})]), messages=messages)
    assert reply["content"] == "好"
    assert opener.bodies[0]["contents"][1]["parts"][0]["thoughtSignature"] == "old"
    assert opener.bodies[1]["contents"][1]["parts"][0]["thoughtSignature"] == DUMMY_SIGNATURE


def test_missing_key_is_unavailable(monkeypatch):
    monkeypatch.setattr(llm_gemini, "urlopen", FakeUrlopen())
    with pytest.raises(ModelUnavailable, match="GEMINI_API_KEY"):
        Gemini("gemini-3.6-flash", key="").stream([{"role": "user", "content": "x"}], False,
                                                  lambda *a, **k: None, time.monotonic() + 5)


class FakeModel:
    def __init__(self, name, outcome):
        self.model, self.outcome, self.calls = name, outcome, []

    def stream(self, messages, think, emit, deadline, *, allow_tools=True):
        self.calls.append(allow_tools)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return {"role": "assistant", "content": self.outcome}


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


def test_chain_falls_back_in_order_and_cools_down():
    first = FakeModel("m1", ModelUnavailable("Gemini 429 m1: quota"))
    second = FakeModel("m2", ModelUnavailable("Gemini 連線失敗 m2"))
    third = FakeModel("m3", "第三個回答")
    clock = Clock()
    chain = ModelChain([first, second, third], cooldown=25, clock=clock)
    events = []
    emit = lambda kind, **f: events.append((kind, f))  # noqa: E731
    assert chain.stream([], False, emit, 0, allow_tools=False)["content"] == "第三個回答"
    assert chain.last_backend == "m3" and third.calls == [False]
    assert [f["model"] for k, f in events if k == "model_fallback"] == ["m1", "m2"]
    clock.now += 7  # m2 (network) cools down for 6 s, m1 (429) for 25 s
    chain.stream([], False, emit, 0)
    assert (len(first.calls), len(second.calls)) == (1, 2)
    clock.now += 20
    chain.stream([], False, emit, 0)
    assert len(first.calls) == 2


def test_chain_ends_with_local_rules_using_the_denial_text():
    messages = [{"role": "user", "content": "幫我拿立可帶"},
                {"role": "assistant", "content": "", "tool_calls": []},
                {"role": "tool", "content": json.dumps({
                    "execution": "permission_denied", "say": "立可帶是員工B的，你沒有權限直接拿。"})}]
    chain = ModelChain([FakeModel("m1", ModelUnavailable("down"))])
    deltas = []
    reply = chain.stream(messages, False, lambda kind, **f: deltas.append(f.get("text")), 0)
    assert reply == {"role": "assistant", "content": "立可帶是員工B的，你沒有權限直接拿。",
                     "degraded": True}
    assert chain.last_backend == "local-rules" and deltas[-1] == reply["content"]


def test_chain_uses_local_model_without_private_parts():
    seen = []

    class Local:
        model = "qwen"

        def stream(self, messages, think, emit, deadline, *, allow_tools=True):
            seen.extend(messages)
            return {"role": "assistant", "content": "local"}

    chain = ModelChain([], local=Local())
    reply = chain.stream([{"role": "assistant", "content": "x", PRIVATE_PARTS: []}],
                         False, lambda *a, **k: None, 0)
    assert reply["content"] == "local" and PRIVATE_PARTS not in seen[0]
    assert chain.model == "local-rules"


@pytest.mark.parametrize("results,expected", [
    ([], "我暫時連不上"),
    ([{"error": "超時"}], "沒有完成：超時"),
    ([{"execution": "completed"}], "好的，已經完成。"),
    ([{"execution": "updated"}], "資料已更新"),
    ([{"objects": [{"name": "筆", "location": "A1"}]}], "筆在 A1。"),
    ([{"objects": []}], "查不到符合的物品。"),
])
def test_local_summary(results, expected):
    messages = [{"role": "tool", "content": json.dumps({"execution": "completed"})},
                {"role": "user", "content": "q"}]
    messages += [{"role": "tool", "content": json.dumps(r, ensure_ascii=False)} for r in results]
    assert expected in local_summary(messages)


def test_build_model_spec(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text("GEMINI_API_KEY=k\n", encoding="utf-8")
    monkeypatch.setenv("PROJECT_A_ENV_FILE", str(env))
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "real")
    monkeypatch.setenv("PROJECT_A_GEMINI_MODELS", "gemini-a, gemini-b")
    monkeypatch.setenv("PROJECT_A_LOCAL_MODEL", "")
    factory = []
    ollama = lambda name: factory.append(name) or ("ollama", name)  # noqa: E731
    assert build_model("qwen3:4b", TOOLS, ollama) == ("ollama", "qwen3:4b")
    for spec in ("", "gemini", "Auto"):
        chain = build_model(spec, TOOLS, ollama)
        assert [m.model for m in chain.models] == ["gemini-a", "gemini-b"] and chain.local is None
    chain = build_model("gemini-x,,gemini-y", TOOLS, ollama)
    assert chain.model == "gemini-x,gemini-y" and chain.models[0].key == "real"
    assert chain.models[0].tools is TOOLS
    monkeypatch.setenv("PROJECT_A_LOCAL_MODEL", "qwen-local")
    assert build_model("gemini", TOOLS, ollama).local == ("ollama", "qwen-local")


def test_load_env_never_overrides_real_environment(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text('﻿# comment\nPA_TEST_A="from file"\nPA_TEST_B=\'kept\'\nPA_TEST_C=\n'
                   'not a pair\n', encoding="utf-8")
    monkeypatch.setenv("PROJECT_A_ENV_FILE", str(env))
    monkeypatch.setenv("PA_TEST_A", "")
    monkeypatch.setenv("PA_TEST_B", "real")
    monkeypatch.setenv("PA_TEST_C", "")
    assert load_env() == str(env)
    import os
    assert os.environ["PA_TEST_A"] == "from file"
    assert os.environ["PA_TEST_B"] == "real"
    assert os.environ["PA_TEST_C"] == ""


# ---- key magazine ---------------------------------------------------------------------------
KEY_A, KEY_B, KEY_C = "AIzaKeyAAAAAAAAAAAAAAAAAAAA", "AIzaKeyBBBBBBBBBBBBBBBBBBBB", "AIzaKeyCCCCCCCCCCCCCCCCCCCC"


class KeyedUrlopen:
    """Answers by API key: each key has a queue of results (the last one repeats)."""

    def __init__(self, **by_key):
        self.by_key, self.used = {k: list(v) for k, v in by_key.items()}, []

    def __call__(self, request, timeout):
        key = request.headers["X-goog-api-key"]
        self.used.append(key)
        queue = self.by_key[key]
        result = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(result, Exception):
            raise result
        return result


def ask(gemini):
    return gemini.stream([{"role": "user", "content": "嗨"}], False, lambda *a, **k: None,
                         time.monotonic() + 30)


def ok_stream():
    return Stream([candidate({"text": "好"})])


def test_rate_limited_key_rotates_to_the_next_one(monkeypatch):
    clock = [1000.0]
    ring = llm_gemini.KeyRing([KEY_A, KEY_B], ["甲", "乙"], clock=lambda: clock[0])
    opener = KeyedUrlopen(**{KEY_A: [http_error(429, '{"error":{"status":"RESOURCE_EXHAUSTED",'
                                                     '"details":[{"retryDelay":"34s"}]}}')],
                             KEY_B: [ok_stream()]})
    monkeypatch.setattr(llm_gemini, "urlopen", opener)
    gemini = Gemini("gemini-3.6-flash", tools=TOOLS, keys=ring)
    assert ask(gemini)["content"] == "好"
    assert opener.used == [KEY_A, KEY_B] and gemini.key == KEY_B
    opener.by_key[KEY_B] = [ok_stream()]
    ask(gemini)
    assert opener.used[-1] == KEY_B  # the spent key is not retried while it cools down
    status = ring.snapshot(["gemini-3.6-flash"])
    assert [k["state"] for k in status["keys"]] == ["cooldown", "active"]
    assert status["keys"][0]["blocked"][0]["seconds"] in (35, 36)
    assert status["rotations"][-1]["key"] == "甲"
    clock[0] += 40
    assert [e["key"] for e in ring.candidates("gemini-3.6-flash")] == [KEY_B, KEY_A]


def test_quota_is_tracked_per_model(monkeypatch):
    ring = llm_gemini.KeyRing([KEY_A], clock=lambda: 1000.0)
    ring.failure(ring.entries[0], "gemini-x", 429, "quota exceeded")
    assert ring.candidates("gemini-x") == [] and len(ring.candidates("gemini-y")) == 1
    assert ring.snapshot(["gemini-x", "gemini-y"])["keys"][0]["state"] == "active"
    assert "429" in ring.why_empty("gemini-x") and "quota" in ring.why_empty("gemini-x")


def test_daily_quota_blocks_until_the_reset_and_invalid_keys_are_dropped(monkeypatch):
    ring = llm_gemini.KeyRing([KEY_A, KEY_B, KEY_C], clock=lambda: 1000.0)
    opener = KeyedUrlopen(**{
        KEY_A: [http_error(429, "Quota exceeded for metric GenerateRequestsPerDayPerProjectPerModel-FreeTier")],
        KEY_B: [http_error(400, "API key not valid. Please pass a valid API key.")],
        KEY_C: [ok_stream()]})
    monkeypatch.setattr(llm_gemini, "urlopen", opener)
    gemini = Gemini("gemini-3.6-flash", tools=TOOLS, keys=ring)
    assert ask(gemini)["content"] == "好"
    states = [k["state"] for k in ring.snapshot(["gemini-3.6-flash"])["keys"]]
    assert states == ["exhausted", "invalid", "active"]
    assert ring.entries[0]["blocked"]["gemini-3.6-flash"][0] - 1000 > 3600


def test_all_keys_spent_is_unavailable_and_other_400s_are_not_key_failures(monkeypatch):
    ring = llm_gemini.KeyRing([KEY_A, KEY_B], clock=lambda: 1000.0)
    opener = KeyedUrlopen(**{KEY_A: [http_error(429, "quota")], KEY_B: [http_error(429, "quota")]})
    monkeypatch.setattr(llm_gemini, "urlopen", opener)
    gemini = Gemini("gemini-3.6-flash", tools=TOOLS, keys=ring)
    with pytest.raises(ModelUnavailable, match="429"):
        ask(gemini)
    with pytest.raises(ModelUnavailable, match="都暫時用完了"):
        ask(gemini)
    assert len(opener.used) == 2  # no request is sent while every key is cooling down
    ring.update(ring.entries[0]["id"], reset=True)
    opener.by_key[KEY_A] = [http_error(400, "Invalid JSON payload"), ok_stream()]
    with pytest.raises(ModelUnavailable, match="Invalid JSON"):
        ask(gemini)
    assert ring.entries[0]["invalid"] == "" and ring.entries[0]["failures"] == 1


def test_magazine_is_saved_to_env_file_and_never_shown_unmasked(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("# note\nGEMINI_API_KEY=" + KEY_A + "\nDISCORD_BOT_TOKEN=keep-me\n", encoding="utf-8")
    for name in ("GEMINI_API_KEY", "GEMINI_API_KEYS", "GEMINI_API_KEY_LABELS", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PROJECT_A_ENV_FILE", str(env))
    ring = llm_gemini.KeyRing.from_env()
    assert [e["key"] for e in ring.entries] == [KEY_A] and ring.path == str(env)
    ring.add(KEY_B, "小明")
    with pytest.raises(ValueError, match="已經在彈夾"):
        ring.add(KEY_B)
    with pytest.raises(ValueError, match="格式"):
        ring.add("short key")
    text = env.read_text(encoding="utf-8")
    assert f"GEMINI_API_KEYS={KEY_A},{KEY_B}" in text and "GEMINI_API_KEY=\n" in text
    assert "DISCORD_BOT_TOKEN=keep-me" in text and "# note" in text
    dumped = json.dumps(ring.snapshot(), ensure_ascii=False)
    assert KEY_A not in dumped and KEY_B not in dumped and "小明" in dumped
    for name in ("GEMINI_API_KEY", "GEMINI_API_KEYS", "GEMINI_API_KEY_LABELS"):
        monkeypatch.delenv(name, raising=False)
    again = llm_gemini.KeyRing.from_env()
    assert [(e["key"], e["label"]) for e in again.entries] == [(KEY_A, "金鑰 1"), (KEY_B, "小明")]
    again.update(again.entries[1]["id"], select=True)
    assert again.current() == KEY_B
    again.remove(again.entries[1]["id"])
    assert again.current() == KEY_A and KEY_B not in env.read_text(encoding="utf-8")


def test_chain_shares_one_magazine_and_check_marks_invalid_keys(monkeypatch):
    for name in ("GEMINI_API_KEYS", "GEMINI_API_KEY_LABELS", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", KEY_A)
    monkeypatch.setattr(llm_gemini, "load_env", lambda extra=None: "")
    chain = build_model("gemini-x,gemini-y", TOOLS, lambda name: ("ollama", name))
    assert chain.keys is chain.models[0].keys is chain.models[1].keys and len(chain.keys) == 1
    chain.blocked_until["gemini-x"] = 1e12
    chain.reset()
    assert chain.blocked_until == {}
    listing = io.BytesIO(json.dumps({"models": [
        {"name": "models/gemini-x", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/embed-1", "supportedGenerationMethods": ["embedContent"]}]}).encode())

    class Listing(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False
    monkeypatch.setattr(llm_gemini, "urlopen", lambda request, timeout: Listing(listing.getvalue()))
    key_id = chain.keys.entries[0]["id"]
    assert chain.keys.check(key_id) == dict(ok=True, models=1)
    assert chain.keys.available_models == ["gemini-x"]

    def reject(request, timeout):
        raise http_error(400, "API key not valid")
    monkeypatch.setattr(llm_gemini, "urlopen", reject)
    assert chain.keys.check(key_id)["ok"] is False
    assert chain.keys.snapshot()["keys"][0]["state"] == "invalid"


def test_connection_blips_are_retried_but_timeouts_are_not(monkeypatch):
    from urllib.error import URLError
    monkeypatch.setattr(llm_gemini.time, "sleep", lambda seconds: None)
    opener = FakeUrlopen(URLError(OSError(101, "Network is unreachable")),
                         URLError(ConnectionRefusedError(111, "Connection refused")),
                         Stream([candidate({"text": "好"})]))
    monkeypatch.setattr(llm_gemini, "urlopen", opener)
    gemini = Gemini("gemini-3.5-flash-lite", key="test-key", tools=TOOLS)
    assert ask(gemini)["content"] == "好" and len(opener.bodies) == 3
    opener = FakeUrlopen(URLError(TimeoutError("timed out")), Stream([candidate({"text": "好"})]))
    monkeypatch.setattr(llm_gemini, "urlopen", opener)
    with pytest.raises(ModelUnavailable, match="連線失敗"):
        ask(gemini)
    assert len(opener.bodies) == 1
    opener = FakeUrlopen(*[URLError(OSError(101, "Network is unreachable"))] * 3)
    monkeypatch.setattr(llm_gemini, "urlopen", opener)
    with pytest.raises(ModelUnavailable, match="unreachable"):
        ask(gemini)
    chain = ModelChain([gemini], cooldown=25, clock=lambda: 100.0)
    chain._block(gemini, ModelUnavailable("Gemini 連線失敗 m: <urlopen error [Errno 101] Network is unreachable>"))
    assert chain.blocked_until[gemini.model] == 101.5
    chain._block(gemini, ModelUnavailable("Gemini 連線失敗 m: The read operation timed out"))
    assert chain.blocked_until[gemini.model] == 106.0


# ---- hedged requests -------------------------------------------------------------------------
class SlowModel:
    def __init__(self, name, delay, text=None, error=None, stream_first=False):
        self.model, self.delay, self.text, self.error, self.stream_first = name, delay, text, error, stream_first
        self.calls = 0

    def stream(self, messages, think, emit, deadline, *, allow_tools=True):
        self.calls += 1
        if self.stream_first:
            emit("delta", field="content", text=self.text[:1])
        time.sleep(self.delay)
        if self.error:
            raise self.error
        emit("delta", field="content", text=self.text[1:] if self.stream_first else self.text)
        emit("model_metrics", model=self.model)
        return {"role": "assistant", "content": self.text}


def hedge(models, seconds=0.05):
    chain = ModelChain(models)
    chain.hedge_seconds = seconds
    events = []
    reply = chain.stream([{"role": "user", "content": "嗨"}], False,
                         lambda kind, **f: events.append((kind, f)), time.monotonic() + 10)
    return chain, reply, events


def test_slow_first_model_is_hedged_and_the_faster_answer_wins():
    slow, fast = SlowModel("slow", 0.6, "慢"), SlowModel("fast", 0.0, "快")
    chain, reply, events = hedge([slow, fast])
    assert reply["content"] == "快" and chain.last_backend == "fast"
    kinds = [kind for kind, _ in events]
    assert kinds == ["model_hedge", "delta", "model_metrics"]  # nothing from the loser leaks out
    assert slow.calls == fast.calls == 1


def test_fast_first_model_is_not_hedged_and_a_started_answer_is_not_abandoned():
    first, second = SlowModel("m1", 0.0, "一"), SlowModel("m2", 0.0, "二")
    chain, reply, events = hedge([first, second], seconds=0.3)
    assert reply["content"] == "一" and second.calls == 0
    streaming = SlowModel("m1", 0.25, "正在回答", stream_first=True)
    other = SlowModel("m2", 0.0, "二")
    chain, reply, events = hedge([streaming, other])
    assert reply["content"] == "正在回答" and other.calls == 0  # it was already speaking: no hedge
    assert "".join(f["text"] for kind, f in events if kind == "delta") == "正在回答"


def test_hedge_failures_fall_through_to_the_rest_of_the_chain():
    down = ModelUnavailable("Gemini 503 x")
    a, b, c = SlowModel("a", 0.0, error=down), SlowModel("b", 0.0, error=down), SlowModel("c", 0.0, "第三")
    chain, reply, events = hedge([a, b, c])
    assert reply["content"] == "第三" and chain.last_backend == "c"
    assert [f["model"] for kind, f in events if kind == "model_fallback"] == ["a", "b"]
    chain, reply, events = hedge([SlowModel("a", 0.0, error=down), SlowModel("b", 0.0, error=down)])
    assert reply.get("degraded") and chain.last_backend == "local-rules"
