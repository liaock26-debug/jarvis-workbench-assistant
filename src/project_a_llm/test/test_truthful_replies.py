"""The unreasonable answers of the 2026-12-20 rehearsal, replayed: what is said must match what was done."""
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from project_a_llm import desk_act, desk_scan
from project_a_llm.chat_actions import clean_miss, only_clean_misses
from project_a_llm.chat_core import (
    Rejected, claims_action, misplaced, polish, run_turn, settled_reply, validate_tool,
)
from project_a_llm.chat_node import ChatNode
from project_a_llm.inventory import execute, initialize, remove_command, seed_objects
from project_a_llm.workbench_layout import DEMO_USERS, chosen_side

PLACES = {"筆": "A1", "橡皮擦": "UNKNOWN", "隨身碟": "Workbrench", "立可帶": "B1", "筆芯盒": "B2"}


def quiet(*args, **kwargs):
    return None


def call(name="workbench_action", **arguments):
    return {"function": {"name": name, "arguments": arguments}}


def calls(*items):
    return dict(role="assistant", content="", tool_calls=list(items))


class Model:
    """Scripted cloud model (the parser may act first)."""

    fast_path = quick_reply = True

    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    def stream(self, messages, think, emit, deadline, *, allow_tools=True):
        self.seen.append([dict(m) for m in messages])
        reply = self.replies.pop(0)
        reply = reply if isinstance(reply, dict) else dict(role="assistant", content=reply)
        if reply.get("content"):
            emit("delta", field="content", text=reply["content"])
        return reply

    def ends_voice_conversation(self, phrase):
        return False


def carried(oid, name, source, target):
    return dict(execution="completed", spoken=f"好的，我現在去拿{name}。", labels={oid: name},
                tasks=[dict(object_id=oid, source_location=source, target_location=target)],
                receipts=[dict(execution="completed", object_id=oid)])


def missed(oid, name, source, reason="ITEM_NOT_IN_AREA", safe=True):
    task = dict(object_id=oid, source_location=source, target_location="Place_L")
    receipt = dict(execution="incomplete", spoken=f"好的，我現在去拿{name}。", labels={oid: name}, tasks=[task],
                   receipts=[dict(execution="failed", error=dict(
                       code="OBJECT_NOT_FOUND", reason=reason, arm_safe=safe, object_id=oid))])
    receipt["failure_say"], _ = desk_act.failure_reply(
        dict(action="place", item=name), receipt, {oid: name}, {oid: "U_A"}, "U_A", {}, can_find=lambda o: False)
    return receipt


# ---- what is said about places --------------------------------------------------------------------
@pytest.mark.parametrize("text,wrong", [
    ("目前隨身碟已經成功移到了左交付區，而筆還在 A1。", {"隨身碟": "Workbrench"}),  # 15:42:23
    ("已將隨身碟收至 A2，筆收至 A3。", {"隨身碟": "Workbrench", "筆": "A1"}),  # 15:30:34
    ("筆在 A1，隨身碟在桌面。", {}),
    ("筆芯盒在 B2。", {}),  # 「筆」 inside 「筆芯盒」 is another item
    ("要把隨身碟移到左交付區嗎？", {}),
    ("隨身碟還沒有移到左交付區。", {}),
    ("隨身碟的預設位置是 A2。", {}),
    ("我會把隨身碟放到左交付區。", {}),
    ("筆在 A 區。", {}),
    ("筆已經在交付區。", {"筆": "A1"}),
    ("橡皮擦在 A4 格子裡靠得太近。", {}),  # recorded as unknown: it may be there
    ("橡皮擦已經放回 A4 了。", {"橡皮擦": "UNKNOWN"}),
])
def test_misplaced_items_are_found_in_a_reply(text, wrong):
    assert misplaced(text, lambda: dict(PLACES)) == wrong


ROWS = [dict(object_id="N01", name="隨身碟", location="Workbrench"), dict(object_id="P01", name="筆", location="A1")]


