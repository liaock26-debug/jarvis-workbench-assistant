import pytest

from project_a_llm.speaker_identity import IdentityCache, validate_identity
from project_a_llm.chat_core import run_turn
from project_a_llm.inventory import self_delivery_item
from project_a_llm.workbench_layout import apply_observed_delivery


def observation(**kwargs):
    return dict(user_id="U_A", location="front", timestamp=100.0,
                azimuth_deg=30.0, source="mock", **kwargs)


def test_expiry_unknown_and_out_of_order():
    cache = IdentityCache()
    cache.update(observation())
    assert cache.snapshot(101)["user_id"] == "U_A"
    assert cache.snapshot(104)["user_id"] == ""
    assert cache.snapshot(99)["user_id"] == ""
    cache.update(dict(observation(), user_id="U_B", timestamp=99))
    assert cache.snapshot(101)["user_id"] == "U_A"
    cache.update(dict(observation(), user_id="UNKNOWN", timestamp=101))
    assert cache.snapshot(102)["user_id"] == ""


@pytest.mark.parametrize("area,target,spoken", [
    ("A", "Place_L", "左交付區"), ("B", "Place_R", "右交付區"), ("none", "", "交付區"),
])
def test_official_four_field_identity_and_delivery(area, target, spoken):
    cache = IdentityCache()
    cache.update(dict(user_id="U_B", location=area, timestamp=100, source="voice_detect"))
    result = cache.snapshot(101, source="voice_detect")
    assert (result["user_id"], result["azimuth_deg"], result["delivery_location"]) == ("U_B", None, target)
    assert apply_observed_delivery("把我的筆放到交付區", target) == "把我的筆放到" + spoken
    assert apply_observed_delivery("把筆放到右交付區", target) == "把筆放到右交付區"
    assert apply_observed_delivery("交付區有哪些物品？", target) == "交付區有哪些物品？"
    assert apply_observed_delivery("如果把筆放到交付區會怎樣？", target) == "如果把筆放到交付區會怎樣？"
    assert cache.snapshot(104, source="voice_detect")["status"] == "unavailable"


def test_current_unknown_diagnostic_blocks_held_official_identity():
    cache = IdentityCache()
    cache.update(dict(user_id="U_A", location="A", timestamp=101, source="voice_detect"))
    cache.update_feature(dict(status="ok", location="A", timestamp=100.8, source="voice_detect"), direction=True)
    assert cache.snapshot(101.1, speech_ended_at=101)["delivery_location"] == "Place_L"
    cache.update_feature(dict(status="unknown", user_id="", timestamp=100.9, source="voice_detect"))
    assert cache.snapshot(101.1, speech_ended_at=101)["user_id"] == ""
    cache.update(dict(user_id="none", location="none", timestamp=102, source="voice_detect"))
    assert cache.snapshot(102.1)["delivery_location"] == ""


@pytest.mark.parametrize('phrase,expected', [
    ('給我一支筆', ('筆', False)), ('可以給我我的立可帶嗎？', ('立可帶', True)),
    ('把我的橡皮擦拿給我。', ('橡皮擦', True)), ('不要給我筆', ('', False)),
    ('我的筆在哪裡？', ('', False)),
])
def test_self_delivery_words(phrase, expected):
    assert self_delivery_item(phrase) == expected


def test_formal_delivery_needs_fresh_identity_and_direction():
    cache = IdentityCache()
    source = dict(source='voice_detect')
    cache.update(dict(source, timestamp=101.1, user_id='U_A', location='B'))
    result = cache.snapshot(101.2, speech_ended_at=101.1, require_live_match=True)
    assert result['user_id'] == '' and result['delivery_location'] == ''
    cache.update_feature(dict(source, timestamp=101, status='recognized', user_id='U_A'))
    cache.update_feature(dict(source, timestamp=101, status='ok', location='A'), direction=True)
    result = cache.snapshot(105, speech_ended_at=101.1, require_live_match=True)
    assert (result['user_id'], result['delivery_location']) == ('U_A', 'Place_L')
    cache.update_feature(dict(source, timestamp=101.2, status='no_signal', location=''), direction=True)
    result = cache.snapshot(105, speech_ended_at=101.2, require_live_match=True)
    assert (result['user_id'], result['delivery_location']) == ('U_A', '')
    cache.update(dict(source, timestamp=106, user_id='U_A', location='B'))
    assert cache.snapshot(106.1, require_live_match=True)['user_id'] == ''


@pytest.mark.parametrize("key,value", [("azimuth_deg", float("nan")),
    ("azimuth_deg", 181), ("timestamp", True), ("user_id", 1), ("location", None)])
def test_invalid_observation(key, value):
    with pytest.raises(ValueError):
        validate_identity(dict(observation(), **{key: value}))


def test_model_receives_identity_and_direction():
    class Model:
        def stream(self, messages, *args):
            assert "U_A" in messages[0]["content"]
            assert '"azimuth_deg": 30.0' in messages[0]["content"]
            return {"role": "assistant", "content": "收到"}
    run_turn(Model(), [], "我的筆", "U_A", False, lambda *a: {},
             lambda *a, **k: None, speaker_context=observation())


