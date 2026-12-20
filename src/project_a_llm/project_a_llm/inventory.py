"""Local workbench inventory commands."""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from urllib.request import Request, urlopen

from project_a_arm_node.protocol import STORAGE_SLOTS, VALID_LOCATIONS, migrate_inventory_positions
from project_a_arm_node.workbench_db import (
    STORAGE_ZONE_COLUMN, create_tables, create_vision_table, ensure_locations, seed_objects, seed_workbench,
)
from project_a_llm.workbench_layout import (
    DELIVERY_GROUP, DELIVERY_LOCATIONS, DEMO_OBJECTS, DEMO_USERS, LOCATION_PATTERN,
    MODEL_WORKBENCH_CONTEXT, QUERY_LOCATION_IDS, RETIRED_USER_ID, STORAGE_PATTERN, STORAGE_ZONES,
    TEMPORARY_LOCATIONS, WORKTOP,
    delivery_mentions, lookup_scope, require_delivery_direction,
)

ACTIONS = ["move", "objects", "users", "status", "clarify", "set_home", "restore", "tidy", "place"]
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "action": {"type": "string", "enum": ACTIONS},
        "item": {"type": "string"},
        "location": {"type": "string", "enum": list(QUERY_LOCATION_IDS)},
        "person": {"type": "string"},
    },
    "required": ["action", "item", "location", "person"],
}


@lru_cache(maxsize=512)
def traditional(text):
    """Convert Chinese script before parsing and validating inventory commands."""
    if not text or text.isascii():
        return text
    result = subprocess.run(
        ["uconv", "-f", "UTF-8", "-t", "UTF-8", "-x", "Simplified-Traditional"],
        input=text, encoding="utf-8", capture_output=True, check=True)
    return result.stdout


SOURCE_MODIFIER_RE = re.compile(
    rf"^(?:從)?(?:{LOCATION_PATTERN})的", re.I
)


def _clean_item_phrase(raw: str) -> str:
    cleaned = raw.strip().removeprefix("我的")
    cleaned = SOURCE_MODIFIER_RE.sub("", cleaned).removeprefix("我的")
    cleaned = re.sub(r"(?:都|一起|全部|全|通通)$", "", cleaned).strip()
    return cleaned


def split_items(item: str) -> list[str]:
    raw = item.strip()
    if not raw:
        return []
    if not re.search(r"(?:以及|和|跟|與|及|、|，|,)", raw):
        cleaned = _clean_item_phrase(raw)
        return [cleaned] if cleaned else []
    parts = [_clean_item_phrase(p) for p in re.split(r"(?:以及|和|跟|與|及|、|，|,)", raw)]
    return [p for p in parts if p]


# Spoken lead-ins such as 「那把立可帶拿到桌面」「好，再把筆放回去」 are not part of the item name.
# 「那個」「那支筆」 keep their 那: it is a determiner there, not a lead-in.
LEADING_FILLER = (r"(?:(?:那(?:麼|就)?(?![個些邊裡支枝盒瓶條塊捲卷台])|嗯+|呃|欸|喔|好(?:的|啊|吧)?|然後|接著|再來|再|順便|現在|麻煩你?)"
                  r"[，,]?)*")


_SAID_FROM = rf"(?:從(?i:{LOCATION_PATTERN})(?:那邊|那裡|裡面|裡|上面|上)?)?"
_SAID_AT = re.compile(rf"^(?:我的)?(?:(?:從|在)?(?:{LOCATION_PATTERN})(?:那邊|那裡|裡面|裡|上面|上)?(?:的|把|將|(?<=[1-4])(?=[^的])))", re.I)


def storage_command(text):
    """Recognize explicit home rules before model interpretation."""
    phrase = re.sub(r"\s+", "", text).rstrip("。！")
    location = f"((?i:{LOCATION_PATTERN}))"
    # 「以後我的筆的預設位置改成 A3」: a leading time word is not part of the item name.
    item = LEADING_FILLER + r"(?:以後|之後|今後|從現在(?:開始|起)|從今天(?:開始|起))?(?:就)?(?:我想要|我想)?(?:請)?(?:幫我)?(?:把|將)?(?P<item>[^，。？！?]+?)"
    rule = r"(?:預設|默認|默认)?(?:儲存|收納|歸位|預設)(?:位置|位子|儲位|格)"
    change = r"(?:更新|修改|更改|設定|改設|改)(?:成|為|到)"
    forms = [item + r"的?" + rule + change + location,
             r"(?:請)?(?:更新|修改|更改|設定)" + item + r"的?" + rule + r"(?:成|為|到)" + location,
             item + r"以後(?:都)?(?:收在|放在|放到)" + location]
    if not re.search(r"不要|不准|禁止|取消|假設|如果|是否|可以嗎|[？?]", phrase):
        for form in forms:
            match = re.fullmatch(form, phrase)
            if match:
                name = _clean_item_phrase(match["item"])
                return dict(action="set_home", item=name, location=lookup_scope(match[2]),
                            person="@me" if "我的" in phrase else "")
        if re.fullmatch(
            r"(?:請)?(?:幫我)?(?:(?:清理|整理|清空|回收)(?:我的)?(?:工作區|(?:工作[台檯])?桌面)(?:上的東西|的東西|物品)?|"
            r"(?:把|將)(?:我的)?(?:工作區|(?:工作[台檯])?桌面)(?:上的|裡的|的)?(?:東西|物品)(?:全部|都|通通)?(?:收回(?:去)?|收起來|放回原位|歸位)|"
            r"(?:把)?(?:我的)?(?:桌子|桌面|工作[台檯])(?:整理|收拾)(?:一下|乾淨)?|收拾(?:一下)?(?:我的)?(?:桌子|桌面|工作[台檯]))",
            phrase,
        ):
            return dict(action="tidy", item="", location="", person="@me" if "我的" in phrase else "")
        grab_match = (
            re.fullmatch(
                r"(?:請)?(?:幫我)?(?:先)?(?:只|單獨)?(?:從" + STORAGE_PATTERN + r")?(?:把|將)(?P<item>[^，。？！?]+?)(?:夾起來就好|夾起來先不要放(?:下)?|夾起來不要放(?:下)?|只夾起來)",
                phrase,
            )
            or re.fullmatch(
                r"(?:請)?(?:幫我)?(?:只|單獨)(?:從" + STORAGE_PATTERN + r")?(?:夾取|夾起)(?P<item>[^，。？！?]+)",
                phrase,
            )
        )
        if grab_match:
            return dict(
                action="grab",
                item=_clean_item_phrase(grab_match["item"]),
                location="",
                person="@me" if "我的" in phrase else "",
            )
        # 「把筆從 A3 拿到桌面」「把 A3 的筆拿到桌面」: where it lies is said too (spoken_source reads it).
        match = re.fullmatch(item + _SAID_FROM + r"(?:拿去|拿到|放到|放在|放回|放進|放|搬到|移到|送到|送去|擺在|擺到|交到)" + location, phrase)
        if match:
            return dict(action="place", item=_clean_item_phrase(_SAID_AT.sub("", match["item"])),
                        location=lookup_scope(match[2]), person="@me" if "我的" in phrase else "")
        match = re.fullmatch(item + _SAID_FROM + r"(?:歸位|放回原位|放回原處|收回去|收起來|收好|收進去|放回收納格)", phrase)
        if match:
            return dict(action="restore", item=_clean_item_phrase(_SAID_AT.sub("", match["item"])),
                        location="", person="@me" if "我的" in phrase else "")
    return None


