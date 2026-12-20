"""Shared test setup: unit tests never reach Microsoft's online voice service or the real TTS cache."""
import pytest


@pytest.fixture(autouse=True)
def _no_online_voice(monkeypatch, tmp_path):
    from project_a_llm import jarvis_tts

    def offline(text, voice, rate):
        raise OSError("online voice disabled in unit tests")

    monkeypatch.setattr(jarvis_tts, "_edge_communicate", offline)
    monkeypatch.setenv("PROJECT_A_TTS_CACHE_DIR", str(tmp_path / "tts_edge_cache"))
    # What the real arm learned on this PC must not change item numbers or matches in a test.
    monkeypatch.setenv("PROJECT_A_ITEM_LOOKS", str(tmp_path / "no_item_looks.json"))
