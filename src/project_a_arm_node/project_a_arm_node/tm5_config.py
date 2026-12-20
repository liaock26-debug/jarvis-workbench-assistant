"""Load and validate the ONE site config file for the real TM5 arm (zero ROS deps).

Every site-specific number lives in this file: robot IP, driver service names, taught poses,
approach heights, workspace box, gripper IO, speeds, home / photo poses and timeouts.  `load_config`
refuses an out-of-range file with a message that says which key is wrong, so a typo is caught on the
laptop instead of on the robot.

Poses are `[X, Y, Z, Rx, Ry, Rz]`: X/Y/Z in millimetres, Rx/Ry/Rz in degrees, in the robot BASE frame
(TMflow "Base: RobotBase", tool = the gripper TCP that was used when the point was taught) -- exactly
what `arm_teach` records from the live robot.

Partial teaching is allowed: a location that is neither taught nor interpolated is listed in
cfg["untaught"]; the driver refuses tasks that need it (LOCATION_NOT_TAUGHT, spoken-friendly) instead
of crashing.  Only `home` is mandatory.  `interpolate: [["A1","A4"], ["B1","B4"]]` fills the slots
between two taught end points of a row linearly; a slot taught explicitly always wins.
"""
import copy
import json
import math
from pathlib import Path

from project_a_arm_node.protocol import DELIVERY_LOCATIONS, STORAGE_SLOTS, WORKTOP

SCHEMA = "project_a_tm5_config/1"
ALL_LOCATIONS = (*STORAGE_SLOTS, WORKTOP, *DELIVERY_LOCATIONS)
MULTI_SPOT_LOCATIONS = (WORKTOP, *DELIVERY_LOCATIONS)
MODULES = {"end_effector": 1, "control_box": 0}
SENSOR_MODULES = ("end_effector", "control_box")
MOTION_TYPES = ("PTP_T", "LINE_T")
TRANSIT_TYPES = MOTION_TYPES
PAUSE_METHODS = ("stop_and_reissue", "tm_pause")
PERCEPTION_LEVELS = ("off", "verify", "areas")
INTERFACES = ("send_script", "set_positions")

# Hard ceilings independent of the site file (a TM5-900 reaches ~900 mm; nothing here needs more).
HARD_LIMIT_MM = 1300.0
MAX_LINE_SPEED_MPS = 0.5
MAX_PTP_PERCENT = 60.0

