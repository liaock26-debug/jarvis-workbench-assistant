"""Regression tests covering all Phase 1 conversational fluency and task-handling upgrades."""
import sqlite3
import threading
from types import SimpleNamespace

from project_a_llm.chat_core import Ollama, run_turn
from project_a_llm.chat_identity import declaration, split_declaration_and_task
from project_a_llm.chat_voice import VoiceLoop
from project_a_llm.inventory import execute, initialize, pickup_command, seed_objects, storage_command
from project_a_llm.jarvis_tts import clean_spoken_text
from project_a_llm.workbench_layout import DEMO_USERS


def _make_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    initialize(db)
    db.executemany("INSERT INTO users VALUES (?,?,?)", DEMO_USERS)
    seed_objects(db)
    db.commit()
    return db


def test_item1_spoken_directions_and_cross_turn_delivery_followup():
    with _make_db() as db:
        # Colloquial "放到右邊" and "放左交付區" (without '到')
        for phrase, expected in [("把我的筆放到右邊", "Place_R"), ("把我的筆放左交付區", "Place_L")]:
            cmd = storage_command(phrase)
            assert cmd and cmd["action"] == "place"
            plan = execute(db, cmd, phrase, "U_A")
            assert plan["tasks"] == [{"object_id": "P01", "source_location": "A1", "target_location": expected,
                                      "sources": ["A1", "Workbrench"], "recorded_location": "A1"}]
            db.rollback()

    # Cross-turn follow-up: Turn 1 asks direction, Turn 2 answers "左邊。"
    t1 = run_turn(None, [], "把我的筆送到交付區。", "U_A", False, None, lambda *a, **k: None)
    assert "左交付區還是右交付區" in t1[-1]["content"]

    executed = []
    class ReplyModel:
        def stream(self, messages, *args):
            assert messages[-1]["role"] == "tool"
            return {"role": "assistant", "content": "已送到左交付區。"}

    t2 = run_turn(
        ReplyModel(), t1, "左邊。", "U_A", False,
        lambda args, actor: (executed.append((args, actor)) or {"execution": "simulated_completed", "receipts": []}),
        lambda *a, **k: None,
    )
    assert executed == [({"action": "place", "item": "筆", "location": "Place_L", "person": "@me"}, "U_A")]
    assert "已送到左交付區" in t2[-1]["content"]


def test_item2_source_zone_pick_and_cross_user_handoff():
    # Source modifier in pickup_command
    cmd = pickup_command("幫我拿 A 區的筆")
    assert cmd == {"action": "pick", "item": "筆", "location": "", "person": ""}

    # Model accidentally fills source zone A in pick -> kept as pick(location="")
    executed = []
    class SourceGuessModel:
        calls = 0
        def stream(self, *args):
            self.calls += 1
            if self.calls == 1:
                return {"role": "assistant", "content": "", "tool_calls": [
                    {"function": {"name": "workbench_action", "arguments": {"action": "pick", "item": "筆", "location": "A"}}}
                ]}
            return {"role": "assistant", "content": "已拿到桌面。"}

    run_turn(
        SourceGuessModel(), [], "幫我拿 A 區的筆", "U_A", False,
        lambda args, actor: (executed.append(args) or {"execution": "simulated_completed", "receipts": []}),
        lambda *a, **k: None,
    )
    assert executed == [{"action": "pick", "item": "筆", "location": "", "person": ""}]

    # Cross-user handoff guidance + follow-up direction
    h1 = run_turn(None, [], "幫我把我的筆拿給員工B", "U_A", False, None, lambda *a, **k: None)
    assert "左交付區還是右交付區" in h1[-1]["content"]

    executed.clear()
    class HandoffReplyModel:
        def stream(self, *args):
            return {"role": "assistant", "content": "好的，已放到右交付區轉交。"}

    run_turn(
        HandoffReplyModel(), h1, "右邊", "U_A", False,
        lambda args, actor: (executed.append(args) or {"execution": "simulated_completed", "receipts": []}),
        lambda *a, **k: None,
    )
    assert executed == [{"action": "place", "item": "筆", "location": "Place_R", "person": "@me"}]


