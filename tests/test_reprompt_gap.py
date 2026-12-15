"""The spoken re-prompt's own timing: one "take your time" is heard out before the next.

The k-th re-prompt of a quiet stretch is scheduled from the learner's last activity, so a
line that took seconds to start did not move the next one: on 2026-12-15 the first line
started ~5 s after it was due and played 3.3 s, and the second followed 2.38 s after it
ended. The page now reports the line's start and end (reprompt-start / reprompt-end,
relayed to the watchdog through the WatchdogTicker). A later re-prompt also waits
``reprompt_every_s - 4 s`` (at least 3 s) after the last line ended, and is skipped when,
taken as 4 s long, it could not end 4 s before the turn's own end; the self-noise blank
covers the line. With robot 1's values a page that says its line at once keeps 12 / 22 /
30 s, and a slow one gets one check-in instead of two back to back. The first re-prompt's
timing never changes, nor does the first one after the learner was heard again.
"""

from __future__ import annotations

import time

import pytest

from emori_adapter.hostapp.driver import LiveDriver, SessionInfo, WatchdogTicker
from emori_adapter.hostapp.watchdog import ConversationWatchdog
from emori_adapter.robot.client import DryRunRobotClient

# The driver's production policy (driver.py, robot 1's timings since 2026-12-13).
PROD = dict(reprompt_after_s=12.0, open_ceiling_s=30.0, abs_ceiling_s=90.0,
            reject_extensions=3, first_reprompt_s=12.0, first_ceiling_s=30.0,
            max_reprompts=2, max_reprompts_per_turn=3, reprompt_every_s=10.0,
            present_ceiling_s=180.0, present_silence_s=30.0, present_quiet_s=30.0,
            self_noise_s=3.0, armed_ceiling_s=90.0)
# The same, with ceilings far enough away that every re-prompt the schedule allows shows.
ROOMY = {**PROD, "open_ceiling_s": 60.0, "first_ceiling_s": 60.0, "present_silence_s": 0.0}


def _wd(**kw) -> ConversationWatchdog:
    wd = ConversationWatchdog(**{**PROD, **kw})
    wd.on_armed(now=0.0)
    wd.on_user_speaking(now=0.0)
    return wd


def _run(wd, until: float, *, stages=(), present=False, step=0.1, phase=0.0):
    """Tick every ``step`` like the ticker (finer), relaying (t, stage) first; actions."""
    pending = sorted(stages)
    out = []
    for k in range(int(round(until / step)) + 1):
        t = round(phase + k * step, 3)
        while pending and pending[0][0] <= t + 1e-9:
            at, stage = pending.pop(0)
            wd.on_reprompt_stage(stage, now=at)
        action = wd.due(now=t, present=present)
        if action:
            out.append((t, action))
    return out


def _times(actions, kind="reprompt"):
    return [t for t, a in actions if a == kind]


# --- the first re-prompt ------------------------------------------------------------

def test_the_first_reprompt_keeps_its_timing():
    plain = _run(_wd(), 13.0)
    staged = _run(_wd(), 13.0, stages=[(12.4, "reprompt-start")])
    assert _times(plain) == _times(staged) == [12.0]


def test_every_new_turn_starts_with_no_line_heard():
    wd = _wd(**ROOMY)
    _run(wd, 16.0, stages=[(12.3, "reprompt-start"), (15.6, "reprompt-end")])
    wd.on_submitted(now=17.0)
    wd.on_ai_utterance(now=18.0)
    wd.on_armed(now=20.0)
    wd.on_user_speaking(now=20.0)
    assert wd.due(now=31.9) is None
    assert wd.due(now=32.0) == "reprompt"          # 12 s into the new turn, as ever


# --- robot 1's values ------------------------------------------------------------------

# A page that says its line at once (the prefetched audio): 0.4 s to start, 3.3 s long.
FAST = [(12.4, "reprompt-start"), (15.7, "reprompt-end"),
        (22.4, "reprompt-start"), (25.7, "reprompt-end")]
# 2026-12-15: the first line started 5 s after it was due and played 3.3 s.
SLOW = [(17.0, "reprompt-start"), (20.3, "reprompt-end")]


@pytest.mark.parametrize("present", [True, False])
def test_a_fast_page_keeps_12_22_30(present):
    end = (30.0, "force_end")
    assert _run(_wd(), 31.0, present=present) == [(12.0, "reprompt"), (22.0, "reprompt"), end]
    assert _run(_wd(), 31.0, stages=FAST, present=present) == [
        (12.0, "reprompt"), (22.0, "reprompt"), end]