DEFAULTS = {
    "schema": SCHEMA,
    "operator_verified": False,
    "robot_ip": None,
    "driver": {
        # send_script = TMscript strings over tm_msgs/srv/SendScript (what hw3_team16 ran on the lab PC);
        # set_positions = tm_msgs/srv/SetPositions (kept as an alternative, not proven on the lab PC).
        "interface": "send_script",
        "send_script": "/send_script",
        "set_positions": "/set_positions",
        "set_io": "/set_io",
        "set_event": "/set_event",
        "feedback": "/feedback_states",
        "service_timeout_sec": 5.0,
        "feedback_stale_sec": 2.0,
        "stop_level": -1,
    },
    "frame": "robot_base",
    "units": "mm_deg",
    "workspace_limits_mm": None,
    "transit_z_mm": None,
    "approach_height_mm": 80.0,
    "grasp_z_offset_mm": 0.0,
    "place_release_offset_mm": 3.0,
    "home": None,
    "photo_pose": None,
    "locations": {},
    "interpolate": [],
    "items": {},
    "gripper": {
        "module": "end_effector",
        "pin": None,
        "close_state": None,
        "close_wait_sec": 1.0,
        "open_wait_sec": 1.0,
        "check_output_feedback": False,
        "use_grasp_sensor": False,
        "grasp_sensor": None,
    },
    "motion": {
        "transit_type": "PTP_T",
        "vertical_type": "PTP_T",
        "line_speed_mps": 0.03,
        "ptp_speed_percent": 10.0,
        "first_run": True,
        "first_run_line_mps": 0.01,
        "first_run_ptp_percent": 5.0,
        "first_run_scale": None,
        "acc_time_sec": 0.2,
        "blend_percent": 0,
        "move_timeout_sec": 120.0,
        "settle_sec": 0.4,
        "still_mm": 0.5,
        "pose_tolerance_mm": 6.0,
        "check_orientation": False,
        "pose_tolerance_deg": 5.0,
        "pause_method": "stop_and_reissue",
    },
    "safety": {
        "require_operator_arm": True,
        "require_home_at_start": True,
        "require_project_run": False,
        "max_pose_jump_mm": 900.0,
    },
    "photo": {
        "enabled": False,
        "method": "vision_job",
        "vision_job": "job1",
        "image_topic": "/techman_image",
        "image_timeout_sec": 12.0,
        "inbox_url": None,
        "save_dir": "~/project_a_photos",
        "trigger": None,
        "capture_wait_sec": 1.0,
    },
    "vision_hints": {
        "enabled": False,
        "desk_z_mm": None,
        "default_rx_ry": [180.0, 0.0],
    },
    "state_file": None,
    # A location name is also an AREA: a polygon on the desk (base mm) plus the pose the camera looks from.
    # Missing polygons default to a rectangle around the taught pose(s) (perception.area_half_size_mm).
    "areas": {},
    "perception": {
        "level": "off",               # off = taught points only (default, unchanged) | verify | areas
        "after_pick_only": False,     # economy for verify: only the look after the pick
        # Camera viewpoints.  Each has its own pose, desk homography (pixel -> base mm) and empty-bench photo,
        # all written by `start.sh vision-*`.  Paths are relative to the site config file.
        "looks": {"main": {"pose": "photo", "calibration": "vision/main_calibration.json",
                           "reference_image": "vision/main_reference.png"}},
        "default_look": "main",
        "save_dir": "vision/shots",   # every look's picture (debugging); null = keep none
        "area_half_size_mm": [35.0, 35.0],
        "present_radius_mm": 30.0,    # a detection this close to the expected point means "it is there"
        "match_max_distance": 60.0,   # colour-signature distance accepted as "the same item"
        "min_area_mm2": 150.0,
        "threshold": 40,
        "settle_sec": 0.3,
        "retry_grasp": 1,
        "check_target_full": True,    # areas: look at the desk / hand-over area for a free spot before the pick;
                                      # false = never look, use the taught spot beside what the arm put there itself
        "return_if_target_full": True,  # target found full AFTER the pick: put the item back at its source
        "place_clearance_mm": 15.0,
        "grasp": {
            "yaw_offset_deg": 0.0,    # tool Rz minus finger-closing direction, measured once on site
            "max_width_mm": 60.0,
            "min_width_mm": 3.0,
            "border_keepout_mm": 5.0,
            "neighbour_clearance_mm": 15.0,
            "height_band_mm": [-5.0, 40.0],
        },
    },
}


class ConfigError(ValueError):
    """Raised with a human-readable path to the first wrong key."""


def _deep_merge(base, patch):
    out = copy.deepcopy(base)
    for key, value in patch.items():
        if key.startswith("_"):
            continue  # "_comment" / "_help" keys are documentation only
        if isinstance(value, dict) and isinstance(out.get(key), dict) and key not in ("locations", "items", "areas"):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _num(value, low, high, path):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ConfigError(f"{path} must be a number, got {value!r}")
    if not low <= value <= high:
        raise ConfigError(f"{path} must be {low}..{high}, got {value}")
    return float(value)


def _pose(value, path):
    if not isinstance(value, list) or len(value) != 6:
        raise ConfigError(f"{path} must be [X, Y, Z, Rx, Ry, Rz] (6 numbers, mm / deg), got {value!r}")
    xyz = [_num(v, -HARD_LIMIT_MM, HARD_LIMIT_MM, f"{path}[{i}] (mm)") for i, v in enumerate(value[:3])]
    rot = [_num(v, -360.0, 360.0, f"{path}[{i + 3}] (deg)") for i, v in enumerate(value[3:])]
    if all(abs(v) < 2.0 for v in xyz) and any(v != 0 for v in xyz):
        raise ConfigError(f"{path} looks like metres ({xyz}); write millimetres as the pendant shows")
    return xyz + rot


def inside_limits(pose, limits):
    return all(limits[axis][0] <= pose[i] <= limits[axis][1] for i, axis in enumerate("xyz"))


def lerp_angle(a, b, t):
    d = (b - a + 180.0) % 360.0 - 180.0
    v = a + d * t
    return (v + 180.0) % 360.0 - 180.0 if abs(v) > 180.0 else v


