"""Native-Linux voice mode (a lab PC with no Windows): mic default, Windows device list, fallback voice.

On WSL (powershell.exe on PATH) every branch below must behave exactly as before.
"""
import subprocess
from pathlib import Path

import pytest

from project_a_llm import jarvis_microphones as mics
from project_a_llm import jarvis_tts


@pytest.fixture
def on_wsl(monkeypatch):
    monkeypatch.delenv("PROJECT_A_PLATFORM", raising=False)
    real = jarvis_tts.shutil.which
    monkeypatch.setattr("shutil.which", lambda name: "/mnt/c/x/powershell.exe"
                        if name == "powershell.exe" else real(name))


@pytest.fixture
def on_native(monkeypatch):
    monkeypatch.delenv("PROJECT_A_PLATFORM", raising=False)
    real = jarvis_tts.shutil.which
    monkeypatch.setattr("shutil.which", lambda name: None if name in ("powershell.exe", "wslpath")
                        else real(name))


def test_detection_follows_powershell_and_the_override(on_wsl, monkeypatch):
    assert not mics.native_linux() and not jarvis_tts.native_linux()
    assert mics.default_source_name() == "RDPSource"
    monkeypatch.setenv("PROJECT_A_PLATFORM", "native")
    assert mics.native_linux() and jarvis_tts.native_linux()
    assert mics.default_source_name() == "@DEFAULT_SOURCE@"


def test_native_without_powershell(on_native, monkeypatch):
    assert mics.native_linux() and jarvis_tts.native_linux()
    monkeypatch.setenv("PROJECT_A_PLATFORM", "wsl")
    assert not mics.native_linux()


def test_wsl_keeps_rdpsource_and_the_windows_device_list(on_wsl, monkeypatch):
    monkeypatch.delenv("PROJECT_A_VOICE_SOURCE", raising=False)
    monkeypatch.setattr(mics, "pulse_inputs", lambda: ["RDPSource"])
    monkeypatch.setattr(mics, "windows_inputs", lambda: [dict(id=3, name="USB Mic")])
    options = mics.microphone_options()
    assert options["devices"][0]["label"] == "目前預設 · RDPSource（推薦）"
    assert {"id": "pulse:RDPSource", "label": "WSL · RDPSource"} in options["devices"]
    assert {"id": "wasapi:3", "label": "Windows · USB Mic"} in options["devices"]
    assert mics.capture_input("") == ("RDPSource", "RDPSource", None)


def test_native_uses_the_system_default_and_no_windows_list(on_native, monkeypatch):
    monkeypatch.delenv("PROJECT_A_VOICE_SOURCE", raising=False)
    monkeypatch.setattr(mics, "pulse_inputs", lambda: ["alsa_input.usb-mic", "alsa_output.x.monitor"])

    def windows_inputs():
        raise AssertionError("no Windows device list on a native PC")
    monkeypatch.setattr(mics, "windows_inputs", windows_inputs)
    options = mics.microphone_options()
    assert options["warnings"] == []
    assert options["devices"][0]["label"] == "目前預設 · @DEFAULT_SOURCE@（推薦）"
    assert options["devices"][1:] == [{"id": "pulse:alsa_input.usb-mic", "label": "Linux · alsa_input.usb-mic"}]
    assert mics.capture_input("") == ("@DEFAULT_SOURCE@", "@DEFAULT_SOURCE@", None)
    assert mics.capture_input("pulse:alsa_input.usb-mic")[0] == "alsa_input.usb-mic"
    with pytest.raises(ValueError, match="沒有 Windows"):
        mics.capture_input("wasapi:3")


def test_a_stale_rdpsource_setting_means_the_default_on_a_native_pc(on_native, monkeypatch):
    monkeypatch.setenv("PROJECT_A_VOICE_SOURCE", "RDPSource")
    monkeypatch.setattr(mics, "pulse_inputs", lambda: ["alsa_input.usb-mic"])
    assert mics.capture_input("")[0] == "@DEFAULT_SOURCE@"
    monkeypatch.setattr(mics, "pulse_inputs", lambda: ["RDPSource"])  # WSLg forced native: keep it
    assert mics.capture_input("")[0] == "RDPSource"
    monkeypatch.setenv("PROJECT_A_VOICE_SOURCE", "alsa_input.usb-mic")
    assert mics.capture_input("")[0] == "alsa_input.usb-mic"