@pytest.mark.parametrize("present", [True, False])
def test_2026_12_15_a_slow_page_gets_one_check_in_not_two_back_to_back(present):
    # Before this change the second came at 22 s, 1.7 s after the first line ended. Now it
    # may not start before 20.3 + 6 = 26.3 s, and a 4 s line from then would end 0.3 s
    # after the 30 s end: it is skipped, and the end comes as before.
    actions = _run(_wd(), 31.0, stages=SLOW, present=present)
    assert actions == [(12.0, "reprompt"), (30.0, "force_end")]
    # With room before the end, the same second line comes 6 s after the first ended.
    roomy = _run(_wd(**ROOMY), 40.0, stages=SLOW, present=present)
    assert _times(roomy) == [12.0, 26.3]
    assert _times(roomy)[1] - SLOW[-1][0] >= 6.0 - 1e-9


@pytest.mark.parametrize("first_end, second", [(16.0, [22.0]), (16.5, [])])
def test_a_later_reprompt_that_would_end_within_4_s_of_the_end_is_skipped(first_end, second):
    # Heard out by 16.0 s: due at 22.0, a 4 s line ends at 26.0, exactly 4 s before 30.
    # By 16.5 s: due at 22.5, ending 3.5 s before the end -- skipped, never said late.
    stages = [(12.4, "reprompt-start"), (first_end, "reprompt-end")]
    actions = _run(_wd(), 31.0, stages=stages, present=True)
    assert _times(actions) == [12.0, *second]
    assert actions[-1] == (30.0, "force_end")


def _said(at: float, *, after: float, length: float = 3.3) -> list:
    """The page's line for a re-prompt sent at ``at``: it starts ``after`` s later."""
    return [(round(at + after, 3), "reprompt-start"),
            (round(at + after + length, 3), "reprompt-end")]


@pytest.mark.parametrize("phase", [0.3, 0.7, 0.99])
def test_the_ticker_phase_never_costs_a_fast_page_its_second_check_in(phase):
    # The real ticker looks once a second, at any phase: the first re-prompt goes out up
    # to a second after it fell due, so its line ends up to a second later (16.7 s), and
    # the room is still reckoned from 22 s.
    first, second, end = (round(t + phase, 3) for t in (12.0, 22.0, 30.0))
    stages = _said(first, after=0.4) + _said(second, after=0.4)
    actions = _run(_wd(), 31.0, stages=stages, present=True, step=1.0, phase=phase)
    assert actions == [(first, "reprompt"), (second, "reprompt"), (end, "force_end")]


@pytest.mark.parametrize("phase", [0.0, 0.7])
def test_the_ticker_phase_never_gives_a_slow_page_its_second_check_in(phase):
    first, end = (round(t + phase, 3) for t in (12.0, 30.0))
    stages = _said(first, after=5.0)                     # 2026-12-15: 5 s to start
    actions = _run(_wd(), 31.0, stages=stages, present=True, step=1.0, phase=phase)
    assert actions == [(first, "reprompt"), (end, "force_end")]


def test_the_room_counts_whichever_end_comes_first():
    # Nobody seen, a 29 s silence end: the 22 s line would end 3 s before it.
    assert _times(_run(_wd(open_ceiling_s=29.0, first_ceiling_s=29.0), 30.0)) == [12.0]
    # Seen, with no silence end while seen: only the 180 s cap, far away.
    assert _times(_run(_wd(present_silence_s=0.0), 40.0, present=True)) == [12.0, 22.0]
    # The unseen cap ends it first: 26 s from the turn's open leaves the 22 s line no room.
    assert _times(_run(_wd(**{**ROOMY, "abs_ceiling_s": 26.0}), 27.0)) == [12.0]


def test_the_first_reprompt_is_never_held_back_by_the_room():
    # reprompt at 12 s, ending at 13 s: no room for a line, said anyway, as it always was.
    assert _times(_run(_wd(open_ceiling_s=13.0, first_ceiling_s=13.0), 13.0)) == [12.0]


def test_the_first_reprompt_after_the_learner_spoke_again_is_never_held_back_either():
    # Activity starts a new quiet stretch, whose schedule starts afresh (test_watchdog,
    # test_watchdog_reject_extension): its first is said 12 s in, 3 s before the end.
    wd = _wd(open_ceiling_s=15.0, first_ceiling_s=15.0)
    assert _times(_run(wd, 13.0)) == [12.0]
    wd.on_activity(now=16.0)                       # past the 3 s blank
    assert wd.due(now=27.9) is None
    assert wd.due(now=28.0) == "reprompt"
    assert wd.due(now=31.0) == "force_end"


