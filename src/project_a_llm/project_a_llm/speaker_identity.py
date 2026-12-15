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
        if not buffer or value['timestamp'] > buffer[-1]['timestamp']:
            buffer.append(value)
        elif value['timestamp'] == buffer[-1]['timestamp']:
            buffer[-1] = value

    def update(self, data):
        observation = validate_identity(data)
        if observation["source"] == "voice_detect":
            self.store(self.combined, dict(
                observation, status="recognized" if observation["user_id"] else "unknown",
                continuous="azimuth_deg" not in data,
            ))
            return
        if self.latest is None or observation["timestamp"] >= self.latest["timestamp"]:
            self.latest = observation

    def update_feature(self, data, direction=False):
        if not isinstance(data, dict) or data.get("source") != "voice_detect":
            raise ValueError("invalid voice_detect observation")
        timestamp = number(data.get("timestamp"), 0, float("inf"), "timestamp")
        status = data.get("status")
        value = dict(timestamp=timestamp, source="voice_detect", status=status)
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
                if not self.recognitions or timestamp >= self.recognitions[-1]['timestamp']:
                    value['previous_profile_id'] = user.strip()
                    self.held = value
                return
            if isinstance(data.get("reason"), str):
                value["reason"] = data["reason"][:300]
            if data.get("microphone") in ("A", "B", "C", "D"):
                value["microphone"] = data["microphone"]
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
            if self.held and timestamp >= self.held['timestamp']:
                self.held = None
        self.store(buffer, value)

    def last_scored(self, now=None):
        """Recent diagnostic result only, outside the identity freshness rule."""
        now = time.time() if now is None else now
        match = next((item for item in reversed(self.recognitions)
                      if item.get('scores') and 0 <= now - item['timestamp'] <= 60), None)
        return dict(match) if match else None

    def snapshot(self, now=None, speech_ended_at=None, source=None, diagnostic=False, require_live_match=False):
        now = time.time() if now is None else now
        anchor = speech_ended_at if speech_ended_at is not None else now
        # Real audio observations are aligned to capture, not transcript delivery.
        lower = anchor - (1.5 if speech_ended_at is not None else self.max_age)
        upper = min(now, anchor + (0.3 if speech_ended_at is not None else 0))
        def within(buffer):
            return next((item for item in reversed(buffer) if lower <= item['timestamp'] <= upper), None)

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
                            and direction['timestamp'] >= recognition['timestamp']) else ''
                    result.update(location=area, delivery_location=WORK_AREA_DELIVERY.get(area, ''))
                return result
            if speech_ended_at is None and self.held and lower <= self.held['timestamp'] <= upper:
                if diagnostic or not combined or combined['timestamp'] <= self.held['timestamp']:
                    return dict(self.held, location='', azimuth_deg=None)
            if not diagnostic and combined and (not recognition or combined['timestamp'] >= recognition['timestamp']):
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
