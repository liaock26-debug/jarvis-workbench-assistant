"""Desk acts with LOCAL perception: registration (A), messy-desk tidy look (B), truthful failures (C), cost (D).

Pictures come from the twin desk camera renderer, so detection, signatures and matching run for real
(numpy), without a network or a model; the one Gemini naming call is a counted fake.
"""
import json
import re
import sqlite3
import time

import pytest

from project_a_llm import desk_act, desk_local
from project_a_llm.arm_tracking import ArmTracking
from project_a_llm.chat_core import template_reply, validate_tool
from project_a_llm.desk_scan import desk_scan_request
from project_a_llm.inventory import arm_hints, execute, initialize, seed_objects, storage_command, vision_hints
from project_a_llm.twin_desk import TwinDesk
from project_a_llm.workbench_layout import DEMO_USERS

pytestmark = pytest.mark.skipif(not desk_local.available(), reason="numpy / perception module missing")
NAMES = {"U_A": "員工A", "U_B": "員工B"}
PEN = dict(desk_local.TWIN_LOOKS["P01"])
RED = dict(length_mm=120.0, width_mm=30.0, color=(200, 30, 30))
YELLOW = dict(length_mm=70.0, width_mm=36.0, color=(235, 215, 60))
HUGE = dict(length_mm=160.0, width_mm=110.0, color=(60, 200, 90))


# ---- helpers ---------------------------------------------------------------------------------
def fresh_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    initialize(db)
    db.executemany("INSERT INTO users VALUES (?,?,?)", DEMO_USERS)
    seed_objects(db)
    db.commit()
    return db


def call(db, action, item="", text="", actor="U_A", person=""):
    with db:
        return execute(db, dict(action=action, item=item, location="", person=person), text, actor)


def objects(db):
    return {o["object_id"]: o for o in call(db, "objects", text="我")["objects"]}


def photo(*items, source="arm_sim_twin"):
    """A desk picture rendered like the twin camera: items are (x_mm, y_mm, yaw_deg, look).

    source "tm" stands for the real arm camera, where seed items have no known looks yet.
    """
    png = desk_local.render_desk([dict(x_mm=x, y_mm=y, yaw_deg=yaw, **look) for x, y, yaw, look in items])
    return dict(image=png, mime="image/png", source=source, received_at=time.time())


class Namer:
    """The ONE Gemini naming call, faked: names tile i with names[i] (centre inside that tile)."""

    def __init__(self, names=(), error=None, match=None):
        self.names, self.error, self.match, self.calls, self.known = list(names), error, match or {}, 0, None

    def __call__(self, png, mime, known):
        self.calls += 1
        self.known = known
        if self.error:
            raise self.error
        rgb = desk_local.decode(png)
        columns = (rgb.astype(int).sum(axis=2) != rgb[0, 0].astype(int).sum()).any(axis=0)
        starts = [i for i in range(1, len(columns)) if columns[i] and not columns[i - 1]]
        out = []
        for index, x in enumerate(starts[:len(self.names)]):
            name, color = self.names[index]
            entry = dict(name=name, color=color, center_px=[x + 20, 100], confidence=0.9)
            if index in self.match:
                entry["match"] = self.match[index]
            out.append(entry)
        return dict(objects=out, model="fake")


def act(db, entry, namer=None, actor="U_A", given_name="", events=None):
    events = [] if events is None else events
    return desk_act.run_local_register(
        actor, lambda kind, **f: events.append(dict(kind=kind, **f)),
        take_photo=lambda: (entry, "arm_photo", "") if entry else (None, "", "相機沒有傳來照片"),
        calibration=desk_local.twin_calibration(),
        lookup_known=lambda: list(objects(db).values()),
        lookup_signed=lambda: vision_hints(db),
        register=lambda name, payload: call(db, "register", name, payload, actor),
        observe=lambda payload: call(db, "observe", "", payload, actor),
        namer=namer or Namer(), given_name=given_name, owner_names=NAMES)


def no_ascii(text):
    return not re.search(r"[A-Za-z_/\\]", text.replace("A1", "").replace("A2", "").replace("A3", "")
                         .replace("A4", "").replace("B1", "").replace("B2", "").replace("B3", "").replace("B4", ""))


