"""Look at the desk with the arm camera and register new items (ROS-free logic).

The chat node owns the I/O (arm photo command, camera inbox, Inventory service). This module holds
what can be tested without ROS: the fast-path phrasing, how detections are sorted into known /
already-registered / new / uncertain items, the registration payload and the spoken reply.

Vision itself is the sibling module ``project_a_llm.vision`` (Gemini). ``load_vision()`` returns it,
or, when it is not installed, a stand-in that only supports the ``PROJECT_A_VISION_FAKE`` file mode of
the same contract, so the scenario runner can exercise the flow without a network call.
"""
import json
import math
import os
import re
import threading
import time

from project_a_llm.inventory import registered_name

ACKNOWLEDGEMENT = "好的，我看一下桌面。"
DESK = "Workbrench"
PLACE_WORDS = {"Workbrench": "桌面", "Place_L": "左交付區", "Place_R": "右交付區",
               "GRIPPER": "夾爪上", "UNKNOWN": "位置待確認"}
NUMERALS = "零一兩三四五六七八九十"

# ---- fast path -------------------------------------------------------------------------------
_WAKE = r"(?:(?:jarvis|賈維斯|嘉維斯)[，,、\s]*)?"
_POLITE = r"(?:請|麻煩(?:你)?|那|好|嗯)?[，,]?(?:你)?(?:可以|能不能|能否)?(?:幫我|替我|幫忙)?(?:先|再)?"
_DESK = r"(?:工作)?(?:桌上|桌子上|桌面上?|台上|檯上|檯面上?|台面上?)|工作區(?:上)?"
_LOOK = r"(?:看一下|看一看|看看|看|瞧一下|瞧瞧|瞄一下|拍(?:一下|張照(?:片)?|個照)?(?:看看)?|掃描|掃一下|掃一掃|檢查一下|檢查|辨識一下|辨識|認一下)"
_WHAT = (r"(?:現在|目前)?(?:有(?:什麼|甚麼|哪些)(?:東西)?|多了(?:什麼|甚麼|哪些)(?:東西)?|有沒有(?:新(?:的)?)?東西|"
         r"(?:的|上的)?(?:新)?(?:東西|物品)|是什麼)?")
_REGISTER = r"(?:登記|註冊|記錄|紀錄|建檔)(?:起來|一下|進去)?"
SCAN_PATTERNS = (
    re.compile(rf"{_WAKE}{_POLITE}{_LOOK}(?:一下)?(?:{_DESK}){_WHAT}(?:吧|好嗎|嗎)?"),
    re.compile(rf"{_WAKE}{_POLITE}{_LOOK}(?:一下)?(?:桌面|工作台|工作檯|工作區)"),
    re.compile(rf"{_WAKE}{_POLITE}(?:把|將)?(?:{_DESK})(?:的|上的)?(?:新)?(?:東西|物品)(?:都|全部)?{_REGISTER}"),
    re.compile(rf"{_WAKE}{_POLITE}{_REGISTER}(?:{_DESK})(?:的|上的)?(?:新)?(?:東西|物品)"),
    # "new" things can only be answered by looking: 「桌上有什麼新東西」「桌上多了什麼」
    re.compile(rf"{_WAKE}(?:{_DESK})(?:現在|目前)?(?:有(?:什麼|甚麼|哪些)新(?:的)?(?:東西|物品)|"
               rf"有沒有新(?:的)?(?:東西|物品)|多了(?:什麼|甚麼|哪些)(?:東西)?)(?:嗎|呢)?"),
)
NOT_A_COMMAND = re.compile(r"不要|別|不用|不必|如果|假設|是否|為什麼|怎麼(?!樣)")


def desk_scan_command(text):
    """True for a clear request to look at / scan the desk (never for a plain "桌上有什麼")."""
    phrase = re.sub(r"\s+", "", str(text or "")).rstrip("。！!？?～~").lower()
    if not phrase or len(phrase) > 40 or NOT_A_COMMAND.search(phrase):
        return False
    return any(pattern.fullmatch(phrase) for pattern in SCAN_PATTERNS)


_GIVEN = re.compile(r"[，,、]?(?:它|這個|那個|這|那)?(?:叫做|叫|是)(?:一個|一支|一把|一盒|一張)?"
                    r"([\u3400-\u9fffA-Za-z0-9]{1,12}?)(?:喔|哦|啦|吧)?$")


def desk_scan_request(text):
    """(is a desk-scan request, name the speaker gave): 「把桌上的新東西登記起來，它叫剪刀」→ (True, "剪刀")."""
    if desk_scan_command(text):
        return True, ""
    phrase = re.sub(r"\s+", "", str(text or "")).rstrip("。！!？?～~")
    match = _GIVEN.search(phrase)
    if not match or match.start() == 0 or not desk_scan_command(phrase[:match.start()]):
        return False, ""
    name = registered_name(match.group(1))
    return True, ("" if name == "物品" else name)


