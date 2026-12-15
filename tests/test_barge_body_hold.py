"""yield_v1 body: while the page holds a reply paused to listen, the robot keeps still.

The barge watcher (hostapp/barge_in.py, EMORI_BARGE_STYLE=yield) calls the driver's
``on_barge_yield("pause")`` when the page has paused the reply and ``on_barge_yield("end")``
when it resumes, commits or skips. In between, the reply's plan settles at once, no
recorded move plays on or starts, and the engagement lane starts nothing. The player caps
a hold so a lost "end" never freezes the robot. Nothing changes unless the hook is called:
every other RobotPlayer test runs without it.
"""

from __future__ import annotations

import time

import pytest

from emori_adapter import motion_trace
from emori_adapter.behavior import repertoire as R
from emori_adapter.hostapp.driver import LiveDriver, RobotPlayer
from emori_adapter.models import ContextSignal, DerivedSignals, MotionIntent
from emori_adapter.robot.client import DryRunRobotClient
from tests.test_robot_player_voice import (
    Gen,
    ScriptedVoice,
    _beats,
    _player,
    _reasons,
    _recorded,
    _wait,
)


@pytest.fixture
def fast_wake(monkeypatch):
    monkeypatch.setattr(RobotPlayer, "_WAKE_SETTLE_S", 0.01)


# --- the player -------------------------------------------------------------------

def test_a_hold_settles_a_speaking_plan_at_once_keeps_it_still_and_lets_it_resume(fast_wake):
    voice = ScriptedVoice()
    voice.speak()
    player, client = _player(voice)
    try:
        player.submit(_beats(8, duration=0.3))
        assert _wait(lambda: len(client.applied) >= 2)
        t_hold = time.monotonic()
        player.barge_hold(True)
        assert player.barge_held
        assert _wait(lambda: "cue settle" in _reasons(client), timeout_s=1.0)
        settled = next(t for t, i in client.applied if i.reason == "cue settle")
        assert settled - t_hold < 0.25, "the plan beat on after the reply paused"
        n_settled = len(client.applied)
        time.sleep(0.6)
        # Still while held, though this scripted voice never went quiet (a sustain beat
        # would have come within one beat otherwise).
        assert len(client.applied) == n_settled
        assert len([r for r in _reasons(client) if r.startswith("beat")]) < 8
        player.barge_hold(False)
        assert not player.barge_held
        # The reply resumed: the plan is still lingering, so its voice gets beats again.
        assert _wait(lambda: any(i.reason == "speaking (sustain)"
                                 for _, i in client.applied[n_settled:]), timeout_s=1.5)
    finally:
        player.stop()
        player.join()


def test_a_hold_stops_a_recording_and_none_starts_while_held(fast_wake):
    voice = ScriptedVoice()
    voice.speak()
    player, client = _player(voice)
    gen = Gen()
    try:
        player.submit(_recorded("dance", 3.0), guard=gen.guard())
        assert _wait(lambda: len(client.played) == 1)
        t_hold = time.monotonic()
        player.barge_hold(True)
        assert _wait(lambda: len(client.stopped) == 1, timeout_s=1.0)
        assert client.stopped[0][1] == "uuid-dance"
        assert client.stopped[0][0] - t_hold < 0.3
        assert _wait(lambda: "cue settle" in _reasons(client), timeout_s=1.0)
        # Newer sentences while held: a recording with a settle settles; a lone one is
        # skipped. Neither recording starts.
        gen.bump()
        n_applied = len(client.applied)
        player.submit(_recorded("wave", 1.0), guard=gen.guard())
        player.submit([MotionIntent(kind="play_recorded", move="solo", duration=1.0,
                                    reason="cue (recorded solo)")], guard=gen.guard())
        assert _wait(lambda: "cue settle" in _reasons(client)[n_applied:], timeout_s=1.0)
        time.sleep(0.3)
        assert [name for _, name in client.played] == ["dance"]
    finally:
        player.stop()
        player.join()


def test_a_plan_whose_voice_has_not_come_waits_through_a_hold_and_performs_on_resume(fast_wake):
    voice = ScriptedVoice()           # the page paused the reply: no voice yet
    player, client = _player(voice)
    try:
        player.barge_hold(True)
        player.submit(_beats(3, duration=0.2))
        time.sleep(0.4)
        assert client.applied == [], "moved in silence while the reply was paused"
        player.barge_hold(False)
        voice.speak()                 # the reply resumes
        assert _wait(lambda: "beat 0" in _reasons(client), timeout_s=1.0)
    finally:
        player.stop()
        player.join()


def test_a_batch_with_no_voice_goes_straight_to_its_settle_while_held(fast_wake):
    player, client = _player()
    try:
        player.barge_hold(True)
        player.submit(_beats(4, duration=0.2, speech=False))
        assert _wait(lambda: "cue settle" in _reasons(client), timeout_s=1.0)
        assert _reasons(client) == ["cue settle"]
    finally:
        player.stop()
        player.join()


