"""The command and what the camera sees come first; the database is only a first guess and gets corrected.

The plan (inventory), the arm client (ChatArm), the simulated arm and the receipts (ArmTracking) run together here,
with a database that says something else than what really lies in the world.
"""
import json
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from project_a_llm import desk_act
from project_a_llm.arm_sim_core import ArmSimulator
from project_a_llm.arm_tracking import ArmTracking
from project_a_llm.chat_arm import ChatArm
from project_a_llm.inventory import (
    execute, initialize, places_to_look, seed_objects, settle, spoken_source, states_a_place,
)
from project_a_llm.spoken_requests import stated_place
from project_a_llm.workbench_layout import DEMO_USERS


class Bench:
    """Database, arm client and simulated arm without ROS; ``world`` is where things really lie."""

    def __init__(self):
        self.lock, self.events, self.commands, self.stop = threading.RLock(), [], [], threading.Event()
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        initialize(self.db)
        self.db.executemany("INSERT INTO users VALUES (?,?,?)", DEMO_USERS)
        seed_objects(self.db)
        self.db.commit()
        self.tracker = ArmTracking(self.db)
        origin = time.monotonic()
        self.sim = ArmSimulator(publish=self.on_event, clock=lambda: (time.monotonic() - origin) * 100)
        topics = {}
        node = SimpleNamespace(
            create_publisher=lambda kind, topic, qos: SimpleNamespace(publish=lambda msg: self.send(topic, msg)),
            create_subscription=lambda kind, topic, fn, qos: topics.__setitem__(topic, fn))
        self.arm = ChatArm(node)
        self.topics = topics
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def send(self, topic, msg):
        data = json.loads(msg.data)
        self.commands.append(data)
        with self.lock:
            self.sim.submit(data, topic.endswith("control"))

    def on_event(self, event):
        receipt = self.tracker.consume(event)
        self.topics["/project_a/arm/v1/event"](SimpleNamespace(data=json.dumps(event)))
        if receipt:
            self.topics["/project_a/workbench/arm_result"](SimpleNamespace(data=json.dumps(receipt)))

    def run(self):
        while not self.stop.wait(0.002):
            with self.lock:
                self.sim.update_catalog([dict(r) for r in self.db.execute("SELECT * FROM objects")])
                self.sim.tick()
                state = self.sim.snapshot()
            self.topics["/project_a/arm/v1/state"](SimpleNamespace(data=json.dumps(state)))

    def record(self, **places):
        with self.lock, self.db:
            for oid, place in places.items():
                self.db.execute("UPDATE objects SET location=? WHERE object_id=?", (place, oid))

    def world(self, **places):
        with self.lock:
            self.sim.objects.update(places)

    def ask(self, action, item="", location="", person="", text="", actor="U_A"):
        with self.lock, self.db:
            return execute(self.db, dict(action=action, item=item, location=location, person=person), text, actor)

    def do(self, *args, **kwargs):
        plan = self.ask(*args, **kwargs)
        self.events.clear()
        self.commands.clear()
        out = self.arm.execute(plan["tasks"], kwargs.get("actor", "U_A"), f"t{time.monotonic()}",
                               lambda kind, **f: self.events.append((kind, f)), store_request=plan.get("store_request"))
        return out

    def rows(self):
        with self.lock:
            return {r["object_id"]: dict(r) for r in self.db.execute("SELECT * FROM objects")}

    def places(self):
        return {oid: row["location"] for oid, row in self.rows().items()}

    def check(self):
        """After every command: no slot holds two items, and the records equal the world where they are known."""
        places, homes = self.places(), [r["home_location"] for r in self.rows().values() if r["home_location"]]
        slots = [p for p in places.values() if p[0] in "AB" and p[1:].isdigit()]
        assert len(slots) == len(set(slots)) and len(homes) == len(set(homes))
        assert {oid: p for oid, p in places.items() if p != "UNKNOWN"} == {
            oid: self.sim.objects[oid] for oid, p in places.items() if p != "UNKNOWN"}