def test_recognition_without_direction_and_late_transcript():
    cache = IdentityCache()
    cache.update_feature(dict(timestamp=100.0, source="voice_detect", status="recognized", user_id="U_A"))
    cache.update_feature(dict(timestamp=101.0, source="voice_detect", status="unusable_audio", user_id=""))
    assert cache.snapshot(103)["user_id"] == ""
    context = cache.snapshot(106, speech_ended_at=100.2)
    assert context["user_id"] == "U_A"
    assert context["azimuth_deg"] is None
    assert cache.snapshot(106)["status"] == "unavailable"


def test_combined_identity_and_diagnostics_remain_independent():
    cache = IdentityCache()
    cache.update_feature(dict(timestamp=100.0, source="voice_detect", status="recognized", user_id="U_A"))
    cache.update(dict(observation(), source="voice_detect", timestamp=101.0, user_id="U_B"))
    assert cache.snapshot(101)["user_id"] == 'U_B'
    assert cache.snapshot(101, diagnostic=True)["azimuth_deg"] is None
    cache.update_feature(dict(timestamp=101.0, source="voice_detect", status="unknown", user_id="U_B"))
    assert cache.snapshot(101, diagnostic=True)["user_id"] == ""
    assert cache.snapshot(101, diagnostic=True)["azimuth_deg"] == 30.0


def test_combined_null_direction_is_valid_and_empty_id_clears_current_actor():
    cache = IdentityCache()
    event = dict(observation(), source='voice_detect', azimuth_deg=None)
    cache.update(event)
    assert cache.snapshot(100.1)['user_id'] == 'U_A'
    cache.update_feature(dict(source='voice_detect', timestamp=100, status='recognized',
                              user_id='U_A', scores={'U_A': .9, 'U_B': .6}))
    assert cache.snapshot(100.1)['user_id'] == 'U_A'
    assert cache.snapshot(100.1)['azimuth_deg'] is None
    cache.update(dict(event, user_id='', timestamp=101))
    cache.update_feature(dict(source='voice_detect', timestamp=100, status='held', user_id='U_A'))
    assert cache.snapshot(101.1)['user_id'] == ''
    assert cache.snapshot(101.1)['timestamp'] == 101
    assert cache.snapshot(101.1, speech_ended_at=100.3)['user_id'] == 'U_A'
    assert cache.last_scored(101.1)['scores']['U_B'] == .6
    assert cache.snapshot(104.1)['status'] == 'unavailable'


def test_live_mode_never_uses_mock_identity():
    cache = IdentityCache()
    cache.update(observation())
    assert cache.snapshot(101, source='voice_detect')['status'] == 'unavailable'
    cache.update_feature(dict(source='voice_detect', timestamp=100.5, status='recognized', user_id='real-profile'))
    assert cache.snapshot(101, source='mock')['user_id'] == 'U_A'
    assert cache.snapshot(101, source='voice_detect')['user_id'] == 'real-profile'


def test_unknown_profile_scores_are_visible_and_expire():
    cache = IdentityCache()
    cache.update_feature(dict(source='voice_detect', timestamp=100, status='unknown', user_id='',
        threshold=.65, score=.6, score_gap=.02, scores={'first':.6, 'second':.58, 'bad':True}))
    sample = cache.snapshot(101, source='voice_detect')
    assert sample['user_id'] == ''
    assert sample['scores'] == {'first':.6, 'second':.58}
    cache.update_feature(dict(source='voice_detect', timestamp=102, status='unusable_audio',
                              user_id='', reason='Too short'))
    assert 'scores' not in cache.snapshot(102, source='voice_detect')
    assert cache.snapshot(106, source='voice_detect')['status'] == 'unavailable'
    assert cache.last_scored(106)['scores'] == {'first': .6, 'second': .58}
    assert cache.last_scored(161) is None


def test_pending_and_held_do_not_assign_or_refresh_previous_speaker():
    cache = IdentityCache()
    def put(timestamp, status, user_id='', **fields):
        cache.update_feature(dict(source='voice_detect', timestamp=timestamp, status=status, user_id=user_id, **fields))

    put(100, 'recognized', 'real-profile', scores={'real-profile': .8})
    put(100, 'held', 'real-profile', last_recognized_at=100)
    assert cache.snapshot(101, source='voice_detect')['user_id'] == ''
    assert cache.snapshot(101, source='voice_detect')['previous_profile_id'] == 'real-profile'
    assert cache.snapshot(102, speech_ended_at=100.2, source='voice_detect')['user_id'] == 'real-profile'
    assert cache.last_scored(102)['scores'] == {'real-profile': .8}
    assert cache.snapshot(104, source='voice_detect')['status'] == 'unavailable'
    put(105, 'pending', detected_speech_seconds=.54)
    put(100, 'held', 'real-profile', last_recognized_at=100)
    current = cache.snapshot(105.1, source='voice_detect')
    assert current['status'] == 'pending' and current['detected_speech_seconds'] == .54
    assert current['user_id'] == ''
    put(106, 'insufficient_speech')
    assert cache.snapshot(106.1, source='voice_detect')['status'] == 'insufficient_speech'


