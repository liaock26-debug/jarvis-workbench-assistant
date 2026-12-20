"""Desk scan: registering items seen by the arm camera, the phrasing boundary, replies and the flow."""
import json
import re
import sqlite3
import time
from types import SimpleNamespace

import pytest

from project_a_arm_node.protocol import ProtocolError, validate_message
from project_a_llm import desk_scan as scan
from project_a_llm.arm_sim_core import ArmSimulator
from project_a_llm.chat_core import run_turn, template_reply, validate_tool
from project_a_llm.inventory import execute, initialize, registered_name, seed_objects, storage_command, pickup_command
from project_a_llm.workbench_layout import DEMO_USERS

NAMES = {"U_A": "員工A", "U_B": "員工B"}


def fresh_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    initialize(db)
    db.executemany("INSERT INTO users VALUES (?,?,?)", DEMO_USERS)
    seed_objects(db)
    db.commit()
    return db


def register(db, name, actor="U_A", **hints):
    hints.setdefault("graspable", True)
    with db:
        return execute(db, dict(action="register", item=name, location="", person=""),
                       json.dumps(hints, ensure_ascii=False), actor)


def objects(db):
    with db:
        found = execute(db, dict(action="objects", item="", location="", person=""), "我", "U_A")["objects"]
    return {o["object_id"]: o for o in found}


# ---- A. database ------------------------------------------------------------------------------
def test_register_assigns_new_ids_unique_names_and_free_home_slots():
    db = fresh_db()
    first = register(db, "剪刀", xy_mm=[10, 20], color="紅色", name_en="scissors")
    second = register(db, "剪刀")
    third = register(db, "便利貼")
    assert (first["object_id"], second["object_id"], third["object_id"]) == ("N01", "N02", "N03")
    assert (first["name"], second["name"], third["name"]) == ("剪刀", "剪刀2", "便利貼")
    # A1 (筆) and A4 (橡皮擦) are taken, so the speaker's zone A offers A2, then A3, then nothing.
    assert (first["home_location"], second["home_location"], third["home_location"]) == ("A2", "A3", None)
    assert third["zone_full"] is True
    rows = objects(db)
    assert rows["N01"] == dict(object_id="N01", name="剪刀", owner="U_A", location="Workbrench", home_location="A2")
    found = execute(db, dict(action="vision_hints", item="", location="", person=""), "", "U_A")["objects"]
    hints = {row["object_id"]: row for row in found}
    assert hints["N01"]["xy_mm"] == [10.0, 20.0] and hints["N01"]["color"] == "紅色"
    assert hints["N01"]["name_en"] == "scissors" and hints["N01"]["graspable"] is True


def test_names_are_per_owner_and_ids_never_collide():
    db = fresh_db()
    db.execute("INSERT INTO objects VALUES ('N07','舊東西','U_B','B3','B3')")
    db.commit()
    a = register(db, "剪刀", actor="U_A")
    b = register(db, "剪刀", actor="U_B")
    assert (a["object_id"], b["object_id"]) == ("N08", "N09")
    assert a["name"] == b["name"] == "剪刀"  # unique per owner, as specified
    assert b["home_location"] == "B4"  # B1 立可帶, B2 筆芯盒, B3 taken by N07


def test_slot_reserved_as_someone_elses_home_is_not_free():
    db = fresh_db()
    db.execute("UPDATE objects SET location='Workbrench' WHERE object_id='P01'")  # A1 empty but reserved
    db.commit()
    assert register(db, "剪刀")["home_location"] == "A2"


def test_only_a_known_ungraspable_item_gets_no_slot():
    db = fresh_db()
    refused = register(db, "大箱子", graspable=False)
    assert refused["home_location"] is None and not refused["zone_full"]
    result = register(db, "盒子", graspable=None)  # Gemini-only registration: nobody measured the width
    assert result["home_location"] == "A2" and result["graspable"] is None and not result["zone_full"]
    assert register(db, "尺", graspable=None)["home_location"] == "A3"
    full = register(db, "膠帶", graspable=None)
    assert full["home_location"] is None and full["zone_full"]


@pytest.mark.parametrize("actor", ["", "UNKNOWN", "U_Z"])
def test_unknown_speaker_cannot_register(actor):
    db = fresh_db()
    with pytest.raises(ValueError, match="已確認身分"):
        register(db, "剪刀", actor=actor)
    assert "N01" not in objects(db)


def test_registered_names_are_parser_safe():
    assert registered_name("紅色的剪刀") == "紅色剪刀"
    assert registered_name("膠帶和夾子") == "膠帶夾子"
    assert registered_name("我的 筆筒!") == "筆筒"
    assert registered_name("") == registered_name("它") == registered_name("N01") == "物品"
    assert storage_command("把剪刀2放回原位")["item"] == "剪刀2"
    assert pickup_command("幫我拿便利貼")["item"] == "便利貼"


def test_reset_restores_the_four_seed_objects_and_initialize_keeps_side_table():
    db = fresh_db()
    register(db, "剪刀")
    # The scenario runner's restore: rows of objects/users/locations replaced, side table cleared.
    db.execute("DELETE FROM objects")
    db.execute("DELETE FROM object_vision")
    seed_objects(db)
    db.commit()
    initialize(db)
    assert set(objects(db)) == {"P01", "E01", "CT01", "LEAD01"}
    assert register(db, "剪刀")["object_id"] == "N01"


