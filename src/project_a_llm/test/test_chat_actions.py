import pytest
import sqlite3
from contextlib import closing
from project_a_arm_node.prepare_slot_db import create_demo
from project_a_arm_node.protocol import DEFAULT_INVENTORY, LOCATION_ROWS, VALID_LOCATIONS
from project_a_llm.chat_actions import finish_action
from project_a_llm.chat_core import Ollama, SYSTEM, TOOLS, run_turn, validate_tool
from project_a_llm.inventory import initialize, seed_objects, execute, storage_command
from project_a_llm.workbench_layout import DEMO_USERS, DELIVERY_LOCATIONS


def call(action, **fields):
    return {"function": {"name": "workbench_action", "arguments": {"action": action, **fields}}}


def test_jarvis_and_sqlite_share_workbench_definitions(tmp_path):
    path = tmp_path / "lan-demo.sqlite3"
    create_demo(path)
    with closing(sqlite3.connect(path)) as db:
        before = list(db.iterdump())
        initialize(db)
        assert list(db.iterdump()) == before
        assert set(db.execute("SELECT * FROM locations")) == set(LOCATION_ROWS)
        assert set(db.execute("SELECT * FROM objects")) == {(*row, row[-1]) for row in DEFAULT_INVENTORY}
    for oid, name, _, home in DEFAULT_INVENTORY:
        assert f"{name}（{oid}，原始格 {home}）" in SYSTEM
    assert set(TOOLS[1]["function"]["parameters"]["properties"]["location"]["enum"]) == {"", *VALID_LOCATIONS}
    assert validate_tool(call("place", item="筆", location="右交付區"), "U_A")["location"] == "Place_R"
    with pytest.raises(ValueError, match="有效的工作台位置"):
        validate_tool(call("place", item="筆", location="B"), "U_A")


def test_only_the_owner_can_change_the_home_slot(tmp_path):
    path = tmp_path / "inventory.sqlite3"
    create_demo(path)
    text = "修改筆的預設歸位格為 A3"
    command = storage_command(text)
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        for actor, error in (("", "確認使用者身分"), ("U_B", "只有物品擁有者")):
            with pytest.raises(ValueError, match=error), db:
                execute(db, command, text, actor)
        with db:
            assert execute(db, command, text, "U_A") == {
                "object_id": "P01", "location": "A1", "home_location": "A3",
            }
        assert tuple(db.execute("SELECT location, home_location FROM objects WHERE object_id='P01'").fetchone()) == ("A1", "A3")


def test_pick_with_destination_becomes_placement():
    args = validate_tool(call("pick", item="筆", location="Workbrench"), "U_A")
    assert args["action"] == "place"
    assert args["location"] == "Workbrench"


@pytest.mark.parametrize("action", ["pick", "place", "restore", "tidy", "set_home", "move"])
def test_actions_require_actor(action):
    with pytest.raises(ValueError):
        validate_tool(call(action, item="筆", location="A"), "")


def test_simulation_never_dispatches_arm():
    sent = []
    data = {"tasks": [{"object_id": "P01", "source_location": "A1", "target_location": "Workbrench"}], "simulated": True}
    result = finish_action({"action": "pick"}, "U_A", "turn", data, sent.append, lambda *a, **k: None)
    assert not sent
    assert result["execution"] == "simulated"
    assert result["physical_completion"] is False


def test_dispatch_is_stable_and_not_completion():
    sent = []
    data = {"tasks": [{"object_id": "P01", "source_location": "A1", "target_location": "Workbrench"}]}
    result = finish_action({"action": "pick"}, "U_A", "turn", data, sent.append, lambda *a, **k: None)
    assert sent[0]["api"] == "place_object"
    assert result["execution"] == "dispatched" and result["physical_completion"] is False
    again = finish_action({"action": "pick"}, "U_A", "turn", data, lambda _: None, lambda *a, **k: None)
    assert again["commands"][0]["task_id"] == sent[0]["task_id"]


