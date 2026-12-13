"""EMORI_HOLD_MOTION_WHILE_LISTENING: the robot keeps still while the learner has the floor.

Every servo move is broadband noise at the head's own microphone. With the mic open the
engagement lane's nods, lean-ins and antenna wiggles reached the STT as answers the learner
never gave. With the flag on, that lane is held from the moment the turn arms until the
reply starts (watchdog ARMED, OPEN or SUBMITTED), and the "your turn" and re-prompt cues
become slow, head-only leans.

Off (the default) is every lane exactly as it was: the flag-off cases here pin that.
"""

from __future__ import annotations

import time

import pytest

from emori_adapter import motion_trace
from emori_adapter.behavior import repertoire as R
from emori_adapter.hostapp.driver import (
    LiveDriver,
    WatchdogTicker,
    hold_motion_while_listening,
)
from emori_adapter.models import ContextSignal, DerivedSignals
from emori_adapter.robot.client import DryRunRobotClient


class _Player:
    """Records each batch; never busy, no thread."""

    busy = False

    def __init__(self) -> None:
        self.batches: list[list] = []

    def submit(self, intents, *, drop_if_busy: bool = False, guard=None) -> bool:
        self.batches.append(list(intents))
        return True


def _driver(monkeypatch, *, hold: bool) -> LiveDriver:
    # On by default since 2026-12-13: "off" is said out loud.
    monkeypatch.setenv("EMORI_HOLD_MOTION_WHILE_LISTENING", "1" if hold else "0")
    return LiveDriver(DryRunRobotClient(), player=_Player(), fiware_factory=None)


def _sig() -> DerivedSignals:
    return DerivedSignals(timestamp="2026-12-10T00:00:00Z", session_id="s1",
                          person_id="p1", context=ContextSignal())


def _analysis() -> dict:
    return {
        "type": "pokamind_analysis_update",
        "seq": 1,
        "body_language": {"posture": "upright", "engagement_score": 52.4},
        "body_language_metrics": {"engagement": 52.4, "confidence": 43.7},
        "communication_styles": {"neutral": 12.41, "steady": 7.81},
    }


def _floor(driver: LiveDriver, state: str) -> None:
    """Walk the real watchdog to ``state`` the way the page's events do."""

    now = time.monotonic()
    if state == "IDLE":
        return
    driver.watchdog.on_armed(now=now)
    if state in ("OPEN", "SUBMITTED"):
        driver.watchdog.on_user_speaking(now=now)
    if state == "SUBMITTED":
        driver.watchdog.on_submitted(now=now)
    assert driver.watchdog.state.name == state


def _recovery() -> list:
    """The engine's 'recovery' batch: a gaze, a nod and an antenna wiggle."""

    return [R.gaze_to(0.0, pitch_deg=6.0, reason="recovery: return gaze to learner"),
            *R.nod(reason="recovery: affirming nod"),
            *R.antenna_wiggle(reason="recovery: re-capture attention")]


@pytest.fixture
def traced(monkeypatch):
    lines: list[tuple[str, dict]] = []
    monkeypatch.setattr(motion_trace, "emit",
                        lambda stream, **fields: lines.append((stream, fields)))
    return lines


# --- the flag ---------------------------------------------------------------------

@pytest.mark.parametrize("raw, on", [(None, True), ("", True), ("1", True), (" 1 ", True),
                                     ("true", True), ("0", False), ("false", False),
                                     ("no", False), ("off", False)])
def test_the_flag_is_on_unless_it_is_turned_off(monkeypatch, raw, on):
    if raw is None:
        monkeypatch.delenv("EMORI_HOLD_MOTION_WHILE_LISTENING", raising=False)
    else:
        monkeypatch.setenv("EMORI_HOLD_MOTION_WHILE_LISTENING", raw)
    assert hold_motion_while_listening() is on


def test_the_flag_is_read_once_at_construction(monkeypatch):
    driver = _driver(monkeypatch, hold=True)
    monkeypatch.setenv("EMORI_HOLD_MOTION_WHILE_LISTENING", "0")
    assert driver.hold_motion_while_listening is True
    assert _driver(monkeypatch, hold=False).hold_motion_while_listening is False