def interpolate_pose(p0, p1, t):
    return [a + (b - a) * t for a, b in zip(p0[:3], p1[:3])] + [lerp_angle(a, b, t) for a, b in zip(p0[3:], p1[3:])]


def _sensor(value, path):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ConfigError(f"{path} must be null or {{module, pin, active}}")
    module = value.get("module")
    if module not in SENSOR_MODULES:
        raise ConfigError(f"{path}.module must be one of {SENSOR_MODULES}")
    pin = value.get("pin")
    if type(pin) is not int or not 0 <= pin < 16:
        raise ConfigError(f"{path}.pin must be an integer 0..15")
    active = value.get("active")
    if active not in (0, 1) or isinstance(active, bool):
        raise ConfigError(f"{path}.active must be 0 or 1")
    return {"module": module, "pin": pin, "active": active}


def _bool(container, key, path):
    if type(container[key]) is not bool:
        raise ConfigError(f"{path}.{key} must be true or false")


def _row_slots(start, end):
    """Slots strictly between two slots of the same row (A1..A4 -> A2, A3)."""
    if start[0] != end[0] or start[1:] == end[1:]:
        raise ConfigError(f"interpolate {start}-{end}: both ends must be in the same row (e.g. A1 and A4)")
    i0, i1 = int(start[1:]), int(end[1:])
    step = 1 if i1 > i0 else -1
    return [(f"{start[0]}{i}", (i - i0) / (i1 - i0)) for i in range(i0 + step, i1, step)]


def _locations(cfg, limits):
    locations = cfg["locations"]
    if not isinstance(locations, dict):
        raise ConfigError("locations must map location IDs to taught poses")
    unknown = sorted(set(locations) - set(ALL_LOCATIONS) - {k for k in locations if k.startswith("_")})
    if unknown:
        raise ConfigError(f"locations has unknown IDs {unknown}; allowed: {', '.join(ALL_LOCATIONS)}")
    norm = {}
    for loc in ALL_LOCATIONS:
        entry = locations.get(loc)
        if entry is None:
            continue
        if isinstance(entry, list):
            entry = {"pose": entry}
        if not isinstance(entry, dict):
            raise ConfigError(f"locations.{loc} must be a pose list or {{pose|spots, approach_height_mm}}")
        if entry.get("pose") is None and not entry.get("spots"):
            continue  # an empty entry (e.g. only a _status note) means "not taught yet"
        approach = _num(entry.get("approach_height_mm", cfg["approach_height_mm"]), 20, 300,
                        f"locations.{loc}.approach_height_mm")
        zoff = _num(entry.get("grasp_z_offset_mm", cfg["grasp_z_offset_mm"]), -30, 100,
                    f"locations.{loc}.grasp_z_offset_mm")
        if loc in MULTI_SPOT_LOCATIONS:
            spots = entry.get("spots")
            if spots is None and "pose" in entry:
                spots = [entry["pose"]]
            if not isinstance(spots, list) or not spots or len(spots) > 8:
                raise ConfigError(f"locations.{loc}.spots must be a list of 1..8 poses")
            poses = [_pose(p, f"locations.{loc}.spots[{i}]") for i, p in enumerate(spots)]
        else:
            if "spots" in entry:
                raise ConfigError(f"locations.{loc} is a storage slot: give one 'pose', not 'spots'")
            poses = [_pose(entry.get("pose"), f"locations.{loc}.pose")]
        norm[loc] = {"poses": poses, "approach_height_mm": approach, "grasp_z_offset_mm": zoff,
                     "interpolated": False}

    pairs = cfg["interpolate"] or []
    if not isinstance(pairs, list):
        raise ConfigError('interpolate must be a list like [["A1", "A4"], ["B1", "B4"]]')
    for pair in pairs:
        if not (isinstance(pair, list) and len(pair) == 2 and all(p in STORAGE_SLOTS for p in pair)):
            raise ConfigError(f'interpolate entry {pair!r} must be two storage slots like ["A1", "A4"]')
        start, end = pair
        missing = [p for p in pair if p not in norm or norm[p]["interpolated"]]
        if missing:
            continue  # end points not taught yet: the in-between slots stay untaught
        for slot, t in _row_slots(start, end):
            if slot in norm:
                continue  # explicitly taught slot overrides the interpolation
            a, b = norm[start], norm[end]
            norm[slot] = {
                "poses": [interpolate_pose(a["poses"][0], b["poses"][0], t)],
                "approach_height_mm": min(a["approach_height_mm"], b["approach_height_mm"]),
                "grasp_z_offset_mm": max(a["grasp_z_offset_mm"], b["grasp_z_offset_mm"]),
                "interpolated": True,
                "from": [start, end],
            }

    for loc, entry in norm.items():
        for i, pose in enumerate(entry["poses"]):
            if not inside_limits(pose, limits):
                raise ConfigError(f"locations.{loc} pose #{i} {[round(v, 1) for v in pose[:3]]} is outside "
                                  "workspace_limits_mm")
            hover_z = max(pose[2] + entry["approach_height_mm"], cfg["transit_z_mm"])
            if hover_z > limits["z"][1]:
                raise ConfigError(f"locations.{loc} pose #{i}: approach height {hover_z} mm exceeds z max")
    return norm


