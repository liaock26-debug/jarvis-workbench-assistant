"""Unit tests for LLM continuous conversation <-> robot arm controls & arm_disabled gate."""
import sqlite3

import pytest

from project_a_llm.chat_core import Ollama, run_turn, validate_tool
from project_a_llm.inventory import (
    execute,
    initialize,
    robot_control_command,
    seed_objects,
    storage_command,
)
from project_a_llm.workbench_layout import DEMO_USERS


def _make_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    initialize(db)
    db.executemany("INSERT INTO users VALUES (?,?,?)", DEMO_USERS)
    seed_objects(db)
    db.commit()
    return db


def test_robot_control_phrase_parser_and_tool_validation():
    assert robot_control_command("手臂暫停")["action"] == "stop"
    assert robot_control_command("緊急停止！")["action"] == "stop"
    assert robot_control_command("先停下來")["action"] == "stop"
    assert robot_control_command("讓手臂繼續執行")["action"] == "resume"
    assert robot_control_command("放棄任務並放回去")["action"] == "abort"
    assert robot_control_command("不要搬了放回原位")["action"] == "abort"
    assert robot_control_command("讓機械手臂回待命點")["action"] == "home"
    assert robot_control_command("回待命點")["action"] == "home"
    assert robot_control_command("解除手臂故障")["action"] == "reset_fault"

    # Must not match voice/session commands or hypothetical questions
    assert robot_control_command("任務結束") is None
    assert robot_control_command("停止語音播報") is None
    assert robot_control_command("如果手臂暫停怎麼辦？") is None

    # Safety: stop is allowed even without actor; home/resume/abort require actor
    assert validate_tool({"function": {"name": "robot_control", "arguments": {"command": "stop"}}}, "") == {
        "action": "stop", "item": "", "location": "", "person": ""
    }
    with pytest.raises(ValueError):
        validate_tool({"function": {"name": "robot_control", "arguments": {"command": "home"}}}, "")
    assert validate_tool({"function": {"name": "robot_control", "arguments": {"command": "home"}}}, "U_A") == {
        "action": "home", "item": "", "location": "", "person": ""
    }


def test_standalone_grab_pick_and_place_from_gripper():
    with _make_db() as db:
        # 1. Standalone grab ("把我的筆夾起來就好") -> command="pick" into GRIPPER
        cmd = storage_command("幫我把我的筆夾起來就好")
        assert cmd and cmd["action"] == "grab"
        plan = execute(db, cmd, "幫我把我的筆夾起來就好", "U_A")
        assert plan["tasks"] == [{
            "command": "pick",
            "object_id": "P01",
            "source_location": "A1",
            "target_location": "GRIPPER",
            "sources": ["A1", "Workbrench"],
            "recorded_location": "A1",
        }]

        # Simulate pick_completed updating SQLite to GRIPPER
        db.execute("UPDATE objects SET location='GRIPPER' WHERE object_id='P01'")
        db.commit()

        # 2. Place from GRIPPER ("把筆放到左交付區") -> command="place"
        cmd2 = storage_command("把筆放到左交付區")
        assert cmd2 and cmd2["action"] == "place"
        plan2 = execute(db, cmd2, "把筆放到左交付區", "U_A")
        assert plan2["tasks"] == [{
            "command": "place",
            "object_id": "P01",
            "source_location": "GRIPPER",
            "target_location": "Place_L",
        }]

    # 3. Colloquial worktop store phrases ("把工作區的東西全部收回去")
    tidy_cmd = storage_command("把工作區的東西全部收回去")
    assert tidy_cmd and tidy_cmd["action"] == "tidy"


def test_arm_disabled_gate_prevents_hallucinated_completion(monkeypatch):
    model = Ollama("qwen3.5:4b")
    # Even if model tries to claim it moved the pen, arm_disabled overrides with truthful message!
    monkeypatch.setattr(
        model,
        "stream",
        lambda messages, *a, **kw: {"role": "assistant", "content": "好的，已經幫您把筆拿過來了！"},
    )
    turns = run_turn(
        model,
        [],
        "幫我拿我的筆",
        "U_A",
        False,
        lambda args, actor: {
            "execution": "arm_disabled",
            "message": "目前機械手臂串聯尚未開啟（預設關閉），未發送機械手臂搬運指令。",
        },
        lambda *a, **k: None,
    )
    assert "尚未開啟" in turns[-1]["content"]
    assert "已經幫您把筆拿過來" not in turns[-1]["content"]


def test_fast_path_robot_controls_in_run_turn(monkeypatch):
    model = Ollama("qwen3.5:4b")
    monkeypatch.setattr(
        model,
        "stream",
        lambda messages, *a: {"role": "assistant", "content": "已執行手臂指令。"},
    )
    dispatched = []

    def fake_tool(args, actor):
        dispatched.append((args["action"], actor))
        return {"execution": "completed", "physical_completion": True, "receipts": []}

    # Emergency stop works even when actor is empty!
    run_turn(model, [], "手臂暫停", "", False, fake_tool, lambda *a, **k: None)
    assert dispatched[-1] == ("stop", "")

    for phrase, expected_act in [
        ("讓手臂繼續執行", "resume"),
        ("放棄任務並放回去", "abort"),
        ("讓手臂回待命點", "home"),
    ]:
        run_turn(model, [], phrase, "U_A", False, fake_tool, lambda *a, **k: None)
        assert dispatched[-1] == (expected_act, "U_A")