@pytest.fixture
def bench(monkeypatch):
    monkeypatch.setenv("PROJECT_A_ARM_BUSY_WAIT", "5")
    rig = Bench()
    while not rig.arm.snapshot().get("boot_id"):
        time.sleep(0.005)
    yield rig
    rig.stop.set()
    rig.thread.join(2)


def looked(bench):
    return [f["looked"] + ">" + f["next"] for kind, f in bench.events if kind == "arm_next_place"]


# ---- a wrong record never stops a command ---------------------------------------------------------
@pytest.mark.parametrize("record,really,tried", [
    ("A1", "Workbrench", ["A1>Workbrench"]),       # the record says its slot, it lies on the desk
    ("UNKNOWN", "Workbrench", ["A1>Workbrench"]),  # the record does not know: look anyway
    ("UNKNOWN", "A1", []),
    ("A3", "A1", ["A3>A1"]),
    ("Place_L", "Workbrench", ["Place_L>A1", "A1>Workbrench"]),
])
def test_hand_over_looks_on_when_the_record_is_wrong(bench, record, really, tried):
    bench.record(P01=record)
    bench.world(P01=really)
    out = bench.do("place", "筆", "Place_R", "@me", "把我的筆放到右交付區")
    assert out["execution"] == "simulated_completed" and len(out["receipts"]) == 1
    assert looked(bench) == tried and bench.places()["P01"] == "Place_R"
    assert out["receipts"][0]["source_location"] == really
    bench.check()


def test_not_found_anywhere_is_said_once_with_every_place(bench):
    bench.world(P01="Place_L")  # nobody told Jarvis
    plan = bench.ask("place", "筆", "Place_R", "@me", "把我的筆放到右交付區")
    out = bench.do("place", "筆", "Place_R", "@me", "把我的筆放到右交付區")
    assert out["execution"] == "incomplete" and len(out["receipts"]) == 1
    assert out["tried_sources"] == {"P01": ["A1", "Workbrench"]} and bench.places()["P01"] == "UNKNOWN"
    said, offer = desk_act.failure_reply(
        dict(action="place", item="筆", location="Place_R"), dict(out, tasks=plan["tasks"]),
        {"P01": "筆"}, {"P01": "U_A"}, "U_A", {"U_A": "員工A"})[:2]
    assert said.startswith("我看過 A1 和桌面，都沒有看到你的筆。") and offer["kind"] == "find"


def test_the_place_the_speaker_names_is_looked_at_first(bench):
    bench.world(P01="A3")
    out = bench.do("place", "筆", "Place_L", text="把筆從 A3 放到左交付區")
    assert out["execution"] == "simulated_completed" and looked(bench) == []
    assert bench.commands[0]["source_location"] == "A3" and bench.places()["P01"] == "Place_L"
    bench.check()


def test_another_item_in_the_slot_corrects_both_records(bench):
    bench.world(P01="Workbrench", E01="A1")  # somebody put the eraser into the pen's slot
    out = bench.do("place", "筆", "Place_R", "@me", "把我的筆放到右交付區")
    assert out["execution"] == "simulated_completed" and bench.places()["P01"] == "Place_R"
    assert bench.places()["E01"] in ("A1", "UNKNOWN")
    out = bench.do("restore", "橡皮擦", text="把我的橡皮擦放回原位", person="@me")
    assert bench.sim.objects["E01"] == "A4" and bench.places()["E01"] == "A4"
    bench.check()


# ---- into a slot ------------------------------------------------------------------------------------
def test_the_slot_named_in_the_command_becomes_the_items_slot(bench):
    out = bench.do("place", "筆", "A3", text="把筆放到 A3")
    assert out["execution"] == "simulated_completed"
    row = bench.rows()["P01"]
    assert (row["location"], row["home_location"]) == ("A3", "A3")
    assert out["receipts"][-1]["home_changed"]["previous_home"] == "A1"
    bench.check()