def validate_config(raw):
    """Return a normalized config dict or raise ConfigError naming the bad key."""
    if not isinstance(raw, dict):
        raise ConfigError("config must be a JSON object")
    if raw.get("_validated"):
        return raw
    if raw.get("schema") != SCHEMA:
        raise ConfigError(f"schema must be {SCHEMA!r}")
    cfg = _deep_merge(DEFAULTS, raw)
    if cfg["frame"] != "robot_base" or cfg["units"] != "mm_deg":
        raise ConfigError("frame must be 'robot_base' and units 'mm_deg' (poses as shown on the pendant)")
    if type(cfg["operator_verified"]) is not bool:
        raise ConfigError("operator_verified must be true or false")

    ip = cfg["robot_ip"]
    parts = ip.split(".") if isinstance(ip, str) else []
    if len(parts) != 4 or not all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
        raise ConfigError(f"robot_ip must be an IPv4 address like 192.168.50.108, got {ip!r}")

    drv = cfg["driver"]
    if drv["interface"] not in INTERFACES:
        raise ConfigError(f"driver.interface must be one of {INTERFACES}")
    for key in ("send_script", "set_positions", "set_io", "set_event", "feedback"):
        if not isinstance(drv[key], str) or not drv[key].strip("/"):
            raise ConfigError(f"driver.{key} must be a ROS topic/service name")
    drv["service_timeout_sec"] = _num(drv["service_timeout_sec"], 0.2, 30, "driver.service_timeout_sec")
    drv["feedback_stale_sec"] = _num(drv["feedback_stale_sec"], 0.2, 5, "driver.feedback_stale_sec")
    if type(drv["stop_level"]) is not int or not -1 <= drv["stop_level"] <= 2:
        raise ConfigError("driver.stop_level must be -1 (StopAndClearBuffer()), 0, 1 or 2")

    lim = cfg["workspace_limits_mm"]
    if not isinstance(lim, dict):
        raise ConfigError("workspace_limits_mm must be {x:[min,max], y:[min,max], z:[min,max]} in mm")
    limits = {}
    for axis in "xyz":
        pair = lim.get(axis)
        if not isinstance(pair, list) or len(pair) != 2:
            raise ConfigError(f"workspace_limits_mm.{axis} must be [min, max]")
        lo = _num(pair[0], -HARD_LIMIT_MM, HARD_LIMIT_MM, f"workspace_limits_mm.{axis}[0]")
        hi = _num(pair[1], -HARD_LIMIT_MM, HARD_LIMIT_MM, f"workspace_limits_mm.{axis}[1]")
        if not lo < hi:
            raise ConfigError(f"workspace_limits_mm.{axis} min must be below max")
        limits[axis] = [lo, hi]
    cfg["workspace_limits_mm"] = limits

    cfg["approach_height_mm"] = _num(cfg["approach_height_mm"], 20, 300, "approach_height_mm")
    cfg["grasp_z_offset_mm"] = _num(cfg["grasp_z_offset_mm"], -30, 100, "grasp_z_offset_mm")
    cfg["place_release_offset_mm"] = _num(cfg["place_release_offset_mm"], 0, 30, "place_release_offset_mm")
    if cfg["home"] is None:
        raise ConfigError("home is missing: teach it first (arm_teach home) -- it is the only mandatory pose")
    cfg["home"] = _pose(cfg["home"], "home")
    if not inside_limits(cfg["home"], limits):
        raise ConfigError(f"home {cfg['home'][:3]} is outside workspace_limits_mm")
    if cfg["transit_z_mm"] is None:
        cfg["transit_z_mm"] = cfg["home"][2]
    cfg["transit_z_mm"] = _num(cfg["transit_z_mm"], limits["z"][0], limits["z"][1], "transit_z_mm")

    cfg["locations"] = _locations(cfg, limits)
    cfg["untaught"] = [loc for loc in ALL_LOCATIONS if loc not in cfg["locations"]]

    items = cfg["items"]
    if not isinstance(items, dict):
        raise ConfigError('items must map object IDs to {"grasp_z_offset_mm": .., "approach_height_mm": ..}')
    norm_items = {}
    for oid, entry in items.items():
        if oid.startswith("_"):
            continue
        if not isinstance(entry, dict):
            raise ConfigError(f"items.{oid} must be an object")
        norm_items[oid] = {}
        if "grasp_z_offset_mm" in entry:
            norm_items[oid]["grasp_z_offset_mm"] = _num(entry["grasp_z_offset_mm"], -30, 100,
                                                        f"items.{oid}.grasp_z_offset_mm")
        if "approach_height_mm" in entry:
            norm_items[oid]["approach_height_mm"] = _num(entry["approach_height_mm"], 20, 300,
                                                         f"items.{oid}.approach_height_mm")
    cfg["items"] = norm_items

    if cfg["photo_pose"] is not None:
        cfg["photo_pose"] = _pose(cfg["photo_pose"], "photo_pose")
        if not inside_limits(cfg["photo_pose"], limits):
            raise ConfigError("photo_pose is outside workspace_limits_mm")

    grip = cfg["gripper"]
    if grip["module"] not in MODULES:
        raise ConfigError(f"gripper.module must be one of {list(MODULES)}")
    if type(grip["pin"]) is not int or not 0 <= grip["pin"] < 16:
        raise ConfigError("gripper.pin must be the digital-output pin number 0..15 (measured on site)")
    if grip["close_state"] not in (0, 1) or isinstance(grip["close_state"], bool):
        raise ConfigError("gripper.close_state must be 1 (DO on = close) or 0 (DO off = close)")
    grip["close_wait_sec"] = _num(grip["close_wait_sec"], 0.1, 5, "gripper.close_wait_sec")
    grip["open_wait_sec"] = _num(grip["open_wait_sec"], 0.1, 5, "gripper.open_wait_sec")
    _bool(grip, "check_output_feedback", "gripper")
    _bool(grip, "use_grasp_sensor", "gripper")
    grip["grasp_sensor"] = _sensor(grip["grasp_sensor"], "gripper.grasp_sensor")
    if grip["use_grasp_sensor"] and grip["grasp_sensor"] is None:
        raise ConfigError("gripper.use_grasp_sensor is true but gripper.grasp_sensor is null")

    mot = cfg["motion"]
    for key in ("transit_type", "vertical_type"):
        if mot[key] not in MOTION_TYPES:
            raise ConfigError(f"motion.{key} must be one of {MOTION_TYPES}")
    if mot["pause_method"] not in PAUSE_METHODS:
        raise ConfigError(f"motion.pause_method must be one of {PAUSE_METHODS}")
    mot["line_speed_mps"] = _num(mot["line_speed_mps"], 0.002, MAX_LINE_SPEED_MPS, "motion.line_speed_mps (m/s)")
    mot["ptp_speed_percent"] = _num(mot["ptp_speed_percent"], 0.5, MAX_PTP_PERCENT, "motion.ptp_speed_percent (%)")
    _bool(mot, "first_run", "motion")
    if mot["first_run_scale"] is not None:  # legacy form: first-run = demo speed * scale
        scale = _num(mot["first_run_scale"], 0.05, 1, "motion.first_run_scale")
        mot["first_run_line_mps"] = mot["line_speed_mps"] * scale
        mot["first_run_ptp_percent"] = mot["ptp_speed_percent"] * scale
    mot["first_run_line_mps"] = _num(mot["first_run_line_mps"], 0.002, MAX_LINE_SPEED_MPS,
                                     "motion.first_run_line_mps (m/s)")
    mot["first_run_ptp_percent"] = _num(mot["first_run_ptp_percent"], 0.5, MAX_PTP_PERCENT,
                                        "motion.first_run_ptp_percent (%)")
    mot["acc_time_sec"] = _num(mot["acc_time_sec"], 0.05, 3, "motion.acc_time_sec (seconds, not ms)")
    if type(mot["blend_percent"]) is not int or not 0 <= mot["blend_percent"] <= 100:
        raise ConfigError("motion.blend_percent must be an integer 0..100")
    mot["move_timeout_sec"] = _num(mot["move_timeout_sec"], 3, 300, "motion.move_timeout_sec")
    mot["settle_sec"] = _num(mot["settle_sec"], 0.05, 3, "motion.settle_sec")
    mot["still_mm"] = _num(mot["still_mm"], 0.05, 5, "motion.still_mm")
    mot["pose_tolerance_mm"] = _num(mot["pose_tolerance_mm"], 0.5, 20, "motion.pose_tolerance_mm")
    _bool(mot, "check_orientation", "motion")
    mot["pose_tolerance_deg"] = _num(mot["pose_tolerance_deg"], 0.5, 20, "motion.pose_tolerance_deg")

    saf = cfg["safety"]
    for key in ("require_operator_arm", "require_home_at_start", "require_project_run"):
        _bool(saf, key, "safety")
    saf["max_pose_jump_mm"] = _num(saf["max_pose_jump_mm"], 50, 2000, "safety.max_pose_jump_mm")

    photo = cfg["photo"]
    _bool(photo, "enabled", "photo")
    if photo["method"] not in ("vision_job", "io_trigger"):
        raise ConfigError("photo.method must be 'vision_job' (TMflow Vision_DoJob) or 'io_trigger'")
    if photo["enabled"] and cfg["photo_pose"] is None:
        raise ConfigError("photo.enabled needs photo_pose (the pose used for the planar calibration)")
    if not isinstance(photo["vision_job"], str) or not photo["vision_job"].replace("_", "").isalnum():
        raise ConfigError("photo.vision_job must be the TMflow vision job name, e.g. job1")
    photo["image_timeout_sec"] = _num(photo["image_timeout_sec"], 1, 60, "photo.image_timeout_sec")
    if photo["save_dir"] is not None and not isinstance(photo["save_dir"], str):
        raise ConfigError("photo.save_dir must be null or a folder path")
    if photo["inbox_url"] is not None and not str(photo["inbox_url"]).startswith("http"):
        raise ConfigError("photo.inbox_url must be null or http://<laptop-ip>:6189/api/DET")
    trig = photo["trigger"]
    if trig is not None:
        if not isinstance(trig, dict) or trig.get("module") not in MODULES:
            raise ConfigError("photo.trigger must be null or {module, pin, state, pulse_sec}")
        if type(trig.get("pin")) is not int or not 0 <= trig["pin"] < 16 or trig.get("state") not in (0, 1):
            raise ConfigError("photo.trigger.pin must be 0..15 and state 0/1")
        trig["pulse_sec"] = _num(trig.get("pulse_sec", 0.3), 0.05, 3, "photo.trigger.pulse_sec")
    if photo["enabled"] and photo["method"] == "io_trigger" and trig is None:
        raise ConfigError("photo.method io_trigger needs photo.trigger")
    photo["capture_wait_sec"] = _num(photo["capture_wait_sec"], 0, 10, "photo.capture_wait_sec")

    hints = cfg["vision_hints"]
    _bool(hints, "enabled", "vision_hints")
    if hints["enabled"]:
        hints["desk_z_mm"] = _num(hints["desk_z_mm"], limits["z"][0], limits["z"][1], "vision_hints.desk_z_mm")
        rr = hints["default_rx_ry"]
        if not isinstance(rr, list) or len(rr) != 2:
            raise ConfigError("vision_hints.default_rx_ry must be [Rx, Ry] in degrees")
        hints["default_rx_ry"] = [_num(v, -360, 360, "vision_hints.default_rx_ry") for v in rr]
    if cfg["state_file"] is not None and not isinstance(cfg["state_file"], str):
        raise ConfigError("state_file must be null or a path")
    _perception(cfg, limits)
    cfg["_validated"] = True
    return cfg