def test_a_false_place_is_corrected_once_by_the_model_then_by_the_database():
    false, right = "隨身碟已經移到左交付區了。", "更正一下，隨身碟還在桌面，沒有送到交付區。"
    model, events = Model(false, right), []
    turn = run_turn(model, [], "嬸麼情況", "U_A", False, None, lambda k, **f: events.append(k), item_rows=lambda: ROWS)
    assert turn[-1]["content"] == right and len(turn) == 2 and "wrong_place_claim" in events
    assert "隨身碟現在在桌面" in model.seen[1][-1]["content"]
    turn = run_turn(Model(false, false), [], "嬸麼情況", "U_A", False, None, quiet, item_rows=lambda: ROWS)
    assert turn[-1]["content"] == "更正一下，隨身碟現在在桌面。"
    # what was right in the second answer stays
    model = Model(false, "筆還在 A1。" + false)
    turn = run_turn(model, [], "嬸麼情況", "U_A", False, None, quiet, item_rows=lambda: ROWS)
    assert turn[-1]["content"] == "更正一下，隨身碟現在在桌面。筆還在 A1。"


def test_a_place_the_arm_just_confirmed_counts_before_the_database_caught_up():
    model = Model(calls(call(action="place", item="筆", location="Place_L")), "筆已經送到左交付區了。")
    turn = run_turn(model, [], "那個送過去", "U_A", False, lambda args, actor: carried("P01", "筆", "A1", "Place_L"),
                    quiet, item_rows=lambda: ROWS)
    assert turn[-1]["content"] == "筆已經送到左交付區了。"


def test_codes_are_not_read_out():
    assert polish("系統判定它「不在工作區內」（NOT_ON_WORKTOP），位置不明（UNKNOWN）。") == "系統判定它「不在工作區內」，位置不明。"
    assert polish("這支 USB 隨身碟（Transcend）在 A2。") == "這支 USB 隨身碟（Transcend）在 A2。"


def test_promises_and_questions_are_told_apart():
    assert claims_action("好的，我了解了。既然您已經拿走，我會將麥克筆從桌面相關的紀錄中移除。")  # 15:35:00
    assert not claims_action("請問要我現在幫您把這兩樣東西移到交付區嗎？")  # 15:40:53
    assert claims_action("好的，我馬上幫你拿。") and not claims_action("你的筆現在在 A1。")


# ---- register, then put away ----------------------------------------------------------------------
def scan_receipt():
    return dict(execution="scanned", spoken="好的，我看一下桌面。", seen=[dict(kind="new")], registered=[dict(object_id="N01")],
                say="好的，我看一下桌面。我看到桌上有一樣東西，是新的：白色隨身碟。")


@pytest.mark.parametrize("text,stored", [
    ("桌面上有心東西，幫我註冊好之後收回去", True),  # 15:29:59
    ("幫我註冊桌上的新東西，先不要收回去", False),
    ("桌上那個新東西幫我登記", False),
])
def test_register_and_store_does_both_halves(text, stored):
    said, done = [], []

    def tool(args, actor):
        done.append((args["action"], args["person"]))
        if args["action"] == "desk_scan":
            return scan_receipt()
        return dict(execution="completed", spoken="好的，我來整理桌面。", labels=dict(N01="隨身碟"), tasks=[
            dict(object_id="N01", source_location="Workbrench", target_location="A2")],
            store_request=dict(object_ids=["N01"]), store_result=dict(
                stored_objects=[dict(object_id="N01", target_location="A2")], skipped_objects=[]))
    turn = run_turn(Model(calls(call("desk_scan"))), [], text, "U_A", False, tool,
                    lambda kind, **f: said.append(f["text"]) if kind == "delta" else None)
    assert done == [("desk_scan", "")] + ([("tidy", "@me")] if stored else [])
    assert turn[-1]["content"] == scan_receipt()["say"] + (
        "好的，我來整理桌面。桌面整理好了，隨身碟放回 A2。" if stored else "")


def test_why_question_gets_an_answer_not_another_scan_report():
    """15:32:59 「為什麼麥克筆還在桌面」."""
    model = Model(calls(call("desk_scan")), "手臂剛才沒有認出它，所以沒有收。")
    turn = run_turn(model, [], "為什麼麥克筆還在桌面", "U_A", False, lambda args, actor: scan_receipt(), quiet)
    assert turn[-1]["content"] == "手臂剛才沒有認出它，所以沒有收。"