def test_registered_item_works_with_ordinary_commands():
    db = fresh_db()
    register(db, "剪刀", xy_mm=[1, 2], yaw_deg=30, width_mm=15, name_en="scissors")
    register(db, "大箱子", graspable=False)
    db.execute("UPDATE objects SET location='Workbrench' WHERE object_id='P01'")
    db.commit()
    with db:
        tidy = execute(db, dict(action="tidy", item="", location="", person="@me"), "清理我的桌面", "U_A")
    assert {(t["object_id"], t["target_location"]) for t in tidy["tasks"]} == {("P01", "A1"), ("N01", "A2")}
    assert next(t for t in tidy["tasks"] if t["object_id"] == "N01")["hints"] == dict(
        name_en="scissors", xy_mm=[1.0, 2.0], yaw_deg=30.0, width_mm=15.0)
    assert tidy["store_request"]["hints"]["N01"]["xy_mm"] == [1.0, 2.0]
    assert tidy["left_without_home"] == [dict(object_id="N02", name="大箱子")]
    with db:
        where = execute(db, dict(action="objects", item="剪刀", location="", person="@me"), "我的剪刀在哪裡", "U_A")
    assert [o["object_id"] for o in where["objects"]] == ["N01"]
    with db:
        moved = execute(db, dict(action="set_home", item="剪刀", location="A3", person="@me"),
                        "把我的剪刀的預設位置改為A3", "U_A")
    assert moved["home_location"] == "A3"
    with db:
        restore = execute(db, dict(action="restore", item="剪刀", location="", person=""), "把剪刀放回原位", "U_A")
    assert restore["tasks"][0]["target_location"] == "A3" and restore["tasks"][0]["hints"]["width_mm"] == 15.0


def test_seed_objects_carry_no_hints():
    db = fresh_db()
    db.execute("UPDATE objects SET location='Workbrench'")
    db.commit()
    with db:
        tidy = execute(db, dict(action="tidy", item="", location="", person=""), "清理桌面", "U_A")
    assert all("hints" not in t for t in tidy["tasks"]) and "hints" not in tidy["store_request"]


# ---- C. phrasing boundary ---------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "看一下桌上有什麼", "Jarvis，看一下桌上有什麼", "幫我看桌上多了什麼", "掃描桌面", "把桌上的新東西登記起來",
    "幫我看一下桌面", "你看看桌上有什麼", "拍一下桌面", "請檢查一下桌上有沒有新東西", "看看桌上有哪些東西？",
    "登記桌上的新東西", "幫我掃描一下工作台",
])
def test_scan_phrases(text):
    assert scan.desk_scan_command(text)


@pytest.mark.parametrize("text", [
    "桌面上現在有什麼", "桌上有什麼", "Jarvis，桌面上現在有什麼", "我的筆在哪裡", "把筆拿到桌面", "清理桌面",
    "不要看桌面", "如果掃描桌面會怎樣", "看一下桌上的筆", "桌上的東西是誰的", "", "看一下",
])
def test_not_scan_phrases(text):
    assert not scan.desk_scan_command(text)


def test_desk_scan_tool_takes_no_free_form_arguments():
    call = lambda args: {"function": {"name": "desk_scan", "arguments": args}}  # noqa: E731
    assert validate_tool(call({}), "")["action"] == "desk_scan"
    assert validate_tool(call({"target": "Workbrench"}), "U_A")["action"] == "desk_scan"
    with pytest.raises(ValueError):
        validate_tool(call({"item": "剪刀"}), "U_A")


# ---- replies ----------------------------------------------------------------------------------
def det(name, color="", match=None, confidence=0.95, center=(600, 500), size=(120, 20)):
    return dict(name=name, name_en="", color=color, match=match, confidence=confidence,
                center_px=list(center), size_px=list(size), angle_deg=0.0, box_2d=[0, 0, 1, 1])


KNOWN = [dict(object_id="P01", name="筆", owner="U_A", location="Workbrench", home_location="A1"),
         dict(object_id="CT01", name="立可帶", owner="U_B", location="B1", home_location="B1")]


def test_reply_known_and_new_items_with_slots():
    decisions = scan.classify([det("筆", match="P01"), det("剪刀", "紅色"), det("便利貼", "黃色")], KNOWN, [])
    results = {1: dict(registered=True, name="剪刀", home_location="A2", graspable=True),
               2: dict(registered=True, name="便利貼", home_location="A3", graspable=True)}
    assert scan.compose_reply(decisions, results, "U_A", NAMES) == (
        "我看到桌上有三樣東西：你的筆，還有兩樣新的：紅色剪刀和黃色便利貼。"
        "我已經登記成你的，剪刀之後會收在 A2，便利貼收在 A3。")


def test_reply_empty_desk_and_only_known_items_with_mismatch():
    assert scan.compose_reply([], {}, "U_A", NAMES) == "桌上現在沒有東西。"
    decisions = scan.classify([det("立可帶", match="CT01")], KNOWN, [])
    text = scan.compose_reply(decisions, {}, "U_A", NAMES)
    assert text.startswith("我看到桌上有一樣東西：員工B的立可帶。")
    assert "資料庫裡立可帶不在桌上，我先不改登記。" in text and "登記成" not in text