def test_item3_multi_item_single_utterance():
    with _make_db() as db:
        phrase = "把我的筆和橡皮擦都放到右交付區"
        cmd = storage_command(phrase)
        plan = execute(db, cmd, phrase, "U_A")
        assert [t["object_id"] for t in plan["tasks"]] == ["P01", "E01"]
        assert all(t["target_location"] == "Place_R" for t in plan["tasks"])
        db.rollback()

        phrase2 = "幫我拿我的筆跟橡皮擦"
        cmd2 = pickup_command(phrase2)
        plan2 = execute(db, cmd2, phrase2, "U_A")
        assert [t["object_id"] for t in plan2["tasks"]] == ["P01", "E01"]
        assert all(t["target_location"] == "Workbrench" for t in plan2["tasks"])


def test_item4_compound_identity_declaration():
    assert declaration("我是員工A，幫我拿我的筆") is None
    assert split_declaration_and_task("我是員工A，幫我拿我的筆") == ("員工A", "幫我拿我的筆")
    assert split_declaration_and_task("我是員工 B。") == ("員工 B", "")
    assert split_declaration_and_task("如果我是員工A，幫我拿筆") == (None, "")


def test_item5_clean_spoken_text_strips_sim_prefix_and_db_ids():
    raw = "模擬執行結果（未搬動實體手臂）：好的員工A（U_A），已將筆（P01）與 LEAD01 送到工作檯桌面！"
    cleaned = clean_spoken_text(raw, wake_name="Jarvis")
    assert "模擬執行結果" not in cleaned
    assert "P01" not in cleaned and "LEAD01" not in cleaned and "U_A" not in cleaned
    assert "員工A" in cleaned and "筆" in cleaned and "筆芯盒" in cleaned


def test_item6_ollama_fast_path_skips_first_llm_roundtrip(monkeypatch):
    llm_calls = []
    model = Ollama("qwen3.5:4b")
    monkeypatch.setattr(
        model, "stream",
        lambda messages, *a: (llm_calls.append(messages[-1]["role"]) or {"role": "assistant", "content": "已幫你拿過來。"}),
    )
    executed = []
    run_turn(
        model, [], "幫我拿我的筆", "U_A", False,
        lambda args, actor: (executed.append(args) or {"execution": "simulated_completed", "receipts": []}),
        lambda *a, **k: None,
    )
    assert executed == [{"action": "pick", "item": "筆", "location": "", "person": "@me"}]
    # Only 1 LLM call (after tool result), 0 LLM calls needed to parse the explicit pick!
    assert llm_calls == ["tool"]


def test_item7_streaming_first_sentence_tts():
    node = SimpleNamespace(
        lock=threading.RLock(),
        voice_event=lambda *a, **k: None,
        sessions={"s": {"busy": True, "phase": "等待模型", "turns": [
            {"turn_id": "t1", "content": "你的筆目前在 A 區。", "final": "", "error": ""}
        ]}},
    )
    v = VoiceLoop(node)
    v.sid = "s"
    spoken_chunks = []
    def fake_speak(txt, *a, **k):
        spoken_chunks.append(txt)
        # While speaking chunk 1, model finishes sentence 2!
        with node.lock:
            node.sessions["s"]["turns"][-1]["content"] = "你的筆目前在 A 區。需要幫你拿過來嗎？"
            node.sessions["s"]["turns"][-1]["final"] = "你的筆目前在 A 區。需要幫你拿過來嗎？"
            node.sessions["s"]["busy"] = False
        return True
    v.speak = fake_speak

    turn = v.wait_for_answer("t1", stream_tts=True)
    assert spoken_chunks == ["你的筆目前在 A 區。"]
    assert turn["_spoken_prefix"] == "你的筆目前在 A 區。"