def remove_command(text):
    """「把麥克筆的紀錄刪掉」「麥克筆我拿走了」: a clear wish about one item's record."""
    phrase = re.sub(r"\s+", "", traditional(text)).rstrip("。！!")
    if re.search(r"不要|不准|禁止|取消|如果|假設|是否|為什麼|怎麼|[？?嗎]", phrase):
        return None
    item, record = r"(?P<item>[^，,。！？!?]{1,16}?)", r"(?:的)?(?:紀錄|記錄|登記|資料)"
    lead = LEADING_FILLER + r"(?:算了[，,]?)?(?:請)?(?:你)?(?:幫我)?(?:直接)?"
    for form in (lead + rf"(?:把|將){item}(?:{record})?(?:從(?:資料庫|紀錄)(?:裡)?)?(?:直接)?(?:移除|刪除|刪掉|刪了)(?:掉|吧)?",
                 lead + rf"(?:移除|刪除|刪掉){item}(?:{record})?",
                 rf"{item}(?:我)?(?:已經)?(?:拿走|帶走)了"):
        match = re.fullmatch(form, phrase)
        if match:
            name = _clean_item_phrase(match["item"]).removesuffix("我")
            return dict(action="remove", item=name, location="", person="") if name else None
    return None


def robot_control_command(text):
    """Recognize direct robot posture & pause/resume/abort commands deterministically."""
    phrase = re.sub(r"\s+", "", traditional(text)).rstrip("。！!.")
    if not phrase or re.search(r"如果|假設|是否|可以嗎|怎麼|如何|為什麼|[？?]", phrase):
        return None
    if re.search(r"語音|麥克風|朗讀|播報|對話|會話", phrase) or phrase == "任務結束":
        return None
    low = phrase.lower()
    if low in ("stop", "pause") or re.fullmatch(
        r"(?:請)?(?:幫我)?(?:把|讓)?(?:機械)?(?:手臂)?(?:緊急停止|緊急暫停|先?暫停(?:一下|動作|搬運|任務|工作)?|先?停下來|先?停一下|停住)",
        phrase,
    ):
        return dict(action="stop", item="", location="", person="")
    if low == "resume" or re.fullmatch(
        r"(?:請)?(?:幫我)?(?:讓)?(?:機械)?(?:手臂)?(?:繼續(?:執行|搬運|動作|任務|工作)?|恢復(?:執行|搬運|動作|任務|工作)|續跑)",
        phrase,
    ):
        return dict(action="resume", item="", location="", person="")
    if low == "abort" or re.fullmatch(
        r"(?:請)?(?:幫我)?(?:讓)?(?:機械)?(?:手臂)?(?:放棄(?:目前|當前)?(?:任務|搬運|動作)?(?:並?放回(?:去|原位)?)?|"
        r"(?:取消|中止)(?:目前|當前)?(?:任務|搬運|動作)(?:並?放回(?:去|原位)?)?|不要搬了(?:並)?放回(?:去|原位)?)",
        phrase,
    ):
        return dict(action="abort", item="", location="", person="")
    if low == "home" or re.fullmatch(
        r"(?:請)?(?:幫我)?(?:(?:讓|把)?(?:機械)?手臂(?:回(?:到)?(?:待命點|待命位置|待命姿態|原點|初始位置)|待命)|回(?:到)?待命點)",
        phrase,
    ):
        return dict(action="home", item="", location="", person="")
    if re.fullmatch(
        r"(?:請)?(?:幫我)?(?:解除|重設|清除)(?:機械)?(?:手臂)?(?:的)?(?:故障|錯誤)(?:鎖定)?",
        phrase,
    ):
        return dict(action="reset_fault", item="", location="", person="")
    return None


def pickup_command(text):
    phrase = re.sub(r"\s+", "", text).rstrip("。！")
    prefix = (LEADING_FILLER + r"(?:我想要|我想|我要)?(?:請)?(?:幫我)?(?:從(?:" + LOCATION_PATTERN
              + r")(?:裡面|裡|上面|上)?(?:把|將)?)?(?:拿取|拿一下|拿)")
    target = rf"(?:送|放|拿|移)?(?:去|到|至)((?i:{LOCATION_PATTERN}))(?:交付)?"
    match = re.fullmatch(prefix + r"(我的)?([^，。？！?]+?)(?:[，,]?" + target + r")?", phrase)
    if not match:
        return None
    mine, raw_name, location = match.groups()
    name = _clean_item_phrase(raw_name)
    if not name or re.search(r"不要|別|然後|或|送到|放到|拿去|[，,]", name):
        return None
    return dict(action="place" if location else "pick", item=name, location=lookup_scope(location or ""),
                person="@me" if (mine or "我的" in raw_name) else "")


def self_delivery_item(text):
    """Parse the item in a direct request to hand something to the speaker."""
    phrase = re.sub(r"\s+", "", text).rstrip("。！？!?")
    prefix = r"(?:請)?(?:你)?(?:可以|能不能|能否)?(?:幫我)?"
    item = r"([^，,。！？?]+?)"
    match = re.fullmatch(prefix + rf"(?:(?:拿|交|遞|送)?給我{item}|(?:把|將|拿){item}(?:拿|交|遞|送)?給我)(?:嗎)?", phrase)
    if not match:
        return "", False
    raw = next(group for group in match.groups() if group is not None)
    name = re.sub(r"^(?:一|1)[支枝個件盒瓶把]", "", _clean_item_phrase(raw))
    return name, "我的" in raw