# ---- local perception and the twin camera ------------------------------------------------------
def test_local_detection_measures_mm_and_matches_by_signature():
    entry = photo((-100, -200, 20, PEN), (80, -250, -35, RED))
    found = desk_local.detect(entry["image"], desk_local.twin_calibration())
    assert len(found) == 2
    pen = min(found, key=lambda d: d["width_mm"])
    assert abs(pen["xy_mm"][0] + 100) < 4 and abs(pen["xy_mm"][1] + 200) < 4
    assert abs(pen["length_mm"] - 140) < 8 and abs(pen["width_mm"] - 12) < 4
    assert desk_local.assign(found, [dict(object_id="P01", signature=desk_local.twin_seed_signature("P01"))]) \
        == {found.index(pen): ("P01", pytest.approx(0, abs=5))}
    assert desk_local.grasp_check(pen) == (True, "")
    assert desk_local.grasp_check(dict(width_mm=95, length_mm=120, yaw_deg=0)) == (False, "太大")


def test_tile_picture_holds_every_new_object_once():
    entry = photo((-100, -200, 20, PEN), (80, -250, -35, RED), (150, -120, 0, YELLOW))
    found = desk_local.detect(entry["image"], desk_local.twin_calibration())
    png, ranges = desk_local.tile_crops(entry["image"], found)
    assert png.startswith(b"\x89PNG") and len(ranges) == 3
    assert all(r[0] < r[1] for r in ranges) and ranges == sorted(ranges)
    named = desk_local.names_from_tiles([dict(name="a", center_px=[(ranges[1][0] + ranges[1][1]) / 2, 50])], ranges)
    assert list(named) == [1]


def test_twin_desk_drop_claim_scatter_and_render():
    desk = TwinDesk(seed=3)
    world = {"P01": "A1", "E01": "A4", "CT01": "B1"}
    stranger = desk.drop("剪刀")
    assert stranger["label"] == "剪刀" and stranger["color"] == (205, 35, 35)
    assert desk.scatter(world, ["P01", "CT01"]) == ["P01", "CT01"] and world["P01"] == "Workbrench"
    found = desk_local.detect(desk.render(), desk_local.twin_calibration())
    assert len(found) == 3
    world["N01"] = "Workbrench"
    assert desk.claim("N01", "剪刀") is stranger and not desk.strangers
    desk.sync(world)
    assert set(desk.poses) == {"P01", "CT01", "N01"}
    world["P01"] = "A1"
    desk.sync(world)
    assert "P01" not in desk.poses
    desk.clear()
    assert not desk.poses and not desk.strangers


# ---- A. registration --------------------------------------------------------------------------
def test_registration_with_the_spoken_name_costs_no_gemini_call():
    db, namer, events = fresh_db(), Namer(), []
    receipt = act(db, photo((60, -230, 30, RED)), namer, given_name="剪刀", events=events)
    assert receipt["say"] == "好的，我看一下桌面。我看到一樣新東西：剪刀，已經登記成你的，收在 A2。"
    assert receipt["gemini_calls"] == 0 and namer.calls == 0
    row = objects(db)["N01"]
    assert (row["name"], row["owner"], row["location"], row["home_location"]) == ("剪刀", "U_A", "Workbrench", "A2")
    hints = {h["object_id"]: h for h in vision_hints(db)}["N01"]
    assert len(hints["signature"]) >= 3 and abs(hints["length_mm"] - 120) < 8 and hints["graspable"] is True
    kinds = [e["kind"] for e in events if e["kind"] != "delta"]
    assert kinds == ["vision_start", "vision_result", "object_registered"]
    assert next(e for e in events if e["kind"] == "vision_result")["gemini_calls"] == 0


