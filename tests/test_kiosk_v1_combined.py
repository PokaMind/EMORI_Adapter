"""The kiosk-v1 flags together: the combinations no single item's tests can see.

EMORI_EARLY_SUMMARY (the ending starts when the frame acknowledges it), EMORI_GESTURE_BACK_V2
(the strict push back and its gesture-end safety) and EMORI_HOLD_MOTION_WHILE_LISTENING (the
engagement lane keeps still while the learner has the floor) all touch the end of a session.
Each is pinned on its own elsewhere; these pin how they meet.
"""

from __future__ import annotations

import pytest

from emori_adapter.hostapp import driver as drv
from tests.test_early_summary import _driver, _farewells, _stop
from tests.test_early_summary import _roster  # noqa: F401 - a fixture, used by name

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


# --- After 'received' the robot is saying goodbye: nothing else moves its head -------------

_ANALYSIS = {
    "type": "pokamind_analysis_update",
    "seq": 1,
    "body_language": {"posture": "upright", "engagement_score": 52.4},
    "body_language_metrics": {"engagement": 52.4, "confidence": 43.7},
    "communication_styles": {"neutral": 12.41, "steady": 7.81},
}


def test_a_cycle_relayed_while_the_frame_finalizes_moves_nothing(monkeypatch):
    # The frame may keep relaying analysis cycles after it acknowledged the end. Their
    # engagement nods and leans must not resume over the robot's own spoken summary.
    monkeypatch.setenv("EMORI_HOLD_MOTION_WHILE_LISTENING", "1")
    d, moves = _driver(early=True)
    try:
        _utter(d)
        assert d.on_end_progress(_RECEIVED)["ending"] is True
        before = list(moves)
        for seq in range(1, 4):
            d.on_analysis(d.stamp({**_ANALYSIS, "seq": seq}))
        assert moves == before
        assert d.counters["engagement_held_ending"] == 3
    finally:
        _stop(d)


def test_a_turn_armed_after_the_acknowledgement_is_no_turn(monkeypatch):
    # A gesture asked for the end; the frame acknowledged it, then its last sentence
    # finished and it armed a turn on the way out. No second `end`, no "your turn" lean
    # queued behind the farewell.
    monkeypatch.setenv("EMORI_GESTURE_BACK_V2", "1")
    monkeypatch.setenv("EMORI_HOLD_MOTION_WHILE_LISTENING", "1")
    d, moves = _driver(early=True)
    try:
        _utter(d)
        d.on_turn_armed(d.stamp({"type": "pokamind_turn_armed"}))
        assert d.request_gesture_end() is True
        assert d.pop_cmd() == "end"
        assert d.on_end_progress(_RECEIVED)["ending"] is True
        before = list(moves)
        d.on_turn_armed(d.stamp({"type": "pokamind_turn_armed"}))
        assert d.pop_cmd() is None
        assert moves == before
        assert len(_farewells(moves)) == 1
    finally:
        _stop(d)


def test_without_early_summary_a_late_turn_armed_is_what_it_always_was(monkeypatch):
    monkeypatch.setenv("EMORI_HOLD_MOTION_WHILE_LISTENING", "1")
    d, moves = _driver(early=False)
    try:
        _utter(d)
        d.on_end_progress(_RECEIVED)
        d.on_turn_armed(d.stamp({"type": "pokamind_turn_armed"}))
        assert "your turn (mic armed, quiet)" in moves
    finally:
        _stop(d)


def test_the_idle_tick_holds_while_the_robot_says_goodbye(monkeypatch):
    monkeypatch.setenv("EMORI_START_ATTENTIVE_IDLE", "1")
    d, moves = _driver(early=True)
    try:
        idle = drv.IdleTicker(d, idle_after_s=0.0, attentive_while_starting=True)
        _utter(d)
        idle._tick()  # noqa: SLF001
        assert moves[-1] == "idle: stay alive"
        assert d.on_end_progress(_RECEIVED)["ending"] is True
        before = list(moves)
        idle._tick()  # noqa: SLF001
        assert moves == before and d.counters["idle_held_ending"] == 1
        # Once the session is finalized, the idle tick is the one it always was.
        d.on_completed(d.stamp({"type": "pokamind_session_completed", "status": "completed",
                                "results": {"ok": True}}))
        idle._tick()  # noqa: SLF001
        assert moves[-1] == "idle: stay alive"
    finally:
        _stop(d)


# --- The whole ending through the app, every new flag on (as the test robot runs) ----------

_ALL_FLAGS = ("EMORI_EARLY_SUMMARY", "EMORI_HOLD_MOTION_WHILE_LISTENING", "EMORI_GESTURE_BACK_V2",
              "EMORI_QR_FAST", "EMORI_SCAN_ACK", "EMORI_LANG_EPOCH", "EMORI_START_ATTENTIVE_IDLE")