# ---- several items to the hand-over areas ---------------------------------------------------------
def test_one_missing_item_does_not_stop_the_others_and_nothing_goes_over_the_desk():
    """15:39:20: pick + place for three items; the eraser was not found and nothing else was tried."""
    done = []

    def tool(args, actor):
        done.append((args["action"], args["item"], args["location"]))
        return {"橡皮擦": missed("E01", "橡皮擦", "A4"), "隨身碟": carried("N01", "隨身碟", "A2", "Place_L"),
                "筆": carried("P01", "筆", "A1", "Place_R")}[args["item"]]
    plan = [c for name, side in (("橡皮擦", "Place_L"), ("隨身碟", "Place_L"), ("筆", "Place_R"))
            for c in (call(action="pick", item=name, location="", person="@me"),
                      call(action="place", item=name, location=side, person="@me"))]
    model = Model(calls(*plan))
    turn = run_turn(model, [], "左右你隨機分配", "U_A", False, tool, quiet)
    assert done == [("place", "橡皮擦", "Place_L"), ("place", "隨身碟", "Place_L"), ("place", "筆", "Place_R")]
    assert turn[-1]["content"].endswith(
        "隨身碟已經拿到左交付區了。筆已經拿到右交付區了。我在 A4 沒有認出你的橡皮擦。請把它擺到格子中間，要我再試一次嗎？")


def test_items_sent_one_by_one_continue_after_a_miss_and_the_model_does_not_word_the_miss():
    replies = {"橡皮擦": missed("E01", "橡皮擦", "A4"), "筆": carried("P01", "筆", "A1", "Place_R")}
    model = Model(calls(call(action="place", item="橡皮擦", location="Place_L")),
                  calls(call(action="place", item="筆", location="Place_R")), "都送到了！")
    said = []
    turn = run_turn(model, [], "都送過去", "U_A", False, lambda args, actor: replies[args["item"]],
                    lambda kind, **f: said.append(f["text"]) if kind == "delta" else None)
    assert "都送到了" not in "".join(said) + turn[-1]["content"]
    assert "筆已經拿到右交付區了。" in turn[-1]["content"] and turn[-1]["content"].endswith("要我再試一次嗎？")


@pytest.mark.parametrize("receipt", [
    missed("E01", "橡皮擦", "A4", safe=False),
    dict(execution="incomplete", tasks=[], receipts=[dict(execution="failed", error=dict(code="GRASP_FAILED", arm_safe=True))]),
    dict(execution="incomplete", tasks=[], receipts=[dict(execution="uncertain", error="逾時")]),
    dict(execution="incomplete", tasks=[], receipts=[dict(
        execution="failed", held_object="E01", error=dict(code="OBJECT_NOT_FOUND", arm_safe=True))]),
])
def test_only_a_clean_miss_lets_the_arm_go_on(receipt):
    assert not only_clean_misses(receipt)
    done = []

    def tool(args, actor):
        done.append(args["item"])
        return receipt
    run_turn(Model(calls(call(action="place", item="橡皮擦", location="Place_L"),
                         call(action="place", item="筆", location="Place_R")), "沒有完成。"),
             [], "都送過去", "U_A", False, tool, quiet)
    assert done == ["橡皮擦"]


def test_a_refused_direction_does_not_block_or_confuse_the_rest():
    """15:41:27: the refusal of one place blocked the pen and produced a technical sentence."""
    def tool(args, actor):
        if args["item"] == "隨身碟":
            raise Rejected("請明確指定左交付區（Place_L）或右交付區（Place_R）。")
        return carried("P01", "筆", "A1", "Place_R")
    model = Model(calls(call(action="place", item="隨身碟", location="Place_L"),
                        call(action="place", item="筆", location="Place_R")), "筆送到右交付區了，隨身碟要放左邊還是右邊？")
    turn = run_turn(model, [], "幫我筆和隨身碟就好", "U_A", False, tool, quiet, item_rows=lambda: ROWS)
    assert turn[-1]["content"] == "筆送到右交付區了，隨身碟要放左邊還是右邊？"


@pytest.mark.parametrize("together", [True, False])
def test_an_item_on_the_desk_goes_through_its_slot_to_the_hand_over_area(together):
    done = []

    def tool(args, actor):
        done.append((args["action"], args["item"], args["location"]))
        if len(done) == 1:
            raise Rejected("筆 目前已在工作區（回收區），不支援從工作區夾取至其他位置。")
        return carried("P01", "筆", "Workbrench", "A1") if args["action"] == "restore" else carried(
            "P01", "筆", "A1", "Place_L")
    back, go = call(action="restore", item="筆"), call(action="place", item="筆", location="Place_L")
    model = Model(*([calls(back, go)] if together else [calls(back), calls(go)]), "筆已經送到左交付區了。")
    turn = run_turn(model, [], "把筆送到左交付區", "U_A", False, tool, quiet)
    assert done == [("place", "筆", "Place_L"), ("restore", "筆", ""), ("place", "筆", "Place_L")]
    assert turn[-1]["content"] == "筆已經送到左交付區了。"