def test_listen_still_alone_does_not_hold_the_engagement_lane(monkeypatch):
    monkeypatch.setenv("EMORI_LISTEN_STILL", "1")
    driver = _driver(monkeypatch, hold=False)
    _floor(driver, "OPEN")
    driver._submit_engagement(_recovery(), _sig())
    assert len(driver.player.batches) == 1
    assert driver.counters["engagement_held_listening"] == 0


def test_a_driver_built_without_init_reads_as_off():
    driver = LiveDriver.__new__(LiveDriver)
    assert driver.hold_motion_while_listening is False
    assert driver._learner_has_floor() is False


# --- the engagement lane ----------------------------------------------------------

@pytest.mark.parametrize("state", ["IDLE", "ARMED", "OPEN", "SUBMITTED"])
def test_flag_off_the_lane_moves_whoever_has_the_floor(monkeypatch, traced, state):
    driver = _driver(monkeypatch, hold=False)
    _floor(driver, state)
    driver._submit_engagement(_recovery(), _sig())
    assert [i.reason for i in driver.player.batches[0]] == [i.reason for i in _recovery()]
    assert driver.counters["engagement_held_listening"] == 0
    assert ("engagement", {"action": "submitted"}) in traced


@pytest.mark.parametrize("state", ["ARMED", "OPEN", "SUBMITTED"])
def test_flag_on_the_lane_is_held_while_the_learner_has_the_floor(monkeypatch, traced, state):
    driver = _driver(monkeypatch, hold=True)
    _floor(driver, state)
    driver._submit_engagement(_recovery(), _sig())
    assert driver.player.batches == []                   # the nod and the wiggle never play
    assert driver.counters["engagement_held_listening"] == 1
    assert driver.counters["engagement_yielded_to_speech"] == 0
    assert ("engagement", {"action": "held_listening", "gaze": False}) in traced


def test_flag_on_the_lane_moves_again_once_the_reply_starts(monkeypatch, traced):
    driver = _driver(monkeypatch, hold=True)
    driver._submit_engagement(_recovery(), _sig())       # IDLE: nobody is talking
    assert len(driver.player.batches) == 1
    _floor(driver, "SUBMITTED")
    driver._submit_engagement(_recovery(), _sig())
    assert len(driver.player.batches) == 1
    driver.watchdog.on_ai_utterance(now=time.monotonic())
    driver._submit_engagement(_recovery(), _sig())
    assert len(driver.player.batches) == 2
    assert driver.counters["engagement_held_listening"] == 1


def test_only_the_engines_neutral_gaze_gets_through_and_slower(monkeypatch, traced):
    driver = _driver(monkeypatch, hold=True)
    _floor(driver, "OPEN")
    driver._submit_engagement([R.neutral_gaze(reason="idle / unknown")], _sig())
    (batch,) = driver.player.batches
    (gaze,) = batch
    assert gaze.kind == "goto" and gaze.head == R.neutral_gaze().head
    assert gaze.antennas is None and gaze.body_yaw is None
    assert gaze.duration >= 1.2 > R.neutral_gaze().duration
    assert ("engagement", {"action": "held_listening", "gaze": True}) in traced


@pytest.mark.parametrize("speaking", ["cue", "player"])
def test_the_held_gaze_yields_to_the_robots_own_voice(monkeypatch, traced, speaking):
    # Holding must never move more than not holding: off, the lane yields to speech.
    driver = _driver(monkeypatch, hold=True)
    _floor(driver, "OPEN")
    if speaking == "cue":
        monkeypatch.setattr(type(driver.cue), "speaking", property(lambda self: True))
    else:
        driver.player.performing_speech = True
    driver._submit_engagement([R.neutral_gaze(reason="idle / unknown")], _sig())
    assert driver.player.batches == []
    assert driver.counters["engagement_held_listening"] == 1
    assert ("engagement", {"action": "held_listening", "gaze": False}) in traced


@pytest.mark.parametrize("intent", [
    R.gaze_to(0.0, pitch_deg=10.0, reason="lean in"),                 # a different pose
    R.perk_antennas(),                                                # antennas only
    R.neutral_gaze().model_copy(update={"antennas": (0.5, -0.5)}),    # gaze + antennas
])
def test_nothing_but_a_bare_neutral_gaze_gets_through(monkeypatch, intent):
    driver = _driver(monkeypatch, hold=True)
    _floor(driver, "OPEN")
    driver._submit_engagement([intent], _sig())
    assert driver.player.batches == []