def test_registration_names_new_objects_with_one_call_and_skips_known_ones():
    db = fresh_db()
    first = act(db, photo((60, -230, 30, RED)), given_name="剪刀")
    assert first["registered"][0]["object_id"] == "N01"
    namer = Namer([("便利貼", "黃色")])
    receipt = act(db, photo((60, -230, 30, RED), (-120, -150, 0, YELLOW)), namer)
    assert namer.calls == 1 and receipt["gemini_calls"] == 1
    assert receipt["say"].endswith("我看到一樣新東西：黃色便利貼，已經登記成你的，收在 A3。")
    assert set(objects(db)) >= {"N01", "N02"} and objects(db)["N02"]["name"] == "便利貼"
    again = act(db, photo((60, -230, 30, RED), (-120, -150, 0, YELLOW)), Namer())
    assert again["say"].endswith(desk_act.NOTHING_NEW) and again["gemini_calls"] == 0


def test_two_new_objects_are_both_registered_from_one_call():
    db, namer = fresh_db(), Namer([("剪刀", "紅色"), ("膠帶", "黃色")])
    receipt = act(db, photo((-120, -230, 30, RED), (120, -200, 0, YELLOW)), namer)
    assert namer.calls == 1
    assert receipt["say"] == ("好的，我看一下桌面。我看到兩樣新東西：紅色剪刀和黃色膠帶，都登記成你的，"
                              "剪刀收在 A2、膠帶收在 A3。")
    assert len(receipt["say"]) - len(desk_act.ACKNOWLEDGEMENT) <= 90


def test_registration_failure_paths_have_one_plain_sentence():
    db = fresh_db()
    # Gemini unavailable and one new object: ask for the name; the answer registers it without a photo.
    receipt = act(db, photo((60, -230, 30, RED)), Namer(error=RuntimeError("HTTP Error 429 quota")))
    assert receipt["execution"] == "needs_name" and receipt["say"].endswith(desk_act.ASK_NAME)
    assert receipt["gemini_calls"] == 1 and receipt["pending"]["detection"]["signature"]
    follow = desk_act.register_pending("U_A", lambda *a, **k: None, name="剪刀", pending=receipt["pending"],
                                       register=lambda n, p: call(db, "register", n, p))
    assert follow["say"] == "好，登記成你的剪刀，收在 A2。" and follow["gemini_calls"] == 0
    # two unnamed objects: nothing registered
    receipt = act(fresh_db(), photo((-120, -230, 30, RED), (120, -200, 0, YELLOW)), Namer(error=TimeoutError()))
    assert receipt["say"].endswith(desk_act.NO_NAME_MANY.format(n="兩"))
    # too big to grasp: registered, no home
    db = fresh_db()
    receipt = act(db, photo((0, -210, 0, HUGE)), given_name="盒子")
    assert "太大，手臂夾不起來，先留在桌上" in receipt["say"] and objects(db)["N01"]["home_location"] is None
    # no camera picture
    receipt = act(fresh_db(), None)
    assert receipt["execution"] == "vision_unavailable" and "這次沒有登記任何東西" in receipt["say"]
    # unknown speaker
    assert act(fresh_db(), photo((60, -230, 30, RED)), actor="")["execution"] == "identity_required"
    for text in (r["say"] for r in (receipt,)):
        assert no_ascii(text)


def test_full_zone_registers_without_a_slot():
    db = fresh_db()
    for name in ("夾子", "尺"):  # registered earlier (they carry signatures), lying elsewhere
        call(db, "register", name, json.dumps(dict(graspable=True, signature=[1, 1, 1, 0, 0, 0, 9, 9])))
    receipt = act(db, photo((60, -230, 30, RED)), given_name="剪刀")
    assert "你的收納格滿了，先留在桌上" in receipt["say"]


def test_seed_items_recognised_by_name_learn_their_signature():
    db = fresh_db()
    db.execute("UPDATE objects SET location='Workbrench' WHERE object_id='P01'")
    db.commit()
    namer = Namer([("筆", "藍色")], match={0: "P01"})
    receipt = act(db, photo((-100, -200, 20, PEN), source="tm"), namer)
    assert namer.calls == 1 and "P01" in [k["object_id"] for k in namer.known]  # unsigned seeds can be recognised
    assert receipt["say"].endswith(desk_act.NOTHING_NEW) and "N01" not in objects(db)
    assert {h["object_id"]: h for h in vision_hints(db)}["P01"]["signature"]
    # identity is now local: the next look recognises the pen with no call
    namer = Namer()
    again = act(db, photo((40, -180, -60, PEN), source="tm"), namer)
    assert again["say"].endswith(desk_act.NOTHING_NEW) and namer.calls == 0