def interpret(text, model, *, allow_pick=False):
    text = traditional(text)
    explicit = storage_command(text) or (allow_pick and pickup_command(text))
    if explicit:
        return explicit
    prompt = (
        "你解析單一工作台資料庫指令。明確要求登記或修改位置才用 move。"
        "將物品放到指定位置用 place，工具歸位用 restore，清理桌面用 tidy，修改預設收納規則用 set_home。"
        "想知道某處有什麼、是否為空，以及物品在哪裡，都用 objects。查地點內容時 location 填對應的位置 ID 或查詢群組，item 留空；詢問某物在哪時 item 填物品，location 留空。查使用者資料用 users；"
        "查整體資料庫現況用 status；不明、複合、假設或否定指令用 clarify。"
        "item 是物品名稱或 ID，person 是指定的使用者名稱或 ID，「我」填 @me。"
        "item 和 person 依原句辨認，不含動詞和所有格。用精確位置 ID 表示寫入目的地，不適用的欄位填空字串。"
        + MODEL_WORKBENCH_CONTEXT
    )
    schema = SCHEMA
    if allow_pick:
        schema = {**SCHEMA, "properties": {**SCHEMA["properties"], "action": {
            "type": "string", "enum": [*ACTIONS, "pick"]}}}
        prompt += ("明確要求機械手臂拿取物品，例如「幫我拿我的筆」，action 必須填 pick，"
                   "item 填筆，person 填 @me，location 留空。單純詢問位置仍用 objects。")
    obj, name, _, _ = DEMO_OBJECTS[0]
    user_name = DEMO_USERS[0][1]
    zone = STORAGE_ZONES[-1]
    examples = [
        (f"將 {obj} 的位置登記為桌面", "move", obj, WORKTOP, ""),
        (f"我的{name}在哪裡", "objects", name, "", "@me"),
        ("桌上現在擺了哪些工具", "objects", "", WORKTOP, ""),
        (f"工具箱{zone}裡面有什麼", "objects", "", zone, ""),
        (f"查看{user_name}的使用者資料", "users", "", "", user_name),
        ("顯示資料庫現況", "status", "", "", ""),
    ]
    if allow_pick:
        examples.append((f"請幫我拿我的{name}", "pick", name, "", "@me"))
    messages = [{"role": "system", "content": prompt}]
    for utterance, action, item, location, person in examples:
        messages.extend((
            {"role": "user", "content": utterance},
            {"role": "assistant", "content": json.dumps(
                dict(action=action, item=item, location=location, person=person), ensure_ascii=False)},
        ))
    messages.append({"role": "user", "content": text})
    payload = dict(model=model, stream=False, think=False, format=schema,
                   options={"temperature": 0}, messages=messages)
    return ollama_json(payload)


def ollama_json(payload):
    request = Request("http://127.0.0.1:11434/api/chat",
                      data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=120) as response:
        return json.loads(json.load(response)["message"]["content"])


def initialize(db):
    """Create or atomically migrate the workbench tables."""
    db.execute("PRAGMA foreign_keys=ON")
    with db:
        db.execute("BEGIN IMMEDIATE")
        create_tables(db)
        if "storage_zone" not in {r[1] for r in db.execute("PRAGMA table_info(users)")}:
            db.execute(f"ALTER TABLE users ADD COLUMN storage_zone {STORAGE_ZONE_COLUMN}")
        existing_users = {r[0] for r in db.execute("SELECT user_id FROM users")}
        db.executemany("UPDATE users SET storage_zone=? WHERE user_id=? AND storage_zone IS NULL",
                       [(zone, uid) for uid, _, zone in DEMO_USERS])
        db.execute("UPDATE users SET name='員工A' WHERE user_id='U_A' AND name='小安'")
        db.execute("UPDATE users SET name='員工B' WHERE user_id='U_B' AND name='小林'")
        ensure_locations(db)
        if "home_location" not in {r[1] for r in db.execute("PRAGMA table_info(objects)")}:
            db.execute("ALTER TABLE objects ADD COLUMN home_location TEXT REFERENCES locations(location)")
            db.executemany("UPDATE objects SET home_location=? WHERE object_id=?",
                           [(zone, oid) for oid, _, _, zone in DEMO_OBJECTS])
        if RETIRED_USER_ID in existing_users:
            if db.execute("SELECT 1 FROM objects WHERE owner=? LIMIT 1", (RETIRED_USER_ID,)).fetchone():
                db.execute("INSERT OR IGNORE INTO users (user_id,name,storage_zone) VALUES (?,?,?)", DEMO_USERS[1])
                db.execute("UPDATE objects SET owner='U_B' WHERE owner=?", (RETIRED_USER_ID,))
            db.execute("DELETE FROM users WHERE user_id=?", (RETIRED_USER_ID,))
        db.execute("UPDATE users SET storage_zone=NULL WHERE storage_zone='C'")
        records = db.execute("SELECT object_id,location,home_location FROM objects").fetchall()
        migrated = migrate_inventory_positions(records)
        db.executemany("UPDATE objects SET location=?, home_location=? WHERE object_id=?", [
            result for original, result in zip(records, migrated)
            if (original[1], original[2]) != result[:2]
        ])
        markers = ",".join("?" for _ in VALID_LOCATIONS)
        db.execute(f"DELETE FROM locations WHERE location NOT IN ({markers})", VALID_LOCATIONS)


def destination(requested):
    """The exact place that was asked for. What the records say about it is no reason to refuse."""
    name = lookup_scope(requested)
    if name in (DELIVERY_GROUP, "前交付區"):
        raise ValueError("請明確指定左交付區或右交付區。")
    if name not in VALID_LOCATIONS:
        raise ValueError("請指定確切位置，例如 A1、B4、Workbrench、Place_L 或 Place_R。")
    return name


def rows(cursor):
    return [dict(row) for row in cursor]