def test_reply_ungraspable_zone_full_uncalibrated_and_uncertain():
    one = lambda kind, **r: scan.compose_reply(  # noqa: E731
        scan.classify([det("大箱子")], KNOWN, [], plan_for=lambda o: dict(graspable=False, reason="object too wide")),
        {0: dict(registered=True, name="大箱子", home_location=None, **r)}, "U_A", NAMES, calibrated=kind)
    assert "大箱子太大，夾爪張不開，手臂夾不了，不安排收納格。" in one(True, graspable=False)
    assert "你的收納格滿了，大箱子先留在桌上。" in one(True, graspable=True)
    assert one(False, graspable=None).endswith("我已經登記成你的。相機還沒校正，先不安排收納格。")
    assert scan.plain_reason("物體太寬（90 mm > 夾爪最大開口 80 mm）") == "太寬"
    decisions = scan.classify([det("大箱子"), det("剪刀"), det("杯子", confidence=0.3)], KNOWN, [],
                              plan_for=lambda o: dict(graspable=o["name"] != "大箱子", reason="object too wide"))
    assert decisions[2]["kind"] == "uncertain"
    results = {0: dict(registered=True, name="大箱子", home_location=None, graspable=False),
               1: dict(registered=True, name="剪刀", home_location=None, graspable=True, zone_full=True)}
    text = scan.compose_reply(decisions, results, "U_A", NAMES)
    # Too many remarks for one breath: the uncertain item is only counted in the first sentence.
    assert text == ("我看到桌上有三樣東西，其中兩樣是新的：大箱子和剪刀，另外有一樣我不太確定是什麼。"
                    "我已經登記成你的。大箱子太大，夾爪張不開，手臂夾不了，不安排收納格。你的收納格滿了，剪刀先留在桌上。")
    assert len(text) <= scan.SPOKEN_LIMIT
    single = scan.compose_reply(scan.classify([det("杯子", confidence=0.3)], KNOWN, []), {}, "U_A", NAMES)
    assert "有一樣看起來像杯子，可以告訴我它是什麼嗎？我先不登記。" in single


def test_reply_stays_short_with_many_items_and_mismatches():
    known = [dict(object_id=i, name=n, owner=o, location=l) for i, n, o, l in
             [("P01", "筆", "U_A", "A1"), ("E01", "橡皮擦", "U_A", "A4"),
              ("CT01", "立可帶", "U_B", "B1"), ("LEAD01", "筆芯盒", "U_B", "B2")]]
    detections = [det(row["name"], match=row["object_id"]) for row in known] + [det("剪刀", "紅色"), det("便條紙", "黃色")]
    text = scan.compose_reply(scan.classify(detections, known, []),
                              {4: dict(registered=True, name="剪刀", graspable=None),
                               5: dict(registered=True, name="便條紙", graspable=None)}, "U_A", NAMES, calibrated=False)
    assert len(text) <= scan.SPOKEN_LIMIT
    assert text.count("不在桌上") == 1 and text.count("校正") == 1  # one clause each, not one per item
    assert "筆、橡皮擦等四樣已登記的東西" in text and "紅色剪刀和黃色便條紙" in text
    many = [det(n, center=(100 * i, 400)) for i, n in enumerate(["夾子", "尺", "膠帶", "杯子", "滑鼠"])]
    results = {i: dict(registered=True, name=d["name"], home_location=["A2", "A3", None, None, None][i],
                       graspable=i != 3) for i, d in enumerate(many)}
    text = scan.compose_reply(scan.classify(many, [], [], plan_for=lambda o: dict(graspable=True)), results,
                              "U_A", NAMES)
    assert len(text) <= scan.SPOKEN_LIMIT and "夾子、尺等" in text and "膠帶等三樣先沒有收納格" in text


def test_unavailable_reply_registers_nothing():
    assert scan.unavailable_reply("相機沒有傳來照片") == "我現在看不到桌面，相機沒有傳照片過來。這次沒有登記任何東西。"


def test_template_reply_uses_the_scan_say_text():
    receipt = dict(execution="scanned", spoken=scan.ACKNOWLEDGEMENT, say=scan.ACKNOWLEDGEMENT + "桌上現在沒有東西。")
    assert template_reply(dict(action="desk_scan"), receipt) == "好的，我看一下桌面。桌上現在沒有東西。"


# ---- the flow (injected photo / vision / inventory) ----------------------------------------------
class FakeVision:
    VisionUnavailable = scan.VisionUnavailable

    def __init__(self, objects=None, error=None):
        self.objects, self.error, self.calls = objects or [], error, []

    def detect(self, image, mime="image/jpeg", known=(), **kwargs):
        self.calls.append(dict(image=image, mime=mime, known=list(known)))
        if self.error:
            raise self.error
        return dict(objects=json.loads(json.dumps(self.objects)), model="fake-model", image_size=[1280, 960],
                    elapsed_ms=5)

    @staticmethod
    def grasp_plan(obj, calibration):
        x, y = obj["center_px"]
        return dict(xy_mm=[x / 2, y / 2], yaw_deg=0, width_mm=obj["size_px"][1] / 2,
                    graspable=obj["size_px"][1] <= 100, reason="" if obj["size_px"][1] <= 100 else "too wide")


def scan_with(db, vision, actor="U_A", photo=True, calibration=True):
    events = []
    entry = dict(image=b"jpeg-bytes", mime="image/jpeg", source="test", received_at=time.time())

    def call(action, name, payload):
        with db:
            return execute(db, dict(action=action, item=name, location="", person=""), payload, actor)
    receipt = scan.run_scan(
        actor, lambda kind, **f: events.append(dict(kind=kind, **f)),
        take_photo=lambda: (entry, "arm_photo", "") if photo else (None, "", "手臂串聯沒有開啟，也沒有最近傳來的照片"),
        lookup_known=lambda: list(objects(db).values()),
        lookup_registered=lambda: call("vision_hints", "", "")["objects"],
        register=lambda name, payload: call("register", name, payload),
        vision=vision, calibration=object() if calibration else None, owner_names=NAMES)
    return receipt, events


SCENE = [det("筆", match="P01", center=(300, 300), size=(150, 15)),
         det("剪刀", "紅色", center=(640, 480), size=(140, 30)),
         det("便利貼", "黃色", center=(900, 600), size=(70, 70))]