def test_desk_scan_turn_falls_back_to_the_whole_frame_scan():
    calls = []

    def run_scan(actor, emit, **kw):
        calls.append(kw["take_photo"]())
        return dict(execution="scanned", say="舊流程", spoken="")
    jpeg = dict(image=b"\xff\xd8\xff\xe0 not a png", mime="image/jpeg", source="tm", received_at=time.time())
    receipt = desk_act.desk_scan_turn(
        "U_A", lambda *a, **k: None, take_photo=lambda: (jpeg, "arm_photo", ""), lookup_known=lambda: [],
        lookup_signed=lambda: [], register=None, observe=None,
        vision=type("V", (), {"detect": staticmethod(lambda *a, **k: {})}),
        calibration=None, owner_names=NAMES, run_scan=run_scan)
    assert receipt["say"] == "舊流程" and receipt["mode"] == "whole_frame" and calls[0][0] is jpeg


def test_phrases_for_the_act():
    assert desk_scan_request("把桌上的新東西登記起來，它叫剪刀") == (True, "剪刀")
    assert desk_scan_request("看一下桌上有什麼") == (True, "")
    assert desk_scan_request("桌上有什麼") == (False, "")
    for line in ("Jarvis，看一下桌上有什麼", "看看桌上有什麼", "看一下桌子上有什麼", "桌上有什麼新東西", "幫我看一下桌面"):
        assert desk_scan_request(line) == (True, ""), line
    assert desk_scan_request("Jarvis，桌面上現在有什麼") == (False, "")  # a database question, no photo
    assert desk_act.name_answer("它叫剪刀") == "剪刀" and desk_act.name_answer("是紅色膠帶") == "紅色膠帶"
    assert desk_act.name_answer("把筆拿到桌面") == ""
    assert desk_act.accepts_offer("好，登記起來") and desk_act.accepts_offer("好") and not desk_act.accepts_offer("不用")
    assert desk_act.follow_up_kind("再試一次", "retry") == "retry"
    assert desk_act.follow_up_kind("找找看", "find") == "find"
    assert desk_act.follow_up_kind("好", "find") == "find" and desk_act.follow_up_kind("不用了", "find") == ""
    assert storage_command("把剪刀收好")["action"] == "restore"
    assert storage_command("幫我把桌子整理一下")["action"] == "tidy"
    assert validate_tool(dict(function=dict(name="desk_scan", arguments=dict(name="剪刀"))), "U_A")["item"] == "剪刀"
    found = validate_tool(dict(function=dict(name="desk_scan", arguments=dict(find="筆"))), "U_A")
    assert (found["item"], found["location"]) == ("筆", "find")


# ---- database semantics ------------------------------------------------------------------------
def test_observe_follows_the_camera_and_never_touches_the_gripper():
    db = fresh_db()
    db.execute("UPDATE objects SET location='GRIPPER' WHERE object_id='E01'")
    db.execute("UPDATE objects SET location='Workbrench' WHERE object_id='CT01'")
    db.commit()
    result = call(db, "observe", "", json.dumps(dict(seen=[
        dict(object_id="P01", location="Workbrench", xy_mm=[1, 2], signature=[1, 2, 3]),
        dict(object_id="E01", location="Workbrench")], looked=["Workbrench"], mark_missing=True, only=["CT01"])))
    rows = objects(db)
    assert rows["P01"]["location"] == "Workbrench" and rows["E01"]["location"] == "GRIPPER"
    assert rows["CT01"]["location"] == "UNKNOWN"
    assert {(c["object_id"], c["from_location"], c["to_location"]) for c in result["corrections"]} == {
        ("P01", "A1", "Workbrench"), ("CT01", "Workbrench", "UNKNOWN")}
    assert result["learned_signatures"] == ["P01"]
    hint = arm_hints(db)["P01"]
    assert hint["signature"] == [1, 2, 3] and hint["xy_mm"] == [1.0, 2.0]
    with pytest.raises(ValueError):
        call(db, "observe", "", "{}", actor="")


