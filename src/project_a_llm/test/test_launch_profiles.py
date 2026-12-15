"""Profiles must round trip without secrets or launching unselected nodes."""
from types import SimpleNamespace
from threading import RLock

import pytest

from project_a_llm import launch_profiles as lp


@pytest.fixture
def profiles(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("PROJECT_A_DEMO_COPY", "1")
    monkeypatch.setattr(lp, "live_snapshot", lambda: None)
    monkeypatch.setattr(lp, "save_tts_settings", lambda _: None)
    nodes = {k: dict(online=True, managed=True, mode=m)
             for k, m in dict(state="normal", chat="speaker", mock_speaker=None).items()}
    def control(k, action, mode, **kw):
        nodes[k].update(online=action == "start", managed=action == "start", mode=mode)
    node = SimpleNamespace(
        lock=RLock(), chat_model="qwen3.5:4b", arm_bridge={}, control=control,
        report=lambda: dict(nodes=nodes, speaker=dict(source="mock", config={}),
                            arm_bridge=dict(enabled=False, backend="lan", auth_token="secret",
                                            remote_url="http://localhost:8769")),
        configure_speaker=lambda _: None, set_speaker_source=lambda _: None)
    return lp.Profiles(node)


def test_saved_launch(profiles):
    request = dict(name="測試", voice=dict(wake_name="Friday", microphone="wasapi:12", start_voice=True))
    profiles.save(request)
    assert "secret" not in lp.profile_path("測試").read_text()
    with pytest.raises(ValueError):
        profiles.save(request)
    assert profiles.list()["profiles"][0]["voice"]["start_voice"]
    for key in profiles.node.report()["nodes"]:
        profiles.node.control(key, "stop", None)
    assert profiles.apply(request)["voice"]["wake_name"] == "Friday"
    assert all(v["managed"] for v in profiles.node.report()["nodes"].values())


def test_profile_guards(profiles):
    with pytest.raises(ValueError):
        lp.profile_path("../escape")
    with pytest.raises(ValueError):
        lp.voice_options(dict(wake_threshold=2))
    profiles.node.report()["nodes"]["arm_lan"] = dict(online=True, managed=True, mode="http://localhost:8769")
    profiles.save(dict(name="LAN", voice={}))
    with pytest.raises(ValueError, match="網址"):
        profiles.apply(dict(name="LAN"))
    lp.profile_path("broken").write_text("{")
    assert profiles.list()["errors"] == ["broken.json"]