def test_home_change_reply_uses_the_database_receipt():
    class Model(Ollama):
        def stream(self, messages, *_):
            assert messages[-1]["role"] == "tool"
            return {"role": "assistant", "content": "下次清理桌面時會把 B1 上的立可帶搬回 B3。"}

    def tool(args, actor):
        assert args["action"] == "set_home"
        assert args["location"] == "B3"
        return {"execution": "updated", "object_id": "CT01", "home_location": "B3", "location": "B1"}

    history = run_turn(Model("test"), [], "把立可帶的預設位置改為 B3。", "U_B", False, tool, lambda *a, **kw: None)
    assert history[-1]["content"] == "立可帶的預設位置已改為 B3，現在放在 B1。"


@pytest.mark.parametrize("fails", [False, True])
def test_repeated_model_mutation_is_not_reexecuted(fails):
    executed = []
    class Model:
        count = 0
        def stream(self, *a):
            self.count += 1
            return {"role": "assistant", "content": "處理結果"} if self.count == 3 else {
                "role": "assistant", "content": "", "tool_calls": [call("pick", item="筆")]}
    def tool(*a):
        executed.append(a)
        if fails:
            raise TimeoutError("unknown outcome")
        return {"execution": "dispatched", "commands": [{"args": {"object_id": "P01"}}]}
    result = run_turn(Model(), [], "拿筆", "U_A", False, tool, lambda *a, **k: None)
    assert len(executed) == 1
    if not fails:
        assert "尚未收到手臂完成回報" in result[-1]["content"]


@pytest.mark.parametrize("person,expected", [("", {"P01", "CT01", "LEAD01"}), ("@me", {"P01"})])
def test_tidy_scope_excludes_delivery_area(person, expected):
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        initialize(db)
        db.executemany("INSERT INTO users VALUES (?,?,?)", DEMO_USERS)
        seed_objects(db)
        db.execute("UPDATE objects SET location='Workbrench'")
        db.execute("UPDATE objects SET location='Place_R' WHERE object_id='E01'")
        db.commit()
        data = execute(db, dict(action="tidy", item="", location="", person=person), "清理我的桌面", "U_A")
        assert {task["object_id"] for task in data["tasks"]} == expected
        assert all(task["source_location"] == "Workbrench" for task in data["tasks"])


@pytest.mark.parametrize("spoken,target", zip(("左交付區", "右交付區"), DELIVERY_LOCATIONS))
def test_item_on_the_desk_is_delivered_directly(spoken, target):
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        initialize(db)
        db.executemany("INSERT INTO users VALUES (?,?,?)", DEMO_USERS)
        seed_objects(db)
        db.execute("UPDATE objects SET location='Workbrench' WHERE object_id='P01'")
        db.commit()
        phrase = "把我的筆放到" + spoken
        assert execute(db, storage_command(phrase), phrase, "U_A") == {
            "tasks": [{"object_id": "P01", "source_location": "Workbrench", "target_location": target,
                       "sources": ["Workbrench", "A1"], "recorded_location": "Workbrench"}]}
        db.rollback()
        # "Bring me the pen" although the record says it is on the desk: the arm looks in its slot instead of
        # refusing because of the record.
        again = execute(db, dict(action="pick", item="筆", location="", person=""), "拿筆", "U_A")["tasks"]
        assert [(t["sources"], t["recorded_location"], t["target_location"]) for t in again] == [
            (["A1"], "Workbrench", "Workbrench")]
        db.rollback()
        back = execute(db, dict(action="restore", item="筆", location="", person=""), "把筆放回原位", "U_A")
        assert back["store_request"] == {"command": "store", "object_ids": ["P01"]}
        db.rollback()
        into = execute(db, dict(action="place", item="筆", location="A2", person=""), "把筆放到 A2", "U_A")["tasks"]
        assert [(t["source_location"], t["target_location"]) for t in into] == [("Workbrench", "A2")]
        db.rollback()
        # From one hand-over area to the other one, when told to.
        other = next(loc for loc in DELIVERY_LOCATIONS if loc != target)
        db.execute("UPDATE objects SET location=? WHERE object_id='P01'", (other,))
        db.commit()
        moved = execute(db, storage_command(phrase), phrase, "U_A")["tasks"]
        assert [(t["source_location"], t["target_location"]) for t in moved] == [(other, target)]