def tracked(events, location="A1", command="pick", target=None):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE objects(object_id TEXT PRIMARY KEY, location TEXT, home_location TEXT)")
    db.execute("INSERT INTO objects VALUES ('P01', ?, 'A1')", (location,))
    tracker = ArmTracking(db)
    request = dict(command=command, object_id="P01", source_location="A1")
    if target:
        request["target_location"] = target
    base = dict(schema_version="1.0", boot_id="b", request_id="r")
    receipt = tracker.consume(dict(base, seq=1, event="accepted", request=request))
    for seq, event in enumerate(events, 2):
        receipt = tracker.consume(dict(base, seq=seq, **event))
    return db.execute("SELECT location FROM objects").fetchone()[0], receipt


@pytest.mark.parametrize("code,expected", [
    ("ITEM_NOT_IN_AREA", "UNKNOWN"), ("OBJECT_NOT_FOUND", "UNKNOWN"), ("GRASP_MISSED", "A1"),
    ("GRASP_FAILED", "A1"), ("ITEM_LOST_IN_TRANSIT", "UNKNOWN"), ("AREA_FULL", "A1"), ("WORKTOP_FULL", "A1"),
])
def test_arm_outcomes_set_the_database_truthfully(code, expected):
    location, receipt = tracked([dict(event="task_completed", outcome="FAILED", held_object=None,
                                      error=dict(code=code, message="x"), perception=dict(level="verify"))])
    assert location == expected and receipt["execution"] == "failed"
    assert receipt["perception"] == dict(level="verify")


def test_missed_grasp_after_a_grasp_milestone_goes_back_to_the_source():
    location, _ = tracked([dict(event="pick_completed", object_id="P01"),
                           dict(event="task_completed", outcome="FAILED", held_object=None, object_location="A1",
                                error=dict(code="GRASP_FAILED"))])
    assert location == "A1"


# ---- B. the look before a tidy -------------------------------------------------------------------
def tidy(db, entry, actor="U_A"):
    events = []
    result = desk_act.tidy_look(
        actor, lambda kind, **f: events.append(dict(kind=kind, **f)), entry=entry, calibration=None,
        lookup_known=lambda: list(objects(db).values()), lookup_signed=lambda: vision_hints(db),
        observe=lambda payload: call(db, "observe", "", payload, actor))
    return result, events


def test_tidy_look_corrects_the_record_and_offers_unknown_objects():
    db = fresh_db()
    ct = dict(desk_local.TWIN_LOOKS["CT01"])
    result, events = tidy(db, photo((-100, -200, 20, PEN), (100, -150, 60, ct), (60, -300, 0, RED)))
    assert result["note"] == "你的筆不在 A1，我在桌面找到了。"
    assert result["offer"] == desk_act.UNKNOWN_OFFER_ONE and result["gemini_calls"] == 0
    rows = objects(db)
    assert rows["P01"]["location"] == "Workbrench" and rows["CT01"]["location"] == "Workbrench"
    out = call(db, "tidy", text="清理我的桌面", person="@me")
    assert [t["object_id"] for t in out["tasks"]] == ["P01"]  # only the requester's own item moves
    assert out["tasks"][0]["hints"]["xy_mm"] and out["tasks"][0]["hints"]["signature"]
    assert next(e for e in events if e["kind"] == "vision_result")["gemini_calls"] == 0


def test_tidy_look_marks_the_requesters_unseen_desk_item():
    db = fresh_db()
    db.execute("UPDATE objects SET location='Workbrench' WHERE object_id='E01'")
    db.commit()
    result, _ = tidy(db, photo((-100, -200, 20, PEN)))
    assert "你的筆不在 A1，我在桌面找到了。" in result["note"] and "我在桌上沒看到你的橡皮擦" in result["note"]
    assert objects(db)["E01"]["location"] == "UNKNOWN"
    assert tidy_look_wanted_defaults()


def tidy_look_wanted_defaults():
    return (not desk_act.tidy_look_wanted({}) and desk_act.tidy_look_wanted({"perception": "areas"})
            and not desk_act.tidy_look_wanted({"perception": "off"}))