def test_a_whole_analysis_cycle_still_runs_while_its_motion_is_held(monkeypatch):
    driver = _driver(monkeypatch, hold=True)
    _floor(driver, "OPEN")
    assert driver.on_analysis(driver.stamp(_analysis()))["ok"] is True
    assert driver.counters["cycles"] == 1
    assert all(not any(i.antennas for i in b) for b in driver.player.batches)
    assert driver.counters["engagement_held_listening"] == 1


def test_the_motion_owner_switch_still_wins(monkeypatch):
    monkeypatch.setenv("EMORI_ROS_MOTION_OWNER", "ros")
    driver = _driver(monkeypatch, hold=True)
    _floor(driver, "OPEN")
    driver._submit_engagement([R.neutral_gaze()], _sig())
    assert driver.player.batches == []
    assert driver.counters["engagement_suppressed_by_owner"] == 1
    assert driver.counters["engagement_held_listening"] == 0


# --- the "your turn" cue ----------------------------------------------------------

def test_flag_off_your_turn_is_the_perked_listening_gesture(monkeypatch):
    driver = _driver(monkeypatch, hold=False)
    assert driver.on_turn_armed({})["ok"] is True
    assert [i.model_dump() for i in driver.player.batches[-1]] == [
        i.model_dump() for i in R.listening_gesture(reason="your turn (mic armed)")]


def test_flag_on_your_turn_is_a_slow_head_only_lean(monkeypatch):
    driver = _driver(monkeypatch, hold=True)
    assert driver.on_turn_armed({})["ok"] is True
    (lean,) = driver.player.batches[-1]
    assert lean.antennas is None and lean.body_yaw is None
    assert lean.head == R.listening_gesture()[0].head    # the same pose, reached slowly
    assert lean.duration > R.listening_gesture()[0].duration
    assert lean.interpolation == "minjerk"
    assert driver.watchdog.state.name == "OPEN"


# --- the watchdog re-prompt -------------------------------------------------------

def _reprompt_motion(monkeypatch, driver) -> list:
    sent: list[list] = []
    monkeypatch.setattr(driver, "submit_legacy_motion",
                        lambda intents, **kw: sent.append(list(intents)) or True)
    WatchdogTicker(driver, tick_s=10.0)._reprompt_gesture()
    return sent


def test_flag_off_the_reprompt_keeps_its_antenna_flicks(monkeypatch):
    sent = _reprompt_motion(monkeypatch, _driver(monkeypatch, hold=False))
    assert [i.model_dump() for i in sent[0]] == [
        i.model_dump() for i in R.reprompt_gesture(reason="watchdog: re-prompt")]


def test_flag_on_the_reprompt_is_a_slow_head_only_lean(monkeypatch):
    sent = _reprompt_motion(monkeypatch, _driver(monkeypatch, hold=True))
    (batch,) = sent
    assert batch and all(i.kind == "goto" and i.antennas is None for i in batch)
    assert batch[-1].head == R.listening_gesture()[0].head   # settles back to listening


def test_a_fake_driver_that_answers_anything_gets_the_legacy_reprompt():
    class _Anything:
        def __getattr__(self, name):
            return lambda *a, **k: True

    sent: list[list] = []

    class _Fake(_Anything):
        def submit_legacy_motion(self, intents, **kw):
            sent.append(list(intents))
            return True

    WatchdogTicker(_Fake(), tick_s=10.0)._reprompt_gesture()
    assert any(i.kind == "antennas" for i in sent[0])


# --- the shapes -------------------------------------------------------------------

@pytest.mark.parametrize("shape", [R.listening_lean, R.reprompt_lean])
def test_the_quiet_shapes_never_touch_the_antennas_or_the_body(shape):
    batch = shape()
    assert batch and all(i.kind == "goto" for i in batch)
    assert all(i.antennas is None and i.body_yaw is None for i in batch)
    moving = [i for i in batch if "(hold)" not in i.reason]
    assert all(i.interpolation == "minjerk" and i.duration >= 0.9 for i in moving)