def test_a_slot_the_record_calls_taken_is_used_when_it_is_really_free(bench):
    bench.world(E01="Workbrench")  # the record still has the eraser in A4
    out = bench.do("place", "筆", "A4", text="把筆放到 A4")
    assert out["execution"] == "simulated_completed"
    rows = bench.rows()
    assert (rows["P01"]["location"], rows["P01"]["home_location"]) == ("A4", "A4")
    assert (rows["E01"]["location"], rows["E01"]["home_location"]) == ("UNKNOWN", "A1")  # the two swap slots
    bench.do("restore", "橡皮擦", text="把我的橡皮擦放回原位", person="@me")
    assert bench.places()["E01"] == bench.sim.objects["E01"] == "A1"
    bench.check()


def test_a_slot_that_is_really_taken_is_not_used_and_nothing_gets_lost(bench):
    out = bench.do("place", "筆", "A4", text="把筆放到 A4")
    assert out["execution"] == "incomplete" and out["receipts"][-1]["error"]["code"] == "WORKTOP_FULL"
    rows = bench.rows()
    assert (rows["P01"]["location"], rows["P01"]["home_location"], rows["E01"]["location"]) == ("A1", "A1", "A4")
    bench.check()


def test_only_another_persons_slot_is_refused(bench):
    with pytest.raises(ValueError, match="B1 是員工B的立可帶的收納格"):
        bench.ask("place", "筆", "B1", text="把筆放到 B1")
    with pytest.raises(ValueError, match="只有物主"):
        bench.ask("place", "筆", "A3", text="把筆放到 A3", actor="U_B")
    assert bench.do("place", "筆", "B4", text="把筆放到 B4")["execution"] == "simulated_completed"
    assert bench.rows()["P01"]["home_location"] == "B4"


# ---- putting away -----------------------------------------------------------------------------------
@pytest.mark.parametrize("record,really", [
    ("A1", "Workbrench"), ("UNKNOWN", "Workbrench"), ("Workbrench", "Workbrench"), ("Place_R", "Place_R"),
    ("Place_R", "Workbrench"), ("A3", "A3"), ("A3", "Workbrench"),
])
def test_put_back_works_wherever_the_record_has_it(bench, record, really):
    bench.record(P01=record)
    bench.world(P01=really)
    out = bench.do("restore", "筆", text="把筆放回原位")
    assert out["execution"] == "simulated_completed"
    assert [s["object_id"] for s in out["store_result"]["stored_objects"]] == ["P01"]
    assert bench.places()["P01"] == bench.sim.objects["P01"] == "A1"
    bench.check()


def test_several_items_from_several_places_in_one_request(bench):
    bench.record(P01="Place_R", E01="A4")
    bench.world(P01="Place_R", E01="Workbrench")
    out = bench.do("restore", "筆、橡皮擦", text="把筆、橡皮擦放回原位")
    assert {s["object_id"] for s in out["store_result"]["stored_objects"]} == {"P01", "E01"}
    assert out["execution"] == "simulated_completed" and not out["store_result"]["skipped_objects"]
    assert (bench.places()["P01"], bench.places()["E01"]) == ("A1", "A4")
    bench.check()


def test_tidy_puts_away_what_lies_there_not_what_the_record_says(bench):
    bench.record(P01="A1", E01="Workbrench")
    bench.world(P01="Workbrench", E01="A4")
    out = bench.do("tidy", text="清理桌面")
    assert [s["object_id"] for s in out["store_result"]["stored_objects"]] == ["P01"]
    assert bench.places()["P01"] == "A1" and bench.places()["E01"] in ("A4", "UNKNOWN")
    bench.check()


def test_an_item_without_a_slot_gets_one_and_a_full_zone_is_said(bench):
    with bench.lock, bench.db:
        bench.db.execute("UPDATE objects SET home_location=NULL, location='Workbrench' WHERE object_id='P01'")
    plan = bench.ask("restore", "筆", text="把筆放回原位")
    assert plan["tasks"][0]["target_location"] == "A1" and bench.rows()["P01"]["home_location"] == "A1"