def test_legacy_layout_migrates_idempotently():
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            CREATE TABLE users (user_id TEXT PRIMARY KEY, name TEXT NOT NULL);
            INSERT INTO users VALUES ('U_A', '小安'), ('U_B', '小林'), ('U_C', '小陳');
            CREATE TABLE locations (location TEXT PRIMARY KEY, zone TEXT NOT NULL, capacity INTEGER);
            INSERT INTO locations VALUES ('A1', 'A', 1), ('C', 'C', NULL), ('交付區', '交付區', NULL);
            CREATE TABLE objects (
                object_id TEXT PRIMARY KEY, name TEXT NOT NULL, owner TEXT NOT NULL,
                location TEXT NOT NULL, home_location TEXT REFERENCES locations(location));
            INSERT INTO objects VALUES ('P01', '筆', 'U_A', '交付區', 'A1'),
                ('CAL01', '計算機', 'U_C', 'C', 'C');
        """)
        initialize(db)
        migrated = list(db.iterdump())
        initialize(db)
        assert list(db.iterdump()) == migrated
        assert db.execute("SELECT user_id, name, storage_zone FROM users ORDER BY user_id").fetchall() == [
            ("U_A", "員工A", "A"), ("U_B", "員工B", "B")]
        assert db.execute("SELECT * FROM objects").fetchall() == [
            ("P01", "筆", "U_A", "UNKNOWN", "A1"), ("CAL01", "計算機", "U_B", "UNKNOWN", None)]
        assert db.execute("SELECT count(*) FROM locations").fetchone()[0] == 11


def test_storage_zone_queries_multiple_exact_slots():
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        initialize(db)
        db.executemany("INSERT INTO users VALUES (?,?,?)", DEMO_USERS)
        seed_objects(db)
        db.commit()
        query = dict(action="objects", item="", location="A", person="")
        assert {row["object_id"] for row in execute(db, query, "看看Ａ區", "U_A")["objects"]} == {"P01", "E01"}
        phrase = "把筆的預設位置改為Ａ３"
        assert execute(db, storage_command(phrase), phrase, "U_A")["home_location"] == "A3"


@pytest.mark.parametrize("spoken,target", zip(("左側交付區", "右交付區"), DELIVERY_LOCATIONS))
def test_delivery_plans_use_canonical_targets(spoken, target):
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        initialize(db)
        db.executemany("INSERT INTO users VALUES (?,?,?)", DEMO_USERS)
        seed_objects(db)
        db.commit()
        phrase = "把我的筆芯盒放到" + spoken
        assert execute(db, storage_command(phrase), phrase, "U_B") == {
            "tasks": [{"object_id": "LEAD01", "source_location": "B2", "target_location": target,
                       "sources": ["B2", "Workbrench"], "recorded_location": "B2"}]}
        db.rollback()
        phrase = "把筆芯盒放到交付區"
        with pytest.raises(ValueError, match="明確指定"):
            execute(db, storage_command(phrase), phrase, "U_B")
        db.rollback()
        phrase = "把筆芯盒放到前交付區"
        with pytest.raises(ValueError, match="Place_L.*Place_R"):
            execute(db, storage_command(phrase), phrase, "U_B")
        db.rollback()
        phrase = "把筆芯盒的預設位置改為A1"
        with pytest.raises(ValueError, match="A1 是員工A的筆的收納格"):
            execute(db, storage_command(phrase), phrase, "U_B")
        db.rollback()
        phrase = "把筆芯盒的預設位置改為A2"  # nobody's slot: the owner's word is enough, also in the other zone
        assert execute(db, storage_command(phrase), phrase, "U_B")["home_location"] == "A2"


@pytest.mark.parametrize("text,action,item", [
    ("那把立可帶拿到桌面", "place", "立可帶"),
    ("好，再把筆拿到桌面", "place", "筆"),
    ("那就把我的筆放回原位", "restore", "筆"),
    ("嗯把橡皮擦拿到桌面", "place", "橡皮擦"),
    ("那個拿到桌面", "place", "那個"),      # determiner, left for the model to resolve
    ("那支筆拿到桌面", "place", "那支筆"),
])
def test_spoken_lead_in_is_not_part_of_the_item(text, action, item):
    command = storage_command(text)
    assert (command["action"], command["item"]) == (action, item)
