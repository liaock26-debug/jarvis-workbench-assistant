"""Arm API v1 wire contract validation and message builders (zero external deps)."""
import copy
import math
import time
import uuid
from collections import Counter

SCHEMA_VERSION = "1.0"
DEFAULT_ACTION_TIMEOUT_SEC = 120
PREFIX = "/project_a/arm/v1"
LEGACY_COMMAND_TOPIC = "/project_a/arm/command"

STORAGE_ZONES = ("A", "B")
STORAGE_SLOTS = tuple(f"{zone}{number}" for zone in STORAGE_ZONES for number in range(1, 5))
WORKTOP = "Workbrench"
DELIVERY_LOCATIONS = ("Place_L", "Place_R")
STORE_SOURCE_LOCATION = WORKTOP
# `store` empties the desk by default; it may also collect named items from a hand-over area.
STORE_SOURCE_LOCATIONS = (WORKTOP, *DELIVERY_LOCATIONS)
STORE_ALLOWED_TARGETS = STORAGE_SLOTS
TEAM_LOCATIONS = (*STORAGE_SLOTS, WORKTOP, *DELIVERY_LOCATIONS)
VALID_LOCATIONS = TEAM_LOCATIONS
# 2026-12-20: what was asked for decides. An item may be fetched from and put down at any place; the arm's
# camera says whether it is there and whether there is room, and the inventory follows.
PICK_ALLOWED_LOCATIONS = VALID_LOCATIONS
PLACE_ALLOWED_LOCATIONS = VALID_LOCATIONS
LOCATION_ROWS = tuple(
    (location, location[0], 1) if location in STORAGE_SLOTS else (location, location, None)
    for location in VALID_LOCATIONS
)
LEGACY_POSITION_ALIASES = {
    "工作檯桌面": WORKTOP, "工作台桌面": WORKTOP,
    "左交付區": DELIVERY_LOCATIONS[0], "右交付區": DELIVERY_LOCATIONS[1],
}

DEFAULT_LOCATION_COORDS_M = {
    WORKTOP: [0.0, -0.21, 0.04],
    DELIVERY_LOCATIONS[0]: [-0.55, -0.12, 0.04],
    DELIVERY_LOCATIONS[1]: [0.55, -0.12, 0.04],
}
# Virtual coordinates for the standalone DryRun driver.
for _zone, _center in zip(STORAGE_ZONES, (-0.22, 0.22)):
    for _number in range(1, 5):
        _row, _column = divmod(_number - 1, 2)
        DEFAULT_LOCATION_COORDS_M[f"{_zone}{_number}"] = [
            _center + (-0.06, 0.06)[_column], (0.44, 0.32)[_row], 0.04
        ]
HOME_TCP_M = [0.0, 0.28, 0.42]
DEFAULT_USERS = (("U_A", "員工A", "A"), ("U_B", "員工B", "B"))
DEFAULT_INVENTORY = (
    ("P01", "筆", "U_A", "A1"),
    ("E01", "橡皮擦", "U_A", "A4"),
    ("CT01", "立可帶", "U_B", "B1"),
    ("LEAD01", "筆芯盒", "U_B", "B2"),
)
DEMO_SLOT_OBJECTS = {obj: slot for obj, _name, _owner, slot in DEFAULT_INVENTORY}
DEMO_OBJECTS = DEMO_SLOT_OBJECTS


def migrate_position(value, object_id, *, home=False):
    if value in STORAGE_ZONES:
        slot = DEMO_SLOT_OBJECTS.get(object_id)
        if slot and slot.startswith(value):
            return slot
    if value in STORAGE_SLOTS:
        return value
    if home:
        return None
    value = LEGACY_POSITION_ALIASES.get(value, value)
    return value if value in (*VALID_LOCATIONS, "GRIPPER") else "UNKNOWN"