@pytest.mark.usefixtures("_roster")
def test_a_silent_learner_ends_once_with_one_ack_and_one_summary_all_flags_on(
        monkeypatch, tmp_path):
    from emori_adapter.hostapp import pages
    from tests.test_early_summary import _cycle, _kiosk, _open, _say

    for name in _ALL_FLAGS:
        monkeypatch.setenv(name, "1")
    client = _kiosk(monkeypatch, tmp_path, early=True, cached=drv.ending_lines("en"))
    with client:
        page = _open(client)
        assert page.startswith(pages.SESSION_HTML_EARLY_SUMMARY[:200])
        assert "cache_only=1" in page
        driver = client.app.state.driver
        live = client.app.state.glue.live_session
        moves: list[str] = []
        real = driver.submit_legacy_motion
        driver.submit_legacy_motion = lambda intents, **kw: (
            moves.extend(str(getattr(i, "reason", "")) for i in intents), real(intents, **kw))[1]

        _cycle(client, type="pokamind_ai_utterance", seq=1, text="Hello.")
        _cycle(client, type="pokamind_tts_ended")
        _cycle(client, type="pokamind_turn_armed")
        assert "your turn (mic armed, quiet)" in moves
        _cycle(client, **_ANALYSIS)                       # the learner has the floor: held
        assert driver.counters["engagement_held_listening"] == 1
        assert _say(client, drv.ENDING_ACK["en"]["robot"]) == 409   # no Piper while live

        # The silence watchdog ends it: one `end`, a winding-down nod, still no Piper.
        ticker = drv.WatchdogTicker(driver, tick_s=10.0, end_grace_s=12.0,
                                    end_grace_talked_s=150.0)
        ticker._request_pokamind_end("watchdog_force_ends")
        assert client.get("/api/pending-cmd").json()["cmd"] == "end"
        assert any(m.startswith("winding down") for m in moves)
        assert _say(client, drv.ENDING_ACK["en"]["robot"]) == 409

        # A strict push while that end is in flight: no second `end`.
        assert driver.request_gesture_end() is False
        assert client.get("/api/pending-cmd").json()["cmd"] is None

        received = _cycle(client, type="pokamind_session_end_progress", step="received")
        assert received["ending"] is True
        assert live() is True                             # add-ons still see the session
        assert _say(client, received["ack"] + " " + received["summary"]) == 200
        assert client.tts.synthesized == []
        assert _cycle(client, type="pokamind_session_end_progress",
                      step="received")["ending"] is False

        # The frame still relays a cycle and arms a turn on the way out: nothing moves.
        before = list(moves)
        _cycle(client, **_ANALYSIS)
        _cycle(client, type="pokamind_turn_armed")
        assert moves == before
        assert client.get("/api/pending-cmd").json()["cmd"] is None

        done = _cycle(client, type="pokamind_session_completed", status="completed",
                      results={"ok": True})
        assert done["completed"] is True and done["spoken_summary"] == received["summary"]
        assert live() is False
        # The completion is the page's own exit (finish): no `home` is needed or sent.
        assert client.get("/api/pending-cmd").json()["cmd"] is None
    assert len(_farewells(moves, "farewell (end received)")) == 1
    assert _farewells(moves, "farewell (session end)") == []


# --- The silent learner at the test robot's recommended turn values -------------------------

_SILENT_LEARNER_ENV = {
    "EMORI_TURN_REPROMPT_S": "12", "EMORI_TURN_FIRST_REPROMPT_S": "12",
    "EMORI_TURN_REPROMPT_EVERY_S": "10", "EMORI_TURN_MAX_REPROMPTS": "2",
    "EMORI_TURN_CEILING_S": "30", "EMORI_TURN_FIRST_CEILING_S": "30",
    "EMORI_TURN_PRESENT_SILENCE_S": "30", "EMORI_TURN_PRESENT_QUIET_S": "30",
}


@pytest.mark.parametrize("present", [True, False])
@pytest.mark.parametrize("first_turn", [True, False])
def test_the_recommended_values_check_in_twice_then_end_at_thirty_seconds(
        monkeypatch, present, first_turn):
    for name, value in _SILENT_LEARNER_ENV.items():
        monkeypatch.setenv(name, value)
    d, _ = _driver(early=True)
    try:
        wd = d.watchdog
        if not first_turn:
            wd.on_armed(now=0.0)
            wd.on_user_speaking(now=0.0)
            wd.on_submitted(now=1.0)
        wd.on_armed(now=100.0)
        wd.on_user_speaking(now=100.0)
        seen = {}
        for tenth in range(1, 400):
            t = 100.0 + tenth / 10
            action = wd.due(now=t, present=present)
            if action:
                seen.setdefault(action, []).append(round(t - 100.0, 1))
            if action == "force_end":
                break
        assert seen["reprompt"] == [12.0, 22.0]
        assert seen["force_end"] == [30.0]
    finally:
        _stop(d)
