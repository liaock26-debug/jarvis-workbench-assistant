"""Streamed speech (2026-12-19 night): sentences are spoken while the model is still writing, the next
ones are synthesised during playback, a long first sentence starts at its first pause, a sentence
that claims or promises an action waits until a tool has really done something, and the arm start
is acknowledged at once. Every part has an off switch."""
import threading
import time

import pytest

from test_voice_mute import make_loop, wait_for


def streaming_turn(chunks, *, events=(), finish_after=None, final=None):
    """A voice loop whose current turn grows chunk by chunk (like model deltas) and then finishes."""
    v, voice_events, synthesized, _ = make_loop()
    session = {"busy": True, "phase": "等待模型", "turns": [dict(turn_id="t1", content="", final="", error="")],
               "events": list(events)}
    v.node.sessions["s"] = session
    v.sid = "s"
    v.stop_event = threading.Event()
    v.command = lambda **k: None
    said = []

    def speak(text, phase="notice", interruptible=False):
        said.append((round(time.monotonic() - started, 2), phase, text))
        time.sleep(0.3)          # playback takes time; the stream goes on meanwhile
        return True
    v.speak = speak

    def grow():
        for delay, text in chunks:
            time.sleep(delay)
            with v.node.lock:
                session["turns"][-1]["content"] += text
        time.sleep(finish_after if finish_after is not None else 0.4)
        with v.node.lock:
            session["turns"][-1]["final"] = final if final is not None else session["turns"][-1]["content"]
            session["busy"] = False
    started = time.monotonic()
    threading.Thread(target=grow, daemon=True).start()
    turn = v._wait_for_answer("t1", stream_tts=True)
    return turn, said, voice_events, synthesized, session, v


def test_sentences_are_spoken_as_they_stream_in():
    turn, said, *_ = streaming_turn([(0.1, "筆在 A1。"), (0.4, "你要我拿過來嗎？")])
    assert [t for _, _, t in said] == ["筆在 A1。", "你要我拿過來嗎？"]
    assert said[0][0] < 0.4                       # the first sentence did not wait for the second
    assert turn["_spoken_prefix"] == "筆在 A1。你要我拿過來嗎？"


def test_a_long_first_sentence_starts_at_its_first_pause(monkeypatch):
    turn, said, *_ = streaming_turn([(0.1, "立可帶是員工B的物品，目前放在 B1"), (0.6, " 的收納格裡面。")])
    assert said[0][2] == "立可帶是員工B的物品，"
    assert said[0][0] < 0.5
    monkeypatch.setenv("PROJECT_A_STREAM_FIRST_PAUSE", "0")
    turn, said, *_ = streaming_turn([(0.1, "立可帶是員工B的物品，目前放在 B1"), (0.6, " 的收納格裡面。")])
    assert said[0][2] == "立可帶是員工B的物品，目前放在 B1 的收納格裡面。"


@pytest.mark.parametrize("claim", ["好的，我現在幫你把筆拿到桌面。", "我已經幫你通知員工B了。",
                                   "好，我幫你拿立可帶。", "沒問題，我馬上把筆芯盒拿過來。"])
def test_a_claim_is_not_streamed_before_a_tool_has_done_anything(claim):
    """The permission gate may still refuse, or the claim may be an unbacked one the turn retracts."""
    turn, said, voice_events, *_ = streaming_turn([(0.1, claim)], final="立可帶是員工B的，你沒有權限直接拿。")
    assert said == []
    assert any(e["kind"] == "stream_held" for e in voice_events)
    assert turn["_spoken_prefix"] == ""          # the caller says the final answer instead


def test_a_claim_after_the_arm_was_dispatched_is_spoken():
    events = [dict(turn_id="t1", kind="arm_dispatch")]
    turn, said, *_ = streaming_turn([(0.1, "好的，我現在把筆拿到桌面。")], events=events)
    assert [t for _, _, t in said if _ != "progress_speech"][-1] == "好的，我現在把筆拿到桌面。"


def test_a_sentence_before_a_held_one_is_still_spoken_and_order_is_kept():
    turn, said, *_ = streaming_turn([(0.1, "筆在 A1。"), (0.3, "我現在幫你拿過來。"), (0.3, "請稍等。")])
    assert [t for _, _, t in said] == ["筆在 A1。"]   # nothing after the held sentence jumps ahead


def test_the_arm_start_is_acknowledged_at_once():
    v_events = []
    turn, said, *_ = streaming_turn([(1.5, "")], events=[dict(turn_id="t1", kind="arm_dispatch")],
                                    finish_after=0.2, final="好的，已經完成。")
    assert said and said[0][1] == "progress_speech" and said[0][0] < 1.0


def test_streaming_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("PROJECT_A_STREAM_SPEECH", "0")
    turn, said, *_ = streaming_turn([(0.1, "筆在 A1。"), (0.3, "你要我拿過來嗎？")])
    assert said == [] and turn["_spoken_prefix"] == ""


def test_later_sentences_are_synthesised_while_the_first_one_plays():
    turn, said, voice_events, synthesized, session, v = streaming_turn(
        [(0.1, "筆在 A1。立可帶在 B1。筆芯盒在 B2。")], finish_after=1.2)
    assert {"立可帶在 B1。", "筆芯盒在 B2。"} <= set(synthesized)   # warmed by the prefetcher
    assert wait_for(lambda: all(e.is_set() for e in v.tts_inflight.values()))


def test_prefetch_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("PROJECT_A_TTS_PREFETCH", "0")
    turn, said, voice_events, synthesized, session, v = streaming_turn(
        [(0.1, "筆在 A1。立可帶在 B1。")], finish_after=0.6)
    assert synthesized == []


def test_an_opening_acknowledgement_is_spoken_alone_first_and_the_rest_prefetched():
    turn, said, voice_events, synthesized, session, v = streaming_turn(
        [(0.1, "好的，筆已經在桌面上，你可以直接拿來寫字。")], finish_after=0.8)
    assert [t for _, _, t in said] == ["好的，", "筆已經在桌面上，你可以直接拿來寫字。"]
    assert "筆已經在桌面上，你可以直接拿來寫字。" in synthesized
    assert "好的，筆已經在桌面上，你可以直接拿來寫字。" not in synthesized   # no wasted synthesis


def test_an_acknowledgement_before_a_claim_is_not_split_off():
    """「好的，我現在幫你拿」 may still be refused by the permission gate: nothing is said early."""
    turn, said, *_ = streaming_turn([(0.1, "好的，我現在幫你把立可帶拿過來。")], final="立可帶是員工B的。")
    assert said == []


def test_the_acknowledgement_split_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("PROJECT_A_STREAM_ACK_SPLIT", "0")
    turn, said, *_ = streaming_turn([(0.1, "好的，筆已經在桌面上，你可以直接拿來寫字。")])
    assert said[0][2] == "好的，筆已經在桌面上，你可以直接拿來寫字。"


def test_the_opening_words_are_in_the_prewarm_list():
    from project_a_llm.tts_phrases import VOICE_LOOP
    assert {"好的，", "好，", "沒問題，"} <= set(VOICE_LOOP)


def test_a_sentence_already_in_the_voice_cache_is_not_split(monkeypatch):
    """A fixed sentence (「好的，我來整理桌面。」) is pre-warmed: it starts at once whole."""
    from project_a_llm.chat_voice import VoiceLoop
    monkeypatch.setattr(VoiceLoop, "speech_is_cached", lambda self, text: True)
    turn, said, *_ = streaming_turn([(0.1, "好的，我來整理桌面。")])
    assert said[0][2] == "好的，我來整理桌面。"