# ---- the records follow the command and the camera, never the other way round (2026-12-20) ------------------
# A record is a hint where to look first. It never refuses, cancels or silently skips a command; whatever the arm
# saw or did, and whatever a person states, replaces it. What still decides "no": whose item it is (consent),
# and what the arm's camera sees.
def settle(db, object_id, location):
    """Record where an item is. Another item recorded in that slot cannot be there too: its place is unknown now.

    Returns the items that lost their place, [{object_id, name, owner, from_location}].
    """
    gone = []
    if location in STORAGE_SLOTS:
        gone = [dict(object_id=r["object_id"], name=r.get("name"), owner=r.get("owner"), from_location=location)
                for r in rows(db.execute("SELECT * FROM objects WHERE location=? AND object_id<>?",
                                         (location, object_id)))]
        db.execute("UPDATE objects SET location='UNKNOWN' WHERE location=? AND object_id<>?", (location, object_id))
    db.execute("UPDATE objects SET location=? WHERE object_id=?", (location, object_id))
    return gone


def rehome(db, object_id, slot):
    """Make ``slot`` the item's own slot; an item that called it home gets this item's old slot instead.

    Returns {object_id, name, previous_home, home_location[, swapped]} or None when nothing changed.
    """
    row = next(iter(rows(db.execute("SELECT * FROM objects WHERE object_id=?", (object_id,)))), None)
    if row is None or row["home_location"] == slot or slot not in STORAGE_SLOTS:
        return None
    old = row["home_location"]
    out = dict(object_id=object_id, name=row.get("name"), previous_home=old, home_location=slot)
    for other in rows(db.execute("SELECT * FROM objects WHERE home_location=? AND object_id<>?", (slot, object_id))):
        db.execute("UPDATE objects SET home_location=? WHERE object_id=?", (old, other["object_id"]))
        out["swapped"] = dict(object_id=other["object_id"], name=other.get("name"), owner=other.get("owner"),
                              home_location=old)
    db.execute("UPDATE objects SET home_location=? WHERE object_id=?", (slot, object_id))
    return out


def slot_owner_refusal(db, obj, slot):
    """Why this slot may not become the item's own one, or "": only another person's slot needs their word."""
    other = db.execute("""SELECT o.name, u.name FROM objects o JOIN users u ON u.user_id=o.owner
        WHERE o.home_location=? AND o.owner<>?""", (slot, obj["owner"])).fetchone()
    return f"{slot} 是{other[1]}的{other[0]}的收納格，要先請{other[1]}換地方，或換一格給你的{obj['name']}。" if other else ""


def own_slot(db, obj):
    """The item's home slot; one without a slot gets the first free one of its owner's zone right now."""
    if obj["home_location"]:
        return obj["home_location"]
    zone = db.execute("SELECT storage_zone FROM users WHERE user_id=?", (obj["owner"],)).fetchone()
    slot = free_slot(db, zone[0] if zone else None)
    if slot:
        db.execute("UPDATE objects SET home_location=? WHERE object_id=?", (slot, obj["object_id"]))
    return slot


_STATES_A_PLACE = re.compile(r"登記|記錄|紀錄|更正|更新|其實|明明|剛剛|剛才|已經|不在|(?:我|有人)(?:把|將)"
                             r"|(?:現在|是|放|擺|就|還)在|了[。！!]*$")
_ASKS_TO_CARRY = re.compile(r"(?:幫|請|麻煩)(?:我|你)|可以(?:幫|把)|給我|^(?:那|好|請|再|先|然後)*(?:把|將|拿|放|搬|移|送|收)")


def states_a_place(text):
    """「筆其實在桌面」「我把筆放到 A3 了」「把筆登記在桌面」: the speaker says where it is, nothing is to be moved."""
    said = re.sub(r"\s+", "", text or "")
    return bool(re.search(r"登記|記錄|紀錄|更正", said)
                or _STATES_A_PLACE.search(said) and not _ASKS_TO_CARRY.search(said))


_FROM = re.compile(rf"從(?P<place>{LOCATION_PATTERN})", re.I)


def spoken_source(text, name, target):
    """The place the speaker says the item is taken from or lies at (「從 A3 拿筆」「A3 的筆」「筆在 A3」), or ""."""
    phrase = re.sub(r"\s+", "", text or "")
    thing = re.escape(re.sub(r"\s+", "", name or ""))
    forms = [_FROM] + ([re.compile(rf"(?P<place>{LOCATION_PATTERN})(?:裡面|裡|上面|上)?的{thing}", re.I),
                        re.compile(rf"{thing}(?:現在|其實|明明|已經|就|是)*(?:放)?在(?P<place>{LOCATION_PATTERN})", re.I)]
                       if thing else [])
    for form in forms:
        for match in form.finditer(phrase):
            place = lookup_scope(match["place"])
            if place in VALID_LOCATIONS and place != target:
                return place
    return ""


def places_to_look(db, obj, target, spoken=""):
    """Where the arm should look for an item, best guess first: what was said, the record, its slot, the desk.

    A slot recorded for another person's item is left out unless the speaker named it: in a slot the camera
    cannot always tell two items apart.
    """
    taken = {r[0] for r in db.execute("SELECT location FROM objects WHERE object_id<>? AND owner<>?",
                                      (obj["object_id"], obj["owner"]))}
    found = [spoken] if spoken else []
    for place in (obj["location"], obj["home_location"], WORKTOP):
        if place in VALID_LOCATIONS and not (place in STORAGE_SLOTS and place in taken):
            found.append(place)
    return [place for place in dict.fromkeys(found) if place != target]


# ---- objects registered from a desk photo ---------------------------------------------------
REGISTER_PREFIX = "N"
# Item names must survive split_items() and the fast-path parsers, so connectives are dropped.
NAME_BREAKERS = re.compile(r"以及|和|跟|與|及|的|、|，|,")
PRONOUN_NAMES = ("它", "這個", "那個", "東西")
HINT_KEYS = ("name_en", "xy_mm", "yaw_deg", "width_mm", "length_mm", "signature")
SIGNATURE_MAX_CHARS = 2048


def _accepted_hint_fields():
    try:
        from project_a_arm_node.protocol import HINT_FIELDS
    except ImportError:
        return HINT_KEYS[:4]
    return tuple(HINT_FIELDS)


def _hint_fields():
    """The hint fields the arm protocol accepts right now (signature/size only once it does)."""
    accepted = _accepted_hint_fields()
    return tuple(key for key in HINT_KEYS if key in accepted)


def _signature(value):
    """A stored appearance signature: any small JSON value, kept as JSON text (None if absent/too big)."""
    if value is None or value == "" or value == []:
        return None
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return text if len(text) <= SIGNATURE_MAX_CHARS else None