# ---- sorting detections ----------------------------------------------------------------------
def min_confidence():
    try:
        return float(os.getenv("PROJECT_A_VISION_MIN_CONFIDENCE", "0.6"))
    except ValueError:
        return 0.6


def base_name(name):
    """「剪刀2」→「剪刀」: registered duplicates share the name stem."""
    return re.sub(r"\d+$", "", str(name or ""))


def display_name(obj):
    """Colour + name for speaking, e.g. 紅色剪刀 (no colour repeated, no colour when unknown)."""
    name = registered_name(obj.get("name"))
    color = re.sub(r"[^\u3400-\u9fff]", "", str(obj.get("color") or ""))[:4]
    if color and not color.endswith("色"):
        color += "色"
    return name if not color or name.startswith(color) or name.startswith(color[:-1]) else color + name


def _close(a, b, limit):
    return (isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)) and len(a) == 2 and len(b) == 2
            and math.hypot(a[0] - b[0], a[1] - b[1]) <= limit)


def same_registered(obj, row, xy_mm=None):
    """Is a detection the item already registered as ``row`` (name stem, colour, position)?"""
    if base_name(row.get("name")) != registered_name(obj.get("name")):
        return False
    if obj.get("color") and row.get("color") and obj["color"] != row["color"]:
        return False
    if xy_mm and row.get("xy_mm"):
        return _close(xy_mm, row["xy_mm"], 60)
    if obj.get("center_px") and row.get("center_px"):
        return _close(obj["center_px"], row["center_px"], 80)
    return True  # same name and colour on the desk, no position to tell them apart


LOOKS_LIMIT = 1.2  # measured 2026-12-20: right items cost 0.01-0.93, a 32 mm block taken for the eraser 1.89
LOOKS_MIN_CONFIDENCE = 0.8  # an outline merged with a printed line is less filled than this


def item_looks(path=None):
    """object_id -> size and colour ranges the arm learned while carrying the item ({} without them)."""
    path = os.path.expanduser(path or os.getenv("PROJECT_A_ITEM_LOOKS", "~/project_a_arm/vision/item_looks.json"))
    try:
        with open(path, encoding="utf-8") as handle:
            items = json.load(handle)["items"]
        return items if isinstance(items, dict) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def look_cost(seen, look):
    """How far an outline the arm measured is from an item's learned size and colour (0 = the same)."""
    try:
        off = [max(low - value, value - high, 0.0) for value, (low, high) in (
            (seen["length_mm"], look["length_mm"]), (seen["width_mm"], look["width_mm"]))]
        colour = math.dist(seen["signature"][:3], look["rgb"])
        return math.sqrt((off[0] / 25) ** 2 + (off[1] / 5) ** 2 + (0.8 * colour / 60) ** 2)
    except (KeyError, TypeError, ValueError):
        return None


def impostors(detections, known, plan_for, measured, looks):
    """{object_id: cost} of matches that cannot be right: the thing on the desk has another size or colour.

    Only for items recorded somewhere else; ``measured`` are the arm's own outlines of the same picture.
    """
    by_id = {row.get("object_id"): row for row in known or []}
    wrong = {}
    for obj in detections:
        oid = obj.get("match") if isinstance(obj, dict) else None
        if not oid or oid not in looks or (by_id.get(oid) or {}).get("location") in (None, DESK):
            continue
        xy = (plan_for(obj) or {}).get("xy_mm")
        near = [d for d in measured or [] if _close(xy, d.get("center_mm"), 40)
                and (d.get("confidence") or 0) >= LOOKS_MIN_CONFIDENCE]
        if near:
            cost = look_cost(min(near, key=lambda d: math.dist(xy, d["center_mm"])), looks[oid])
            if cost is not None and cost > LOOKS_LIMIT:
                wrong[oid] = round(cost, 2)
    return wrong


