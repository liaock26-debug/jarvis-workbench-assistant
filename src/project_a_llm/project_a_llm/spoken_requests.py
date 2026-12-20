"""Everyday sentences with one clear meaning, recognised without the language model.

Pure functions (no ROS, no database). Each returns None / "" unless the whole sentence matches, so
anything unusual still goes to the model.
"""
import re

from project_a_llm.workbench_layout import DELIVERY_LOCATIONS, LOCATION_PATTERN, WORKTOP, lookup_scope

# Speech recognition writes 它 / 他 / 她 / 牠 for the same sound.
PRONOUNS = ("它", "他", "她", "牠", "這個", "那個", "這支", "那支", "這盒", "那盒")
OUT_LOCATIONS = (WORKTOP, *DELIVERY_LOCATIONS)  # places an item is "not put away" in

_AWAY = re.compile(r"(?:好(?:的)?)?(?:那)?我(?:先|要|得|要先|得先|先要)?(?:離開|出去|走開|離席|去忙)(?:一下|一會兒?|一陣子)?(?:了|囉|喔)?")
_BACK = re.compile(r"(?:好(?:的)?)?我(?:已經)?回來(?:了|囉|啦)?")
_THINGS = r"(?:東西|物品|文具)"
_PUT_AWAY = r"(?:收好|收起來|收回去?|收進去|收拾好|收拾一下|收一下|收一收|歸位|放回去|放回原位|放回原處)"
_MINE = re.compile(
    r"(?:請|麻煩)?(?:你)?(?:幫我)?(?:(?:把|將)?(?:所有)?我(?:自己)?的(?:所有|全部)?" + _THINGS
    + r"(?:都|全部|通通|全)?" + _PUT_AWAY + r"|(?:收好|收拾|整理|歸位|收)(?:一下)?我(?:自己)?的" + _THINGS + r")(?:吧|喔|謝謝)?")
_BORROW = re.compile(
    r"(?:那)?(?:我)?(?:想要|想|要|可以|可不可以|能不能|能)?(?:再)?(?:跟|向|和|找)(?:員工)?(?:[A-Za-z]|[\u3400-\u9fff]{1,4}?)"
    r"(?:再)?借(?:用)?(?:一下)?(?:他的|她的)?(?P<item>[^，,。？！?!的]{1,12}?)(?:一下)?(?:可以)?(?:嗎)?[，,。？?]*"
    r"(?:然後|再|並)?(?:請)?(?:你)?(?:幫我)?(?:把[它他她牠])?(?:拿|放|送|搬)(?:到|去|來|過來)(?P<place>" + LOCATION_PATTERN + r")(?:上)?")


def _compact(text):
    return re.sub(r"\s+", "", text or "").strip("，,。.！!")


def presence_request(text):
    """「我先離開一下」 -> "away", 「我回來了」 -> "back", anything longer -> ""."""
    phrase = _compact(text)
    return "away" if _AWAY.fullmatch(phrase) else "back" if _BACK.fullmatch(phrase) else ""


def put_away_mine(text):
    """True for 「幫我把我的東西收好」: everything of the speaker's that is out, wherever it lies."""
    return bool(_MINE.fullmatch(_compact(text)))


def borrow_command(text):
    """「我想跟員工B借筆芯盒，幫我拿到桌面」 is a carry request; the permission check happens later.

    Without this the model answered from memory that the owner had refused before, so a second,
    honest request was never asked.
    """
    match = _BORROW.fullmatch(_compact(text))
    if not match:
        return None
    place = lookup_scope(match["place"])
    if place != WORKTOP:  # a hand-over side needs the delivery checks of the normal path
        return None
    item = re.sub(r"^(?:一|1)?[支枝個件盒瓶把](?=.{2,})", "", match["item"])
    return dict(action="place", item=item, location=place, person="")


_PLACE = rf"(?P<place>(?i:{LOCATION_PATTERN}))(?:那邊|那裡|裡面|裡|上面|上)?"
_NAME = r"(?:我的)?(?P<item>(?!把|將|手臂|相機|夾爪)[^，,。？！?!的我你他]{1,12}?)"
_END = r"(?:才對|了|喔|啦|啊|欸)*"
_STATED = [re.compile(form) for form in (
    # 「筆其實在桌面」「橡皮擦現在在 A3 了」
    rf"(?:不對[，,]?)?{_NAME}(?:不在[^，,]{{1,6}}[，,])?(?:它)?(?:其實|明明|現在|目前|已經|應該|是|就|還)*(?:放|擺)?在{_PLACE}{_END}",
    # 「我剛剛把筆放到 A3 了」: the speaker did it
    rf"(?:其實)?我(?:(?:已經|剛剛|剛才|自己)+(?:把|將){_NAME}(?:放|擺|拿|移|收|換)(?:到|在|回|進){_PLACE}{_END}"
    rf"|(?:把|將){_NAME.replace('item', 'item2')}(?:放|擺|拿|移|收|換)(?:到|在|回|進){_PLACE.replace('place', 'place2')}了{_END})",
    # 「把筆的位置更正為桌面」「把筆登記在桌面」
    rf"(?:請)?(?:幫我)?(?:把|將){_NAME}(?:(?:的)?(?:位置|紀錄|記錄|現址)(?:登記|記錄|紀錄|更正|更新|改|修改|修正)|登記|記錄|紀錄|記)(?:成|為|到|在){_PLACE}{_END}",
)]


