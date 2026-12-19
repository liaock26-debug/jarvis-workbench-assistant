"""Online voice (edge) engine: hedging, time budget, Windows fallback, circuit breaker, disk cache.

No network: the Edge service is replaced by fake async streams.
"""
import asyncio
import shutil
import threading
import time
import wave

import pytest

from project_a_llm import jarvis_tts as tts


def write_wav(path, seconds=0.2):
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(24000)
        out.writeframes(b"\0\0" * int(24000 * seconds))


class FakeStream:
    """One request to the fake service: waits ``delay`` then yields audio, or raises ``error``."""

    def __init__(self, delay=0.0, error=None, audio=b"MP3DATA"):
        self.delay, self.error, self.audio = delay, error, audio

    async def stream(self):
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        if self.audio:
            yield {"type": "audio", "data": self.audio}
        yield {"type": "WordBoundary"}


class FakeService:
    def __init__(self, *plans):
        self.plans = list(plans)
        self.calls = []
        self.lock = threading.Lock()
        self.active = self.peak = 0

    def __call__(self, text, voice, rate):
        with self.lock:
            self.calls.append((text, voice, rate))
            plan = self.plans.pop(0) if len(self.plans) > 1 else self.plans[0]
        service = self

        class Tracked(FakeStream):
            async def stream(inner):
                with service.lock:
                    service.active += 1
                    service.peak = max(service.peak, service.active)
                try:
                    async for chunk in FakeStream.stream(inner):
                        yield chunk
                finally:
                    with service.lock:
                        service.active -= 1
        return Tracked(**plan)