def classify(detections, known, registered, *, minimum=None, plan_for=None):
    """Sort detections into decisions, in the order they should be spoken.

    ``known``: current inventory rows; ``registered``: rows of already registered items with their
    vision hints (inventory ``vision_hints``); ``plan_for(obj)`` returns a grasp plan or None.
    """
    minimum = min_confidence() if minimum is None else minimum
    by_id = {row.get("object_id"): row for row in known or []}
    used = set()
    decisions = []
    for obj in detections or []:
        if not isinstance(obj, dict) or not obj.get("name"):
            continue
        confidence = obj.get("confidence")
        match = obj.get("match")
        if match in by_id and match not in used:
            used.add(match)
            row = by_id[match]
            decisions.append(dict(kind="known", object_id=match, name=row.get("name"), owner=row.get("owner"),
                                  db_location=row.get("location"), detection=obj))
            continue
        if isinstance(confidence, (int, float)) and confidence < minimum:
            decisions.append(dict(kind="uncertain", display=display_name(obj), confidence=confidence, detection=obj))
            continue
        plan = plan_for(obj) if plan_for else None
        xy_mm = plan.get("xy_mm") if isinstance(plan, dict) else None
        twin = next((row for row in registered or [] if row.get("object_id") not in used
                     and row.get("location") == DESK and same_registered(obj, row, xy_mm)), None)
        if twin is not None:
            used.add(twin["object_id"])
            decisions.append(dict(kind="duplicate", object_id=twin["object_id"], name=twin.get("name"),
                                  owner=twin.get("owner"), db_location=twin.get("location"), detection=obj))
            continue
        decisions.append(dict(kind="new", display=display_name(obj), name=registered_name(obj.get("name")),
                              plan=plan, detection=obj))
    return decisions


def register_payload(obj, plan, seen_at=None):
    """The JSON hints sent to the Inventory ``register`` action for one new detection."""
    plan = plan if isinstance(plan, dict) else {}
    graspable = plan.get("graspable") if isinstance(plan.get("graspable"), bool) else None
    return dict(name=registered_name(obj.get("name")), name_en=obj.get("name_en") or "", color=obj.get("color") or "",
                xy_mm=plan.get("xy_mm"), yaw_deg=plan.get("yaw_deg", obj.get("angle_deg")),
                width_mm=plan.get("width_mm"), graspable=graspable, center_px=obj.get("center_px"),
                size_px=obj.get("size_px"), confidence=obj.get("confidence"),
                seen_at=seen_at if seen_at is not None else time.time())


# ---- the spoken reply ------------------------------------------------------------------------
def count_word(n):
    return NUMERALS[n] if 0 <= n <= 10 else str(n)


def join(words):
    words = [w for w in words if w]
    if len(words) <= 1:
        return "".join(words)
    return "、".join(words[:-1]) + "和" + words[-1]


def place_word(location):
    return PLACE_WORDS.get(location) or (f" {location}" if location else "不明的位置")


def plain_reason(reason):
    """A grasp planner's reason in plain spoken Chinese."""
    text = str(reason or "").strip()
    if re.search(r"[\u3400-\u9fff]", text):
        # 「物體太寬（90 mm > 夾爪最大開口 80 mm）」→「太寬」: numbers are for the log, not for speech.
        plain = re.sub(r"[（(][^）)]*[）)]", "", text).removeprefix("物體").rstrip("。")
        if plain and not re.search(r"[A-Za-z_]", plain):
            return plain
        text = re.sub(r"[\u3400-\u9fff]", " ", text)
    low = text.lower()
    for keys, words in ((("wide", "width", "large", "big", "too long"), "太大，夾爪張不開"),
                        (("small", "thin", "tiny"), "太小或太薄，夾不穩"),
                        (("reach", "outside", "out of", "edge", "workspace"), "位置超出手臂能拿到的範圍"),
                        (("angle", "orientation", "yaw"), "擺放角度不好夾"),
                        (("calibrat",), "相機還沒校正")):
        if any(key in low for key in keys):
            return words
    return "大小或位置不適合夾取"


def some(words, limit=3, unit="樣", counted=True):
    """Name at most ``limit`` items; more become 「A、B等五樣」 so the reply stays short to speak."""
    words = [w for w in words if w]
    if len(words) <= limit:
        return join(words)
    return "、".join(words[:limit - 1]) + "等" + (f"{count_word(len(words))}{unit}" if counted else "")


def owned_group(items, actor, owner_names, limit=3):
    """「你的筆、橡皮擦，員工B的立可帶」: names grouped by owner, at most ``limit`` names in all."""
    order, groups = [], {}
    for d in items:
        owner = d.get("owner")
        if owner not in groups:
            order.append(owner)
            groups[owner] = []
        groups[owner].append(d.get("name") or "東西")
    if len(items) > limit:
        names = [d.get("name") or "東西" for d in items]
        return "、".join(names[:limit - 1]) + f"等{count_word(len(items))}樣已登記的東西"
    parts = []
    for owner in order:
        who = "你的" if owner == actor else f"{owner_names.get(owner, '別人')}的"
        parts.append(who + join(groups[owner]))
    return "，".join(parts)


SPOKEN_LIMIT = 90  # Chinese characters, after the acknowledgement: what can be said in one breath