def test_flow_registers_new_items_and_double_scan_is_idempotent():
    db = fresh_db()
    db.execute("UPDATE objects SET location='Workbrench' WHERE object_id='P01'")
    db.commit()
    vision = FakeVision(SCENE)
    receipt, events = scan_with(db, vision)
    assert receipt["execution"] == "scanned" and "error" not in receipt
    assert receipt["say"] == ("好的，我看一下桌面。我看到桌上有三樣東西：你的筆，還有兩樣新的：紅色剪刀和黃色便利貼。"
                              "我已經登記成你的，剪刀之後會收在 A2，便利貼收在 A3。")
    assert [e["kind"] for e in events if e["kind"] != "delta"] == [
        "vision_start", "vision_result", "object_registered", "object_registered"]
    result = next(e for e in events if e["kind"] == "vision_result")
    assert (result["known"], result["new"], result["model"]) == (1, 2, "fake-model")
    assert {k["object_id"] for k in vision.calls[0]["known"]} == {"P01", "E01", "CT01", "LEAD01"}
    rows = objects(db)
    assert (rows["N01"]["name"], rows["N01"]["owner"], rows["N01"]["home_location"]) == ("剪刀", "U_A", "A2")
    again, events = scan_with(db, FakeVision(SCENE))
    assert set(objects(db)) == set(rows)  # nothing registered twice
    assert "之前已經登記過了，這次不重複登記" in again["say"]
    assert not [e for e in events if e["kind"] == "object_registered"]


def test_flow_unknown_speaker_and_unavailable_camera_register_nothing():
    db = fresh_db()
    receipt, events = scan_with(db, FakeVision(SCENE), actor="")
    assert receipt["execution"] == "identity_required" and "不能把桌上的東西登記給你" in receipt["say"]
    receipt, events = scan_with(db, FakeVision(SCENE), photo=False)
    assert receipt["say"].startswith("好的，我看一下桌面。我現在看不到桌面，手臂沒有連線，也沒有最近的照片")
    receipt, _ = scan_with(db, FakeVision(error=scan.VisionUnavailable("Gemini 金鑰全部用完")))
    assert "我現在看不到桌面，辨識服務的額度或金鑰有問題" in receipt["say"]
    receipt, _ = scan_with(db, FakeVision(error=RuntimeError("HTTP 503 upstream")))
    assert "辨識服務連不上" in receipt["say"]
    assert set(objects(db)) == {"P01", "E01", "CT01", "LEAD01"}


def test_flow_without_calibration_still_assigns_slots():
    db = fresh_db()
    receipt, _ = scan_with(db, FakeVision(SCENE[1:]), calibration=False)
    rows = objects(db)
    assert (rows["N01"]["home_location"], rows["N02"]["home_location"]) == ("A2", "A3")
    assert "A2" in receipt["say"] and "A3" in receipt["say"] and "校正" not in receipt["say"]


def test_flow_without_calibration_says_when_the_zone_is_full():
    db = fresh_db()
    scene = [det(name, center=(100 + 200 * i, 400), size=(60, 40)) for i, name in enumerate(["夾子", "尺", "膠帶"])]
    receipt, _ = scan_with(db, FakeVision(scene), calibration=False)
    assert "你的收納格滿了，膠帶先留在桌上" in receipt["say"] and "校正" not in receipt["say"]


def test_flow_more_new_items_than_free_slots():
    db = fresh_db()
    scene = [det(name, center=(100 + 200 * i, 400), size=(60, 40)) for i, name in enumerate(["夾子", "尺", "膠帶"])]
    receipt, _ = scan_with(db, FakeVision(scene))
    homes = {o["name"]: o["home_location"] for o in objects(db).values() if o["object_id"].startswith("N")}
    assert homes == {"夾子": "A2", "尺": "A3", "膠帶": None}
    assert "你的收納格滿了，膠帶先留在桌上" in receipt["say"]


def test_run_turn_fast_path_scans_without_a_model_call():
    class NoModel:
        fast_path = True

        def stream(self, *args, **kwargs):
            raise AssertionError("the desk scan reply must not call the model")

    calls = []

    def tool(args, actor):
        calls.append(args["action"])
        return dict(execution="scanned", spoken=scan.ACKNOWLEDGEMENT,
                    say=scan.ACKNOWLEDGEMENT + "我看到桌上有一樣東西：你的筆。")
    events = []
    group = run_turn(NoModel(), [], "看一下桌上有什麼", "U_A", False, tool,
                     lambda kind, **f: events.append(kind))
    assert calls == ["desk_scan"]
    assert group[-1]["content"] == "好的，我看一下桌面。我看到桌上有一樣東西：你的筆。"
    assert "reply_templated" in events


def test_plain_desk_question_is_not_a_scan():
    seen = []

    class Model:
        fast_path = True

        def stream(self, messages, think, emit, deadline, *, allow_tools=True):
            seen.append(1)
            return {"role": "assistant", "content": "桌面上目前沒有任何物品。"}

    def tool(args, actor):
        raise AssertionError("no tool for a database question answered from the brief")
    group = run_turn(Model(), [], "桌面上現在有什麼", "U_A", False, tool, lambda *a, **k: None)
    assert seen and group[-1]["content"] == "桌面上目前沒有任何物品。"


# ---- B. arm protocol and twin --------------------------------------------------------------------
class Clock:
    value = 1000.0

    def __call__(self):
        return self.value


def run(engine, clock):
    for _ in range(10000):
        if not engine.active:
            return
        clock.value += .025
        engine.tick()
    raise AssertionError("simulation did not finish")


def photo_request(clock, rid="photo-1", **extra):
    return {**dict(schema_version="1.0", request_id=rid, command="photo", sent_at=clock(), location="Workbrench"),
            **extra}