def stated_place(text):
    """The speaker says where an item lies (nothing is to be moved): the record follows at once, or None.

    Left to the model, such a sentence was sometimes answered with 「已更新」 without any update.
    """
    if re.search(r"[？?嗎呢]|為什|為何|怎麼|什麼|甚麼|哪|誰|如果|假設|是不是|是否|有沒有|應該要|預設|不要|只要", text or ""):
        return None
    for form in _STATED:
        match = form.fullmatch(_compact(text))
        if not match:
            continue
        found = match.groupdict()
        name, place = (found.get(key) or found.get(key + "2") or "" for key in ("item", "place"))
        place = lookup_scope(place)
        if name and (place in OUT_LOCATIONS or re.fullmatch(r"[AB][1-4]", place)):
            return dict(action="move", item=name, location=place, person="@me" if "我的" in text else "")
    return None


def _mentioned(text, names):
    """Item names in the text, longest first, so 「筆芯盒」 does not also count as 「筆」."""
    found = []
    for name in sorted(set(names), key=len, reverse=True):
        if name and name in text:
            found.append(name)
            text = text.replace(name, "\0")
    return found


def item_meant(groups, objects, actor):
    """The item 「它」 stands for in this speaker's own conversation, or None when that is not clear.

    ``groups`` is that speaker's history (oldest first), so the other person's items never count.
    """
    names = [o.get("name") for o in objects]
    own = {o.get("name") for o in objects if o.get("owner") == actor}
    for group in reversed(groups[-12:]):
        said = "".join(str(m.get("content") or "") for m in group if m.get("role") == "user")
        answer = "".join(str(m.get("content") or "") for m in group if m.get("role") == "assistant")
        for text in (said, answer):
            found = _mentioned(text, names)
            if len(found) > 1:
                found = [name for name in found if name in own]
            if len(found) == 1:
                rows = [o for o in objects if o.get("name") == found[0]]
                return next((o for o in rows if o.get("owner") == actor), rows[0])
            if found:
                return None  # several candidates: better ask than fetch the wrong one
    return None


# ---- questions about the speaker's own items, answered from the database alone ------------------
_PLACES = {WORKTOP: "桌面", "Place_L": "左交付區", "Place_R": "右交付區"}
_HAVE = re.compile(r"(?:請問)?我(?:現在|目前)?(?:總共|一共)?(?:擁有|有)(?:哪些|什麼|甚麼|哪幾樣)" + _THINGS + r"(?:呢|啊)?")
_ALL_AWAY = re.compile(r"(?:請問)?我的" + _THINGS + r"(?:現在|目前)?(?:都|全部|全都)?(?:已經)?(?:收好|收起來|歸位|放回去|放好)了?(?:嗎|沒有?)")
_WHERE = re.compile(r"(?P<lead>.*?)我的(?P<item>[^，,。？！?!的]{1,12}?)(?:現在|目前)?(?:放)?在(?:哪裡|哪里|哪兒|哪邊|哪一格|哪)(?:呢|啊)?")
_ASKS_MORE = re.compile(r"拿|放|搬|送|收|借|停|還給|改|登記|[？?]")


def _at(location):
    """「在 A1」/「在桌面」, or None for an item whose place is not certain."""
    if location in _PLACES:
        return "在" + _PLACES[location]
    return f"在 {location}" if re.fullmatch(r"[AB][1-4]", location or "") else None


def own_items_answer(text, actor, tool):
    """「我有哪些物品」「我的筆在哪裡」「我的東西都收好了嗎」 from the database, or None for the model.

    A lead-in such as 「等一下我要用筆簽名。先幫我查一下，」 may come before the question; it stays in the
    conversation memory. An item whose place is uncertain is left to the model to explain.
    """
    if not actor or actor == "UNKNOWN":
        return None
    phrase = re.sub(r"\s+", "", text or "").strip("，,。.！!？?")
    have, away = _HAVE.fullmatch(phrase), _ALL_AWAY.fullmatch(phrase)
    where = None if have or away else _WHERE.fullmatch(phrase)
    if where and _ASKS_MORE.search(where["lead"]):
        return None
    if not (have or away or where):
        return None
    try:
        rows = tool(dict(action="objects", item="", location="", person=""), actor).get("objects") or []
    except Exception:
        return None
    mine = [o for o in rows if o.get("owner") == actor and o.get("name")]
    if where:
        found = [o for o in mine if o["name"] == where["item"]]
        place = _at(found[0].get("location")) if len(found) == 1 else None
        return f"你的{found[0]['name']}{place}。" if place else None
    if not mine or len(mine) > 8:
        return None
    if have:
        names = [o["name"] for o in mine]
        return "你有" + ("、".join(names[:-1]) + "和" if len(names) > 1 else "") + names[-1] + "。"
    places = [(o, _at(o.get("location"))) for o in mine]
    if any(place is None for _, place in places):
        return None
    out = [(o, place) for o, place in places if o.get("location") != o.get("home_location")]
    if not out:
        return "都收好了，" + "，".join(f"{o['name']}{place}" for o, place in places) + "。"
    return "還沒有，" + "，".join(f"{o['name']}還{place}" for o, place in out) + "。"