# ---- the gripper, statements and records --------------------------------------------------------------
def test_a_held_item_is_put_down_before_the_rest_is_put_away(bench):
    bench.do("grab", "筆", text="把筆夾起來")
    assert bench.places()["P01"] == "GRIPPER"
    out = bench.do("restore", "筆", text="把筆放回原位")
    assert out["execution"] == "simulated_completed" and bench.places()["P01"] == "A1"
    bench.check()


def test_the_gripper_record_follows_the_idle_arm(bench):
    bench.record(P01="GRIPPER")
    assert bench.tracker.reconcile_gripper(None) and bench.places()["P01"] == "UNKNOWN"
    assert bench.tracker.reconcile_gripper("E01") and bench.places()["E01"] == "GRIPPER"
    assert not bench.tracker.reconcile_gripper("E01")


@pytest.mark.parametrize("text,statement", [
    ("筆其實在桌面", True), ("我把筆放到 A3 了", True), ("把筆登記在桌面", True), ("筆現在在 A3", True),
    ("把筆放到 A3", False), ("幫我把筆放到 A3", False), ("請把筆移到桌面", False), ("拿筆到桌面", False)])
def test_a_statement_corrects_the_record_and_a_command_moves(text, statement):
    assert states_a_place(text) is statement


@pytest.mark.parametrize("text,place", [
    ("筆其實在桌面", "Workbrench"), ("我剛剛把筆放到 A3 了", "A3"), ("把筆的位置更正為桌面", "Workbrench"),
    ("筆不在 A1，在桌面", "Workbrench"), ("為什麼筆還在桌面", None), ("筆在哪裡", None), ("把筆放到 A3", None)])
def test_a_plain_statement_is_recorded_without_the_model(text, place):
    found = stated_place(text)
    assert (found or {}).get("location") == place and (found is None or found["item"] == "筆")


def test_a_statement_wins_over_whatever_was_recorded_there(bench):
    done = bench.ask("move", "筆", "A4", text="筆其實在 A4")
    assert done["displaced"][0]["object_id"] == "E01"
    assert (bench.places()["P01"], bench.places()["E01"]) == ("A4", "UNKNOWN")


@pytest.mark.parametrize("text,place", [
    ("從 A3 拿筆給我", "A3"), ("把筆從左交付區拿到桌面", "Place_L"), ("A3 的筆拿到桌面", "A3"), ("筆在 A3，幫我拿到桌面", "A3"),
    ("把筆拿到桌面", ""), ("把橡皮擦旁邊的筆拿到桌面", "")])
def test_where_the_speaker_says_it_is(text, place):
    assert spoken_source(text, "筆", "Workbrench") == place


def test_another_persons_slot_is_not_searched_unless_named(bench):
    with bench.lock:
        bench.record(P01="B1")  # the record is wrong in a way that would grab B's correction tape
        obj = dict(bench.rows()["P01"])
        assert places_to_look(bench.db, obj, "Place_R") == ["A1", "Workbrench"]
        assert places_to_look(bench.db, obj, "Place_R", "B1") == ["B1", "A1", "Workbrench"]


def test_one_slot_one_item(bench):
    with bench.lock, bench.db:
        assert [g["object_id"] for g in settle(bench.db, "P01", "A4")] == ["E01"]
        assert settle(bench.db, "P01", "Workbrench") == [] and settle(bench.db, "E01", "Workbrench") == []


def test_records_can_be_edited_while_the_arm_works(bench):
    bench.tracker.consume(dict(schema_version="1.0", boot_id="b", request_id="r", seq=1, event="accepted",
                               request=dict(command="home")))
    assert bench.tracker.busy()
    text = "把筆的預設位置改為 A3"
    assert bench.ask("set_home", "筆", "A3", text=text)["home_location"] == "A3"
    assert bench.ask("move", "筆", "Workbrench", text="筆其實在桌面")["location"] == "Workbrench"