def compose_reply(decisions, results, actor, owner_names, *, calibrated=True):
    """A truthful, short reply built only from what was seen and what the database accepted.

    ``results``: index in ``decisions`` → the Inventory ``register`` result (or {"error": ...}).
    Every kind of remark is one clause at most, whatever the number of items.
    """
    if not decisions:
        return "桌上現在沒有東西。"
    seen = [d for d in decisions if d["kind"] in ("known", "duplicate")]
    new = [d for d in decisions if d["kind"] == "new"]
    unsure = [d for d in decisions if d["kind"] == "uncertain"]
    listed = owned_group(seen, actor, owner_names)
    if new:
        news = some([d["display"] for d in new], counted=False)
        if listed:
            listed += f"，還有{count_word(len(new))}樣新的：{news}"
        elif unsure:
            listed = f"其中{count_word(len(new))}樣是新的：{news}"
        else:
            listed = (f"都是新的：{news}" if len(new) > 1 else f"是新的：{news}")
    if unsure:
        listed += ("，" if listed else "") + (f"另外有{count_word(len(unsure))}樣我不太確定是什麼" if listed
                                             else "但我不太確定是什麼")
    head = f"我看到桌上有{count_word(len(decisions))}樣東西"
    text = head + ("：" if not listed.startswith(("都是", "是新的", "其中", "但")) else "，") + listed + "。"

    clauses = []  # (priority, text, homeless?) - lower priority numbers are kept first
    elsewhere = [d["name"] for d in seen if d.get("db_location") and d.get("db_location") != DESK]
    if elsewhere:
        clauses.append((1, f"資料庫裡{some(elsewhere, 2)}不在桌上，我先不改登記。", False))

    registered, failed = [], []
    for index, d in enumerate(decisions):
        if d["kind"] == "new":
            result = results.get(index) or {}
            (registered if result.get("registered") else failed).append((d, result))
    homeless = [(d, r) for d, r in registered if not r.get("home_location")]
    if registered:
        slots = [r for _, r in registered if r.get("home_location")]
        clauses.append((0, "我已經登記成你的" + ("，" + "，".join(
            f"{r['name']}{'之後會收在' if i == 0 else '收在'} {r['home_location']}" for i, r in enumerate(slots))
            if slots else "") + "。", False))
        unknown = [r["name"] for _, r in homeless if r.get("graspable") is None and not r.get("zone_full")]
        refused = [(d, r) for d, r in homeless if r.get("graspable") is False]
        full = [r["name"] for _, r in homeless if r.get("graspable") is True or r.get("zone_full")]
        if unknown:
            clauses.append((1, ("相機還沒校正，" if not calibrated else f"{some(unknown, 2)}不確定能不能夾，")
                            + "先不安排收納格。", True))
        if refused:
            names = some([r["name"] for _, r in refused], 2)
            plan = refused[0][0].get("plan") if isinstance(refused[0][0].get("plan"), dict) else {}
            why = plain_reason(plan.get("reason")) + "，" if len(refused) == 1 else ""
            clauses.append((1, f"{names}{why}手臂夾不了，不安排收納格。", True))
        if full:
            clauses.append((1, f"你的收納格滿了，{some(full, 2)}先留在桌上。", True))
    if failed:
        reason = next((r.get("error") for _, r in failed if r.get("error")), "")
        clauses.append((1, f"{some([d['display'] for d, _ in failed], 2)}沒有登記成功"
                        + (f"：{reason}" if reason and len(reason) <= 20 else "") + "。", False))
    dupes = [d["name"] for d in decisions if d["kind"] == "duplicate"]
    if dupes:
        clauses.append((1 if not new else 2, f"{some(dupes, 2)}之前已經登記過了，這次不重複登記。" if not new
                        else f"{some(dupes, 2)}之前登記過，沒有重複登記。", False))
    if len(unsure) == 1:
        clauses.append((2, f"有一樣看起來像{unsure[0]['display']}，可以告訴我它是什麼嗎？我先不登記。", False))
    elif unsure:
        clauses.append((2, "不確定的東西我先不登記，可以告訴我它們是什麼嗎？", False))

    def spoken(items):
        return text + "".join(c for _, c, _ in items)
    if len(spoken(clauses)) > SPOKEN_LIMIT:
        clauses = [c for c in clauses if c[0] < 2]  # the head already says what is uncertain
    if len(spoken(clauses)) > SPOKEN_LIMIT and sum(c[2] for c in clauses) > 1:
        # One clause for every item without a slot, whatever the reasons.
        merged = (1, f"{some([r['name'] for _, r in homeless], 2)}先沒有收納格，留在桌上。", True)
        clauses = [c for c in clauses if not c[2]] + [merged]
    return spoken(clauses)