def test_photo_is_only_accepted_where_enabled_and_hints_are_validated():
    clock = Clock()
    with pytest.raises(ProtocolError):
        validate_message(photo_request(clock))  # real-arm validators must opt in
    assert validate_message(photo_request(clock), allow_photo=True)["location"] == "Workbrench"
    with pytest.raises(ProtocolError):
        validate_message(photo_request(clock, location="A1"), allow_photo=True)
    base = dict(schema_version="1.0", request_id="h", command="handover", sent_at=clock(), object_id="N01",
                source_location="A2", target_location="Workbrench")
    assert validate_message({**base, "hints": dict(name_en="scissors", xy_mm=[1, 2], yaw_deg=10, width_mm=12)})
    for bad in (dict(colour="red"), dict(xy_mm=[1]), dict(width_mm=-1)):
        with pytest.raises(ProtocolError):
            validate_message({**base, "hints": bad})
    store = dict(schema_version="1.0", request_id="s", command="store", sent_at=clock(),
                 hints={"N01": dict(xy_mm=[1, 2])})
    assert validate_message(store)["hints"]["N01"]["xy_mm"] == [1, 2]


def test_twin_photo_moves_above_desk_delivers_image_and_returns_home():
    clock = Clock()
    delivered = []
    engine = ArmSimulator(clock=clock, wall=clock,
                          camera=lambda req: delivered.append(req["request_id"]) or dict(delivered=True, size=10))
    engine.configure(dict(vision_sec=.1, motion_sec=.1, gripper_sec=.1))
    assert engine.submit(photo_request(clock))["event"] == "accepted"
    heights = []
    for _ in range(400):
        if not engine.active:
            break
        clock.value += .025
        engine.tick()
        heights.append(engine.tcp[2])
    events = [e["event"] for e in engine.events]
    assert delivered == ["photo-1"] and "photo_captured" in events
    shot = next(e for e in engine.events if e["event"] == "photo_captured")
    assert shot["delivered"] is True and shot["location"] == "Workbrench"
    done = engine.events[-1]
    assert done["event"] == "task_completed" and done["outcome"] == "SUCCEEDED" and done["command"] == "photo"
    assert max(heights) > 0.45 and engine.tcp == pytest.approx([0.0, 0.28, 0.42])


def test_twin_waits_for_a_slow_delivery_and_reports_failure():
    clock = Clock()

    class Slow:
        def __init__(self):
            self.ticks = 0

        def done(self):
            self.ticks += 1
            return self.ticks > 3

        def result(self):
            return dict(delivered=False, reason="no image")
    engine = ArmSimulator(clock=clock, wall=clock, camera=lambda req: Slow())
    engine.configure(dict(vision_sec=.1, motion_sec=.1, gripper_sec=.1))
    engine.submit(photo_request(clock))
    run(engine, clock)
    shot = next(e for e in engine.events if e["event"] == "photo_captured")
    assert shot["delivered"] is False and shot["reason"] == "no image"


def test_twin_adopts_registered_objects_and_handles_them_like_others():
    clock = Clock()
    engine = ArmSimulator(clock=clock, wall=clock)
    engine.configure(dict(vision_sec=.1, motion_sec=.1, gripper_sec=.1))
    rows = [dict(object_id="N01", name="剪刀", owner="U_A", location="Workbrench", home_location="A2"),
            dict(object_id="P01", name="筆", owner="U_A", location="Workbrench", home_location="A1")]
    engine.update_catalog(rows)
    assert engine.adopt_objects(rows) == ["N01"]  # P01 is known: never teleported
    assert engine.objects["P01"] == "A1" and engine.objects["N01"] == "Workbrench"
    assert engine.snapshot()["object_info"] == {"N01": {"name": "剪刀", "owner": "U_A"}}
    engine.submit(dict(schema_version="1.0", request_id="st", command="store", sent_at=clock(), object_ids=["N01"],
                       hints={"N01": dict(xy_mm=[1, 2])}))
    run(engine, clock)
    assert engine.objects["N01"] == "A2"
    engine.submit(dict(schema_version="1.0", request_id="hand", command="handover", sent_at=clock(), object_id="N01",
                       source_location="A2", target_location="Workbrench", hints=dict(width_mm=12)))
    run(engine, clock)
    assert engine.objects["N01"] == "Workbrench"
    engine.reset_world()
    assert "N01" not in engine.objects and engine.snapshot()["object_info"] == {}


# ---- node photo step (fake arm + inbox, no ROS) ---------------------------------------------------
def node_like(arm_enabled=True, photo_receipt=None, inbox=None):
    from project_a_llm.chat_node import ChatNode
    inbox = inbox or scan.StandInInbox()
    node = SimpleNamespace(camera_inbox=inbox,
                           get_parameter=lambda name: SimpleNamespace(value=arm_enabled),
                           arm_v1=SimpleNamespace(photo=lambda *a: photo_receipt(inbox)))
    return node, ChatNode.desk_photo


def test_desk_photo_waits_for_a_picture_newer_than_the_request(monkeypatch):
    monkeypatch.setenv("PROJECT_A_CAMERA_WAIT", "2")
    inbox = scan.StandInInbox()
    inbox.put(b"old", "image/jpeg", "receiver")
    requested = time.time() + 0.01
    time.sleep(0.02)

    def receipt(box):
        box.put(b"new", "image/jpeg", "arm_sim")
        return dict(execution="simulated_completed", photo_event=dict(delivered=True))
    node, photo = node_like(photo_receipt=receipt, inbox=inbox)
    entry, how, reason = photo(node, "U_A", "t", lambda *a, **k: None, requested)
    assert entry["image"] == b"new" and how == "arm_photo"


def test_desk_photo_falls_back_to_a_fresh_inbox_picture_when_the_arm_is_off_or_refuses(monkeypatch):
    inbox = scan.StandInInbox()
    inbox.put(b"recent", "image/jpeg", "receiver")
    node, photo = node_like(arm_enabled=False, inbox=inbox)
    entry, how, _ = photo(node, "U_A", "t", lambda *a, **k: None, time.time())
    assert entry["image"] == b"recent" and how == "inbox_latest"
    rejected = lambda box: dict(execution="incomplete", receipts=[dict(execution="rejected",  # noqa: E731
                                                                       error=dict(code="INVALID_COMMAND"))])
    node, photo = node_like(photo_receipt=rejected, inbox=inbox)
    assert photo(node, "U_A", "t", lambda *a, **k: None, time.time())[1] == "inbox_latest"
    monkeypatch.setenv("PROJECT_A_CAMERA_MAX_AGE", "0")
    node, photo = node_like(arm_enabled=False, inbox=inbox)
    entry, _, reason = photo(node, "U_A", "t", lambda *a, **k: None, time.time())
    assert entry is None and "手臂串聯沒有開啟" in reason