def migrate_inventory_positions(rows):
    planned = [
        (migrate_position(location, obj), migrate_position(home, obj, home=True), obj)
        for obj, location, home in rows
    ]
    current_counts = Counter(location for location, _, _ in planned)
    home_counts = Counter(home for _, home, _ in planned)
    return [
        ("UNKNOWN" if location in STORAGE_SLOTS and current_counts[location] > 1 else location,
         None if home in STORAGE_SLOTS and home_counts[home] > 1 else home, obj)
        for location, home, obj in planned
    ]

COMMANDS = ("pick", "place", "handover", "store", "home")
CONTROLS = (
    "stop",
    "resume",
    "abort",
    "emergency_stop",
    "reset_stop",
    "cancel",
    "reset_fault",
)
IMMEDIATE_STOP_CONTROLS = ("stop", "emergency_stop")
REQUIRED_FIELDS = {
    "pick": ("object_id", "source_location"),
    "place": ("object_id", "target_location"),
    "handover": ("object_id", "source_location", "target_location"),
    "store": (),
    "retrieve": ("object_id",),
    "home": (),
    "cancel": ("target_request_id",),
}
OPTIONAL_FIELDS = {
    "store": ("object_ids", "source_location"),
}
# Additive v1 extensions (2026-12-19), accepted only where a caller opts in or the field is optional:
# - "photo": move to the taught photo pose above the desk and trigger the eye-in-hand camera
#   (validate_message(..., allow_photo=True)); the picture travels out of band to the chat node.
# - "hints": optional vision hints for an object the arm was never taught (registered from a photo).
PHOTO_COMMAND = "photo"
PHOTO_LOCATIONS = ("Workbrench",)
HINT_COMMANDS = ("pick", "place", "handover", "store", "look")
HINT_FIELDS = ("name_en", "xy_mm", "yaw_deg", "width_mm", "signature", "signature_version", "size_mm")
# Additive v1 extension (2026-12-20 night): "look" -- the real arm photographs areas and returns what its
# local detector sees per area (validate_message(..., allow_look=True)); optional "location" (an area or
# "ALL") and "forward_photo" (also send the picture to the laptop's camera inbox).
LOOK_COMMAND = "look"
LOOK_ALL = "ALL"
INJECTABLE_FAULTS = (
    "none",
    "object_not_found",
    "wrong_object_in_slot",
    "camera_timeout",
    "grasp_failed",
    "place_verification_failed",
    "singularity",
    "control_deviation",
    "unknown_worktop_object",
)

LAN_HEADER = "X-Project-A-Arm"
LAN_TOKEN_HEADER = "X-Arm-Token"


class ProtocolError(ValueError):
    """Structured error mapped directly to ARM_API_V1 rejection codes."""

    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def validate_world_positions(objects):
    if not isinstance(objects, dict) or any(
        not isinstance(obj, str) or not obj.strip() or len(obj) > 128
        or location not in (*VALID_LOCATIONS, "UNKNOWN")
        for obj, location in objects.items()
    ):
        raise ValueError("World requires object IDs and canonical locations")
    slots = [location for location in objects.values() if location in STORAGE_SLOTS]
    if len(slots) != len(set(slots)):
        raise ValueError("A storage slot can contain only one object")


def require_finite(value, low, high, name):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not low <= value <= high
    ):
        raise ProtocolError("INVALID_REQUEST", f"{name} must be {low}..{high}")
    return float(value)


def validate_zone_constraints(data, valid_locations=VALID_LOCATIONS):
    """Known places only, and never a blind sweep of a hand-over area. Any place may be source or target."""
    cmd = data["command"]
    for key in ("source_location", "target_location"):
        if key in data and data[key] not in valid_locations:
            raise ProtocolError("UNKNOWN_LOCATION", data[key])
    if cmd == "store" and "source_location" in data:
        src = data["source_location"]
        if src not in STORE_SOURCE_LOCATIONS:
            raise ProtocolError(
                "INVALID_ZONE", f"store source_location must be Workbrench, Place_L, or Place_R, got {src}")
        if src != WORKTOP and not data.get("object_ids"):
            # People put their own things there: never sweep a hand-over area, only collect named items.
            raise ProtocolError("INVALID_REQUEST", "store from a hand-over area needs object_ids")