# Raw failure reason (env-var names, English errors, paths, exception text) → a short phrase that can
# be said aloud. The raw text stays in the event fields (vision_result.reason) for the dashboard.
SPOKEN_FAILURES = (
    (("沒有傳過來", "not set", "simulated camera image", "did not accept the image", "沒有傳來照片",
      "delivered"), "相機沒有傳照片過來"),
    (("太舊", "too old", "stale"), "照片太舊"),
    (("串聯沒有開啟",), "手臂沒有連線，也沒有最近的照片"),
    (("沒有完成拍照", "camera_timeout"), "手臂沒有拍成照片"),
    (("無法辨識的影像", "不是 png", "損毀", "corrupt"), "照片壞掉了，看不清楚"),
    (("gemini_api_key", "金鑰", "api key", "quota", "exhaust", "429", "額度"), "辨識服務的額度或金鑰有問題"),
    (("vision_fake", "假辨識"), "測試用的辨識資料讀不到"),
    (("time budget", "timeout", "timed out", "逾時", "deadline"), "辨識服務沒有及時回應"),
    (("connect", "network", "unreachable", "urlerror", "http", "ssl", "dns", "503", "502",
      "影像辨識失敗", "no model"), "辨識服務連不上"),
    (("格式", "json", "malformed", "parse", "decode"), "辨識結果看不懂"),
    (("沒有安裝", "not installed", "no module"), "辨識功能還沒有裝好"),
    (("資料庫", "database", "inventory", "service"), "資料庫沒有回應"),
    (("校正", "calibrat"), "相機還沒校正"),
)
ASCII_WORD = re.compile(r"[A-Za-z_]")


def spoken_failure(reason, fallback="相機或辨識服務出了問題"):
    """A short plain 繁體中文 phrase for any failure reason; never env names, paths or English text."""
    text = str(reason or "").strip()
    low = text.lower()
    for keys, phrase in SPOKEN_FAILURES:
        if any(key in low for key in keys):
            return phrase
    plain = re.sub(r"[（(][^）)]*[）)]", "", text).strip().rstrip("。，")
    if plain and re.search(r"[\u3400-\u9fff]", plain) and not ASCII_WORD.search(plain) and len(plain) <= 30:
        return plain
    return fallback


def unavailable_reply(reason):
    return f"我現在看不到桌面，{spoken_failure(reason)}。這次沒有登記任何東西。"


def spoken_reason(error, fallback="影像辨識服務暫時無法使用"):
    """Kept for callers that want a spoken phrase from an exception (see spoken_failure)."""
    return spoken_failure(error, fallback)


NOT_IDENTIFIED = "我還不確定你是誰，所以不能把桌上的東西登記給你。請已註冊的使用者再說一次。"


def memory_note(decisions, results, known, owner_names):
    """What the conversation remembers about this scan, written so later answers follow the database.

    Returns (note, database_on_desk, seen_but_recorded_elsewhere). The database is the record: an item
    the camera saw on the desk but the database keeps elsewhere stays recorded where it was (the scan
    reports the mismatch, it never moves the record), so it must not be counted as "on the desk".
    """
    def label(owner, name):
        return f"{owner_names.get(owner, owner or '沒有主人')}的{name or '東西'}"

    on_desk = [dict(object_id=row.get("object_id"), name=row.get("name"), owner=row.get("owner"))
               for row in known or [] if row.get("location") == DESK]
    listed = {item["object_id"] for item in on_desk}
    for result in results.values():
        if result.get("registered") and result.get("object_id") not in listed:
            on_desk.append(dict(object_id=result.get("object_id"), name=result.get("name"),
                                owner=result.get("owner")))
    elsewhere = [dict(object_id=d.get("object_id"), name=d.get("name"), owner=d.get("owner"),
                      db_location=d.get("db_location"))
                 for d in decisions if d["kind"] == "known" and d.get("db_location") != DESK]
    unrecorded = [d.get("display") or d.get("name") or "東西" for index, d in enumerate(decisions)
                  if d["kind"] == "uncertain" or (d["kind"] == "new" and not results.get(index, {}).get("registered"))]
    parts = ["掃描後的資料庫記錄（之後回答物品位置或「桌上有什麼」一律以此為準）："
             + ("資料庫登記在桌面的是" + "、".join(label(i["owner"], i["name"]) for i in on_desk) + "。"
                if on_desk else "資料庫裡沒有任何物品登記在桌面。")]
    if elsewhere:
        listed_elsewhere = "、".join(
            f"{label(i['owner'], i['name'])}（資料庫記在 {i['db_location'] or '未知位置'}）" for i in elsewhere)
        parts.append("相機在桌上看到、但資料庫沒有記在桌面、這次也沒有改登記的："
                     + listed_elsewhere + "；它們在資料庫裡仍在原位置，不算在桌上。")
    if unrecorded:
        parts.append("相機另外看到但沒有登記進資料庫的：" + "、".join(unrecorded) + "。")
    parts.append("之後被問到桌上有什麼或東西在哪裡，只能依資料庫回答（需要時先查詢），"
                 "可以補充相機曾看到的差異，但不要把只有相機看到的東西說成登記在桌上。")
    return "".join(parts), on_desk, elsewhere


