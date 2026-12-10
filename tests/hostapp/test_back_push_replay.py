"""The strict push back (``EMORI_GESTURE_BACK_V2=1``) against a real robot's own head.

``tests/fixtures/back_push_residual.csv`` is about ten minutes of the residual head pitch a
v2 robot reported at 10 Hz, numbers only: idle time, one roleplay session with every move
the robot made while it talked and listened, and one real push back by a person. The
default detector reads the robot's own moves in it as pushes; the strict one has to find
the one push and nothing else.

Stillness is computed the way ``GestureTicker._robot_still`` computes it, from what the
trace carries: the node's head_moving flag, the ticks since it was last set, and a steady
commanded pitch.
"""

from __future__ import annotations

import math
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from emori_adapter.hostapp import driver as driver_module
from emori_adapter.hostapp.driver import GestureTicker
from emori_adapter.hostapp.gestures import BackPushDetector, StillBackPushDetector

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "back_push_residual.csv"

# Seconds from the first sample. The residual left a quiet baseline at 428.94 s, the only
# drop from quiet in the whole trace, and the push had been held long enough 0.4 s later.
PUSH_WINDOW_S = (429.19, 429.40)


def _samples() -> list[tuple[float, float, float, bool]]:
    """(t, residual pitch rad, commanded pitch rad, moving) for every row of the fixture."""

    rows = []
    for line in FIXTURE.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#") or line.startswith("t_s"):
            continue
        t, res, cmd, moving = line.split(",")
        rows.append((float(t), math.radians(float(res)), math.radians(float(cmd)),
                     moving == "1"))
    return rows


def _replay(samples, *, settle_ticks: int = 5, **detector) -> list[float]:
    """The times the strict detector fires, fed the way the ticker feeds it."""

    back = StillBackPushDetector(**detector)
    since_move = 0
    last_cmd = None
    fires = []
    for t, res, cmd, moving in samples:
        since_move = 0 if moving else since_move + 1
        steady = (last_cmd is not None
                  and abs(cmd - last_cmd) < driver_module._BACK_PUSH_STEADY_RAD)
        last_cmd = cmd
        still = not moving and since_move >= settle_ticks and steady
        if back.update(res, still=still):
            fires.append(t)
    return fires


def _in_push(t: float) -> bool:
    return PUSH_WINDOW_S[0] <= t <= PUSH_WINDOW_S[1]


def test_the_fixture_is_the_whole_trace():
    samples = _samples()
    assert len(samples) > 5000
    assert samples[-1][0] > 590.0
    assert any(moving for *_, moving in samples)


def test_the_one_real_push_fires_once_and_nothing_else_does():
    fires = _replay(_samples())

    assert len(fires) == 1, fires
    assert _in_push(fires[0]), fires


@pytest.mark.parametrize("knobs", [
    {"rise_rad": 0.07},
    {"rise_rad": 0.10},
    {"quiet_ticks": 3},
    {"quiet_ticks": 4},
    {"settle_ticks": 1},
    {"settle_ticks": 3},
])
def test_it_holds_across_the_range_it_was_checked_at(knobs):
    knobs = dict(knobs)
    settle = knobs.pop("settle_ticks", 5)
    fires = _replay(_samples(), settle_ticks=settle, **knobs)

    assert len(fires) == 1 and _in_push(fires[0]), (knobs, fires)


def test_the_default_detector_reads_the_robots_own_moves_as_pushes():
    # Why the strict one exists: the same trace, through the absolute-threshold detector.
    legacy = BackPushDetector()
    fires = [t for t, res, _cmd, _moving in _samples() if legacy.update(res)]

    assert len([t for t in fires if not _in_push(t)]) > 5


# --- the same trace through the ticker itself --------------------------------------------


class _Driver:
    """The parts of LiveDriver the gesture ticker touches, at idle in an add-on mode."""

    def __init__(self) -> None:
        self.counters: Counter = Counter()
        self.player = SimpleNamespace(busy=False)
        self.tracker = SimpleNamespace(active=False, cycles=0)
        self.motions: list[list] = []

    def enqueue_cmd(self, cmd: str) -> None:
        raise AssertionError("nothing to end at idle")

    def submit_legacy_motion(self, intents, *, drop_if_busy=False) -> bool:
        self.motions.append([i.reason for i in intents])
        return True

    def touch(self) -> None:
        pass