def test_stand_in_vision_reads_the_fake_file(monkeypatch, tmp_path):
    fake = tmp_path / "fake.json"
    fake.write_text(json.dumps(dict(objects=[det("剪刀")], image_size=[1280, 960])), encoding="utf-8")
    monkeypatch.delenv("PROJECT_A_VISION_FAKE", raising=False)
    with pytest.raises(scan.VisionUnavailable):
        scan.StandInVision.detect(b"x")
    monkeypatch.setenv("PROJECT_A_VISION_FAKE", str(fake))
    assert scan.StandInVision.detect(b"x")["objects"][0]["name"] == "剪刀"
    calibration = scan.StandInVision.Calibration({"affine": [[0.5, 0, -320], [0, -0.5, 700]]})
    plan = scan.StandInVision.grasp_plan(det("剪刀", center=(640, 480), size=(140, 30)), calibration)
    assert plan["graspable"] is True and plan["xy_mm"] == [0.0, 460.0] and plan["width_mm"] == 15.0


def test_scan_note_tells_later_turns_to_follow_the_database():
    # 筆 is seen on the desk but recorded in its slot: the note keeps it there, the new 剪刀 is on the desk.
    db = fresh_db()
    seeds = objects(db)
    pen_slot = seeds["P01"]["location"]
    assert pen_slot != "Workbrench"
    receipt, _ = scan_with(db, FakeVision(SCENE[:2]))
    note = receipt["note"]
    assert list(receipt)[0] == "note"  # first thing the model reads in the remembered tool result
    assert "一律以此為準" in note and "資料庫登記在桌面的是員工A的剪刀。" in note
    assert f"員工A的筆（資料庫記在 {pen_slot}）" in note and "不算在桌上" in note
    assert "只能依資料庫回答" in note and "不要把只有相機看到的東西說成登記在桌上" in note
    assert receipt["database_on_desk"] == [dict(object_id="N01", name="剪刀", owner="U_A")]
    assert receipt["seen_but_recorded_elsewhere"] == [
        dict(object_id="P01", name="筆", owner="U_A", db_location=pen_slot)]
    assert "資料庫裡筆不在桌上，我先不改登記" in receipt["say"]  # still reported, never moved
    assert objects(db)["P01"]["location"] == pen_slot


def test_scan_note_with_empty_desk_and_unregistered_items():
    db = fresh_db()
    receipt, _ = scan_with(db, FakeVision([det("杯子", center=(400, 400), size=(80, 80), confidence=0.3)]))
    assert "資料庫裡沒有任何物品登記在桌面。" in receipt["note"]
    assert "相機另外看到但沒有登記進資料庫的：" in receipt["note"] and receipt["database_on_desk"] == []


RAW_FAILURES = [
    "手臂拍了照，但照片沒有傳過來（PROJECT_A_SIM_CAMERA_IMAGE is not set）",
    "手臂拍了照，但照片沒有傳過來（cannot read simulated camera image: No such file or directory）",
    "手臂拍了照，但照片沒有傳過來（chat node did not accept the image: HTTP Error 413）",
    "手臂串聯沒有開啟，也沒有最近傳來的照片",
    "手臂沒有完成拍照：CAMERA_TIMEOUT，也沒有最近傳來的照片",
    "尚未設定 GEMINI_API_KEY，無法辨識影像",
    "影像辨識失敗：gemini-3.1-flash: HTTPError: HTTP Error 429: Too Many Requests",
    "影像辨識失敗：gemini-3.1-flash: TimeoutError: timed out | time budget spent",
    "影像辨識失敗：no model configured",
    "無法辨識的影像（不是 PNG/JPEG/BMP/GIF/WebP，或檔案損毀）",
    "PROJECT_A_VISION_FAKE 無法讀取：[Errno 2] No such file or directory: '/home/x/detections.json'",
    "讀不到假辨識檔：Expecting value: line 1 column 1 (char 0)",
    "辨識結果格式不正確",
    "資料庫沒有回應",
    "照片太舊（age 45.2 s > 30 s）",
    "ValueError: unexpected key 'foo' in /tmp/whatever.py",
    "KeyError",
    "",
]


def test_spoken_failure_text_has_no_ascii_identifiers():
    for raw in RAW_FAILURES:
        text = scan.unavailable_reply(raw)
        assert not re.search(r"[A-Za-z_/\\]", text), (raw, text)
        assert text.startswith("我現在看不到桌面，") and text.endswith("這次沒有登記任何東西。")
    assert scan.spoken_failure(RAW_FAILURES[0]) == "相機沒有傳照片過來"
    assert scan.spoken_failure(RAW_FAILURES[6]) == "辨識服務的額度或金鑰有問題"
    assert scan.spoken_failure(RAW_FAILURES[14]) == "照片太舊"