@pytest.fixture
def synth(tmp_path, monkeypatch):
    monkeypatch.setenv("PROJECT_A_TTS_CONFIG", str(tmp_path / "tts.json"))
    monkeypatch.setenv("PROJECT_A_TTS_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("PROJECT_A_TTS_ENGINE", "edge")
    monkeypatch.setenv("PROJECT_A_TTS_EDGE_TIMEOUT", "0.3")  # live default is 3.0 s
    monkeypatch.setenv("PROJECT_A_TTS_EDGE_TOTAL", "1.0")
    monkeypatch.setattr(tts, "render_audio", lambda src, dst, settings: write_wav(dst))
    monkeypatch.setattr(tts, "postprocess_wav", lambda src, dst, settings: shutil.copy2(src, dst))
    s = tts.TtsSynthesizer()
    s.windows_calls, s.windows_voices = [], []
    monkeypatch.setattr(s, "_synthesize_windows",
                        lambda text, raw, settings, voice="male": (
                            s.windows_calls.append(text), s.windows_voices.append((voice, settings["speed"])),
                            write_wav(raw)))
    monkeypatch.setattr(tts.EdgeEngine, "installed", staticmethod(lambda: True))
    return s


def test_engine_choice_and_rate():
    assert tts.validate_tts_settings({"engine": "edge"})["engine"] == "edge"
    with pytest.raises(ValueError):
        tts.validate_tts_settings({"engine": "mystery"})
    assert tts.edge_rate(1.25) == "+10%"
    assert tts.edge_rate(1.0) == "-10%"


def test_default_voice_is_hsiaochen_with_a_female_windows_fallback(monkeypatch):
    monkeypatch.delenv("PROJECT_A_TTS_EDGE_VOICE", raising=False)
    assert tts.edge_voice() == "zh-TW-HsiaoChenNeural" and tts.edge_fallback_voice() == "female"
    monkeypatch.setenv("PROJECT_A_TTS_EDGE_VOICE", "zh-TW-YunJheNeural")
    assert tts.edge_fallback_voice() == "male"


def test_rate_and_voice_can_be_overridden(monkeypatch):
    monkeypatch.setenv("PROJECT_A_TTS_EDGE_RATE", "+0%")
    monkeypatch.setenv("PROJECT_A_TTS_EDGE_VOICE", "zh-TW-YunJheNeural")
    assert tts.edge_rate(1.25) == "+0%" and tts.edge_voice() == "zh-TW-YunJheNeural"


def test_sentence_segments_split_only_at_sentence_ends():
    assert tts.sentence_segments("好的，我現在去拿筆。筆已經拿到桌面了。還需要別的嗎？") == [
        "好的，我現在去拿筆。", "筆已經拿到桌面了。", "還需要別的嗎？"]
    assert tts.sentence_segments("好，停下來了。說「繼續」或「放棄」。") == ["好，停下來了。", "說「繼續」或「放棄」。"]
    assert tts.speech_segments("一。二。", {"engine": "windows", "split_clauses": False}) == ["一。二。"]


def test_hedge_first_request_with_audio_wins(synth, tmp_path):
    synth.edge.communicate = FakeService({"delay": 0.0, "error": RuntimeError("closed")}, {"delay": 0.05})
    info = synth.synthesize_to_file("好的，我現在去拿筆。", tmp_path / "a.wav")
    assert info["engine_used"] == "edge" and not info.get("fallback")
    synth.edge.communicate = service = FakeService({"delay": 0.8}, {"delay": 0.02})
    started = time.monotonic()
    synth.synthesize_to_file("筆已經拿到桌面了。", tmp_path / "b.wav")
    assert len(service.calls) == 2 and time.monotonic() - started < 0.5  # did not wait for the slow one


def test_no_audio_in_time_falls_back_to_windows_without_raising(synth, tmp_path):
    synth.edge.communicate = FakeService({"delay": 5.0})
    started = time.monotonic()
    info = synth.synthesize_to_file("橡皮擦已經拿到桌面了。", tmp_path / "a.wav")
    assert info["engine_used"] == "windows" and info["fallback"] and "沒有聲音" in info["reason"]
    assert time.monotonic() - started < 1.0 and synth.windows_calls == ["橡皮擦已經拿到桌面了。"]
    assert synth.windows_voices == [("female", 1.125)]  # Yating/Hanhan, never Zhiwei, a little slower
    assert (tmp_path / "a.wav").is_file() and synth.edge.stats["fallback"] == 1


def test_dead_network_trips_the_breaker_after_one_fast_failure(synth, tmp_path):
    synth.edge.communicate = service = FakeService({"error": OSError("Cannot connect to host")})
    started = time.monotonic()
    first = synth.synthesize_to_file("第一句。", tmp_path / "a.wav")
    assert first["fallback"] and time.monotonic() - started < 0.3  # no 2.5 s wait on a dead network
    assert synth.edge.breaker_open()
    calls = len(service.calls)
    second = synth.synthesize_to_file("第二句。", tmp_path / "b.wav")
    assert second["fallback"] and len(service.calls) == calls  # the network is not tried again
    synth.edge.open_until = 0.0  # cooldown over
    synth.edge.communicate = FakeService({"delay": 0.0})
    assert synth.synthesize_to_file("第三句。", tmp_path / "c.wav")["engine_used"] == "edge"
    assert not synth.edge.breaker_open()


def test_two_slow_sentences_in_a_row_trip_the_breaker(synth, tmp_path):
    synth.edge.communicate = FakeService({"delay": 5.0})
    synth.synthesize_to_file("慢一。", tmp_path / "a.wav")
    assert not synth.edge.breaker_open()
    synth.synthesize_to_file("慢二。", tmp_path / "b.wav")
    assert synth.edge.breaker_open()


def test_disk_cache_survives_a_restart_and_needs_no_network(synth, tmp_path, monkeypatch):
    synth.edge.communicate = service = FakeService({"delay": 0.0})
    synth.synthesize_to_file("好的，我現在去拿筆。", tmp_path / "a.wav")
    again = tts.TtsSynthesizer()  # a new process after a restart: same cache directory
    again.edge.communicate = FakeService({"error": OSError("offline")})
    info = again.synthesize_to_file("好的，我現在去拿筆。", tmp_path / "b.wav")
    assert info["engine_used"] == "edge" and info["cached"] and len(service.calls) == 2
    assert again.edge.stats["cached"] == 1


def test_cache_key_includes_voice_and_rate(synth, tmp_path, monkeypatch):
    synth.edge.communicate = service = FakeService({"delay": 0.0})
    synth.synthesize_to_file("好。", tmp_path / "a.wav")
    monkeypatch.setenv("PROJECT_A_TTS_EDGE_RATE", "+20%")
    synth.synthesize_to_file("好。", tmp_path / "b.wav")
    assert {call[2] for call in service.calls} == {"+10%", "+20%"}


def test_prewarm_fetches_missing_sentences_two_at_a_time(synth, tmp_path, monkeypatch):
    monkeypatch.setenv("PROJECT_A_TTS_PREWARM_GAP", "0")
    synth.edge.communicate = FakeService({"delay": 0.05})
    synth.synthesize_to_file("已經有了。", tmp_path / "a.wav")
    synth.edge.communicate = service = FakeService({"error": RuntimeError("flaky")}, {"delay": 0.05})
    synth.prewarm(["已經有了。", "第一句。第二句。", "第三句。", "第四句。", "第五句。"])
    synth.prewarm_thread.join(timeout=20)
    state = synth.prewarm_state
    assert state["total"] == 5 and state["done"] == 5 and state["failed"] == 0 and not state["running"]
    assert service.peak <= 2 and "已經有了。" not in [c[0] for c in service.calls]  # cached: skipped
    synth.edge.communicate = FakeService({"error": OSError("offline")})
    assert synth.synthesize_to_file("第三句。", tmp_path / "b.wav")["cached"]


def test_fixed_sentences_cover_the_demo():
    from project_a_llm.tts_phrases import fixed_sentences
    sentences = fixed_sentences()
    for expected in ("好的，我現在去拿筆。", "筆已經拿到桌面了。", "好，停下來了。說「繼續」或「放棄」。",
                     "好的，我看一下桌面。", "員工A，員工B回覆同意了，我現在幫你拿立可帶。"):
        assert expected in sentences, expected
    assert any(s.startswith("立可帶是員工B的，你沒有權限直接拿。") for s in sentences)
    assert len(sentences) > 60


def test_a_sentence_that_fell_back_is_fetched_later_for_next_time(synth, tmp_path):
    synth.edge.communicate = FakeService({"delay": 0.6})  # too slow for the 0.3 s live budget
    first = synth.synthesize_to_file("慢慢來的一句。", tmp_path / "a.wav")
    assert first["fallback"]
    synth.backfill_thread.join(timeout=10)
    synth.edge.communicate = FakeService({"error": OSError("offline")})
    again = synth.synthesize_to_file("慢慢來的一句。", tmp_path / "b.wav")
    assert again["engine_used"] == "edge" and again["cached"]


def test_slow_answers_pause_live_use_only_briefly(synth, tmp_path, monkeypatch):
    monkeypatch.setenv("PROJECT_A_TTS_EDGE_SLOW_COOLDOWN", "8")
    synth.edge.communicate = FakeService({"delay": 5.0})
    synth.synthesize_to_file("慢一。", tmp_path / "a.wav")
    synth.synthesize_to_file("慢二。", tmp_path / "b.wav")
    assert synth.edge.breaker_open() and not synth.edge.open_hard
    assert synth.edge.open_until - synth.edge.clock() <= 8.1