def test_mock_ab_delivery_and_recognition_mic_diagnostics():
    left_obs = validate_identity(dict(observation(), location="A", azimuth_deg=-75.0))
    right_obs = validate_identity(dict(observation(), location="B", azimuth_deg=75.0))
    front_obs = validate_identity(dict(observation(), location="front", azimuth_deg=0.0))
    assert left_obs["delivery_location"] == "Place_L"
    assert right_obs["delivery_location"] == "Place_R"
    assert front_obs["delivery_location"] == ""

    cache = IdentityCache()
    cache.update_feature(dict(
        source="voice_detect", timestamp=200.0, status="pending", user_id="",
        microphone="B", input_rms_dbfs=-41.5, detected_speech_seconds=0.28, required_speech_seconds=0.45,
    ))
    snap = cache.snapshot(200.2, source="voice_detect", diagnostic=True)
    assert snap["microphone"] == "B"
    assert snap["input_rms_dbfs"] == -41.5
    assert snap["required_speech_seconds"] == 0.45


def test_geometry_builder_and_live_settings_roundtrip(tmp_path, monkeypatch):
    import json
    from project_a_llm.voice_detect_launch import build_geometry_json, live_settings, write_live_settings

    # Valid 4-mic array_m geometry matching MI-305 coordinates
    geo, dists = build_geometry_json(
        dict(
            coordinate_mode="array_m",
            measured=True,
            array_origin=[0.181545, 0.07604, 0.0748],
            positions=[
                [0.47339, 0.3766, 0.2353],
                [-0.1083, 0.38581, 0.0748],
                [-0.1137, -0.23096, 0.0748],
                [0.47479, -0.22729, 0.0748],
            ],
            calibration_source=[0.155, 0.31, 0.0],
            clock_jump_samples=256,
            max_extrapolation_seconds=30,
        ),
        4,
        require_valid_for_localization=True,
        localization_method="tdoa",
    )
    assert geo["geometry_measured"] is True
    assert geo["array_origin_m"] == [0.181545, 0.07604, 0.0748]
    assert len(geo["positions_m"]) == 4
    assert dists == []

    # Collinear points must be rejected when localization is enabled
    with pytest.raises(ValueError, match="共線"):
        build_geometry_json(
            dict(
                coordinate_mode="robot_base_mm",
                measured=True,
                positions=[[0, 0, 0], [100, 0, 0], [200, 0, 0]],
            ),
            3,
            require_valid_for_localization=True,
        )

    # Full write_live_settings roundtrip in isolated temp config
    cfg_path = tmp_path / "live.json"
    monkeypatch.setenv("PROJECT_A_VOICE_DETECT_CONFIG", str(cfg_path))
    _, initial = live_settings()
    assert initial["mi305_preset"] is not None
    profile_map = {initial["profile_ids"][0]: "U_A"} if initial["profile_ids"] else {}
    saved = write_live_settings(
        dict(
            settings=dict(threshold=0.48, margin=0.08, window_seconds=1.5, update_seconds=0.5, sample_rate_hz=48000),
            extra_settings=dict(
                speaker_min_speech_seconds=0.45,
                speech_gap_seconds=0.8,
                vad_mode=1,
                calibration_seconds=15,
                max_clock_age_seconds=0,
            ),
            enable_speaker_recognition=True,
            enable_localization=True,
            microphone_count=4,
            capture_mode="shared_raw",
            localization_method="speech_level",
            speaker_input_order=["B", "A"],
            devices=[1, 2, 3, 4],
            device_endpoints=["ep1", "ep2", "ep3", "ep4"],
            profile_map=profile_map,
            geometry=dict(
                coordinate_mode="array_m",
                measured=True,
                array_origin=[0.181545, 0.07604, 0.0748],
                positions=[
                    [0.47339, 0.3766, 0.2353],
                    [-0.1083, 0.38581, 0.0748],
                    [-0.1137, -0.23096, 0.0748],
                    [0.47479, -0.22729, 0.0748],
                ],
                clock_jump_samples=256,
                max_extrapolation_seconds=30,
            ),
            level_reference_dbfs=[-59.4, -61.5, -60.1, -60.9],
            level_trim_db=[0, 0.5, 0, -0.5],
        ),
        {"U_A", "U_B"},
    )
    assert saved["capture_mode"] == "shared_raw"
    assert saved["localization_method"] == "speech_level"
    assert saved["speaker_input_order"] == ["B", "A"]
    assert saved["geometry"]["array_origin"] == [0.181545, 0.07604, 0.0748]
    assert len(saved["geometry"]["positions"]) == 4
    raw_saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert raw_saved["vad_mode"] == 1
    assert raw_saved["speaker_min_speech_seconds"] == 0.45