def _validate_hint(hint):
    if not isinstance(hint, dict) or set(hint) - set(HINT_FIELDS):
        raise ProtocolError("INVALID_REQUEST", "hints may contain only " + ", ".join(HINT_FIELDS))
    name = hint.get("name_en")
    if name is not None and (not isinstance(name, str) or len(name) > 64):
        raise ProtocolError("INVALID_REQUEST", "hints.name_en must be a string of up to 64 characters")
    xy = hint.get("xy_mm")
    if xy is not None:
        if not isinstance(xy, list) or len(xy) != 2:
            raise ProtocolError("INVALID_REQUEST", "hints.xy_mm must be [x_mm, y_mm]")
        for value in xy:
            require_finite(value, -5000, 5000, "hints.xy_mm")
    for key, low, high in (("yaw_deg", -360, 360), ("width_mm", 0, 1000)):
        if hint.get(key) is not None:
            require_finite(hint[key], low, high, "hints." + key)
    sig = hint.get("signature")  # opaque appearance vector; its meaning is named by signature_version
    if sig is not None:
        if not isinstance(sig, list) or not 1 <= len(sig) <= 64:
            raise ProtocolError("INVALID_REQUEST", "hints.signature must be a list of 1..64 numbers")
        for value in sig:
            require_finite(value, -1e6, 1e6, "hints.signature")
    version = hint.get("signature_version")
    if version is not None and (not isinstance(version, str) or not 0 < len(version) <= 32):
        raise ProtocolError("INVALID_REQUEST", "hints.signature_version must be a short string")
    size = hint.get("size_mm")
    if size is not None:
        if not isinstance(size, list) or len(size) != 2:
            raise ProtocolError("INVALID_REQUEST", "hints.size_mm must be [length_mm, width_mm]")
        for value in size:
            require_finite(value, 0, 1000, "hints.size_mm")


def validate_hints(hints, cmd):
    """Optional grasp hints: one object for pick/place/handover, {object_id: hint} for store and look."""
    if cmd not in HINT_COMMANDS:
        raise ProtocolError("INVALID_REQUEST", f"Unexpected hints for {cmd}")
    if cmd in ("store", "look"):
        if not isinstance(hints, dict) or len(hints) > 32 or any(
                not isinstance(key, str) or not key.strip() or len(key) > 128 for key in hints):
            raise ProtocolError("INVALID_REQUEST", "store hints must map up to 32 object IDs to hints")
        for hint in hints.values():
            _validate_hint(hint)
    else:
        _validate_hint(hints)