def refresh_positions(decisions, registered_rows, plan_for, observe, emit, seen_at=None, known=()):
    """Camera-registered items seen again on the desk: keep their position fresh for the arm.

    An item whose place was lost (UNKNOWN, e.g. after a tidy that missed it) is on the desk again once
    the camera sees it there. An item recorded in a slot keeps its record.
    """
    mine = {row.get("object_id") for row in registered_rows or []}
    seen, found = [], []
    for d in decisions:
        if (d["kind"] not in ("known", "duplicate") or d.get("db_location") not in (DESK, "UNKNOWN")
                or d.get("object_id") not in mine):
            continue
        plan = plan_for(d["detection"])
        if plan and plan.get("xy_mm"):
            seen.append(dict(object_id=d["object_id"], location=DESK, xy_mm=plan["xy_mm"],
                             yaw_deg=plan.get("yaw_deg"), seen_at=seen_at))
            found.append(d)
    if not seen:
        return
    try:
        observe(json.dumps(dict(seen=seen, looked=[], mark_missing=False), ensure_ascii=False))
    except Exception as error:  # the scan's answer is still right without it
        emit("vision_refresh_failed", reason=str(error)[:200])
        return
    for d in found:
        d["db_location"] = DESK
        for row in known or ():
            if row.get("object_id") == d["object_id"]:
                row["location"] = DESK