# --- the gap -------------------------------------------------------------------------

@pytest.mark.parametrize("every_s, gap_s", [(10.0, 6.0), (12.0, 8.0), (6.0, 3.0), (2.0, 3.0)])
def test_the_gap_is_every_s_less_a_line_and_never_under_3_s(every_s, gap_s):
    assert _wd(reprompt_every_s=every_s)._prompt_gap_s() == gap_s


def test_a_later_reprompt_waits_the_gap_after_the_last_line_ended():
    actions = _run(_wd(**ROOMY), 40.0,
                   stages=[(13.0, "reprompt-start"), (17.0, "reprompt-end")])
    assert _times(actions) == [12.0, 23.0]         # due at 22, heard out at 17 + 6 = 23


def test_the_gap_follows_reprompt_every_s_whatever_it_is_set_to():
    actions = _run(_wd(**{**ROOMY, "reprompt_every_s": 6.0}), 40.0,
                   stages=[(12.2, "reprompt-start"), (16.5, "reprompt-end")])
    assert _times(actions) == [12.0, 19.5]         # due at 12 + 6 = 18, heard out + 3 = 19.5


def test_with_no_end_the_start_plus_a_line_estimate_stands_in():
    est = ConversationWatchdog.PROMPT_PLAY_EST_S
    actions = _run(_wd(**ROOMY), 40.0, stages=[(13.0, "reprompt-start")])
    assert _times(actions) == [12.0, round(13.0 + est + 6.0, 1)]


@pytest.mark.parametrize("stage", ["reprompt-spoken", "reprompt-end"])
def test_the_older_pages_spoken_stage_also_ends_the_line(stage):
    actions = _run(_wd(**ROOMY), 40.0, stages=[(13.0, "reprompt-start"), (16.3, stage)])
    assert _times(actions) == [12.0, 22.3]


def test_a_line_that_failed_after_it_started_ended_there():
    # Failed at 17.5 s: heard until then (not start + 4 = 17.0), so 17.5 + 6 = 23.5.
    actions = _run(_wd(**ROOMY), 40.0,
                   stages=[(13.0, "reprompt-start"), (17.5, "reprompt-failed")])
    assert _times(actions) == [12.0, 23.5]


@pytest.mark.parametrize("stage", ["reprompt-skipped", "reprompt-failed"])
def test_a_line_never_heard_changes_nothing(stage):
    actions = _run(_wd(**ROOMY), 40.0, stages=[(12.5, stage)])
    assert _times(actions) == [12.0, 22.0]


def test_stages_outside_an_open_turn_are_ignored():
    wd = ConversationWatchdog(**PROD)
    wd.on_reprompt_stage("reprompt-start", now=1.0)
    wd.on_reprompt_stage("reprompt-end", now=2.0)
    assert wd._prompt_started_at is None and wd._prompt_ended_at is None
    wd.on_armed(now=3.0)
    wd.on_reprompt_stage("reprompt-start", now=3.5)
    assert wd._prompt_started_at is None


# --- the blank ------------------------------------------------------------------------

def test_the_blank_covers_the_line_that_started_late_and_its_tail():
    wd = _wd()
    assert wd.due(now=12.0) == "reprompt"          # blank to 15.0 (self_noise_s)
    wd.on_reprompt_stage("reprompt-start", now=17.0)
    wd.on_activity(now=19.0)                       # the robot's own line
    assert wd.snapshot(now=19.5)["quiet_s"] == 19.5
    wd.on_reprompt_stage("reprompt-end", now=20.3)
    wd.on_activity(now=20.6)                       # its tail
    assert wd.snapshot(now=21.5)["quiet_s"] == 21.5
    wd.on_activity(now=21.2)                       # the learner, after both
    assert wd.snapshot(now=21.5)["quiet_s"] == 0.3


def test_a_long_line_is_covered_up_to_its_end_and_tail():
    wd = _wd()
    wd.due(now=12.0)
    wd.on_reprompt_stage("reprompt-start", now=13.0)   # blank to 17.0
    wd.on_reprompt_stage("reprompt-end", now=19.0)     # ... and to 19.5
    wd.on_activity(now=19.4)
    assert wd.snapshot(now=19.5)["quiet_s"] == 19.5
    wd.on_activity(now=19.6)
    assert wd.snapshot(now=19.7)["quiet_s"] == 0.1


