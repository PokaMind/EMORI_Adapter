"""The spoken re-prompt's own timing: one "take your time" is heard out before the next.

The k-th re-prompt of a quiet stretch is scheduled from the learner's last activity, so a
line that took seconds to start did not move the next one: on 2026-12-15 the first line
started ~5 s after it was due and played 3.3 s, and the second followed 2.38 s after it
ended. The page now reports the line's start and end (reprompt-start / reprompt-end,
relayed to the watchdog through the WatchdogTicker); a later re-prompt also waits
``reprompt_every_s`` after the last line ended, and the self-noise blank covers the line.
The first re-prompt's timing never changes.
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


def _run(wd, until: float, *, stages=(), present=False, step=0.1):
    """Tick every ``step`` like the ticker (finer), relaying (t, stage) first; actions."""
    pending = sorted(stages)
    out = []
    for k in range(int(round(until / step)) + 1):
        t = round(k * step, 3)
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


# --- the gap -------------------------------------------------------------------------

def test_2026_12_15_the_second_reprompt_no_longer_lands_on_the_first():
    # Without the page's stages (or before this change) the second came at 22 s, 1.7 s
    # after a line that started at 17 s and ended at 20.3 s.
    assert _times(_run(_wd(), 30.0)) == [12.0, 22.0]
    timeline = [(17.0, "reprompt-start"), (20.3, "reprompt-end")]
    actions = _run(_wd(), 31.0, stages=timeline, present=True)
    # The next line may not come before 30.3 s, and the 30 s silence end comes first.
    assert actions == [(12.0, "reprompt"), (30.0, "force_end")]


def test_a_later_reprompt_waits_every_s_after_the_last_line_ended():
    actions = _run(_wd(**ROOMY), 40.0,
                   stages=[(12.4, "reprompt-start"), (15.7, "reprompt-end")])
    assert _times(actions) == [12.0, 25.7]


def test_the_gap_is_reprompt_every_s_whatever_it_is_set_to():
    actions = _run(_wd(**{**ROOMY, "reprompt_every_s": 6.0}), 40.0,
                   stages=[(12.2, "reprompt-start"), (14.0, "reprompt-end")])
    assert _times(actions) == [12.0, 20.0]         # due at 12 + 6 = 18, heard out + 6 = 20


def test_with_no_end_the_start_plus_a_line_estimate_stands_in():
    est = ConversationWatchdog.PROMPT_PLAY_EST_S
    actions = _run(_wd(**ROOMY), 40.0, stages=[(13.0, "reprompt-start")])
    assert _times(actions) == [12.0, round(13.0 + est + 10.0, 1)]


@pytest.mark.parametrize("stage", ["reprompt-spoken", "reprompt-end"])
def test_the_older_pages_spoken_stage_also_ends_the_line(stage):
    actions = _run(_wd(**ROOMY), 40.0, stages=[(13.0, "reprompt-start"), (16.3, stage)])
    assert _times(actions) == [12.0, 26.3]


def test_a_line_that_failed_after_it_started_ended_there():
    actions = _run(_wd(**ROOMY), 40.0,
                   stages=[(13.0, "reprompt-start"), (14.0, "reprompt-failed")])
    assert _times(actions) == [12.0, 24.0]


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