def test_an_unconfirmed_move_is_reported_in_plain_words():
    moves = {json.dumps(dict(action="place", item="筆", location="Place_R")): carried("P01", "筆", "A1", "Place_R"),
             json.dumps(dict(action="place", item="隨身碟", location="Place_L")): dict(error="動作結果未確認，禁止本輪自動重送")}
    text, already = settled_reply(moves)
    assert text == "好的，我現在去拿筆。筆已經拿到右交付區了。隨身碟沒有搬完：有一個動作沒有收到完成的回報。"
    assert already == "好的，我現在去拿筆。"


def test_one_command_with_several_items_says_what_became_of_each():
    receipt = dict(execution="incomplete", tasks=[
        dict(object_id=o, source_location=s, target_location="Place_L") for o, s in (("E01", "A4"), ("P01", "A1"))],
        receipts=[dict(execution="failed", error=dict(code="OBJECT_NOT_FOUND", reason="AREA_UNCLEAR", object_id="E01")),
                  dict(execution="completed")])
    said, offer = desk_act.failure_reply(dict(action="place", item="橡皮擦和筆", location="Place_L"), receipt,
                                         dict(E01="橡皮擦", P01="筆"), {}, "U_A", {})
    assert said == ("筆已經拿到左交付區了。A4 那裡看得到東西，但是和旁邊連在一起分不清楚，我沒有去夾橡皮擦。"
                    "請把它擺到格子中間，要我再試一次嗎？")
    assert offer["kind"] == "retry" and offer["args"]["item"] == "橡皮擦"
    assert clean_miss(dict(error=dict(code="OBJECT_NOT_FOUND", arm_safe=True)))


# ---- the node: direction, offers, records ---------------------------------------------------------
@pytest.fixture
def db(tmp_path):
    base = sqlite3.connect(":memory:")
    base.row_factory = sqlite3.Row
    initialize(base)
    base.executemany("INSERT INTO users VALUES (?,?,?)", DEMO_USERS)
    seed_objects(base)
    base.commit()
    return base


def command(db, action, item="", person="", text="", actor="U_A"):
    with db:
        return execute(db, dict(action=action, item=item, location="", person=person), text, actor)


def register(db, name="隨身碟", actor="U_A"):
    return command(db, "register", name, text="{}", actor=actor)


def rows_of(db):
    return {r["object_id"]: dict(r) for r in db.execute("SELECT * FROM objects")}


@pytest.fixture
def node(db):
    fake = SimpleNamespace(delivery_choice={}, arm_offers={})
    fake.inventory_call = lambda action, item, text, actor: command(db, action, item, text=text, actor=actor)
    fake.call_inventory = lambda req: command(db, req.action, req.item, req.person, actor=req.user_id)
    fake.inventory_lookup = lambda item, person, actor: [
        r for r in rows_of(db).values() if not item or r["name"] == item]
    for name in ("direction_settled", "note_direction", "direction_brief", "edit_record"):
        setattr(fake, name, getattr(ChatNode, name).__get__(fake))
    return fake


def test_direction_is_asked_once_and_then_remembered(node):
    asked = "請問您希望將物品移到左交付區還是右交付區呢？"
    assert chosen_side("左右你隨機分配") == "any" and chosen_side("對") == ""
    node.note_direction("U_A", "左右你隨機分配", asked)  # 15:39:20
    assert node.direction_settled("Place_L", "對", "U_A") and node.direction_settled("Place_R", "幫我筆和隨身碟就好", "U_A")
    assert "不要再問左右" in node.direction_brief("U_A") and node.direction_brief("U_B") == ""
    node.note_direction("U_A", "右邊", asked)
    assert node.direction_settled("Place_R", "那筆呢", "U_A") and not node.direction_settled("Place_L", "那筆呢", "U_A")
    assert not node.direction_settled("Place_R", "放到左交付區", "U_A")
    assert not node.direction_settled("Workbrench", "對", "U_A")
    node.note_direction("U_A", "把筆送到交付區", "")  # a new request: ask again
    assert not node.direction_settled("Place_R", "把筆送到交付區", "U_A")
    node.note_direction("U_A", "隨便", "今天想聽什麼？")  # not about a hand-over area
    assert node.delivery_choice == {}
    node.delivery_choice["U_A"] = dict(side="any", at=time.time() - 301)
    assert not node.direction_settled("Place_R", "對", "U_A")