def test_no_self_noise_blank_means_none_for_the_line_either():
    wd = _wd(self_noise_s=0.0)
    wd.due(now=12.0)
    wd.on_reprompt_stage("reprompt-start", now=13.0)
    wd.on_activity(now=14.0)
    assert wd.snapshot(now=14.5)["quiet_s"] == 0.5
    wd.on_reprompt_stage("reprompt-end", now=16.0)
    assert wd._blank_until is None


def test_the_blank_is_never_shortened():
    wd = _wd(self_noise_s=8.0)
    wd.due(now=12.0)                                    # blank to 20.0
    wd.on_reprompt_stage("reprompt-start", now=12.5)    # 12.5 + 8 = 20.5
    wd.on_reprompt_stage("reprompt-end", now=15.0)      # 15.5 < 20.5
    assert wd._blank_until == 20.5


# --- the ticker relays every stage to the watchdog -------------------------------------

def _driver() -> LiveDriver:
    d = LiveDriver(DryRunRobotClient(), fiware_factory=None)
    d.start_session(SessionInfo(session_id="t", person_id="p", lang="en"))
    return d


def test_the_ticker_tells_the_watchdog_and_the_end_never_moves_the_robot(monkeypatch):
    d = _driver()
    sent = []
    monkeypatch.setattr(d, "submit_legacy_motion",
                        lambda intents, **kw: sent.append(list(intents)) or True)
    heard = []
    monkeypatch.setattr(d.watchdog, "on_reprompt_stage",
                        lambda stage, *, now: heard.append((stage, now)))
    ticker = WatchdogTicker(d, tick_s=10.0, spoken_reprompt=True)
    try:
        ticker._reprompt(time.monotonic(), False)
        assert d.pop_cmd() == "reprompt"
        before = time.monotonic()
        ticker.on_reprompt_stage("reprompt-start")
        assert len(sent) == 1                               # the gesture, as before
        ticker.on_reprompt_stage("reprompt-end")
        assert len(sent) == 1
        assert [s for s, _ in heard] == ["reprompt-start", "reprompt-end"]
        assert all(before <= now <= time.monotonic() for _, now in heard)
        assert d.counters["reprompt_start"] == 1 and d.counters["reprompt_end"] == 1
    finally:
        d.player.stop()
        d.player.join()


def test_an_end_with_no_start_cancels_the_waiting_gesture(monkeypatch):
    d = _driver()
    sent = []
    monkeypatch.setattr(d, "submit_legacy_motion",
                        lambda intents, **kw: sent.append(list(intents)) or True)
    ticker = WatchdogTicker(d, tick_s=10.0, spoken_reprompt=True)
    try:
        now = time.monotonic()
        ticker._reprompt(now, False)
        ticker.on_reprompt_stage("reprompt-spoken")         # the start post was lost
        ticker._flush_deferred_gesture(now + 10.0)
        assert sent == [] and d.counters["reprompt_unacked"] == 0
        assert d.counters["reprompt_spoken"] == 1
    finally:
        d.player.stop()
        d.player.join()


def test_a_real_turn_end_to_end_through_the_ticker(monkeypatch):
    d = _driver()
    monkeypatch.setattr(d, "submit_legacy_motion", lambda intents, **kw: True)
    ticker = WatchdogTicker(d, tick_s=10.0, spoken_reprompt=True)
    try:
        t0 = time.monotonic()
        d.watchdog.on_armed(now=t0)
        d.watchdog.on_user_speaking(now=t0)
        ticker.on_reprompt_stage("reprompt-start")
        ticker.on_reprompt_stage("reprompt-end")
        assert d.watchdog._prompt_started_at is not None
        assert d.watchdog._prompt_ended_at >= d.watchdog._prompt_started_at
    finally:
        d.player.stop()
        d.player.join()


def test_a_watchdog_that_fails_never_stops_the_gesture(monkeypatch):
    d = _driver()
    sent = []
    monkeypatch.setattr(d, "submit_legacy_motion",
                        lambda intents, **kw: sent.append(list(intents)) or True)

    def boom(stage, *, now):
        raise RuntimeError("watchdog gone")

    monkeypatch.setattr(d.watchdog, "on_reprompt_stage", boom)
    ticker = WatchdogTicker(d, tick_s=10.0, spoken_reprompt=True)
    try:
        ticker._reprompt(time.monotonic(), False)
        ticker.on_reprompt_stage("reprompt-start")
        assert len(sent) == 1
    finally:
        d.player.stop()
        d.player.join()