def test_the_ticker_finds_the_same_one_push(monkeypatch):
    monkeypatch.setenv("EMORI_GESTURE_MODE", "push_turn")
    monkeypatch.setenv("EMORI_GESTURE_BACK_EXIT", "1")
    monkeypatch.setenv("EMORI_GESTURE_BACK_V2", "1")
    monkeypatch.delenv("EMORI_GESTURE_BEGIN", raising=False)
    monkeypatch.delenv("EMORI_GESTURE_RESIDUAL", raising=False)
    now = [0.0]
    ticker = GestureTicker(_Driver(), clock=lambda: now[0])
    pushed: list[float] = []
    ticker.on_back = lambda: pushed.append(now[0]) or True

    for t, res, cmd, moving in _samples():
        now[0] = t
        motion = {"active": moving, "head_moving": moving,
                  "command": {"roll": 0.0, "pitch": cmd, "yaw": 0.0},
                  "residual": {"roll": 0.0, "pitch": res, "yaw": 0.0}}
        ticker.process_pose((0.0, res, 0.0), motion)

    assert len(pushed) == 1 and _in_push(pushed[0]), pushed


# --- synthetic shapes the robot makes on its own ------------------------------------------


def _ticks(*runs) -> list[tuple[float, float, float, bool]]:
    """Samples from (count, residual deg, command deg, moving) runs, 10 Hz."""

    out = []
    for count, res, cmd, moving in runs:
        for _ in range(count):
            res_deg = res(len(out)) if callable(res) else res
            cmd_deg = cmd(len(out)) if callable(cmd) else cmd
            out.append((len(out) * 0.1, math.radians(res_deg), math.radians(cmd_deg), moving))
    return out


def test_a_static_offset_left_by_a_move_is_not_a_push():
    # The head stops 9 deg short of a downward target and stays there.
    samples = _ticks((30, 0.0, 4.0, False), (6, -9.0, 14.0, True), (80, -9.0, 14.0, False))

    assert _replay(samples) == []


def test_a_static_offset_that_settles_in_after_the_move_is_not_a_push():
    # ...arriving over the first still ticks, before the settle count is reached.
    def settling(i):
        return max(-9.0, -3.0 - 2.0 * (i - 36))

    samples = _ticks((30, 0.0, 4.0, False), (6, -3.0, 14.0, True),
                     (80, settling, 14.0, False))

    assert _replay(samples) == []


def test_gaze_drift_with_the_head_stuck_is_not_a_push():
    # Gaze streams the command 0.5 deg a tick while the head does not follow.
    samples = _ticks((30, 0.0, 0.0, False),
                     (40, lambda i: -0.5 * (i - 29), lambda i: 0.5 * (i - 29), False))

    assert min(res for _t, res, *_ in samples) < -0.30
    assert _replay(samples) == []


def test_a_slow_creep_under_a_steady_command_is_not_a_push():
    # Too slow for the steady-command gate to see: the rise-from-quiet shape refuses it.
    samples = _ticks((30, 0.0, 0.0, False), (120, lambda i: -0.2 * (i - 29), 0.0, False))

    assert min(res for _t, res, *_ in samples) < -0.30
    assert _replay(samples) == []


def test_a_push_from_quiet_fires_in_under_half_a_second():
    samples = _ticks((30, 0.0, 3.0, False), (1, -3.0, 3.0, False), (1, -8.0, 3.0, False),
                     (1, -13.0, 3.0, False), (10, -17.0, 3.0, False))

    fires = _replay(samples)

    assert len(fires) == 1
    assert 0.0 < fires[0] - 3.0 <= 0.4


def test_a_push_that_starts_while_the_robot_moves_is_not_counted():
    # The documented price of the strict detector.
    samples = _ticks((30, 0.0, 3.0, False), (3, -8.0, 3.0, True), (20, -17.0, 3.0, False))

    assert _replay(samples) == []