def run_scan(actor, emit, *, take_photo, lookup_known, lookup_registered, register, vision, calibration,
             owner_names, observe=None):
    """The whole "look at the desk" turn, with every I/O step injected (the chat node passes ROS calls).

    take_photo() -> (entry|None, how, reason); lookup_known() / lookup_registered() -> rows;
    register(name, payload_json) -> Inventory register result (raises on refusal).
    Returns a receipt whose ``say`` is the complete reply. It never carries an ``error`` key: the
    outcome is always explained in ``say``.
    """
    if not actor or actor == "UNKNOWN":
        emit("identity_required", source="desk_scan")
        return dict(execution="identity_required", say=NOT_IDENTIFIED, spoken="", registered=[],
                    physical_completion=False)
    spoken = ACKNOWLEDGEMENT
    emit("delta", field="content", text=spoken)
    emit("vision_start", user_id=actor)

    def unavailable(reason):
        reason = str(reason or "")[:300]  # raw, for the dashboard; the spoken text is mapped
        emit("vision_result", ok=False, reason=reason, count=0, registered=0)
        return dict(execution="vision_unavailable", say=spoken + unavailable_reply(reason), spoken=spoken,
                    reason=reason, registered=[], physical_completion=False)

    image, how, why = take_photo()
    if image is None:
        return unavailable(why or "相機沒有傳來照片")
    try:
        known = lookup_known()
    except Exception:
        return unavailable("資料庫沒有回應")
    try:
        result = vision.detect(image["image"], image.get("mime") or "image/jpeg", known=[
            {key: row.get(key) for key in ("object_id", "name", "owner", "location")} for row in known])
    except Exception as error:  # VisionUnavailable, a malformed answer, a network failure
        return unavailable(str(error) or type(error).__name__)
    detections = result.get("objects") if isinstance(result, dict) else None
    if not isinstance(detections, list):
        return unavailable("辨識結果格式不正確")
    try:
        registered_rows = lookup_registered()
    except Exception:
        registered_rows = []

    def plan_for(obj):
        if calibration is None:
            return None
        try:
            return vision.grasp_plan(obj, calibration)
        except Exception as error:
            return dict(graspable=False, reason=str(error))

    looks, dropped = item_looks() if image.get("measured") else {}, set()
    for _ in range(2):
        not_it = impostors(detections, known, plan_for, image.get("measured"), looks)
        if not not_it:
            break
        emit("vision_match_dropped", costs=not_it)
        dropped |= set(not_it)
        # Its first choice was wrong, so things lying in a slot are no better guesses: offer only what it
        # matched to the other objects and what is on the desk or lost. The new thing then gets its own name.
        kept = {obj.get("match") for obj in detections if isinstance(obj, dict)}
        try:
            again = vision.detect(image["image"], image.get("mime") or "image/jpeg", known=[
                {key: row.get(key) for key in ("object_id", "name", "owner", "location")} for row in known
                if row.get("object_id") not in dropped
                and (row.get("object_id") in kept or row.get("location") in (DESK, "UNKNOWN"))])
            detections = again["objects"] if isinstance(again.get("objects"), list) else detections
        except Exception as error:
            emit("vision_recheck_failed", reason=str(error)[:200])
            break
    dropped |= set(impostors(detections, known, plan_for, image.get("measured"), looks)) if dropped else set()
    detections = [dict(obj, match=None) if isinstance(obj, dict) and obj.get("match") in dropped else obj
                  for obj in detections]
    decisions = classify(detections, known, registered_rows, plan_for=plan_for)
    kinds = [d["kind"] for d in decisions]
    emit("vision_result", ok=True, model=result.get("model"), elapsed_ms=result.get("elapsed_ms"),
         image_size=result.get("image_size"), photo=how, source=image.get("source"), count=len(decisions),
         names=[d.get("name") or d.get("display") for d in decisions],
         matches=[d.get("object_id") for d in decisions],
         known=kinds.count("known"), new=kinds.count("new"), duplicate=kinds.count("duplicate"),
         uncertain=kinds.count("uncertain"))
    if observe and calibration is not None:
        refresh_positions(decisions, registered_rows, plan_for, observe, emit, image.get("received_at"), known)
    results = {}
    for index, decision in enumerate(decisions):
        if decision["kind"] != "new":
            continue
        payload = register_payload(decision["detection"], decision.get("plan"), seen_at=image.get("received_at"))
        try:
            outcome = register(decision["name"], json.dumps(payload, ensure_ascii=False))
        except Exception as error:
            results[index] = {"registered": False, "error": spoken_failure(error, "資料庫拒絕登記"),
                              "detail": str(error)[:300]}
            continue
        results[index] = outcome
        emit("object_registered", object_id=outcome.get("object_id"), name=outcome.get("name"), owner=actor,
             home_location=outcome.get("home_location"), graspable=outcome.get("graspable"),
             display=decision["display"])
    reply = compose_reply(decisions, results, actor, owner_names, calibrated=calibration is not None)
    note, on_desk, elsewhere = memory_note(decisions, results, known, owner_names)
    return dict(
        note=note, database_on_desk=on_desk, seen_but_recorded_elsewhere=elsewhere,
        execution="scanned", say=spoken + reply, spoken=spoken, model=result.get("model"), photo=how,
        seen=[{key: d.get(key) for key in ("kind", "object_id", "name", "display", "owner", "db_location")
               if d.get(key) is not None} for d in decisions],
        registered=[{key: r.get(key) for key in ("object_id", "name", "home_location", "graspable")}
                    for r in results.values() if r.get("registered")],
        physical_completion=False)


# ---- vision adapter --------------------------------------------------------------------------
class VisionUnavailable(RuntimeError):
    """Raised by the stand-in when vision cannot run (mirrors vision.VisionUnavailable)."""


class _FakeCalibration:
    """Stand-in calibration: an affine pixel→millimetre map ``{"affine": [[a,b,c],[d,e,f]]}``."""

    def __init__(self, data):
        affine = data.get("affine") if isinstance(data, dict) else None
        if not (isinstance(affine, list) and len(affine) == 2 and all(len(r) == 3 for r in affine)):
            raise VisionUnavailable("相機校正檔格式不正確")
        self.affine = affine

    @classmethod
    def load(cls, path):
        with open(path, encoding="utf-8") as handle:
            return cls(json.load(handle))

    def to_table(self, x_px, y_px):
        (a, b, c), (d, e, f) = self.affine
        return a * x_px + b * y_px + c, d * x_px + e * y_px + f


class StandInVision:
    """Fake-mode-only stand-in for ``project_a_llm.vision`` (same call signatures)."""

    name = "stand-in"
    VisionUnavailable = VisionUnavailable
    Calibration = _FakeCalibration

    @staticmethod
    def detect(image, mime="image/jpeg", known=(), *, models=None, timeout=25.0):
        path = os.getenv("PROJECT_A_VISION_FAKE", "").strip()
        if not path:
            raise VisionUnavailable("視覺辨識模組還沒有安裝")
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError) as error:
            raise VisionUnavailable(f"讀不到假辨識檔：{error}") from error
        data.setdefault("model", "fake")
        data.setdefault("elapsed_ms", 0)
        return data

    @staticmethod
    def grasp_plan(obj, calibration):
        center, size = obj.get("center_px"), obj.get("size_px") or [0, 0]
        if not center:
            return dict(xy_mm=None, yaw_deg=None, width_mm=None, graspable=False, reason="no position")
        x0, y0 = calibration.to_table(*center)
        x1, y1 = calibration.to_table(center[0] + size[1], center[1])
        width = math.hypot(x1 - x0, y1 - y0)
        graspable = 5 <= width <= 80
        return dict(xy_mm=[round(x0, 1), round(y0, 1)], yaw_deg=obj.get("angle_deg"), width_mm=round(width, 1),
                    graspable=graspable, reason="" if graspable else ("too wide" if width > 80 else "too small"))