def registered_name(raw):
    """A short, parser-safe Chinese item name for an object seen by the camera."""
    name = re.sub(r"\s+", "", traditional(str(raw or ""))).removeprefix("我的")
    name = NAME_BREAKERS.sub("", re.sub(r"[^\w\u3400-\u9fff]", "", name)).strip("_")[:12]
    if not name or name in PRONOUN_NAMES or name.isdigit() or re.fullmatch(r"[A-Za-z]+\d+", name):
        return "物品"
    return name


def _number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        return None
    return float(value)


def _pair(value, low=-1e5, high=1e5):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    pair = [_number(v, low, high) for v in value]
    return None if None in pair else pair


def learned_ids():
    """Object IDs the arm already knows by their looks: a new item must not inherit an old look."""
    path = os.path.expanduser(os.getenv("PROJECT_A_ITEM_LOOKS", "~/project_a_arm/vision/item_looks.json"))
    try:
        with open(path, encoding="utf-8") as handle:
            return list(json.load(handle)["items"])
    except (OSError, ValueError, KeyError, TypeError):
        return []


def free_slot(db, zone):
    """The first slot of a storage zone that no item lies in or calls home (None when the zone is full)."""
    busy = {r[0] for r in db.execute(
        "SELECT location FROM objects UNION SELECT home_location FROM objects WHERE home_location IS NOT NULL")}
    return next((slot for slot in STORAGE_SLOTS if zone and slot.startswith(zone) and slot not in busy), None)


def own_name(db, owner, base):
    """``base``, or 「base2」…: item names are unique per owner."""
    taken, name, number = {r[0] for r in db.execute("SELECT name FROM objects WHERE owner=?", (owner,))}, base, 1
    while name in taken:
        number += 1
        name = f"{base}{number}"
    return name


BUILT_IN_ITEMS = tuple(row[0] for row in DEMO_OBJECTS)


def own_item(db, item, actor):
    """The one item of ``actor`` that an edit of its record names."""
    if not actor or actor in ("UNKNOWN", RETIRED_USER_ID):
        raise ValueError("請先確認使用者身分，再修改物品的紀錄。")
    name = re.sub(r"\s+", "", traditional(str(item or ""))).removeprefix("我的")
    found = rows(db.execute("SELECT * FROM objects WHERE object_id=? OR name=? ORDER BY object_id",
                            (name.upper(), name)))
    mine = [row for row in found if row["owner"] == actor]
    if len(mine) == 1:
        return mine[0]
    if found and not mine:
        raise ValueError("這是別人的東西，只有物主能改它的紀錄。")
    raise ValueError("請說明唯一的物品名稱或編號。")


def remove(db, command, text, actor):
    """The owner took an item away (its place becomes UNKNOWN) or wants its record deleted.

    ``text`` is JSON {"delete": bool, "taken": bool, "explicit": bool}. A wish to delete is carried out wherever the
    item is recorded; only an item in the gripper has to be put down first. The items the demo starts with are deleted
    only when the record itself was named (explicit); else they just lose their place. A deleted item leaves an empty object_vision row, so its number is never used again.
    """
    try:
        wish = json.loads(text or "{}")
    except ValueError as error:
        raise ValueError("移除資料格式錯誤。") from error
    db.execute("BEGIN IMMEDIATE")
    create_vision_table(db)
    row = own_item(db, command.get("item"), actor)
    oid, where = row["object_id"], row["location"]
    if where == "GRIPPER":
        raise ValueError("它還在夾爪上，請先放下來。")
    delete = bool(wish.get("delete")) and (oid not in BUILT_IN_ITEMS or bool(wish.get("explicit")))
    if delete:
        db.execute("DELETE FROM objects WHERE object_id=?", (oid,))
        db.execute("DELETE FROM object_vision WHERE object_id=?", (oid,))
        db.execute("INSERT INTO object_vision(object_id, registered_by) VALUES (?, ?)", (oid, actor))
    else:
        db.execute("UPDATE objects SET location='UNKNOWN' WHERE object_id=?", (oid,))
    return dict(removed=delete, object_id=oid, name=row["name"], previous_location=where,
                home_location=row["home_location"], built_in=oid in BUILT_IN_ITEMS)


def set_owner(db, command, actor):
    """Give an item to the person it really belongs to, with a slot in their zone."""
    db.execute("BEGIN IMMEDIATE")
    row = own_item(db, command.get("item"), actor)
    key = re.sub(r"\s+", "", traditional(str(command.get("person") or ""))).upper()
    people = [p for p in rows(db.execute("SELECT * FROM users")) if key and key in (
        p["user_id"].upper(), p["name"].upper(), p["user_id"].upper().removeprefix("U_"))]
    if len(people) != 1 or people[0]["user_id"] == RETIRED_USER_ID:
        raise ValueError("請說明是哪一位已登記的使用者的。")
    new = people[0]
    if new["user_id"] == actor:
        raise ValueError(f"{row['name']}本來就登記成你的。")
    home = free_slot(db, new["storage_zone"])
    name = own_name(db, new["user_id"], re.sub(r"\d+$", "", row["name"]) or row["name"])
    db.execute("UPDATE objects SET owner=?, name=?, home_location=? WHERE object_id=?",
               (new["user_id"], name, home, row["object_id"]))
    return dict(object_id=row["object_id"], name=name, owner=new["user_id"], owner_name=new["name"],
                location=row["location"], home_location=home)