def test_failure_paths_keep_raw_reason_only_in_event_fields():
    db = fresh_db()
    for error in (scan.VisionUnavailable("PROJECT_A_VISION_FAKE 無法讀取：[Errno 2] /tmp/x.json"),
                  RuntimeError("HTTPConnectionPool(host='x'): Max retries exceeded"), ValueError()):
        receipt, events = scan_with(db, FakeVision(error=error))
        assert not re.search(r"[A-Za-z_/]", receipt["say"]), receipt["say"]
        result = next(e for e in events if e["kind"] == "vision_result")
        assert result["ok"] is False and result["reason"] == receipt["reason"] == (str(error) or "ValueError")
    receipt, events = scan_with(db, FakeVision(SCENE), photo=False)
    assert not re.search(r"[A-Za-z_/]", receipt["say"])
    # a grasp reason with English or units never reaches speech
    assert not re.search(r"[A-Za-z_]", scan.plain_reason("width 90 mm exceeds gripper"))
    assert not re.search(r"[A-Za-z_]", scan.plain_reason("物體太寬 width_mm=90"))


def arm_site(tmp_path, **view):
    """A site file like the lab's: calibrated at one pose, the desk seen from another."""
    (tmp_path / "cal.json").write_text(json.dumps(dict(
        matrix=[[0.1, 0, 100.0], [0, -0.1, 300.0], [0, 0, 1.0]], image_size=[2000, 1000],
        pose=[200.0, 250.0, 400.0, 180.0, 0.0, 135.0])))
    look = dict(dict(pose=[600.0, 100.0, 400.0, -180, 0, 135.0], calibration="cal.json"), **view)
    path = tmp_path / "site.json"
    path.write_text(json.dumps(dict(perception=dict(looks=dict(view_W=look)),
                                    areas=dict(Workbrench=dict(look="view_W")))))
    return str(path)


def test_arm_view_calibration_follows_the_camera(tmp_path):
    from project_a_llm import vision
    calib = scan.arm_view_calibration(vision, site_path=arm_site(tmp_path))
    assert calib.to_table(1000, 500) == (600.0, 100.0)  # the picture centre is under the new pose
    assert calib.to_table(1100, 500) == (610.0, 100.0)
    assert calib.contains(*calib.to_table(50, 950))
    turned = scan.arm_view_calibration(vision, site_path=arm_site(tmp_path, pose=[600, 100, 400, -180, 0, 225]))
    assert turned.to_table(1100, 500) == (600.0, 110.0)  # tool turned +90 degrees
    assert scan.arm_view_calibration(vision, site_path=arm_site(tmp_path, pose=[600, 100, 300, -180, 0, 135])) is None
    assert scan.arm_view_calibration(vision, site_path=str(tmp_path / "missing.json")) is None


def test_real_arm_registers_position_and_slot_but_never_judges_the_width(tmp_path):
    from project_a_llm import desk_act, vision
    db, saved = fresh_db(), []

    class Eyes(FakeVision):
        Calibration, grasp_plan = vision.Calibration, staticmethod(vision.grasp_plan)

    eyes = Eyes([det("剪刀", center=(1000, 500), size=(900, 30))])

    def keep(name, payload):
        saved.append(json.loads(payload))
        with db:
            return execute(db, dict(action="register", item=name, location="", person=""), payload, "U_A")
    receipt = desk_act.desk_scan_turn(
        "U_A", lambda *a, **k: None,
        take_photo=lambda: (dict(image=b"x", mime="image/png", source="arm_look"), "arm_look", ""),
        lookup_known=lambda: [], lookup_signed=lambda: [], register=keep, observe=lambda p: {}, vision=eyes,
        calibration=scan.arm_view_calibration(vision, site_path=arm_site(tmp_path)), owner_names=NAMES, gemini_only=True)
    assert saved[0]["xy_mm"] == [600.0, 100.0] and saved[0]["yaw_deg"] is not None
    assert saved[0]["width_mm"] is None and saved[0]["graspable"] is None
    assert objects(db)["N01"]["home_location"] == "A2" and "A2" in receipt["say"]


def test_a_second_look_refreshes_the_position_of_registered_items_only(tmp_path):
    from project_a_llm import desk_act, vision
    db = fresh_db()
    register(db, "剪刀", graspable=None, xy_mm=[590.0, 90.0])
    with db:
        db.execute("UPDATE objects SET location='Workbrench' WHERE object_id='P01'")

    class Eyes(FakeVision):
        Calibration, grasp_plan = vision.Calibration, staticmethod(vision.grasp_plan)

    def ask(action, payload=""):
        with db:
            return execute(db, dict(action=action, item="", location="", person=""), payload, "U_A")
    before = {oid: row["location"] for oid, row in objects(db).items()}
    desk_act.desk_scan_turn(
        "U_A", lambda *a, **k: None,
        take_photo=lambda: (dict(image=b"x", mime="image/png", source="arm_look"), "arm_look", ""),
        lookup_known=lambda: list(objects(db).values()), lookup_signed=lambda: ask("vision_hints")["objects"],
        register=lambda *a: pytest.fail("nothing new to register"), observe=lambda p: ask("observe", p),
        vision=Eyes([det("剪刀", match="N01", center=(1200, 500)), det("筆", match="P01", center=(300, 300)),
                     det("立可帶", match="CT01", center=(900, 800))]),
        calibration=scan.arm_view_calibration(vision, site_path=arm_site(tmp_path)), owner_names=NAMES, gemini_only=True)
    hints = {row["object_id"]: row["xy_mm"] for row in ask("vision_hints")["objects"]}
    assert hints == {"N01": [620.0, 100.0]}
    assert {oid: row["location"] for oid, row in objects(db).items()} == before


def test_tidy_sends_the_position_of_a_new_item_to_the_arm():
    db = fresh_db()
    register(db, "剪刀", graspable=None, xy_mm=[711.8, 144.8], yaw_deg=-77.0)
    with db:
        out = execute(db, dict(action="tidy", item="", location="", person="@me"), "我 tidy @me", "U_A")
    request = out["store_request"]
    assert "N01" in request["object_ids"] and request["hints"]["N01"]["xy_mm"] == [711.8, 144.8]
    assert {t["object_id"]: t["target_location"] for t in out["tasks"]}["N01"] == "A2"
    validate_message(dict(schema_version="1.0", request_id="r1", sent_at=time.time(), **request))