def load_vision():
    """The sibling vision module when installed, else the fake-mode stand-in."""
    try:
        from project_a_llm import vision  # noqa: PLC0415 - optional sibling module
        return vision
    except ImportError:
        return StandInVision


class StandInInbox:
    """Minimal stand-in for ``camera_inbox.CameraInbox`` (newest picture only, thread-safe)."""

    def __init__(self):
        self.condition = threading.Condition()
        self.entry = None

    def put(self, image, mime, source):
        with self.condition:
            self.entry = dict(image=bytes(image), mime=mime, source=source, received_at=time.time())
            self.condition.notify_all()
            return dict(self.entry, image=None)

    def latest(self, max_age_sec=None):
        with self.condition:
            entry = self.entry
        if entry is None or (max_age_sec is not None and time.time() - entry["received_at"] > max_age_sec):
            return None
        return dict(entry)

    def wait_newer(self, than_ts, timeout):
        deadline = time.monotonic() + max(0.0, timeout)
        with self.condition:
            while not (self.entry and self.entry["received_at"] > than_ts):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.condition.wait(remaining)
            return dict(self.entry)


def make_inbox():
    try:
        from project_a_llm.camera_inbox import CameraInbox  # noqa: PLC0415 - optional sibling module
        return CameraInbox()
    except ImportError:
        return StandInInbox()


def moved_homography(matrix, pose_from, pose_to, rz_sign=1.0):
    """Pixel -> desk mm after the camera moved with the tool between two straight-down poses (same height)."""
    turn = math.radians(rz_sign * (pose_to[5] - pose_from[5]))
    c, s = math.cos(turn), math.sin(turn)
    tx = pose_to[0] - c * pose_from[0] + s * pose_from[1]
    ty = pose_to[1] - s * pose_from[0] - c * pose_from[1]
    a, b, w = [[float(v) for v in row] for row in matrix]
    return [[c * x - s * y + tx * z for x, y, z in zip(a, b, w)],
            [s * x + c * y + ty * z for x, y, z in zip(a, b, w)], w]


def arm_view_calibration(vision, location=DESK, site_path=None):
    """Calibration of the picture the real arm's `look` takes of ``location``, from the arm's own site file.

    Returns None when the arm has no usable calibration: items are then registered without a position.
    """
    path = os.path.expanduser(site_path or os.getenv("PROJECT_A_ARM_SITE", "~/project_a_arm/tm5_site.json"))
    try:
        with open(path, encoding="utf-8") as handle:
            site = json.load(handle)
        perception = site["perception"]
        view = perception["looks"][site["areas"][location]["look"]]
        with open(os.path.join(os.path.dirname(path), os.path.expanduser(view["calibration"])),
                  encoding="utf-8") as handle:
            data = json.load(handle)
        pose, taken = view["pose"], data["pose"]
        pose = site["photo_pose"] if pose == "photo" else site["home"] if pose == "home" else pose
        if abs(pose[2] - taken[2]) > 5.0:  # another height is another scale
            return None
        matrix = moved_homography(data["matrix"], taken, pose, perception.get("rz_sign") or 1.0)
        width, height = data["image_size"]
        corners = [(0, 0), (width, 0), (width, height), (0, height)]
        plain = vision.Calibration(matrix)
        return vision.Calibration(matrix, corners, [plain.to_table(*p) for p in corners], [width, height])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return None


class CalibrationCache:
    """Load PROJECT_A_VISION_CALIBRATION once per file change; None when unset or missing."""

    def __init__(self):
        self.key, self.value, self.error = None, None, ""

    def get(self, vision):
        path = os.getenv("PROJECT_A_VISION_CALIBRATION", "").strip()
        if not path or not os.path.isfile(path):
            self.key, self.value, self.error = None, None, ""
            return None
        key = (path, os.path.getmtime(path), getattr(vision, "__name__", getattr(vision, "name", "")))
        if key != self.key:
            self.key = key
            try:
                self.value, self.error = vision.Calibration.load(path), ""
            except Exception as error:  # a broken file means "not calibrated", said aloud
                self.value, self.error = None, str(error)
        return self.value