def register(db, command, text, actor):
    """Insert an object seen on the desk as belonging to the identified speaker.

    ``text`` carries the vision hints as a JSON object (the Inventory service has no other field
    for them). The new item starts on the desk; its home is the first free slot of the owner's own
    zone, also when nobody measured whether it can be grasped (a Gemini-only registration). It gets
    none when the zone is full or the item is known to be ungraspable.
    """
    if not actor or actor in ("UNKNOWN", RETIRED_USER_ID):
        raise ValueError("只有已確認身分的使用者才能登記新物品。")
    try:
        hints = json.loads(text or "{}")
    except ValueError as error:
        raise ValueError("登記資料格式錯誤。") from error
    if not isinstance(hints, dict):
        raise ValueError("登記資料格式錯誤。")
    db.execute("BEGIN IMMEDIATE")
    create_vision_table(db)
    owner = db.execute("SELECT user_id, storage_zone FROM users WHERE user_id=?", (actor,)).fetchone()
    if owner is None:
        raise ValueError("只有已確認身分的使用者才能登記新物品。")
    base = registered_name(command.get("item") or hints.get("name"))
    name = own_name(db, actor, base)
    ids = [r[0] for r in db.execute("SELECT object_id FROM objects UNION SELECT object_id FROM object_vision")]
    ids += learned_ids()
    used = [int(m[1]) for m in (re.fullmatch(REGISTER_PREFIX + r"(\d+)", i or "") for i in ids) if m]
    serial = max(used, default=0) + 1
    while f"{REGISTER_PREFIX}{serial:02d}" in ids:
        serial += 1
    object_id = f"{REGISTER_PREFIX}{serial:02d}"
    graspable = hints.get("graspable") if isinstance(hints.get("graspable"), bool) else None
    home = free_slot(db, owner[1]) if graspable is not False else None
    db.execute("INSERT INTO objects(object_id, name, owner, location, home_location) VALUES (?, ?, ?, ?, ?)",
               (object_id, name, actor, WORKTOP, home))
    xy, center, size = _pair(hints.get("xy_mm")), _pair(hints.get("center_px")), _pair(hints.get("size_px"))
    db.execute("""INSERT OR REPLACE INTO object_vision(object_id, name_en, color, xy_mm, yaw_deg, width_mm,
        graspable, center_px, size_px, confidence, seen_at, registered_by, signature, length_mm)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
        object_id, str(hints.get("name_en") or "")[:64] or None, str(hints.get("color") or "")[:16] or None,
        json.dumps(xy) if xy else None, _number(hints.get("yaw_deg"), -360, 360),
        _number(hints.get("width_mm"), 0, 1000), None if graspable is None else int(graspable),
        json.dumps(center) if center else None, json.dumps(size) if size else None,
        _number(hints.get("confidence"), 0, 1), _number(hints.get("seen_at"), 0, 1e12), actor,
        _signature(hints.get("signature")), _number(hints.get("length_mm"), 0, 2000)))
    return dict(registered=True, object_id=object_id, name=name, requested_name=base, owner=actor,
                location=WORKTOP, home_location=home, graspable=graspable,
                zone_full=bool(graspable is not False and owner[1] and home is None))


def vision_hints(db):
    """Registered objects with their stored vision hints (read-only)."""
    try:
        found = rows(db.execute("""SELECT o.object_id, o.name, o.owner, o.location, o.home_location, v.*
            FROM object_vision v JOIN objects o ON o.object_id=v.object_id ORDER BY o.object_id"""))
    except sqlite3.OperationalError:
        return []
    for row in found:
        for key in ("xy_mm", "center_px", "size_px", "signature"):
            row[key] = json.loads(row[key]) if row.get(key) else None
        row["graspable"] = None if row.get("graspable") is None else bool(row["graspable"])
    return found


def arm_hints(db, object_ids=None):
    """object_id -> the optional v1 ``hints`` for objects the arm was never taught."""
    result = {}
    fields = _hint_fields()
    for row in vision_hints(db):
        if object_ids is not None and row["object_id"] not in object_ids:
            continue
        hint = {key: row.get(key) for key in fields if row.get(key) is not None}
        if "size_mm" in _accepted_hint_fields() and row.get("length_mm") and row.get("width_mm"):
            hint["size_mm"] = [row["length_mm"], row["width_mm"]]
        if isinstance(hint.get("signature"), list) and len(hint["signature"]) > 64:
            hint.pop("signature")
        if (isinstance(hint.get("signature"), list) and len(hint["signature"]) == 8
                and "signature_version" in _accepted_hint_fields()):
            hint["signature_version"] = "rgb8"  # [mean R,G,B, std R,G,B, length, width]: the arm's own format
        if hint:
            result[row["object_id"]] = hint
    return result


def attach_hints(db, out):
    """Add vision hints to arm tasks and store requests for registered objects (no-op otherwise)."""
    hints = arm_hints(db)
    if not hints:
        return out
    for task in out.get("tasks") or []:
        if task.get("object_id") in hints:
            task["hints"] = hints[task["object_id"]]
    store = out.get("store_request")
    if store is not None:
        ids = store.get("object_ids") or [
            r[0] for r in db.execute("SELECT object_id FROM objects WHERE location=?", (WORKTOP,))]
        chosen = {oid: hints[oid] for oid in ids if oid in hints}
        if chosen:
            store["hints"] = chosen
    return out


def observe(db, text, actor):
    """Make the database follow what the camera saw (never moves anything physically).

    ``text`` is JSON: {"seen": [{"object_id", "location", "xy_mm", "yaw_deg", "width_mm", "length_mm",
    "signature"}], "looked": [areas the camera covered], "mark_missing": bool}. A seen item recorded
    elsewhere is moved to where it was seen; with ``mark_missing`` an item recorded in a looked area but
    not seen there becomes UNKNOWN. Items in the gripper are never touched. Returns the corrections so
    Jarvis can say them ("你的筆不在 A1，我在桌面找到了").
    """
    if not actor or actor in ("UNKNOWN", RETIRED_USER_ID):
        raise ValueError("只有已確認身分的使用者才能更新相機看到的位置。")
    try:
        data = json.loads(text or "{}")
    except ValueError as error:
        raise ValueError("觀察資料格式錯誤。") from error
    if not isinstance(data, dict):
        raise ValueError("觀察資料格式錯誤。")
    seen = [entry for entry in data.get("seen") or [] if isinstance(entry, dict) and entry.get("object_id")]
    looked = [area for area in data.get("looked") or [] if area in VALID_LOCATIONS]
    db.execute("BEGIN IMMEDIATE")
    create_vision_table(db)
    records = {r["object_id"]: r for r in rows(db.execute(
        "SELECT object_id, name, owner, location FROM objects"))}
    corrections, seen_ids, learned = [], set(), []
    for entry in seen:
        oid, where = entry["object_id"], entry.get("location")
        row = records.get(oid)
        if row is None or oid in seen_ids:
            continue
        seen_ids.add(oid)
        if where in VALID_LOCATIONS and row["location"] not in (where, "GRIPPER"):
            gone = settle(db, oid, where)
            corrections.append(dict(object_id=oid, name=row["name"], owner=row["owner"],
                                    from_location=row["location"], to_location=where))
            corrections += [dict(other, to_location="UNKNOWN") for other in gone]
        xy, signature = _pair(entry.get("xy_mm")), _signature(entry.get("signature"))
        db.execute("INSERT OR IGNORE INTO object_vision(object_id, registered_by) VALUES (?, ?)", (oid, actor))
        db.execute("""UPDATE object_vision SET xy_mm=COALESCE(?, xy_mm), yaw_deg=COALESCE(?, yaw_deg),
            width_mm=COALESCE(?, width_mm), length_mm=COALESCE(?, length_mm),
            signature=COALESCE(?, signature), seen_at=COALESCE(?, seen_at) WHERE object_id=?""", (
            json.dumps(xy) if xy else None, _number(entry.get("yaw_deg"), -360, 360),
            _number(entry.get("width_mm"), 0, 1000), _number(entry.get("length_mm"), 0, 2000),
            signature, _number(entry.get("seen_at"), 0, 1e12), oid))
        if signature:
            learned.append(oid)
    only = set(data["only"]) if isinstance(data.get("only"), list) else None
    if data.get("mark_missing"):
        for oid, row in records.items():
            if oid not in seen_ids and row["location"] in looked and (only is None or oid in only):
                db.execute("UPDATE objects SET location='UNKNOWN' WHERE object_id=?", (oid,))
                corrections.append(dict(object_id=oid, name=row["name"], owner=row["owner"],
                                        from_location=row["location"], to_location="UNKNOWN"))
    return dict(observed=True, corrections=corrections, learned_signatures=learned, looked=looked)


def execute(db, command, text, actor):
    if command.get("action") == "register":
        return register(db, command, text, actor)
    if command.get("action") == "observe":
        return observe(db, text, actor)
    if command.get("action") == "vision_hints":
        return {"objects": vision_hints(db)}
    if command.get("action") == "remove":
        return remove(db, command, text, actor)
    if command.get("action") == "set_owner":
        return set_owner(db, command, actor)
    text = traditional(text)
    command = {**command, **{key: traditional(command[key]) for key in ("item", "location", "person")}}
    action = command["action"]
    item, location, person = (command[key].strip() for key in ("item", "location", "person"))
    if action not in (*ACTIONS, "pick", "grab") or action == "clarify":
        raise ValueError("請明確指定一項查詢或位置更新。")
    scope = lookup_scope(location)
    mentions = {lookup_scope(word) for word in re.findall(LOCATION_PATTERN, text, re.I)} if location else set()
    if action == "objects" and location:
        if scope in (DELIVERY_GROUP, *DELIVERY_LOCATIONS) and scope not in delivery_mentions(text):
            raise ValueError("請確認要查詢的交付區。")
        if location not in text and scope not in mentions:
            raise ValueError("請確認要查詢的位置。")
    location_confirmed = (not location or location in text or
                          scope in (*STORAGE_ZONES, *VALID_LOCATIONS) and scope in mentions)
    item_list = split_items(item) if action in ("pick", "grab", "place", "restore", "objects") else ([item] if item else [])
    if (item_list and any(part not in text for part in item_list)) or (action != "objects" and not location_confirmed):
        raise ValueError("無法從原句確認物品或位置。")
    if person == "@me":
        if "我" not in text or not actor:
            raise ValueError("查詢自己的資料時請設定 --user-id。")
        person = actor
    elif person and re.sub(r"\s+", "", person).upper() not in re.sub(r"\s+", "", text).upper():
        raise ValueError("無法確認使用者。")
    person_key = re.sub(r"\s+", "", person).upper()
    users = rows(db.execute(
        "SELECT * FROM users WHERE ?='' OR REPLACE(UPPER(user_id),' ','')=? OR REPLACE(UPPER(name),' ','')=? ORDER BY user_id",
        (person_key, person_key, person_key)))
    if action == "users":
        return {"users": users}
    if action == "set_home":
        parsed = storage_command(text)
        if not parsed or {**parsed, "location": lookup_scope(parsed["location"])} != {**command, "location": scope}:
            raise ValueError("變更規則請明確指定，例如：把立可帶的預設位置改為 B3。")
    if action in ("move", "set_home") and (not item or not location):
        raise ValueError("更新需要物品名稱或 ID，以及新位置。")
    if action in ("move", "set_home", "restore", "tidy", "place", "pick", "grab"):
        if actor == RETIRED_USER_ID:
            raise ValueError("此使用者已移除，請改用目前登記的身分。")
        db.execute("BEGIN IMMEDIATE")
    if len(item_list) > 1:
        objects = []
        seen_ids = set()
        for part in item_list:
            matched = rows(db.execute("""
                SELECT o.* FROM objects o JOIN users u ON u.user_id=o.owner
                WHERE (o.object_id=? OR o.name=?) AND (?='' OR u.user_id=? OR u.name=?)
                ORDER BY o.object_id""", (part, part, person, person, person)))
            if action in ("pick", "place", "restore") and len(matched) != 1:
                if action == "pick":
                    return {"clarification": f"請指定唯一的物品名稱或編號（無法確認「{part}」）。"}
                raise ValueError(f"請說明唯一的物品名稱或編號（無法確認「{part}」）。")
            for row in matched:
                if row["object_id"] not in seen_ids:
                    seen_ids.add(row["object_id"])
                    objects.append(row)
    else:
        single_item = item_list[0] if item_list else item
        objects = rows(db.execute("""
            SELECT o.* FROM objects o JOIN users u ON u.user_id=o.owner
            WHERE (?='' OR o.object_id=? OR o.name=?) AND (?='' OR u.user_id=? OR u.name=?)
            ORDER BY o.object_id""", (single_item, single_item, single_item, person, person, person)))
    if action == "objects" and location:
        slots = set(DELIVERY_LOCATIONS) if scope == DELIVERY_GROUP else {r[0] for r in db.execute(
            "SELECT location FROM locations WHERE location=? OR zone=?", (scope, scope))}
        if not slots:
            raise ValueError("查無這個位置，請再說一次位置名稱。")
        return {"location": scope, "objects": [o for o in objects if o["location"] in slots]}
    if action == "set_home":
        if not actor:
            raise ValueError("請先確認使用者身分，再修改物品的預設位置。")
        if len(objects) != 1:
            raise ValueError("請指定唯一物品。")
        if objects[0]["owner"] != actor:
            raise ValueError("只有物品擁有者能修改預設位置。")
        target = destination(location)
        if target in TEMPORARY_LOCATIONS:
            raise ValueError("桌面與交付區只供暫放，請指定收納儲位。")
        refusal = slot_owner_refusal(db, objects[0], target)
        if refusal:
            raise ValueError(refusal)
        changed = rehome(db, objects[0]["object_id"], target) or {}
        return dict(object_id=objects[0]["object_id"], home_location=target, location=objects[0]["location"],
                    **{key: changed[key] for key in ("swapped",) if key in changed})
    if action in ("restore", "tidy", "place", "pick", "grab"):
        if location and action != "place":
            raise ValueError("歸位或夾取的目的地由系統決定。")
        if action == "place" and not item_list:
            # Allow placing the object currently held in the gripper ("放到左交付區")
            held_rows = rows(db.execute("SELECT * FROM objects WHERE location='GRIPPER' ORDER BY object_id"))
            if len(held_rows) == 1:
                objects = held_rows
                item_list = [held_rows[0]["object_id"]]
        expected_count = max(1, len(item_list))
        if action in ("pick", "grab") and (not item_list or len(objects) != expected_count):
            return {"clarification": "請指定唯一的物品名稱或編號。"}
        if action == "grab" and len(objects) != 1:
            return {"clarification": "單獨夾取（pick）一次僅能夾取一件物品。"}
        if action in ("place", "restore", "pick", "grab") and (not item_list or len(objects) != expected_count):
            raise ValueError("請說明唯一的物品名稱或編號。")
        going = _FROM.sub("", text)  # 「從左邊…」 says where it is now, not where it goes
        if action == "pick":
            require_delivery_direction("", going)
            if re.search(rf"(?:到|去|放在)\s*{STORAGE_PATTERN}|(?:送|放|移)(?:到|去)", going, re.I):
                raise ValueError("請明確指定目的地。")
        elif action == "place":
            require_delivery_direction(scope, going)
        tasks = []
        store_ids = []
        homeless = []  # desk items the arm is known not to be able to grasp, or with no free slot left
        ungraspable = {v["object_id"] for v in vision_hints(db) if v["graspable"] is False} if action == "tidy" else ()
        for obj in objects:
            oid, held = obj["object_id"], obj["location"] == "GRIPPER"
            if action == "tidy":
                if obj["location"] != WORKTOP:
                    continue
                if not obj["home_location"] and oid in ungraspable or not own_slot(db, obj):
                    homeless.append(dict(object_id=oid, name=obj["name"]))
                    continue
            if action == "grab":
                if held:
                    continue
                target = "GRIPPER"
            elif action in ("pick", "place"):
                target = WORKTOP if action == "pick" else destination(location)
                if target in STORAGE_SLOTS and target != obj["home_location"]:
                    # 「把筆放到 A3」: A3 becomes its slot once the arm has put it there (arm_tracking).
                    if actor != obj["owner"]:
                        raise ValueError(f"只有物主能決定{obj['name']}要收在哪一格。")
                    refusal = slot_owner_refusal(db, obj, target)
                    if refusal:
                        raise ValueError(refusal)
            else:
                target = own_slot(db, obj)
                if not target:
                    raise ValueError(f"收納區的格子都有主人了，請告訴我{obj['name']}要收在哪一格。")
            if held:
                tasks.append(dict(command="place", object_id=oid, source_location="GRIPPER", target_location=target))
                continue
            looks = places_to_look(db, obj, target, spoken_source(text, obj["name"], target))
            if not looks:
                continue  # recorded at the target and nowhere else to look: nothing to do
            task = dict(object_id=oid, source_location=looks[0], target_location=target, sources=looks,
                        recorded_location=obj["location"])
            tasks.append(dict(task, command="pick") if action == "grab" else task)
            if action == "restore" or target == obj["home_location"]:
                store_ids.append(oid)  # its own slot: the store command brings it home
        out = {"tasks": tasks}
        if action == "tidy":
            out["store_request"] = {
                "command": "store",
                "object_ids": [o["object_id"] for o in objects] if person else [],
            }
            if person:
                out["scope"] = "owner_only"
                out["left_for_others"] = rows(db.execute(
                    """SELECT o.object_id, o.name, u.name AS owner_name FROM objects o
                       JOIN users u ON u.user_id=o.owner
                       WHERE o.location=? AND o.owner NOT IN (SELECT user_id FROM users
                             WHERE user_id=? OR name=?) ORDER BY o.object_id""",
                    (WORKTOP, person, person)))
        elif store_ids:
            out["store_request"] = {"command": "store", "object_ids": store_ids}
            sources = {t["object_id"]: t["source_location"] for t in tasks
                       if t["object_id"] in store_ids and t["source_location"] != WORKTOP}
            if sources:  # collected from a hand-over area or another slot: the arm must look there, not at the desk
                out["store_request"]["source_locations"] = sources
        if homeless:
            out["left_without_home"] = homeless
        return attach_hints(db, out)
    if action == "move":
        if len(objects) != 1:
            raise ValueError("找不到唯一物品，請指定正確的物品 ID。")
        obj = objects[0]
        require_delivery_direction(scope, text)
        location = destination(location)
        return {"object_id": obj["object_id"], "previous_location": obj["location"], "location": location,
                "displaced": settle(db, obj["object_id"], location)}
    result = {"objects": objects}
    if action == "status":
        result["users"] = users
        result["locations"] = rows(db.execute("SELECT * FROM locations ORDER BY location"))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("text", nargs="?")
    parser.add_argument("--db", type=Path, default=Path(os.environ.get(
        "PROJECT_A_DB", "/mnt/d/Robotics/project_a_ws/data/workbench.sqlite3")))
    parser.add_argument("--user-id")
    parser.add_argument("--model", default=os.getenv("PROJECT_A_MODEL", "qwen3:4b"))
    parser.add_argument("--init-demo", action="store_true")
    args = parser.parse_args()
    if not args.init_demo and not (args.text or "").strip():
        parser.error("請輸入指令")
    try:
        args.db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(args.db) as db:
            db.row_factory = sqlite3.Row
            initialize(db)
            if args.init_demo:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT count(*) FROM users").fetchone()[0]:
                    raise ValueError("資料庫已有使用者，未匯入示範資料。")
                seed_workbench(db)
                db.commit()
            result = execute(db, interpret(args.text, args.model), args.text, args.user_id
                             ) if args.text else {"database": str(args.db)}
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OSError, KeyError, AttributeError, TypeError, sqlite3.Error) as error:
        sys.exit(f"資料庫指令失敗：{error}")