def _look(value, cfg, path):
    if value in ("photo", "home"):
        return value
    return _pose(value, path)


def _perception(cfg, limits):
    per = cfg["perception"]
    if per["level"] not in PERCEPTION_LEVELS:
        raise ConfigError(f"perception.level must be one of {PERCEPTION_LEVELS}")
    _bool(per, "after_pick_only", "perception")
    looks = per["looks"]
    if not isinstance(looks, dict) or not looks:
        raise ConfigError("perception.looks must name at least one camera viewpoint")
    for name, look in looks.items():
        if not isinstance(look, dict):
            raise ConfigError(f"perception.looks.{name} must be an object")
        look["pose"] = _look(look.get("pose", "photo"), cfg, f"perception.looks.{name}.pose")
        for key in ("calibration", "reference_image"):
            if look.get(key) is not None and not isinstance(look[key], str):
                raise ConfigError(f"perception.looks.{name}.{key} must be null or a file path")
            look.setdefault(key, None)
    if per["default_look"] not in looks:
        raise ConfigError(f"perception.default_look {per['default_look']!r} is not in perception.looks")
    if per["save_dir"] is not None and not isinstance(per["save_dir"], str):
        raise ConfigError("perception.save_dir must be null or a folder")
    hs = per["area_half_size_mm"]
    if not isinstance(hs, list) or len(hs) != 2:
        raise ConfigError("perception.area_half_size_mm must be [half_x, half_y] in mm")
    per["area_half_size_mm"] = [_num(v, 10, 300, "perception.area_half_size_mm") for v in hs]
    per["present_radius_mm"] = _num(per["present_radius_mm"], 5, 100, "perception.present_radius_mm")
    per["match_max_distance"] = _num(per["match_max_distance"], 1, 500, "perception.match_max_distance")
    per["min_area_mm2"] = _num(per["min_area_mm2"], 10, 20000, "perception.min_area_mm2")
    per["threshold"] = int(_num(per["threshold"], 5, 400, "perception.threshold"))
    per["settle_sec"] = _num(per["settle_sec"], 0, 5, "perception.settle_sec")
    per["retry_grasp"] = int(_num(per["retry_grasp"], 0, 3, "perception.retry_grasp"))
    _bool(per, "check_target_full", "perception")
    _bool(per, "return_if_target_full", "perception")
    per["place_clearance_mm"] = _num(per["place_clearance_mm"], 0, 80, "perception.place_clearance_mm")
    g = per["grasp"]
    g["yaw_offset_deg"] = _num(g["yaw_offset_deg"], -360, 360, "perception.grasp.yaw_offset_deg")
    g["max_width_mm"] = _num(g["max_width_mm"], 1, 200, "perception.grasp.max_width_mm")
    g["min_width_mm"] = _num(g["min_width_mm"], 0, 100, "perception.grasp.min_width_mm")
    g["border_keepout_mm"] = _num(g["border_keepout_mm"], 0, 100, "perception.grasp.border_keepout_mm")
    g["neighbour_clearance_mm"] = _num(g["neighbour_clearance_mm"], 0, 100, "perception.grasp.neighbour_clearance_mm")
    band = g["height_band_mm"]
    if not isinstance(band, list) or len(band) != 2 or not band[0] < band[1]:
        raise ConfigError("perception.grasp.height_band_mm must be [below, above] the taught z in mm")
    g["height_band_mm"] = [_num(v, -50, 150, "perception.grasp.height_band_mm") for v in band]

    raw_areas = cfg["areas"] or {}
    if not isinstance(raw_areas, dict):
        raise ConfigError("areas must map location IDs to {polygon: [[x,y],...], look_pose: ...}")
    unknown = sorted(set(raw_areas) - set(ALL_LOCATIONS) - {k for k in raw_areas if k.startswith("_")})
    if unknown:
        raise ConfigError(f"areas has unknown IDs {unknown}")
    hx0, hy0 = per["area_half_size_mm"]
    centres = {loc: cfg["locations"][loc]["poses"][0][:2] for loc in cfg["locations"]}
    areas = {}
    for loc in ALL_LOCATIONS:
        entry = raw_areas.get(loc) or {}
        if not isinstance(entry, dict):
            raise ConfigError(f"areas.{loc} must be an object")
        poly = entry.get("polygon")
        if poly is None:
            if loc not in cfg["locations"]:
                continue  # untaught and no polygon: no area yet
            pts = [p[:2] for p in cfg["locations"][loc]["poses"]]
            # keep neighbouring default areas apart: at most 45 % of the distance to the nearest other location
            near = min([math.dist(c, centres[loc]) for k, c in centres.items() if k != loc] or [1e9])
            hx, hy = min(hx0, 0.45 * near), min(hy0, 0.45 * near)
            x0, x1 = min(p[0] for p in pts) - hx, max(p[0] for p in pts) + hx
            y0, y1 = min(p[1] for p in pts) - hy, max(p[1] for p in pts) + hy
            x0, x1 = max(x0, limits["x"][0]), min(x1, limits["x"][1])  # default: clip to the safe box
            y0, y1 = max(y0, limits["y"][0]), min(y1, limits["y"][1])
            poly = [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]
            source = "default"
        else:
            if not isinstance(poly, list) or len(poly) < 3:
                raise ConfigError(f"areas.{loc}.polygon needs at least 3 [x, y] points (mm)")
            poly = [[_num(v, -HARD_LIMIT_MM, HARD_LIMIT_MM, f"areas.{loc}.polygon") for v in pt][:2] for pt in poly]
            source = "config"
        for x, y in poly:
            if not (limits["x"][0] <= x <= limits["x"][1] and limits["y"][0] <= y <= limits["y"][1]):
                raise ConfigError(f"areas.{loc} corner {[round(x), round(y)]} is outside workspace_limits_mm")
        look = entry.get("look", per["default_look"])
        if look not in looks:
            raise ConfigError(f"areas.{loc}.look {look!r} is not in perception.looks")
        areas[loc] = {"polygon": poly, "look": look, "source": source}
    cfg["areas"] = areas


