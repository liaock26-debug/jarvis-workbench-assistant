"""Validated, short-lived speaker observations; independent of ASR and ROS."""
import math
import time
from collections import deque
from project_a_arm_node.protocol import DELIVERY_LOCATIONS


TOPIC = "/project_a/speaker/identity"
RECOGNITION_TOPIC = "/project_a/speaker/recognition"
DIRECTION_TOPIC = "/project_a/speaker/direction"
WORK_AREA_DELIVERY = dict(zip(("A", "B"), DELIVERY_LOCATIONS))
LEGACY_ZONE_DELIVERY = {
    **WORK_AREA_DELIVERY,
    "LEFT": DELIVERY_LOCATIONS[0],
    "RIGHT": DELIVERY_LOCATIONS[1],
}


def number(value, low, high, key):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not low <= value <= high):
        raise ValueError("invalid " + key)
    return value


def wsl_mono(data, key="mono"):
    """The observation's time on WSL's monotonic clock, when the voice_detect node re-stamped it on
    arrival (see voice_detect_node.node.restamp). Windows and WSL wall clocks differ and WSL's is
    stepped, so speech-end and observation times are compared on this clock whenever both have it."""
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return None
    return float(value)


def with_clock_age(result, now_mono=None):
    """Add age_s (seconds since the voiceprint observation, on WSL's monotonic clock) for the operator."""
    if isinstance(result, dict) and wsl_mono(result) is not None:
        now_mono = time.monotonic() if now_mono is None else now_mono
        result["age_s"] = round(now_mono - result["mono"], 1)
    return result


def not_before(a, b):
    """a happened at or after b: on the monotonic clock when both carry it, else by wall time."""
    if a.get("mono") is not None and b.get("mono") is not None:
        return a["mono"] >= b["mono"]
    return a["timestamp"] >= b["timestamp"]


def validate_identity(data):
    if not isinstance(data, dict):
        raise ValueError("speaker identity must be an object")
    for key, limit in (("user_id", 64), ("location", 128)):
        if not isinstance(data.get(key), str) or len(data[key]) > limit:
            raise ValueError("invalid " + key)
    number(data.get("timestamp"), 0, float("inf"), "timestamp")
    source = data.get('source')
    if source not in ("mock", "voice_detect"):
        raise ValueError("invalid identity source")
    if source == 'mock' or data.get('azimuth_deg') is not None:
        number(data.get("azimuth_deg"), -180, 180, "azimuth_deg")
    result = {key: data[key] for key in ("user_id", "location", "timestamp", "source")}
    result["azimuth_deg"] = data.get("azimuth_deg")
    if source == "voice_detect" and wsl_mono(data) is not None:
        result["mono"] = wsl_mono(data)
    if source == "voice_detect":
        user = result["user_id"].strip()
        result["user_id"] = "" if user.casefold() in ("none", "unknown") else user
        location = result["location"].strip()
        result["location"] = "" if location.casefold() == "none" else location
        result["delivery_location"] = WORK_AREA_DELIVERY.get(location, "")
    else:
        result["delivery_location"] = LEGACY_ZONE_DELIVERY.get(result["location"].strip().upper(), "")
    return result