def test_a_hold_lets_go_by_itself(fast_wake, monkeypatch):
    monkeypatch.setattr(RobotPlayer, "_BARGE_HOLD_MAX_S", 0.2)
    player, _client = _player()
    try:
        assert not player.barge_held
        player.barge_hold(True)
        assert player.barge_held
        assert _wait(lambda: not player.barge_held, timeout_s=1.0)
        player.barge_hold(True)
        player.barge_hold(False)
        assert not player.barge_held
    finally:
        player.stop()
        player.join()


def test_the_cap_outlasts_the_longest_yield_decision():
    # pause -> decision is at most yield_max_s (2.0 at most) + 0.3 s of verdict wait, and
    # a page that never acks falls back to duck after 0.6 s. The cap must not let the body
    # go while the hub is still deciding.
    from emori_adapter.hostapp.barge_in import BargeConfig

    from emori_adapter.hostapp.barge_in import YIELD_MAX_CAP_S

    cfg = BargeConfig()
    assert RobotPlayer._BARGE_HOLD_MAX_S > 2.0 + 0.3
    assert RobotPlayer._BARGE_HOLD_MAX_S > cfg.yield_max_s + 0.3
    # yield_v2: the max rule waits out a moving head, up to the cap
    assert RobotPlayer._BARGE_HOLD_MAX_S > YIELD_MAX_CAP_S + 0.3


# --- the driver ---------------------------------------------------------------------

class _HoldPlayer:
    """Records each batch and each hold; never busy, no thread."""

    busy = False

    def __init__(self) -> None:
        self.batches: list[list] = []
        self.holds: list[bool] = []
        self._held = False

    def submit(self, intents, *, drop_if_busy: bool = False, guard=None, yields=None) -> bool:
        self.batches.append(list(intents))
        return True

    def barge_hold(self, on: bool) -> None:
        self.holds.append(on)
        self._held = on

    @property
    def barge_held(self) -> bool:
        return self._held


class _OldPlayer:
    busy = False

    def __init__(self) -> None:
        self.batches: list[list] = []

    def submit(self, intents, *, drop_if_busy: bool = False, guard=None) -> bool:
        self.batches.append(list(intents))
        return True


@pytest.fixture
def traced(monkeypatch):
    lines: list[tuple[str, dict]] = []
    monkeypatch.setattr(motion_trace, "emit",
                        lambda stream, **fields: lines.append((stream, fields)))
    return lines


def _driver(monkeypatch, player) -> LiveDriver:
    monkeypatch.setenv("EMORI_HOLD_MOTION_WHILE_LISTENING", "0")
    return LiveDriver(DryRunRobotClient(), player=player, fiware_factory=None)


def _sig() -> DerivedSignals:
    return DerivedSignals(timestamp="2026-12-15T00:00:00Z", session_id="s1",
                          person_id="p1", context=ContextSignal())


def _recovery() -> list:
    return [R.gaze_to(0.0, pitch_deg=6.0, reason="recovery: return gaze to learner"),
            *R.nod(reason="recovery: affirming nod")]


def test_on_barge_yield_holds_and_frees_the_player(monkeypatch, traced):
    player = _HoldPlayer()
    driver = _driver(monkeypatch, player)
    driver.on_barge_yield("pause")
    driver.on_barge_yield("end")
    assert player.holds == [True, False]
    assert driver.counters["barge_hold"] == 1 and driver.counters["barge_release"] == 1
    assert [f for s, f in traced if s == "barge_hold"] == [{"on": True}, {"on": False}]


def test_on_barge_yield_is_harmless_on_a_player_without_a_hold(monkeypatch):
    driver = _driver(monkeypatch, _OldPlayer())
    driver.on_barge_yield("pause")
    driver.on_barge_yield("end")
    assert driver.counters["barge_hold"] == 1


def test_a_failing_hold_never_reaches_the_watcher(monkeypatch):
    player = _HoldPlayer()

    def boom(on):
        raise RuntimeError("player gone")

    player.barge_hold = boom
    driver = _driver(monkeypatch, player)
    driver.on_barge_yield("pause")          # no exception


def test_the_engagement_lane_starts_nothing_while_the_reply_is_paused(monkeypatch, traced):
    player = _HoldPlayer()
    driver = _driver(monkeypatch, player)
    driver.on_barge_yield("pause")
    driver._submit_engagement(_recovery(), _sig())
    assert player.batches == []
    assert driver.counters["engagement_held_barge"] == 1
    assert ("engagement", {"action": "held_barge"}) in traced
    driver.on_barge_yield("end")
    driver._submit_engagement(_recovery(), _sig())
    assert len(player.batches) == 1


def test_only_a_real_hold_holds_the_engagement_lane(monkeypatch):
    player = _OldPlayer()
    player.barge_held = object()            # a truthy non-bool (a Mock attribute) is no hold
    driver = _driver(monkeypatch, player)
    driver._submit_engagement(_recovery(), _sig())
    assert len(player.batches) == 1
    assert driver.counters["engagement_held_barge"] == 0
