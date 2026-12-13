"""The strict push back and the gesture-end safety behind ``EMORI_GESTURE_BACK_V2=1``.

The replay against a real robot's residual is in ``tests/hostapp/test_back_push_replay.py``;
these pin the pieces: the detector's rules, what the ticker counts as "still", what a
gesture end does when an end is already on its way or the page is not up yet, the head
coming back to the person, and the per-session sense trace. With the flag off, every one
of these paths is the one ``tests/test_back_push.py`` pins.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from types import SimpleNamespace

import pytest

from emori_adapter import motion_trace
from emori_adapter.hostapp import driver as driver_module
from emori_adapter.hostapp.driver import GestureTicker, LiveDriver, gesture_back_v2
from emori_adapter.hostapp.gestures import BackPushDetector, StillBackPushDetector

DEEP = -0.17       # past the peak, short of the legacy any-axis nudge (0.20)


def _quiet_push(detector, *, quiet=10, push=(-0.13, DEEP, DEEP, DEEP)):
    out = [detector.update(0.0, still=True) for _ in range(quiet)]
    return out + [detector.update(p, still=True) for p in push]


# --- the detector ---------------------------------------------------------------------


def test_a_drop_from_quiet_held_three_ticks_fires_once():
    detector = StillBackPushDetector()
    fired = _quiet_push(detector)
    assert fired.count(True) == 1
    assert fired.index(True) == 10 + 2
    assert [detector.update(DEEP, still=True) for _ in range(20)] == [False] * 20


def test_the_baseline_is_the_quiet_median():
    detector = StillBackPushDetector()
    for sample in (0.02, 0.021, 0.019, 0.02, 0.022):
        detector.update(sample, still=True)
    assert detector.baseline == pytest.approx(0.02)


def test_a_drop_is_measured_from_the_quiet_baseline_not_from_zero():
    # A head at rest 6 degrees behind its command, then pushed 0.17 rad further.
    detector = StillBackPushDetector()
    fired = [detector.update(-0.10, still=True) for _ in range(10)]
    fired += [detector.update(-0.10 + p, still=True) for p in (-0.13, DEEP, DEEP)]
    assert fired.count(True) == 1
    # ...and the same absolute value as a resting offset never fires.
    detector = StillBackPushDetector()
    assert not any(detector.update(-0.27, still=True) for _ in range(40))


@pytest.mark.parametrize("push", [
    (DEEP,),                                  # a knock
    (DEEP, DEEP),                             # a brush
    (-0.13, -0.13, -0.13, -0.13, -0.13),      # held, but never deep enough
    # A creep: by the time it is deep, the last quiet window is too long ago.
    (-0.02, -0.04, -0.06, -0.08, -0.10, -0.13, DEEP, DEEP, DEEP),
    (0.25, 0.25, 0.25, 0.25),                 # pressed forward
])
def test_what_is_not_a_fast_held_push_never_fires(push):
    detector = StillBackPushDetector()
    assert not any(_quiet_push(detector, push=push))


def test_a_tick_that_is_not_still_forgets_a_push_under_way():
    detector = StillBackPushDetector()
    _quiet_push(detector, push=(-0.13,))
    assert detector.pending
    assert detector.update(DEEP, still=False) is False
    assert not detector.pending
    assert detector.baseline is None
    # No quiet window since, so the rest of that push is not one.
    assert not any(detector.update(DEEP, still=True) for _ in range(10))


def test_a_missing_sample_forgets_too():
    detector = StillBackPushDetector()
    _quiet_push(detector, push=(-0.13,))
    assert detector.update(None, still=True) is False
    assert not detector.pending and detector.baseline is None


def test_it_fires_again_only_after_a_let_go_and_a_fresh_quiet():
    detector = StillBackPushDetector()
    assert _quiet_push(detector).count(True) == 1
    # Let go, then push straight away: no quiet window in between.
    assert detector.update(0.0, still=True) is False
    assert [detector.update(p, still=True) for p in (-0.13, DEEP, DEEP)] == [False] * 3
    detector.update(0.0, still=True)
    assert _quiet_push(detector).count(True) == 1


def test_a_reset_forgets_everything():
    detector = StillBackPushDetector()
    _quiet_push(detector, push=(-0.13,))
    detector.reset()
    assert not detector.pending and detector.baseline is None


def test_bad_knob_values_clamp_so_the_robot_cannot_set_itself_off():
    detector = StillBackPushDetector(rise_rad=0.01, hold_ticks=1, peak_rad=0.01,
                                     quiet_ticks=1, max_rise_ticks=0, stay_rad=0.5,
                                     quiet_band_rad=1.0)
    assert detector.rise_rad == 0.07
    assert detector.hold_ticks == 3
    assert detector.peak_rad == 0.10
    assert detector.quiet_ticks == 3
    assert detector.max_rise_ticks == 1
    assert detector.stay_rad == 0.07
    assert detector.quiet_band_rad == pytest.approx(0.035)


# --- the flag ----------------------------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [
    (None, True), ("", True), ("1", True), (" 1 ", True), ("true", True),
    ("0", False), (" 0 ", False), ("false", False), ("No", False), ("off", False),
])
def test_the_flag_is_on_unless_it_is_turned_off(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("EMORI_GESTURE_BACK_V2", raising=False)
    else:
        monkeypatch.setenv("EMORI_GESTURE_BACK_V2", raw)
    assert gesture_back_v2() is expected


@pytest.mark.parametrize("v2,kind", [("0", BackPushDetector), ("1", StillBackPushDetector)])
def test_the_flag_picks_the_detector(monkeypatch, v2, kind):
    driver = _Driver()
    ticker = _ticker(monkeypatch, driver, v2=v2)
    assert type(ticker.back_detector) is kind


def test_the_strict_knobs_reach_the_detector(monkeypatch):
    monkeypatch.setenv("EMORI_GESTURE_BACK_RISE_RAD", "0.09")
    monkeypatch.setenv("EMORI_GESTURE_BACK_RISE_HOLD_TICKS", "4")
    monkeypatch.setenv("EMORI_GESTURE_BACK_QUIET_TICKS", "6")
    monkeypatch.setenv("EMORI_GESTURE_BACK_SETTLE_TICKS", "7")
    ticker = _ticker(monkeypatch, _Driver())
    detector = ticker.back_detector
    assert (detector.rise_rad, detector.hold_ticks, detector.quiet_ticks) == (0.09, 4, 6)
    assert ticker._back_settle_ticks == 7          # noqa: SLF001


# --- the ticker ------------------------------------------------------------------------


class _Driver:
    def __init__(self, *, active=False) -> None:
        self.counters: Counter = Counter()
        self.player = SimpleNamespace(busy=False)
        self.tracker = SimpleNamespace(active=active, cycles=0)
        self.cmds: list[str] = []
        self.motions: list[list] = []
        self.drops: list[bool] = []
        self.grace = 0
        self.wanted = False

    def enqueue_cmd(self, cmd: str) -> None:
        self.cmds.append(cmd)

    def arm_end_grace(self) -> None:
        self.grace += 1

    def request_gesture_end(self) -> bool:
        first = not self.wanted
        self.wanted = True
        if first:
            self.enqueue_cmd("end")
        return first

    def submit_legacy_motion(self, intents, *, drop_if_busy=False) -> bool:
        self.motions.append([i.reason for i in intents])
        self.drops.append(drop_if_busy)
        return True

    def touch(self) -> None:
        pass


def _ticker(monkeypatch, driver, *, on_back=None, v2="1", clock=None):
    monkeypatch.setenv("EMORI_GESTURE_MODE", "push_turn")
    monkeypatch.setenv("EMORI_GESTURE_BACK_EXIT", "1")
    monkeypatch.setenv("EMORI_GESTURE_BACK_V2", v2)
    monkeypatch.delenv("EMORI_GESTURE_BEGIN", raising=False)
    monkeypatch.delenv("EMORI_GESTURE_RESIDUAL", raising=False)
    ticker = GestureTicker(driver, clock=clock)
    ticker.on_back = on_back
    return ticker


def _motion(pitch, *, head_moving=False, cmd_pitch=0.05, command=True):
    motion = {"active": head_moving, "head_moving": head_moving,
              "residual": {"roll": 0.0, "pitch": pitch, "yaw": 0.0}}
    if command:
        motion["command"] = {"roll": 0.0, "pitch": cmd_pitch, "yaw": 0.0}
    return motion


def _feed(ticker, pitches, **motion):
    for pitch in pitches:
        ticker.process_pose(None, _motion(pitch, **motion))


QUIET = [0.0] * 12
PUSH = [-0.13, DEEP, DEEP, DEEP]


def _counter_back(asked):
    return lambda: asked.append(1) or True


def test_a_push_from_quiet_in_a_mode_leaves_it(monkeypatch):
    driver = _Driver()
    asked: list[int] = []
    ticker = _ticker(monkeypatch, driver, on_back=_counter_back(asked))
    _feed(ticker, QUIET + PUSH)
    assert asked == [1]
    assert driver.counters["gesture_exit"] == 1
    assert ["head push heard"] * 5 in driver.motions


def test_with_the_flag_off_the_same_ticks_go_to_the_default_detector(monkeypatch):
    driver = _Driver()
    asked: list[int] = []
    ticker = _ticker(monkeypatch, driver, on_back=_counter_back(asked), v2="0")
    # The default detector needs seven ticks past its threshold; the strict one three.
    _feed(ticker, QUIET + PUSH)
    assert asked == []
    _feed(ticker, [DEEP] * 4)
    assert asked == [1]


def test_a_push_while_the_player_moves_is_not_counted(monkeypatch):
    driver = _Driver()
    asked: list[int] = []
    ticker = _ticker(monkeypatch, driver, on_back=_counter_back(asked))
    _feed(ticker, QUIET)
    driver.player.busy = True
    _feed(ticker, PUSH)
    driver.player.busy = False
    _feed(ticker, [DEEP] * 20)
    assert asked == []


def test_a_push_while_the_node_moves_the_head_is_not_counted(monkeypatch):
    driver = _Driver()
    asked: list[int] = []
    ticker = _ticker(monkeypatch, driver, on_back=_counter_back(asked))
    _feed(ticker, QUIET)
    _feed(ticker, PUSH, head_moving=True)
    _feed(ticker, [DEEP] * 20)
    assert asked == []


def test_right_after_a_move_the_robot_is_not_still_yet(monkeypatch):
    driver = _Driver()
    asked: list[int] = []
    ticker = _ticker(monkeypatch, driver, on_back=_counter_back(asked))
    _feed(ticker, [0.0] * 3, head_moving=True)
    # Four still ticks: short of the settle count, so no baseline can exist yet.
    _feed(ticker, [0.0] * 4 + PUSH)
    assert asked == []


def test_a_command_that_steps_is_the_robot_moving(monkeypatch):
    driver = _Driver()
    asked: list[int] = []
    ticker = _ticker(monkeypatch, driver, on_back=_counter_back(asked))
    for i, pitch in enumerate(QUIET + PUSH):
        # Gaze streaming: one hundredth of a radian a tick.
        ticker.process_pose(None, _motion(pitch, cmd_pitch=0.01 * i))
    assert asked == []


def test_a_node_that_does_not_report_its_command_is_never_still(monkeypatch):
    driver = _Driver()
    asked: list[int] = []
    ticker = _ticker(monkeypatch, driver, on_back=_counter_back(asked))
    _feed(ticker, QUIET + PUSH + [DEEP] * 10, command=False)
    assert asked == []


def test_a_slow_read_is_skipped_not_taken_as_a_let_go(monkeypatch):
    driver = _Driver()
    asked: list[int] = []
    ticker = _ticker(monkeypatch, driver, on_back=_counter_back(asked))
    _feed(ticker, QUIET + [-0.13, DEEP])
    ticker._read_s = 0.3                                  # noqa: SLF001
    _feed(ticker, [0.0])
    assert asked == []
    ticker._read_s = 0.01                                 # noqa: SLF001
    _feed(ticker, [DEEP])
    assert asked == [1]


def test_the_polling_loop_times_its_state_read(monkeypatch):
    driver = _Driver()
    driver.client = SimpleNamespace()
    ticker = _ticker(monkeypatch, driver)
    ticker.tick_s = 0.001

    def slow_read():
        time.sleep(0.2)
        ticker._stop.set()                                # noqa: SLF001
        return {"motion": _motion(0.0)}

    ticker._read_state = slow_read                        # noqa: SLF001
    ticker._run()                                         # noqa: SLF001
    assert ticker._read_s >= driver_module._BACK_PUSH_STALE_READ_S  # noqa: SLF001


def test_in_a_session_a_push_ends_it_and_brings_the_head_back(monkeypatch):
    driver = _Driver(active=True)
    ticker = _ticker(monkeypatch, driver)
    _feed(ticker, QUIET + PUSH)
    assert driver.cmds == ["end"]
    assert driver.counters["gesture_end"] == 1
    ack = driver.motions.index(["gesture ack"] * 5)
    assert driver.motions[ack + 1] == ["gesture end: head back to the person"]
    # Queued behind the acknowledgement, never dropped.
    assert driver.drops[ack + 1] is False


def test_the_legacy_nudge_ends_a_session_with_its_own_line_and_the_head_comes_back(
        monkeypatch, caplog):
    driver = _Driver(active=True)
    ticker = _ticker(monkeypatch, driver)
    with caplog.at_level(logging.WARNING, logger="emori.hostapp.driver"):
        ticker.process_pose((0.0, 0.0, 0.0), _motion(0.0))
        ticker.process_pose((0.0, 0.0, 0.3), _motion(0.0))
    assert driver.cmds == ["end"]
    assert "gesture: head nudged, ending the session (legacy)" in caplog.messages
    assert driver.motions[-1] == ["gesture end: head back to the person"]


def test_with_the_flag_off_the_legacy_nudge_logs_and_does_nothing_else_new(
        monkeypatch, caplog):
    driver = _Driver(active=True)
    ticker = _ticker(monkeypatch, driver, v2="0")
    with caplog.at_level(logging.WARNING, logger="emori.hostapp.driver"):
        ticker.process_pose((0.0, 0.0, 0.0), _motion(0.0))
        ticker.process_pose((0.0, 0.0, 0.3), _motion(0.0))
    assert driver.cmds == ["end"]
    assert "gesture: head nudged, ending the session (legacy)" in caplog.messages
    assert driver.motions == [["gesture ack"] * 5]


def test_a_second_push_while_an_end_is_in_flight_does_nothing(monkeypatch):
    driver = _Driver(active=True)
    ticker = _ticker(monkeypatch, driver)
    _feed(ticker, QUIET + PUSH)
    motions = len(driver.motions)
    driver.player.busy = True               # the acknowledgement plays
    _feed(ticker, [0.0] * 3)
    driver.player.busy = False
    _feed(ticker, QUIET + PUSH)
    assert driver.cmds == ["end"]
    assert driver.counters["gesture_end"] == 1
    assert len(driver.motions) == motions


# --- the sense trace -----------------------------------------------------------------


@pytest.fixture
def traced(monkeypatch):
    records: list[tuple[str, dict]] = []
    monkeypatch.setattr(motion_trace, "enabled", lambda: True)
    monkeypatch.setattr(motion_trace, "emit",
                        lambda stream, *, at=None, **fields: records.append((stream, fields)))
    return records


def _clocked(monkeypatch, driver, **kw):
    now = [100.0]
    ticker = _ticker(monkeypatch, driver, clock=lambda: now[0], **kw)

    def tick(pitches, **motion):
        for pitch in pitches:
            now[0] += 0.1
            ticker.process_pose(None, _motion(pitch, **motion))

    return ticker, tick


def test_a_session_traces_its_sensing_at_two_hertz_at_most(monkeypatch, traced):
    driver = _Driver(active=True)
    _ticker_, tick = _clocked(monkeypatch, driver)
    tick([0.0] * 40)
    samples = [f for s, f in traced if s == "sense"]
    assert 7 <= len(samples) <= 9                      # 4 s at 10 Hz, one every 0.5 s
    assert all(f["ev"] == "" for f in samples)
    assert set(samples[-1]) == {"pitch", "base", "still", "settled", "ev"}
    assert samples[-1]["still"] == 1 and samples[-1]["base"] == 0.0


def test_the_trace_names_a_rise_a_decay_and_a_fire(monkeypatch, traced):
    driver = _Driver(active=True)
    _ticker_, tick = _clocked(monkeypatch, driver)
    tick(QUIET + [-0.13, 0.0] + QUIET + PUSH)
    events = [f["ev"] for s, f in traced if s == "sense" and f["ev"]]
    assert events == ["rise", "decay", "rise", "fire"]


def test_nothing_is_traced_outside_a_session_or_with_the_flag_off(monkeypatch, traced):
    _ticker_, tick = _clocked(monkeypatch, _Driver(active=False), on_back=lambda: False)
    tick(QUIET + PUSH)
    _ticker_, tick = _clocked(monkeypatch, _Driver(active=True), v2="0")
    tick(QUIET + PUSH)
    assert [s for s, _f in traced if s == "sense"] == []


# --- ending a session (LiveDriver) -----------------------------------------------------


def _live():
    """Just the part of LiveDriver these answers come from."""

    driver = LiveDriver.__new__(LiveDriver)
    driver._lock = threading.RLock()
    driver._gesture_end_wanted = False
    driver._turn_armed_seen = False
    driver._auto_end_reason = None
    driver.frame_alive_at = None
    driver.end_requested_at = None
    driver._pending_cmd = None
    return driver


def test_an_end_already_in_flight_is_the_answer_and_keeps_its_label(monkeypatch):
    monkeypatch.setenv("EMORI_GESTURE_BACK_V2", "1")
    driver = _live()
    driver.frame_alive_at = 1.0
    driver._turn_armed_seen = True
    # The watchdog asked first.
    driver._auto_end_reason = "watchdog_force_ends"
    driver.end_requested_at = 5.0
    assert driver.request_gesture_end() is False
    assert driver._pending_cmd is None
    assert driver.end_requested_at == 5.0
    assert driver._auto_end_reason == "watchdog_force_ends"
    assert driver._gesture_end_wanted is True


def test_with_the_flag_off_an_end_in_flight_still_queues_another(monkeypatch):
    monkeypatch.setenv("EMORI_GESTURE_BACK_V2", "0")
    driver = _live()
    driver._turn_armed_seen = True
    driver.end_requested_at = 5.0
    assert driver.request_gesture_end() is True
    assert driver._pending_cmd == "end"


def test_before_the_frame_is_alive_the_end_is_held_not_lost(monkeypatch):
    monkeypatch.setenv("EMORI_GESTURE_BACK_V2", "1")
    driver = _live()
    assert driver.request_gesture_end() is True
    # Nothing sent to a page that cannot act on it, and no grace clock standing the
    # other watchdogs down.
    assert driver._pending_cmd is None
    assert driver.end_requested_at is None
    assert driver._gesture_end_wanted is True


def test_with_the_flag_off_a_frame_that_never_came_up_gets_the_end_at_once(monkeypatch):
    monkeypatch.setenv("EMORI_GESTURE_BACK_V2", "0")
    driver = _live()
    driver.request_gesture_end()
    assert driver._pending_cmd == "end"
    assert driver.end_requested_at is not None


def test_a_held_end_is_served_by_the_first_turn(monkeypatch):
    from emori_adapter.robot.client import DryRunRobotClient

    class _Player:
        busy = False

        def submit(self, intents, *, drop_if_busy=False, guard=None) -> bool:
            return True

    monkeypatch.setenv("EMORI_GESTURE_BACK_V2", "1")
    driver = LiveDriver(DryRunRobotClient(), player=_Player(), fiware_factory=None)
    assert driver.request_gesture_end() is True
    assert driver.pop_cmd() is None
    driver.frame_alive_at = time.monotonic()
    driver.on_turn_armed({"type": "pokamind_turn_armed"})
    assert driver.pop_cmd() == "end"
    assert driver.end_requested_at is not None