def load_config(path):
    path = Path(path).expanduser()
    if not path.is_file():
        raise ConfigError(f"TM5 config file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as err:
        raise ConfigError(f"{path} is not valid JSON: {err}") from err
    cfg = validate_config(raw)
    cfg["_path"] = str(path.resolve())
    return cfg


def effective_speeds(cfg):
    """Speeds actually sent to the driver (first-run slow mode applied, hard caps enforced)."""
    mot = cfg["motion"]
    if mot["first_run"]:
        line, ptp = mot["first_run_line_mps"], mot["first_run_ptp_percent"]
    else:
        line, ptp = mot["line_speed_mps"], mot["ptp_speed_percent"]
    return {"line_mps": min(MAX_LINE_SPEED_MPS, line), "ptp_percent": min(MAX_PTP_PERCENT, ptp),
            "first_run": mot["first_run"]}


def untaught_message(cfg):
    if not cfg["untaught"]:
        return "all 11 locations taught (or interpolated)"
    return "NOT taught yet (the arm refuses tasks that need them): " + ", ".join(cfg["untaught"])


def summarize(cfg):
    """Short human-readable digest printed by arm_check / arm_teach before anything moves."""
    sp = effective_speeds(cfg)
    lines = [
        f"config      {cfg.get('_path', '(in memory)')}",
        f"robot_ip    {cfg['robot_ip']}   operator_verified={cfg['operator_verified']}   "
        f"interface={cfg['driver']['interface']}",
        f"speeds      PTP {sp['ptp_percent']:.0f}%, line {sp['line_mps'] * 1000:.0f} mm/s"
        + ("  (FIRST-RUN slow mode; set motion.first_run=false for demo speed)"
           if sp["first_run"] else "  (demo speed)"),
        f"limits mm   x{cfg['workspace_limits_mm']['x']} y{cfg['workspace_limits_mm']['y']} "
        f"z{cfg['workspace_limits_mm']['z']}  transit z {cfg['transit_z_mm']:.0f}",
        f"home        {cfg['home']}",
        f"gripper     {cfg['gripper']['module']} DO{cfg['gripper']['pin']} close={cfg['gripper']['close_state']}"
        "  grasp sensor " + ("ON " + str(cfg["gripper"]["grasp_sensor"]) if cfg["gripper"]["use_grasp_sensor"]
                             else "off"),
    ]
    for loc in ALL_LOCATIONS:
        entry = cfg["locations"].get(loc)
        if entry is None:
            lines.append(f"  {loc:<10} -- not taught --")
            continue
        tag = f"  (interpolated {entry['from'][0]}-{entry['from'][1]})" if entry["interpolated"] else ""
        lines.append(f"  {loc:<10} " + "  ".join(str([round(v, 1) for v in p]) for p in entry["poses"]) + tag)
    lines.append(untaught_message(cfg))
    return "\n".join(lines)