# ---- C. failures and follow-ups ----------------------------------------------------------------
def failed(code, task=None, database_location=None):
    task = task or dict(object_id="P01", source_location="A1", target_location="Workbrench")
    return dict(execution="incomplete", tasks=[task],
                receipts=[dict(execution="failed", error=dict(code=code), database_location=database_location)])


@pytest.mark.parametrize("code,sentence,kind", [
    ("GRASP_FAILED", "我沒有夾到筆，它還在 A1，要我再試一次嗎？", "retry"),
    ("GRASP_MISSED", "我沒有夾到筆，它還在 A1，要我再試一次嗎？", "retry"),
    ("OBJECT_NOT_FOUND", "A1 是空的，我找不到你的筆，要我找找看嗎？", "find"),
    ("ITEM_NOT_IN_AREA", "A1 是空的，我找不到你的筆，要我找找看嗎？", "find"),
    ("ITEM_LOST_IN_TRANSIT", "筆在搬運途中掉了，我不確定它現在在哪裡，要我找找看嗎？", "find"),
    ("WORKTOP_FULL", "桌面已經放不下了，筆還在 A1，我沒有動它。", None),
    ("GRASP_REFUSED", "筆太大或擺的方向夾不起來，我沒有動它。", None),
])
def test_each_arm_outcome_has_one_plain_sentence(code, sentence, kind):
    args = dict(action="pick", item="筆", location="", person="@me")
    said, offer = desk_act.failure_reply(args, failed(code), {"P01": "筆"}, {"P01": "U_A"}, "U_A", NAMES)
    assert said == sentence and no_ascii(said)
    assert (offer or {}).get("kind") == kind
    if kind == "retry":
        assert offer["args"] == args
    receipt = dict(failed(code), failure_say=said, spoken="好的，我現在去拿筆。")
    assert template_reply(args, receipt) == "好的，我現在去拿筆。" + said


def test_someone_elses_item_and_success_are_never_misreported():
    task = dict(object_id="CT01", source_location="B1", target_location="Workbrench")
    said, _ = desk_act.failure_reply({}, failed("OBJECT_NOT_FOUND", task), {"CT01": "立可帶"}, {"CT01": "U_B"},
                                     "U_A", NAMES)
    assert said == "B1 是空的，我找不到員工B的立可帶，要我找找看嗎？"
    ok = dict(execution="completed", receipts=[dict(execution="completed")])
    assert desk_act.failure_reply({}, ok, {}, {}, "U_A", NAMES) == (None, None)
    # main's rule: verified empty -> today's wording, non-empty -> camera-confirmed; neither adds a sentence
    report = dict(level="verify", looks=1, verified=[], skipped=["after_place"])
    unconfirmed = dict(execution="completed", receipts=[dict(execution="completed", perception=report)])
    assert desk_act.unverified_note(unconfirmed) == "" and not desk_act.camera_confirmed(unconfirmed)
    confirmed = dict(execution="completed", receipts=[dict(execution="completed", perception=dict(
        level="verify", verified=["source_present", "grasp", "placed"], skipped=[]))])
    assert desk_act.unverified_note(confirmed) == "" and desk_act.camera_confirmed(confirmed)
    lost = dict(execution="completed", receipts=[dict(execution="completed", perception=dict(
        level="verify", verified=["carry_sensor_lost"]))])
    assert "鬆脫" in desk_act.unverified_note(lost)
    assert desk_act.unverified_note(ok) == ""
    store = dict(execution="incomplete", store_request={}, receipts=[dict(execution="failed", command="store")],
                 store_result=dict(skipped_objects=[dict(object_id="P01", reason="GRASP_FAILED")]))
    said, offer = desk_act.failure_reply(dict(action="tidy"), store, {"P01": "筆"}, {"P01": "U_A"}, "U_A", NAMES)
    assert said == "我沒有夾到筆，它還在桌面，要我再試一次嗎？" and offer["args"]["action"] == "restore"


