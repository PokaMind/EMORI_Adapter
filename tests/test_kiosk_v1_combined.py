"""The kiosk-v1 flags together: the combinations no single item's tests can see.

EMORI_EARLY_SUMMARY (the ending starts when the frame acknowledges it), EMORI_GESTURE_BACK_V2
(the strict push back and its gesture-end safety) and EMORI_HOLD_MOTION_WHILE_LISTENING (the
engagement lane keeps still while the learner has the floor) all touch the end of a session.
Each is pinned on its own elsewhere; these pin how they meet.
"""

from __future__ import annotations

from emori_adapter.hostapp import driver as drv
from tests.test_early_summary import _driver, _farewells, _stop

_RECEIVED = {"type": "pokamind_session_end_progress", "step": "received"}


def _utter(d, seq=1):
    d.on_utterance(d.stamp({"type": "pokamind_ai_utterance", "seq": seq, "text": "Hi."}))


def test_a_push_after_the_frame_acknowledged_its_own_end_sends_no_second_end(monkeypatch):
    # The frame ended the session itself ('received' with no end asked for): the ending is
    # already in flight, so a strict push back is the answer to it, not a second `end`.
    monkeypatch.setenv("EMORI_GESTURE_BACK_V2", "1")
    d, moves = _driver(early=True)
    try:
        _utter(d)
        d.on_turn_armed(d.stamp({"type": "pokamind_turn_armed"}))
        assert d.pop_cmd() is None
        out = d.on_end_progress(_RECEIVED)
        assert out["ending"] is True and out["ack"] == drv.ENDING_ACK["en"]["learner"]
        assert d.end_requested_at is not None

        assert d.request_gesture_end() is False
        assert d.pop_cmd() is None                     # no `end` stacked on the page's own
        assert len(_farewells(moves)) == 1
    finally:
        _stop(d)


def test_without_v2_the_same_push_still_asks_for_the_end(monkeypatch):
    # The flag off, request_gesture_end is the one it has always been, early summary or not.
    monkeypatch.delenv("EMORI_GESTURE_BACK_V2", raising=False)
    d, _ = _driver(early=True)
    try:
        _utter(d)
        d.on_turn_armed(d.stamp({"type": "pokamind_turn_armed"}))
        d.on_end_progress(_RECEIVED)
        assert d.request_gesture_end() is True
        assert d.pop_cmd() == "end"
    finally:
        _stop(d)


def test_a_strict_push_before_the_acknowledgement_is_answered_as_a_gesture(monkeypatch):
    monkeypatch.setenv("EMORI_GESTURE_BACK_V2", "1")
    d, _ = _driver(early=True)
    try:
        _utter(d)
        d.on_turn_armed(d.stamp({"type": "pokamind_turn_armed"}))
        assert d.request_gesture_end() is True
        assert d.pop_cmd() == "end"
        out = d.on_end_progress(_RECEIVED)
        assert out["ending"] is True and out["ack"] == drv.ENDING_ACK["en"]["gesture"]
    finally:
        _stop(d)


def test_holding_still_for_the_learner_never_holds_the_farewell(monkeypatch):
    # The learner has the floor (the turn is open) when the frame acknowledges the end: the
    # quiet-listening hold is the engagement lane's, and the farewell is not part of it.
    monkeypatch.setenv("EMORI_HOLD_MOTION_WHILE_LISTENING", "1")
    d, moves = _driver(early=True)
    try:
        assert d.hold_motion_while_listening is True
        _utter(d)
        d.on_turn_armed(d.stamp({"type": "pokamind_turn_armed"}))
        assert d._learner_has_floor() is True  # noqa: SLF001 - the state the hold keys on
        assert d.on_end_progress(_RECEIVED)["ending"] is True
        assert len(_farewells(moves)) == 1
    finally:
        _stop(d)
