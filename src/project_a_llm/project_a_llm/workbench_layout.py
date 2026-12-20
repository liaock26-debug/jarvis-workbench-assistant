"""Canonical workbench locations shared by inventory, ROS and the simulator."""
import re
from unicodedata import normalize

from project_a_arm_node.protocol import (
    DEFAULT_INVENTORY, DEFAULT_USERS, DELIVERY_LOCATIONS, LEGACY_POSITION_ALIASES, LOCATION_ROWS,
    STORAGE_SLOTS, STORAGE_ZONES, VALID_LOCATIONS, WORKTOP,
)

RETIRED_USER_ID = "U_C"
DELIVERY_GROUP = "交付區"
TEMPORARY_LOCATIONS = (WORKTOP, *DELIVERY_LOCATIONS)
DEMO_USERS = DEFAULT_USERS
DEMO_OBJECTS = DEFAULT_INVENTORY
QUERY_LOCATION_IDS = ("", *VALID_LOCATIONS, *STORAGE_ZONES, DELIVERY_GROUP)
ACTION_LOCATION_IDS = ("", *VALID_LOCATIONS)
_left, _right = DELIVERY_LOCATIONS
_shelves = "；".join(
    f"{zone} 區：" + "、".join(slot for slot in STORAGE_SLOTS if slot.startswith(zone))
    for zone in STORAGE_ZONES
)
_defaults = "、".join(f"{name}（{obj}，原始格 {home}）" for obj, name, _, home in DEMO_OBJECTS)
MODEL_WORKBENCH_CONTEXT = (
    f"工作台的單件收納格為 {_shelves}。桌面 ID 是 {WORKTOP}，"
    f"左交付區是 {_left}，右交付區是 {_right}。"
    f"{'、'.join(STORAGE_ZONES)} 和「{DELIVERY_GROUP}」是查詢群組。"
    f"初始化的預設物品為 {_defaults}。這些是示範初始值；目前物品、現址、擁有者及 home_location 以本輪 Inventory 查詢結果為準。"
)

SPOKEN_SIDE_ALIASES = {
    "左": "左交付區", "左邊": "左交付區", "左側": "左交付區", "左方": "左交付區", "左交付": "左交付區",
    "前": "前交付區", "前面": "前交付區", "前方": "前交付區", "正前方": "前交付區", "前交付": "前交付區",
    "右": "右交付區", "右邊": "右交付區", "右側": "右交付區", "右方": "右交付區", "右交付": "右交付區",
}

DELIVERY_PATTERN = (
    r"(?i:Place_[LR])|"
    r"[左前右](?:側|邊|方)?(?:的)?交付區?|"
    r"交付區?[（(]?[左前右](?:側|邊|方)?[）)]?|"
    r"(?:左邊|左側|左方|前面|前方|正前方|右邊|右側|右方)"
)
DELIVERY_MENTION = re.compile(DELIVERY_PATTERN + r"|交付區")
DELIVERY_DESTINATION = re.compile(
    rf"(?:放到|放在|放去|放進|放|送到|送去|送至|送|拿到|拿去|拿至|移到|移去|搬到|搬去|擺在|擺到|交到|到|至)\s*({DELIVERY_MENTION.pattern})"
)
STORAGE_PATTERN = r"(?:工具箱|工具盒)?[ABＡＢ](?:\s*[1-4１-４]|\s*(?:區|工具箱|工具盒))?(?![A-ZＡ-Ｚ0-9０-９])"
LOCATION_PATTERN = rf"{DELIVERY_PATTERN}|交付區|{STORAGE_PATTERN}|(?i:Workbrench)|工作[檯台](?:桌面|上)?|桌面上?|桌上"
BY_CASE = {name.upper(): name for name in VALID_LOCATIONS}


def lookup_scope(value):
    """Normalize a spoken location or query group."""
    key = re.sub(r"\s+", "", normalize("NFKC", value)).upper()
    if key in BY_CASE:
        return BY_CASE[key]
    if key in LEGACY_POSITION_ALIASES:
        return LEGACY_POSITION_ALIASES[key]
    if key in ("桌上", "桌面", "桌面上", "工作台", "工作檯", "工作台上",
               "工作檯上", "工作台桌面", WORKTOP):
        return WORKTOP
    if key in SPOKEN_SIDE_ALIASES:
        side = SPOKEN_SIDE_ALIASES[key]
        return LEGACY_POSITION_ALIASES.get(side, side)
    if re.fullmatch(DELIVERY_PATTERN, key):
        side = next(side for side in "左前右" if side in key) + DELIVERY_GROUP
        return LEGACY_POSITION_ALIASES.get(side, side)
    slot = re.fullmatch(r"(?:工具箱|工具盒)?([AB][1-4])", key)
    if slot:
        return slot[1]
    match = re.fullmatch(r"(?:工具箱|工具盒)?([AB])(?:區|工具箱|工具盒)?", key)
    return match[1] if match else key


def delivery_mentions(text):
    """Return canonical delivery locations mentioned in the utterance."""
    compact = re.sub(r"\s+", "", text)
    found = {lookup_scope(match[0]) for match in DELIVERY_MENTION.finditer(compact)}
    if not found and re.fullmatch(r"(?:送到|放到|拿到|去|選)?([左前右])(?:邊|側|方)?[。！!？?]*", compact):
        side = re.fullmatch(r"(?:送到|放到|拿到|去|選)?([左前右])(?:邊|側|方)?[。！!？?]*", compact).group(1)
        found.add(lookup_scope(side + DELIVERY_GROUP))
    return found


ANY_SIDE = re.compile(r"隨機|隨便|隨意|都可以|都行|都好|哪一?(?:邊|側|個)都|你(?:自己|來|幫我)?(?:決定|選|挑|分配|安排)|看你")


def chosen_side(text):
    """The delivery area an answer settles: its ID, "any" (「左右你隨機分配」) or "" when it settles none."""
    if ANY_SIDE.search(text):
        return "any"
    sides = delivery_mentions(text) & set(DELIVERY_LOCATIONS)
    return next(iter(sides)) if len(sides) == 1 else ""


def apply_observed_delivery(text, target):
    """Fill an unqualified delivery destination while preserving an explicitly spoken side."""
    if target not in DELIVERY_LOCATIONS or delivery_mentions(text) != {DELIVERY_GROUP}:
        return text
    if re.search(r"如果|假設|不要|先別|是否|在哪|有哪些|為什麼|怎麼|如何|了嗎", text):
        return text
    destinations = list(DELIVERY_DESTINATION.finditer(text))
    if len(destinations) != 1:
        return text
    start, end = destinations[0].span(1)
    side = "左交付區" if target == _left else "右交付區"
    return text[:start] + side + text[end:]


def require_delivery_direction(target, text):
    """Reject generic, missing or conflicting delivery directions."""
    compact = re.sub(r"\s+", "", text)
    destinations = {lookup_scope(match[1]) for match in DELIVERY_DESTINATION.finditer(compact)}
    mentions = delivery_mentions(compact)
    if (
        target in (DELIVERY_GROUP, "前交付區") or "前交付區" in mentions
        or (destinations and destinations != {target})
        or (target in DELIVERY_LOCATIONS and not destinations and mentions != {target})
    ):
        raise ValueError("請明確指定左交付區（Place_L）或右交付區（Place_R）。")