def test_find_locates_by_signature_in_any_area_or_on_the_desk():
    db = fresh_db()
    signature = desk_local.twin_seed_signature("P01")
    look = dict(areas={"A1": dict(occupied=False, detections=[]),
                       "B3": dict(occupied=True, detections=[dict(center_mm=[200, 300], yaw_deg=10, length_mm=140,
                                                                  width_mm=12, signature=signature)])})
    receipt = desk_act.run_find("U_A", lambda *a, **k: None, oid="P01", name="筆", owner_word="你的",
                                signature=signature, look_all=lambda: look, desk_photo=None, calibration=None,
                                observe=lambda payload: call(db, "observe", "", payload))
    assert receipt["say"] == "好，我找找看筆。我在 B3 找到你的筆了，資料庫已經更新。" and receipt["gemini_calls"] == 0
    assert objects(db)["P01"]["location"] == "B3"
    # an arm without `look`: only the desk can be checked, and that is what is said
    receipt = desk_act.run_find("U_A", lambda *a, **k: None, oid="P01", name="筆", owner_word="你的",
                                signature=signature, look_all=lambda: None,
                                desk_photo=lambda: (photo((0, -200, 45, PEN)), "arm_photo", ""), calibration=None,
                                observe=lambda payload: call(db, "observe", "", payload))
    assert receipt["found"] == "Workbrench" and objects(db)["P01"]["location"] == "Workbrench"
    receipt = desk_act.run_find("U_A", lambda *a, **k: None, oid="P01", name="筆", owner_word="你的",
                                signature=signature, look_all=lambda: None,
                                desk_photo=lambda: (photo((0, -200, 0, RED)), "arm_photo", ""), calibration=None,
                                observe=lambda payload: None)
    assert receipt["say"].endswith(desk_act.FIND_NOTHING_DESK.format(thing="你的筆"))
    receipt = desk_act.run_find("U_A", lambda *a, **k: None, oid="P01", name="筆", owner_word="你的",
                                signature=None, look_all=None, desk_photo=None, calibration=None, observe=None)
    assert receipt["execution"] == "find_unavailable"


# ---- D. cost --------------------------------------------------------------------------------------
def test_gemini_calls_per_act():
    db = fresh_db()
    assert act(db, photo((60, -230, 30, RED)), given_name="剪刀")["gemini_calls"] == 0     # registration, named
    assert act(db, photo((60, -230, 30, RED), (-120, -150, 0, YELLOW)),
               Namer([("膠帶", "黃色")]))["gemini_calls"] == 1                                # registration, unnamed
    result, _ = tidy(db, photo((60, -230, 30, RED), (-100, -200, 20, PEN)))
    assert result["gemini_calls"] == 0                                                       # tidy
    counter = desk_act.Counter()
    counter.wrap(lambda: None)()
    assert counter.calls == 1


def test_fixed_sentences_for_the_voice_cache_are_plain_chinese():
    sentences = desk_act.register_sentences() + desk_act.failure_sentences()
    assert len(sentences) > 20 and all(no_ascii(s) for s in sentences)


def test_twin_photos_know_the_seed_items_without_a_call():
    db = fresh_db()
    tape = dict(desk_local.TWIN_LOOKS["CT01"])
    entry = photo((-100, -200, 20, PEN), (100, -150, 60, tape), (60, -300, 0, RED))
    namer = Namer()
    receipt = act(db, entry, namer, given_name="剪刀")
    assert namer.calls == 0 and receipt["say"].endswith("我看到一樣新東西：剪刀，已經登記成你的，收在 A2。")


def test_tiles_the_model_skips_are_left_for_later_not_blocking():
    db = fresh_db()
    namer = Namer([("剪刀", "紅色")])  # names the first tile only, like the real model with a fragment
    receipt = act(db, photo((-120, -230, 30, RED), (120, -200, 0, YELLOW)), namer)
    assert namer.calls == 1 and "N01" in objects(db) and "N02" not in objects(db)
    assert receipt["say"].endswith("我看到一樣新東西：紅色剪刀，已經登記成你的，收在 A2。桌上還有一樣東西，這次先不登記。")


# ---- the real arm's contract (arm-oneshot) ------------------------------------------------------
def test_level_is_read_from_the_arm_heartbeat():
    assert desk_act.perception_level({"tm5": {"perception": {"level": "areas", "ready": True}}}) == "areas"
    assert desk_act.perception_level({"tm5.perception.level": "verify"}) == "verify"
    assert desk_act.perception_level({"state": "IDLE"}) == "off"
    assert desk_act.tidy_look_wanted({"tm5": {"perception": {"level": "verify"}}}) or \
        __import__("os").getenv("PROJECT_A_TIDY_LOOK") in ("off", "0", "false")