def test_a_bare_yes_only_answers_the_offer_just_made():
    """15:41:02: 「對」 to 「要繼續移隨身碟和筆嗎」 was taken for the older 「要我找找看嗎」."""
    assert desk_act.follow_up_kind("對", "find") == "find"
    assert desk_act.follow_up_kind("對", "find", just_asked=False) == ""
    assert desk_act.follow_up_kind("再試一次", "retry", just_asked=False) == "retry"


def test_an_item_of_unknown_place_is_looked_for_at_once(db):
    """The command goes first: no question back because the record does not know the place."""
    command(db, "remove", "橡皮擦", text='{"taken": true}')
    with db:
        plan = execute(db, dict(action="place", item="橡皮擦", location="Place_L", person="@me"),
                       "把我的橡皮擦放到左交付區", "U_A")
    assert plan["tasks"][0]["sources"] == ["A4", "Workbrench"] and plan["tasks"][0]["recorded_location"] == "UNKNOWN"
    assert rows_of(db)["E01"]["location"] == "UNKNOWN"  # planning claims nothing


def test_removing_a_record_is_real_and_owner_only(db, node):
    """15:35:00 「算了，直接把它移除，我拿走了」."""
    assert register(db)["object_id"] == "N01" and register(db, "麥克筆")["home_location"] == "A3"
    item = dict(action="remove", item="麥克筆")
    with pytest.raises(Rejected):
        node.edit_record(item, "U_A", "麥克筆在哪裡")
    with pytest.raises(ValueError, match="別人"):
        node.edit_record(item, "U_B", "把麥克筆刪掉")
    done = node.edit_record(item, "U_A", "算了，直接把它移除，我拿走了")
    assert done["say"] == "好，麥克筆的紀錄我刪掉了，A3 空出來了。" and "N02" not in rows_of(db)
    again = register(db, "剪刀")
    assert (again["object_id"], again["home_location"]) == ("N03", "A3")  # the slot is free, the number is not reused
    done = node.edit_record(dict(action="remove", item="筆"), "U_A", "把筆移除")  # one of the demo's own items
    assert rows_of(db)["P01"]["location"] == "UNKNOWN" and done["say"].endswith("A1 還是留給它。")
    done = node.edit_record(dict(action="remove", item="筆"), "U_A", "把筆的紀錄刪掉")  # the record itself is named
    assert "P01" not in rows_of(db) and done["say"] == "好，筆的紀錄我刪掉了，A1 空出來了。"
    # 「拿走了」 alone keeps the record
    node.edit_record(dict(action="remove", item="隨身碟"), "U_A", "隨身碟我拿走了")
    assert rows_of(db)["N01"]["location"] == "UNKNOWN"
    with db:
        db.execute("UPDATE objects SET location='A2' WHERE object_id='N01'")
    # A record of the item in a slot does not stop the owner; Jarvis only reminds them of the item itself.
    done = node.edit_record(dict(action="remove", item="隨身碟"), "U_A", "把隨身碟的紀錄刪掉")
    assert done["removed"] and done["say"].endswith("東西如果還在 A2，記得把它拿走。") and "N01" not in rows_of(db)
    assert register(db, "尺")["object_id"] == "N04"
    assert node.edit_record(dict(action="remove", item="尺"), "U_A", "好", "要我刪掉尺的紀錄嗎？你拿走了對吧？")["removed"]


@pytest.mark.parametrize("text,item", [
    ("把麥克筆的紀錄刪掉", "麥克筆"), ("麥克筆我拿走了", "麥克筆"), ("幫我刪除麥克筆", "麥克筆"),
    ("把麥克筆移除", "麥克筆"), ("不要刪除麥克筆", None), ("麥克筆被誰拿走了嗎", None), ("把筆拿走", None)])
def test_remove_command(text, item):
    found = remove_command(text)
    assert (found or {}).get("item") == item


