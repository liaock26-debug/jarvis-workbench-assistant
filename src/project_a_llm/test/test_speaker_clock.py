"""Voiceprint observations come from a Windows worker stamped with the Windows clock; speech end
is measured in WSL. On 2026-12-19 the two wall clocks differed by -1.6..+1.2 s in a sawtooth, and
WSL's wall clock was stepped ~2 s every ~30 s. These tests push simulated observations through the
real path (voice_detect_node re-stamp -> mailbox -> topics -> IdentityCache) and check that the
[-1.5 s, +0.3 s] window attributes correctly whatever the clocks do."""
import importlib.util
from pathlib import Path

import pytest

from project_a_llm.speaker_identity import DIRECTION_TOPIC, RECOGNITION_TOPIC, TOPIC, IdentityCache, with_clock_age

NODE = Path(__file__).resolve().parents[4] / "voice-detect/ros2/voice_detect_node/voice_detect_node/node.py"
pytestmark = pytest.mark.skipif(not NODE.is_file(), reason="voice-detect checkout not found")


def load_node():
    spec = importlib.util.spec_from_file_location("vd_node_clock", NODE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Clocks:
    """True time t -> Windows wall, WSL wall (offset + steps) and WSL monotonic (never stepped)."""
    def __init__(self, windows_offset=0.0, wsl_wall=None):
        self.windows_offset = windows_offset
        self.wsl_wall_fn = wsl_wall or (lambda t: 1_797_000_000.0 + t)

    def windows(self, t):
        offset = self.windows_offset(t) if callable(self.windows_offset) else self.windows_offset
        return 1_797_000_000.0 + t + offset

    def wall(self, t):
        return self.wsl_wall_fn(t)

    @staticmethod
    def mono(t):
        return 5000.0 + t


def sawtooth(t):
    """Windows minus WSL as measured: climbs from -1.6 to +1.2 s, then WSL is stepped forward."""
    return -1.6 + (t % 30.0) / 30.0 * 2.8


def stepped_wall(t):
    """WSL wall clock running 6.4 % slow and stepped forward every 30 s (as on 2026-12-19)."""
    return 1_797_000_000.0 + (t % 30.0) * 0.936 + (t // 30.0) * 30.0


def feed(node, cache, clocks, user, t_obs, *, status="recognized", area="A", delay=0.35, emit_time=True,
         publish_after=0.1):
    """The worker observes at true time t_obs, emits after `delay`; the WSL node re-stamps it on
    arrival and publishes; chat's IdentityCache receives the three topics."""
    t_arrive = t_obs + delay + 0.01
    event = dict(kind="features", data=dict(
        timestamp=clocks.windows(t_obs), source="voice_detect",
        recognition=dict(status=status, user_id=user if status == "recognized" else ""),
        direction=dict(status="ok", azimuth_deg=-30.0 if area == "A" else 30.0, work_area=area)))
    if emit_time:
        event["emitted_at"] = clocks.windows(t_obs + delay)
    data, exact = node.restamp(event, clocks.wall(t_arrive), clocks.mono(t_arrive))
    assert exact is emit_time
    node_box = feed.mailboxes.setdefault(id(cache), node.FeatureMailbox())
    node_box.update(data)
    t_pub = t_arrive + publish_after
    messages = node_box.messages(clocks.wall(t_pub), clocks.mono(t_pub))
    cache.update(messages[TOPIC])
    cache.update_feature(messages[RECOGNITION_TOPIC])
    cache.update_feature(messages[DIRECTION_TOPIC], direction=True)
    return data, messages


feed.mailboxes = {}


def who(cache, clocks, t_end, t_now):
    result = cache.snapshot(now=clocks.wall(t_now), now_mono=clocks.mono(t_now),
                            speech_ended_at=clocks.wall(t_end), speech_ended_mono=clocks.mono(t_end),
                            require_live_match=True)
    return result.get("user_id", "")


@pytest.mark.parametrize("offset", [-5.0, -1.6, 0.0, 1.2, 5.0])
def test_fixed_windows_offsets_attribute_correctly(offset):
    node, cache, clocks = load_node(), IdentityCache(), Clocks(offset)
    feed(node, cache, clocks, "U_A", t_obs=10.0)   # A's voiceprint window ends as A stops talking
    assert who(cache, clocks, t_end=10.2, t_now=11.4) == "U_A"
    feed(node, cache, clocks, "U_B", t_obs=20.0)
    assert who(cache, clocks, t_end=20.1, t_now=21.0) == "U_B"


def test_sawtooth_offset_and_stepped_wsl_clock_attribute_correctly_all_cycle_long():
    node, cache = load_node(), IdentityCache()
    clocks = Clocks(sawtooth, stepped_wall)
    misses = []
    for k in range(60):  # one turn every 1.5 s across three sawtooth cycles and wall steps
        t, user = 3.0 + k * 1.5, ("U_A", "U_B")[k % 2]
        feed(node, cache, clocks, user, t_obs=t)
        if who(cache, clocks, t_end=t + 0.2, t_now=t + 1.2) != user:
            misses.append(round(t, 1))
    assert misses == []


def test_raw_windows_stamps_would_have_missed_turns():
    """Documents the bug the re-stamp removes: the old path compared Windows stamps with WSL time."""
    cache, clocks = IdentityCache(), Clocks(1.2)
    t = 10.0
    cache.update(dict(user_id="U_A", location="A", timestamp=clocks.windows(t + 0.4), source="voice_detect"))
    cache.update_feature(dict(status="recognized", user_id="U_A", timestamp=clocks.windows(t), source="voice_detect"))
    old = cache.snapshot(now=clocks.wall(t + 1.2), speech_ended_at=clocks.wall(t + 0.2), require_live_match=True)
    assert old.get("user_id", "") == ""


def speak(node, cache, clocks, user, start, end, area):
    """The live worker scores a voiceprint window every 0.5 s while someone talks."""
    t = start + 0.5
    while t <= end + 1e-9:
        feed(node, cache, clocks, user, t_obs=t, area=area)
        t += 0.5


def test_quick_speaker_change_is_not_misattributed():
    clocks = Clocks(sawtooth, stepped_wall)
    for base in (5.0, 18.0, 28.5):   # rising part of the sawtooth, near its top, across a wall step
        node, cache = load_node(), IdentityCache()
        speak(node, cache, clocks, "U_A", base, base + 2.0, "A")
        assert who(cache, clocks, t_end=base + 2.2, t_now=base + 3.0) == "U_A"
        speak(node, cache, clocks, "U_B", base + 3.2, base + 5.2, "B")   # B starts 1 s after A stopped
        assert who(cache, clocks, t_end=base + 5.4, t_now=base + 6.2) == "U_B"


def test_held_observation_keeps_the_age_of_its_voiceprint():
    node = load_node()
    clocks = Clocks(1.2)
    cache = IdentityCache()
    first, _ = feed(node, cache, clocks, "U_A", t_obs=10.0)
    _, messages = feed(node, cache, clocks, "", t_obs=12.0, status="insufficient_speech")
    held = messages[RECOGNITION_TOPIC]
    assert held["status"] == "held" and held["user_id"] == "U_A"
    assert held["mono"] == pytest.approx(first["mono"])         # age of the voiceprint, not of this message
    assert held["timestamp"] == pytest.approx(first["timestamp"])
    assert "last_recognized_mono" not in held


def test_missing_emit_time_falls_back_to_arrival_minus_small_latency():
    node = load_node()
    clocks = Clocks(5.0)
    event = dict(kind="features", data=dict(timestamp=clocks.windows(10.0), source="voice_detect",
                                            recognition=dict(status="recognized", user_id="U_A"),
                                            direction=dict(status="ok", azimuth_deg=-30.0, work_area="A")))
    data, exact = node.restamp(event, clocks.wall(10.4), clocks.mono(10.4))
    assert not exact and data["clock"] == "fallback" and data["windows_offset"] is None
    assert data["mono"] == pytest.approx(clocks.mono(10.4) - node.FALLBACK_LATENCY)
    assert data["timestamp"] == pytest.approx(clocks.wall(10.4) - node.FALLBACK_LATENCY)  # never the raw Windows stamp
    cache = IdentityCache()
    feed.mailboxes.pop(id(cache), None)
    feed(node, cache, clocks, "U_A", t_obs=10.0, emit_time=False)
    assert who(cache, clocks, t_end=10.3, t_now=11.0) == "U_A"
    bad = dict(event, emitted_at=clocks.windows(10.0) + 999)   # nonsense send time: also the fallback
    assert node.restamp(bad, clocks.wall(10.4), clocks.mono(10.4))[1] is False


def test_operator_readout_reports_age_and_offset():
    node, cache, clocks = load_node(), IdentityCache(), Clocks(1.2)
    feed(node, cache, clocks, "U_A", t_obs=10.0)
    d = with_clock_age(cache.snapshot(now=clocks.wall(12.0), now_mono=clocks.mono(12.0),
                                      source="voice_detect", diagnostic=True), now_mono=clocks.mono(12.0))
    assert d["age_s"] == pytest.approx(2.0, abs=0.15)
    assert d["windows_offset"] == pytest.approx(1.2, abs=0.05) and d["clock"] == "restamped"


def test_old_publisher_without_mono_still_works_on_wall_time():
    cache = IdentityCache()
    cache.update(dict(user_id="U_A", location="A", timestamp=100.4, source="voice_detect"))
    cache.update_feature(dict(status="recognized", user_id="U_A", timestamp=100.0, source="voice_detect"))
    result = cache.snapshot(now=101.0, speech_ended_at=100.2, speech_ended_mono=5000.2, now_mono=5001.0,
                            require_live_match=True)
    assert result["user_id"] == "U_A"


def test_speech_end_carries_wsl_monotonic_time_to_the_chat_node():
    import json
    import threading
    from types import SimpleNamespace
    from project_a_llm.chat_audio_worker import SpeechEnd
    from project_a_llm.chat_voice import VoiceLoop
    end = SpeechEnd(1_797_000_123.5, 5123.4)
    assert float(end) == 1_797_000_123.5 and end.mono == 5123.4
    assert json.loads(json.dumps(dict(speech_ended_at=end))) == dict(speech_ended_at=1_797_000_123.5)
    calls = []
    node = SimpleNamespace(lock=threading.RLock(), sessions={}, voice_event=lambda *a, **k: None,
                           submit=lambda *a, **k: calls.append(k) or "tid")
    loop = VoiceLoop(node)
    loop.sid, loop.stop_event = "s", threading.Event()
    assert loop.submit_when_free("我的筆在哪裡", False, 1_797_000_123.5, speech_ended_mono=5123.4) == "tid"
    assert calls[-1]["speech_ended_mono"] == 5123.4 and calls[-1]["speech_ended_at"] == 1_797_000_123.5
    loop.submit_when_free("我的筆在哪裡", False, None)          # no mono: the old call, unchanged
    assert "speech_ended_mono" not in calls[-1]