class FakeKokoro:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail
        self.threads = 1

    def request(self, text, path, speaker, speed, timeout, gain_db=None):
        self.calls.append((text, speaker, speed))
        if self.fail:
            raise jarvis_tts.KokoroFailure("boom")
        Path(path).write_bytes(b"RIFF" + b"\0" * 100)
        return {}


def synth_with(monkeypatch, kokoro, installed=True):
    s = jarvis_tts.TtsSynthesizer()
    s.kokoro = kokoro
    monkeypatch.setattr(jarvis_tts, "kokoro_model_status", lambda: dict(installed=installed))
    return s


def test_native_fallback_voice_is_kokoro_female_for_the_female_online_voice(on_native, monkeypatch, tmp_path):
    monkeypatch.delenv("PROJECT_A_TTS_NATIVE_SPEAKER", raising=False)
    kokoro = FakeKokoro()
    s = synth_with(monkeypatch, kokoro)
    monkeypatch.setattr(s, "_start_windows_worker_locked", lambda: pytest.fail("no Windows worker"))
    s._synthesize_windows("好的。", tmp_path / "raw.wav", dict(speed=1.1), voice="female")
    s._synthesize_windows("好的。", tmp_path / "raw2.wav", dict(speed=1.1), voice="male")
    assert kokoro.calls == [("好的。", jarvis_tts.NATIVE_FEMALE_SPEAKER, 1.1),
                            ("好的。", jarvis_tts.NATIVE_MALE_SPEAKER, 1.1)]
    assert s.win_last_voice.startswith("Kokoro")


def test_native_fallback_uses_espeak_when_kokoro_fails_and_cools_down(on_native, monkeypatch, tmp_path):
    kokoro = FakeKokoro(fail=True)
    s = synth_with(monkeypatch, kokoro)
    real = jarvis_tts.shutil.which
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/espeak-ng" if name == "espeak-ng"
                        else None if name in ("powershell.exe", "wslpath") else real(name))
    seen = []

    def run(cmd, **kw):
        seen.append(cmd)
        Path(cmd[cmd.index("-w") + 1]).write_bytes(b"RIFF" + b"\0" * 100)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")
    monkeypatch.setattr(jarvis_tts.subprocess, "run", run)
    s._synthesize_windows("你好。", tmp_path / "raw.wav", dict(speed=1.0), voice="female")
    assert seen and seen[0][:3] == ["/usr/bin/espeak-ng", "-v", "cmn"] and s.win_last_voice == "espeak-ng"
    s._synthesize_windows("你好。", tmp_path / "raw2.wav", dict(speed=1.0), voice="female")
    assert len(kokoro.calls) == 1  # Kokoro is skipped during its cool-down


def test_native_fallback_without_any_offline_voice_says_what_to_install(on_native, monkeypatch, tmp_path):
    s = synth_with(monkeypatch, FakeKokoro(), installed=False)
    with pytest.raises(RuntimeError, match="setup_jarvis_voice"):
        s._synthesize_windows("你好。", tmp_path / "raw.wav", dict(speed=1.0))


def test_wsl_fallback_still_goes_to_windows(on_wsl, monkeypatch, tmp_path):
    s = synth_with(monkeypatch, FakeKokoro())
    called = []
    monkeypatch.setattr(s, "_start_windows_worker_locked", lambda: False)
    monkeypatch.setattr(s, "_synthesize_windows_oneshot", lambda *a, **k: called.append(a))
    s._synthesize_windows("你好。", tmp_path / "raw.wav", dict(speed=1.0))
    assert called and s.kokoro.calls == []


def test_native_warm_up_starts_kokoro_and_never_the_windows_voice(on_native, monkeypatch, tmp_path):
    monkeypatch.setenv("PROJECT_A_TTS_CONFIG", str(tmp_path / "tts.json"))
    monkeypatch.setenv("PROJECT_A_TTS_ENGINE", "edge")
    s = jarvis_tts.TtsSynthesizer()
    started = []
    monkeypatch.setattr(s, "_start_worker_locked", lambda: started.append("kokoro") or True)
    monkeypatch.setattr(s, "_start_windows_worker_locked", lambda: pytest.fail("no Windows worker"))
    monkeypatch.setattr(s, "_stop_worker_locked", lambda: pytest.fail("must not stop Kokoro"))
    monkeypatch.setattr(s, "prewarm", lambda sentences, settings: started.append("prewarm"))
    s.warm_up()
    for _ in range(100):
        if "kokoro" in started:
            break
        __import__("time").sleep(0.02)
    assert "kokoro" in started and "prewarm" in started
    assert s.status()["native_linux"] is True