def test_an_item_registered_to_the_wrong_person_moves_to_the_owners_zone(db, node):
    """15:36:12 「那是B的，幫它收好」."""
    register(db, "方塊")
    done = node.edit_record(dict(action="set_owner", item="方塊", person="員工B"), "U_A", "那是B的，幫它收好")
    row = rows_of(db)["N01"]
    assert (row["owner"], row["home_location"], row["location"]) == ("U_B", "B3", "Workbrench")
    assert done["owner_name"] == "員工B"
    with pytest.raises(ValueError, match="別人"):
        node.edit_record(dict(action="set_owner", item="方塊", person="B"), "U_A", "那是B的")
    assert node.edit_record(dict(action="set_owner", item="筆", person="B"), "U_A", "筆是B的")["owner_name"] == "員工B"
    plan = command(db, "restore", "方塊", text="我 restore 方塊", actor="U_A")
    assert plan["tasks"][0]["target_location"] == "B3"


def test_new_tools_are_validated():
    assert validate_tool(call(action="remove", item="麥克筆"), "U_A")["item"] == "麥克筆"
    with pytest.raises(ValueError):
        validate_tool(call(action="set_owner", item="方塊"), "U_A")
    with pytest.raises(ValueError):
        validate_tool(call(action="remove", item=""), "U_A")


def test_a_sentence_about_the_talk_is_not_an_item_name():
    """15:33:38: the parser asked the database for 「意思是我剛剛有請你把它」."""
    asked = []

    def tool(args, actor):
        asked.append(args["item"])
        return carried("P01", "麥克筆", "Workbrench", "A3")
    run_turn(Model(calls(call(action="restore", item="麥克筆")), "好了。"), [], "我的意思是我剛剛有請你把它收回去", "U_A", False,
             tool, quiet)
    assert asked == ["麥克筆"]


# ---- the same kind of thing is not the same thing -------------------------------------------------
LOOKS = {"E01": dict(length_mm=[63.0, 65.0], width_mm=[26.0, 28.0], rgb=[86.0, 114.0, 143.0])}
BLOCK = dict(center_mm=[680.6, 163.3], length_mm=31.7, width_mm=30.1, confidence=0.97,
             signature=[33.5, 55.9, 78.8, 14.2, 13.1, 10.2, 31.7, 30.1])  # the arm's own numbers, 15:35:29


def test_a_blue_block_is_not_the_eraser(tmp_path, monkeypatch):
    monkeypatch.setenv("PROJECT_A_ITEM_LOOKS", str(tmp_path / "looks.json"))
    (tmp_path / "looks.json").write_text(json.dumps(dict(items=LOOKS)))
    asked, registered = [], []

    class Vision:
        @staticmethod
        def detect(image, mime, known=()):
            asked.append([k["object_id"] for k in known])
            match = "E01" if "E01" in asked[-1] else None
            return dict(objects=[dict(name="橡皮擦" if match else "積木", color="藍色", match=match, confidence=0.9)])

        @staticmethod
        def grasp_plan(obj, calibration):
            return dict(xy_mm=[683.0, 161.0], graspable=None)

    def scan(measured, location="A4"):
        asked.clear(), registered.clear()
        known = [dict(object_id="E01", name="橡皮擦", owner="U_A", location=location)]
        return desk_scan.run_scan(
            "U_A", quiet, take_photo=lambda: (dict(image=b"x", mime="image/png", measured=measured), "arm_look", ""),
            lookup_known=lambda: known, lookup_registered=lambda: [], vision=Vision, calibration=object(), owner_names={},
            register=lambda name, payload: registered.append(name) or dict(
                registered=True, object_id="N01", name=name, home_location="A2"))
    assert "是新的：藍色積木" in scan([BLOCK])["say"] and registered == ["積木"] and asked == [["E01"], []]
    real = dict(BLOCK, length_mm=62.0, width_mm=27.0, signature=[88, 116, 140, 1, 1, 1, 62, 27])
    assert "你的橡皮擦" in scan([real])["say"] and registered == []
    # no outline, a merged outline, or an item the record already puts on the desk: Gemini's answer stays
    for measured, where in (([], "A4"), ([dict(BLOCK, confidence=0.4)], "A4"), ([BLOCK], "Workbrench")):
        assert "你的橡皮擦" in scan(measured, where)["say"] and registered == []