def tidy_receipt(stored, skipped):
    tasks = [dict(object_id="N01", source_location="Workbrench", target_location="A2"),
             dict(object_id="P01", source_location="Workbrench", target_location="A1")]
    return dict(execution="completed", tasks=tasks, labels=dict(N01="剪刀", P01="筆"),
                store_request=dict(command="store", object_ids=["N01", "P01", "E01"]),
                store_result=dict(stored_objects=[dict(object_id=o) for o in stored],
                                  skipped_objects=[dict(object_id=o, reason=r) for o, r in skipped]))


def test_tidy_reply_only_claims_what_the_arm_stored():
    say = lambda *a: template_reply(dict(action="tidy"), tidy_receipt(*a))  # noqa: E731
    assert say(["N01", "P01"], []) == "桌面整理好了，剪刀放回 A2、筆放回 A1。"
    assert say(["P01"], [("N01", "NOT_ON_WORKTOP")]) == "我收好了一部分，筆放回 A1。我在桌上沒有認出剪刀，所以沒有收。"
    nothing = say([], [("N01", "NOT_ON_WORKTOP"), ("P01", "NOT_ON_WORKTOP")])
    assert nothing == "我在桌上沒有認出剪刀和筆，所以沒有收。"
    assert say(["N01"], [("P01", "HOME_OCCUPIED")]).endswith("筆的收納格裡已經有東西，我先留在桌上。")
    old = {k: v for k, v in tidy_receipt([], []).items() if k != "store_result"}  # no report: as before
    assert template_reply(dict(action="tidy"), old).startswith("桌面整理好了")


def test_a_lost_item_seen_again_is_back_on_the_desk_with_its_new_position(tmp_path):
    from project_a_llm import desk_act, vision
    db = fresh_db()
    register(db, "麥克筆", graspable=None, xy_mm=[500.0, 90.0])
    register(db, "剪刀", graspable=None, xy_mm=[590.0, 90.0])
    with db:
        db.execute("UPDATE objects SET location='UNKNOWN' WHERE object_id='N01'")  # a tidy missed it
        db.execute("UPDATE objects SET location='A3' WHERE object_id='N02'")       # recorded in its slot

    class Eyes(FakeVision):
        Calibration, grasp_plan = vision.Calibration, staticmethod(vision.grasp_plan)

    def ask(action, payload=""):
        with db:
            return execute(db, dict(action=action, item="", location="", person=""), payload, "U_A")
    receipt = desk_act.desk_scan_turn(
        "U_A", lambda *a, **k: None,
        take_photo=lambda: (dict(image=b"x", mime="image/png", source="arm_look"), "arm_look", ""),
        lookup_known=lambda: list(objects(db).values()), lookup_signed=lambda: ask("vision_hints")["objects"],
        register=lambda *a: pytest.fail("nothing new to register"), observe=lambda p: ask("observe", p),
        vision=Eyes([det("麥克筆", match="N01", center=(1200, 500)), det("剪刀", match="N02", center=(800, 500))]),
        calibration=scan.arm_view_calibration(vision, site_path=arm_site(tmp_path)), owner_names=NAMES, gemini_only=True)
    rows = objects(db)
    assert rows["N01"]["location"] == "Workbrench" and rows["N02"]["location"] == "A3"
    assert {r["object_id"]: r["xy_mm"] for r in ask("vision_hints")["objects"]}["N01"] == [620.0, 100.0]
    assert "剪刀不在桌上" in receipt["say"] and "麥克筆不在桌上" not in receipt["say"]


def test_the_speaker_can_name_the_new_object_gemini_took_for_another_item(tmp_path):
    from project_a_llm import desk_act, vision

    class Eyes(FakeVision):
        Calibration, grasp_plan = vision.Calibration, staticmethod(vision.grasp_plan)

    def look(found, given):
        db = fresh_db()

        def ask(action, payload="", item=""):
            with db:
                return execute(db, dict(action=action, item=item, location="", person=""), payload, "U_B")
        receipt = desk_act.desk_scan_turn(
            "U_B", lambda *a, **k: None,
            take_photo=lambda: (dict(image=b"x", mime="image/png", source="arm_look"), "arm_look", ""),
            lookup_known=lambda: list(objects(db).values()), lookup_signed=lambda: ask("vision_hints")["objects"],
            register=lambda name, payload: ask("register", payload, name), observe=lambda p: ask("observe", p),
            vision=Eyes(found), calibration=scan.arm_view_calibration(vision, site_path=arm_site(tmp_path)),
            owner_names=NAMES, given_name=given, gemini_only=True)
        return receipt, objects(db)
    cube = det("橡皮擦", "藍色", match="E01", center=(900, 500))
    receipt, rows = look([cube], "藍色方塊")  # E01 lies in A4: the cube on the desk is something else
    assert rows["N01"]["name"] == "藍色方塊" and rows["N01"]["owner"] == "U_B" and rows["N01"]["home_location"] == "B3"
    assert rows["E01"]["location"] == "A4" and "B3" in receipt["say"]
    assert "N01" not in look([cube], "")[1]                                   # no name given: as before
    assert "N01" not in look([cube], "橡皮擦")[1]                              # the name of a registered item
    two = look([cube, det("剪刀", center=(300, 300))], "藍色方塊")[1]           # which one? keep Gemini's names
    assert [r["name"] for oid, r in two.items() if oid.startswith("N")] == ["剪刀"]


@pytest.mark.parametrize("phrase,name", [("看一下桌上有什麼，那是藍色方塊", "藍色方塊"), ("看一下桌上，這是鑰匙圈", "鑰匙圈")])
def test_naming_phrases(phrase, name):
    assert scan.desk_scan_request(phrase) == (True, name)