def test_full_target_after_the_pick_is_said_as_put_back():
    error = dict(code="WORKTOP_FULL", reason="AREA_FULL", area="A2", returned_to="Workbrench", arm_safe=True)
    assert desk_act.failure_sentence("WORKTOP_FULL", "剪刀", "你的", "Workbrench", "A2", error=error) == (
        "A2已經放不下了，我把剪刀放回桌面了。", "")
    error = dict(code="WORKTOP_FULL", area="A2", holding=True)
    assert "還在夾爪上" in desk_act.failure_sentence("WORKTOP_FULL", "剪刀", "你的", "Workbrench", "A2", error=error)[0]


def test_a_store_stops_at_the_item_the_arm_names():
    receipt = dict(execution="incomplete", store_request={}, tasks=[
        dict(object_id="E01", source_location="Workbrench", target_location="A4"),
        dict(object_id="P01", source_location="Workbrench", target_location="A1")],
        receipts=[dict(execution="failed", command="store",
                       error=dict(code="GRASP_FAILED", reason="GRASP_MISSED", object_id="P01", arm_safe=True))])
    said, offer = desk_act.failure_reply(dict(action="tidy"), receipt, {"P01": "筆", "E01": "橡皮擦"},
                                         {"P01": "U_A", "E01": "U_A"}, "U_A", NAMES)
    assert said == "我沒有夾到筆，它還在桌面，要我再試一次嗎？"
    assert offer["object_id"] == "P01" and offer["args"]["action"] == "restore"


def test_arm_safe_failures_follow_the_arms_object_location():
    location, _ = tracked([dict(event="pick_completed", object_id="P01"),
                           dict(event="task_completed", outcome="FAILED", held_object=None, object_location="A1",
                                error=dict(code="WORKTOP_FULL", reason="AREA_FULL", returned_to="A1",
                                           object_id="P01", arm_safe=True))])
    assert location == "A1"   # put back at its source, not UNKNOWN
    location, _ = tracked([dict(event="task_completed", outcome="FAILED", held_object=None,
                                object_location="UNKNOWN", error=dict(code="ITEM_LOST_IN_TRANSIT",
                                                                      reason="DROPPED_IN_TRANSIT", arm_safe=True))])
    assert location == "UNKNOWN"


def test_find_uses_the_arms_own_match_and_hints_carry_the_version():
    look = dict(areas={"B3": dict(occupied=True, detections=[dict(center_mm=[1, 2], signature=[9] * 8,
                                                                  object_id="P01", match_distance=3.0)])})
    area, det, dist = desk_act.locate(look, [200, 0, 0, 1, 1, 1, 10, 10], "P01")
    assert (area, dist) == ("B3", 3.0)
    db = fresh_db()
    call(db, "observe", "", json.dumps(dict(seen=[dict(object_id="P01", location="A1", signature=list(range(8)),
                                                       length_mm=140, width_mm=12)], looked=[])))
    hint = arm_hints(db)["P01"]
    assert hint["signature_version"] == "rgb8" and hint["size_mm"] == [140.0, 12.0]


def test_full_target_sentence_follows_the_arm_state():
    task = dict(object_id="N01", source_location="Workbrench", target_location="A2")
    labels, owners = {"N01": "剪刀"}, {"N01": "U_A"}

    def said(**receipt_fields):
        receipt = dict(execution="incomplete", tasks=[task],
                       receipts=[dict(execution="failed", command="place", **receipt_fields)])
        return desk_act.failure_reply({}, receipt, labels, owners, "U_A", NAMES)[0]
    assert said(error=dict(code="WORKTOP_FULL", returned_to="Workbrench"), database_location="GRIPPER") == \
        "A2已經放不下了，我把剪刀放回桌面了。"
    assert "還在夾爪上" in said(error=dict(code="WORKTOP_FULL"), held_object="N01")
    assert said(error=dict(code="WORKTOP_FULL")) == "A2已經放不下了，剪刀還在桌面，我沒有動它。"