def validate_message(data, control=False, *, allow_retrieve=False, enforce_zones=True, allow_photo=False,
                     allow_look=False):
    """Validate an incoming ARM_API_V1 command or control dictionary."""
    if not isinstance(data, dict):
        raise ProtocolError("INVALID_REQUEST", "JSON object required")
    allowed = {"schema_version", "request_id", "command", "sent_at"}
    if control:
        allowed |= {"target_request_id"}
    else:
        allowed |= {
            "object_id",
            "object_ids",
            "source_location",
            "target_location",
            "timeout_sec",
            "user_id",
            "hints",
        }
        if allow_photo or allow_look:
            allowed |= {"location"}
        if allow_look:
            allowed |= {"forward_photo"}
    extra = set(data) - allowed
    if extra:
        raise ProtocolError("INVALID_REQUEST", "Unknown fields: " + ", ".join(sorted(extra)))
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ProtocolError("UNSUPPORTED_VERSION", "schema_version must be 1.0")
    for key in ("request_id", "command"):
        val = data.get(key)
        if not isinstance(val, str) or not val.strip() or len(val) > 128:
            raise ProtocolError("INVALID_REQUEST", f"Invalid {key}")
    require_finite(data.get("sent_at"), 0, 1e12, "sent_at")
    valid_commands = CONTROLS if control else (*COMMANDS, "retrieve") if allow_retrieve else COMMANDS
    if allow_photo and not control:
        valid_commands = (*valid_commands, PHOTO_COMMAND)
    if allow_look and not control:
        valid_commands = (*valid_commands, LOOK_COMMAND)
    cmd = data["command"]
    if cmd not in valid_commands:
        raise ProtocolError("INVALID_COMMAND", f"Unsupported command: {cmd}")
    required = REQUIRED_FIELDS.get(cmd, ())
    optional = OPTIONAL_FIELDS.get(cmd, ())
    for key in required:
        val = data.get(key)
        if not isinstance(val, str) or not val.strip() or len(val) > 128:
            raise ProtocolError("INVALID_REQUEST", f"Missing/invalid {key}")
    for key in ("object_id", "object_ids", "source_location", "target_location", "target_request_id"):
        if key in data and key not in required and key not in optional:
            raise ProtocolError("INVALID_REQUEST", f"Unexpected {key} for {cmd}")
    if "location" in data and cmd not in (PHOTO_COMMAND, LOOK_COMMAND):
        raise ProtocolError("INVALID_REQUEST", f"Unexpected location for {cmd}")
    if "forward_photo" in data and (cmd != LOOK_COMMAND or not isinstance(data["forward_photo"], bool)):
        raise ProtocolError("INVALID_REQUEST", "forward_photo is a boolean for look only")
    if cmd == LOOK_COMMAND and data.get("location", LOOK_ALL) not in (*VALID_LOCATIONS, LOOK_ALL):
        raise ProtocolError("UNKNOWN_LOCATION", "look location must be a known area or ALL")
    if cmd == PHOTO_COMMAND and data.get("location") not in PHOTO_LOCATIONS:
        raise ProtocolError("UNKNOWN_LOCATION", "photo location must be Workbrench")
    if "hints" in data:
        validate_hints(data["hints"], cmd)
    out = copy.deepcopy(data)
    if "object_ids" in out:
        ids = out["object_ids"]
        if not isinstance(ids, list) or len(ids) > 32:
            raise ProtocolError("INVALID_REQUEST", "object_ids must be a list of up to 32 IDs")
        cleaned = []
        seen = set()
        for item in ids:
            if not isinstance(item, str) or not item.strip() or len(item) > 128:
                raise ProtocolError("INVALID_REQUEST", "Each object_ids entry must be a non-empty string")
            oid = item.strip()
            if oid in seen:
                raise ProtocolError("INVALID_REQUEST", f"Duplicate object_id in object_ids: {oid}")
            seen.add(oid)
            cleaned.append(oid)
        out["object_ids"] = cleaned
    if not control:
        require_finite(out.get("timeout_sec", DEFAULT_ACTION_TIMEOUT_SEC), 1, 300, "timeout_sec")
        user_id = out.get("user_id", "")
        if not isinstance(user_id, str) or len(user_id) > 64:
            raise ProtocolError("INVALID_REQUEST", "Invalid user_id")
        if enforce_zones:
            validate_zone_constraints(out)
    return out


def build_command(
    command,
    object_id=None,
    source_location=None,
    target_location=None,
    object_ids=None,
    timeout_sec=DEFAULT_ACTION_TIMEOUT_SEC,
    user_id="",
    request_id=None,
    sent_at=None,
):
    """Construct a valid ARM_API_V1 action command payload."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "request_id": request_id or str(uuid.uuid4()),
        "command": command,
        "sent_at": time.time() if sent_at is None else float(sent_at),
        "timeout_sec": timeout_sec,
    }
    if user_id:
        payload["user_id"] = user_id
    if object_id is not None:
        payload["object_id"] = object_id
    if object_ids is not None:
        payload["object_ids"] = list(object_ids)
    if source_location is not None:
        payload["source_location"] = source_location
    if target_location is not None:
        payload["target_location"] = target_location
    return validate_message(payload, control=False)


def build_control(command, target_request_id=None, request_id=None, sent_at=None):
    """Construct a valid ARM_API_V1 control payload."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "request_id": request_id or str(uuid.uuid4()),
        "command": command,
        "sent_at": time.time() if sent_at is None else float(sent_at),
    }
    if target_request_id is not None:
        payload["target_request_id"] = target_request_id
    return validate_message(payload, control=True)