class IdentityCache:
    def __init__(self, max_age=3.0):
        self.max_age = max_age
        self.latest = None
        self.held = None
        self.recognitions = deque(maxlen=80)
        self.directions = deque(maxlen=80)
        self.combined = deque(maxlen=80)

    @staticmethod
    def store(buffer, value):
        if not buffer or not_before(value, buffer[-1]) and not not_before(buffer[-1], value):
            buffer.append(value)
        elif not_before(value, buffer[-1]):
            buffer[-1] = value

    def update(self, data):
        observation = validate_identity(data)
        if observation["source"] == "voice_detect":
            self.store(self.combined, dict(
                observation, status="recognized" if observation["user_id"] else "unknown",
                continuous="azimuth_deg" not in data,
            ))
            return
        if self.latest is None or not_before(observation, self.latest):
            self.latest = observation

    def update_feature(self, data, direction=False):
        if not isinstance(data, dict) or data.get("source") != "voice_detect":
            raise ValueError("invalid voice_detect observation")
        timestamp = number(data.get("timestamp"), 0, float("inf"), "timestamp")
        status = data.get("status")
        value = dict(timestamp=timestamp, source="voice_detect", status=status)
        if wsl_mono(data) is not None:
            value["mono"] = wsl_mono(data)
        if direction:
            if status not in ("ok", "ambiguous", "no_signal", "disabled", "error"):
                raise ValueError("invalid direction status")
            angle = data.get("azimuth_deg")
            value["azimuth_deg"] = number(angle, -180, 180, "azimuth_deg") if status == "ok" and angle is not None else None
            location = data.get("location", "")
            if location not in ("", "none", *WORK_AREA_DELIVERY):
                raise ValueError("invalid work area")
            value["location"] = location if location in WORK_AREA_DELIVERY else ""
            buffer = self.directions
        else:
            if status not in ("recognized", "unknown", "pending", "insufficient_speech", "held",
                              "unusable_audio", "disabled", "error"):
                raise ValueError("invalid recognition status")
            user = data.get("user_id")
            if not isinstance(user, str) or len(user) > 64:
                raise ValueError("invalid recognition user_id")
            value["user_id"] = user.strip() if status == "recognized" and user.strip() != "UNKNOWN" else ""
            if status == "recognized" and not value["user_id"]:
                raise ValueError("recognized requires user_id")
            if status == 'held':
                # The upstream node republishes a past ID with its original timestamp.
                # Keep it for display without overwriting the scored audio window.
                if not self.recognitions or not_before(value, self.recognitions[-1]):
                    value['previous_profile_id'] = user.strip()
                    self.held = value
                return
            if isinstance(data.get("reason"), str):
                value["reason"] = data["reason"][:300]
            if data.get("microphone") in ("A", "B", "C", "D"):
                value["microphone"] = data["microphone"]
            # Clock diagnostics from the voice_detect node (shown to the operator, never matched on).
            if data.get("clock") in ("restamped", "fallback"):
                value["clock"] = data["clock"]
            for opt_key in ("windows_offset", "sender_age"):
                if isinstance(data.get(opt_key), (int, float)) and not isinstance(data[opt_key], bool) \
                        and math.isfinite(data[opt_key]) and abs(data[opt_key]) < 1e6:
                    value[opt_key] = round(float(data[opt_key]), 3)
            for opt_key, opt_low, opt_high in (
                ("required_speech_seconds", 0, 10),
                ("input_rms_dbfs", -160, 20),
            ):
                if opt_key in data:
                    try:
                        value[opt_key] = number(data[opt_key], opt_low, opt_high, opt_key)
                    except ValueError:
                        pass
            if 'detected_speech_seconds' in data:
                value['detected_speech_seconds'] = number(data['detected_speech_seconds'], 0, 10, 'detected speech')
            for key, low, high in (('score', -1.001, 1.001), ('score_gap', 0, 2.001), ('threshold', -1, 1)):
                if key in data:
                    value[key] = number(data[key], low, high, key)
            scores = data.get('scores')
            if status in ('recognized', 'unknown') and isinstance(scores, dict):
                # Optional diagnostics must not invalidate a valid identity verdict.
                value['scores'] = {}
                for profile, score in scores.items():
                    if not isinstance(profile, str) or not profile.strip() or len(profile) > 64:
                        continue
                    try:
                        value['scores'][profile] = number(score, -1.001, 1.001, 'profile score')
                    except ValueError:
                        continue
            buffer = self.recognitions
            if self.held and not_before(value, self.held):
                self.held = None
        self.store(buffer, value)

    def last_scored(self, now=None):
        """Recent diagnostic result only, outside the identity freshness rule."""
        now = time.time() if now is None else now
        match = next((item for item in reversed(self.recognitions)
                      if item.get('scores') and 0 <= now - item['timestamp'] <= 60), None)
        return dict(match) if match else None

    def snapshot(self, now=None, speech_ended_at=None, source=None, diagnostic=False, require_live_match=False,
                 speech_ended_mono=None, now_mono=None):
        now = time.time() if now is None else now
        now_mono = time.monotonic() if now_mono is None else now_mono
        anchor = speech_ended_at if speech_ended_at is not None else now
        # Real audio observations are aligned to capture, not transcript delivery.
        before = 1.5 if speech_ended_at is not None or speech_ended_mono is not None else self.max_age
        after = 0.3 if speech_ended_at is not None or speech_ended_mono is not None else 0
        lower, upper = anchor - before, min(now, anchor + after)
        # Re-stamped observations carry WSL monotonic times: compare those with the speech end on the
        # same clock (never stepped). Only an old publisher without them falls back to wall time.
        if speech_ended_mono is not None:
            anchor_mono = speech_ended_mono
        elif speech_ended_at is None:
            anchor_mono = now_mono
        else:  # a caller that gave only a wall-clock speech end: stay on wall time
            anchor_mono = None
        def inside(item):
            if anchor_mono is not None and item.get('mono') is not None:
                return anchor_mono - before <= item['mono'] <= min(now_mono, anchor_mono + after)
            return lower <= item['timestamp'] <= upper
        def within(buffer):
            return next((item for item in reversed(buffer) if inside(item)), None)

        if source != 'mock':
            recognition = within(self.recognitions)
            combined = within(self.combined)
            if combined and combined['continuous']:
                direction = within(self.directions)
                result = self.continuous_identity(combined, recognition, direction, diagnostic)
                if require_live_match:
                    matched = (recognition and recognition['status'] == 'recognized'
                               and recognition['user_id'] == combined['user_id'])
                    if not matched:
                        result.update(user_id='', status='unknown')
                    area = direction['location'] if (matched and direction and direction['status'] == 'ok'
                            and not_before(direction, recognition)) else ''
                    result.update(location=area, delivery_location=WORK_AREA_DELIVERY.get(area, ''))
                return result
            if speech_ended_at is None and speech_ended_mono is None and self.held and inside(self.held):
                if diagnostic or not combined or not_before(self.held, combined):
                    return dict(self.held, location='', azimuth_deg=None)
            if not diagnostic and combined and (not recognition or not_before(combined, recognition)):
                # An explicit empty identity clears the actor even if recognition
                # still reports the previous speaker as held using an older timestamp.
                return dict(combined)
            if recognition:
                direction = next((item for item in reversed(self.directions)
                                  if item['timestamp'] == recognition['timestamp']), None)
                angle = combined['azimuth_deg'] if combined and combined['timestamp'] == recognition['timestamp'] else None
                result = dict(recognition, location='', azimuth_deg=angle)
                if direction:
                    result.update(azimuth_deg=direction['azimuth_deg'], direction_status=direction['status'])
                    if require_live_match and recognition['status'] == 'recognized' and direction['status'] == 'ok':
                        area = direction['location']
                        result.update(location=area, delivery_location=WORK_AREA_DELIVERY.get(area, ''))
                return result
            if combined:
                return dict(combined)
        if source == 'voice_detect' or self.latest is None or not 0 <= now - self.latest["timestamp"] <= self.max_age:
            return {"user_id": "", "status": "unavailable"}
        value = dict(self.latest)
        value["user_id"] = value["user_id"].strip()
        if value["user_id"] == "UNKNOWN":
            value["user_id"] = ""
        value["status"] = "recognized" if value["user_id"] else "unknown"
        return value

    @staticmethod
    def continuous_identity(combined, recognition, direction, diagnostic):
        result = dict(combined)
        if direction:
            result["direction_status"] = direction["status"]
            if direction["status"] in ("disabled", "error"):
                result.update(location="", delivery_location="")
        if recognition:
            if diagnostic:
                result.update({key: value for key, value in recognition.items()
                               if key not in ("user_id", "timestamp", "source")})
            elif (recognition["status"] in ("unknown", "disabled", "error", "unusable_audio")
                  or (recognition["status"] == "recognized" and recognition["user_id"] != result["user_id"])):
                result.update(user_id="", status="unknown", delivery_location="")
            elif recognition["status"] == "recognized":
                result.update({key: recognition[key] for key in ("score", "threshold", "scores")
                               if key in recognition})
        return result
