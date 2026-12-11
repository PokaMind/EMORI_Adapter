"""The roleplay's character said goodbye and the page ended the session (Pokamind ``endai_v1``).

The robot did not decide that ending, so it is acknowledged with its own line, stored as
``ai_goodbye`` and never counted as robot-ended; it changes no status rule.
"""

from __future__ import annotations

import pytest

from emori_adapter.hostapp import dashboard
from emori_adapter.hostapp import driver as drv
from emori_adapter.robot.client import DryRunRobotClient


def _driver(*, early: bool = True, lang: str = "en"):
    d = drv.LiveDriver(DryRunRobotClient(), fiware_factory=None)
    d.early_summary = early
    finished: list[dict] = []

    class _Metrics:
        def __getattr__(self, name):
            def call(*args, **kw):
                if name == "session_finished":
                    finished.append(kw)
                return {} if name == "recovery_counts" else None
            return call

    d.metrics = _Metrics()
    d.start_session(drv.SessionInfo(session_id="s1", person_id="p1", lang=lang))
    return d, finished


def _stop(d):
    d.player.stop()
    d.player.join()


@pytest.mark.parametrize("lang", ["en", "ca"])
def test_the_ai_ending_has_its_own_pre_rendered_line(lang):
    assert drv.ending_kind("ai_goodbye") == "ai"
    line = drv.ending_ack(lang, "ai")
    assert line == drv.ENDING_ACK[lang]["ai"]
    assert line in drv.ending_lines(lang)
    # A head push still reads as a gesture whatever the page said.
    assert drv.ending_kind("ai_goodbye", gesture=True) == "gesture"
    assert "ai_goodbye" not in drv._ROBOT_END_REASONS


def test_end_received_with_the_ai_reason_speaks_the_ai_line():
    d, _ = _driver(lang="ca")
    try:
        out = d.on_end_progress({"type": "pokamind_session_end_progress", "step": "received",
                                 "reason": "ai_goodbye"})
        assert out["ending"] is True
        assert out["ack"] == drv.ENDING_ACK["ca"]["ai"]
    finally:
        _stop(d)


def test_any_other_frame_reason_is_not_kept():
    d, _ = _driver()
    try:
        out = d.on_end_progress({"type": "pokamind_session_end_progress", "step": "received",
                                 "reason": "walkaway_ends"})
        assert out["ack"] == drv.ENDING_ACK["en"]["learner"]
        assert d._frame_end_reason is None
    finally:
        _stop(d)


@pytest.mark.parametrize("via", ["progress", "completion"])
def test_the_row_records_ai_goodbye_and_stays_completed(via):
    d, finished = _driver()
    try:
        if via == "progress":
            d.on_end_progress({"type": "pokamind_session_end_progress", "step": "received",
                               "reason": "ai_goodbye"})
            env = {"type": "pokamind_session_completed", "results": {"summary": "x"}}
        else:
            env = {"type": "pokamind_session_completed", "results": {"summary": "x"},
                   "end_reason": "ai_goodbye"}
        d.on_completed(d.stamp(env))
        assert finished and finished[-1]["end_reason"] == "ai_goodbye"
        assert finished[-1]["status"] == "completed"
        assert d._frame_end_reason is None          # never colours the next session
    finally:
        _stop(d)


def test_a_robot_reason_wins_over_the_pages():
    d, finished = _driver()
    ticker = drv.WatchdogTicker(d, tick_s=10.0, end_grace_s=12.0, end_grace_talked_s=150.0)
    try:
        ticker._request_pokamind_end("walkaway_ends")
        d.on_completed(d.stamp({"type": "pokamind_session_completed",
                                "results": {"summary": "x"}, "end_reason": "ai_goodbye"}))
        assert finished[-1]["end_reason"] == "walkaway_ends"
    finally:
        _stop(d)


def test_without_the_reason_nothing_changes():
    d, finished = _driver()
    try:
        d.on_completed(d.stamp({"type": "pokamind_session_completed",
                                "results": {"summary": "x"}}))
        assert finished[-1]["end_reason"] in ("", None)
    finally:
        _stop(d)


def test_the_dashboard_does_not_count_it_as_robot_ended():
    assert dashboard._robot_ended("ai_goodbye") is False
    assert dashboard._robot_ended("walkaway_ends") is True
    assert "'ai_goodbye'" in dashboard._ROBOT_ENDED_SQL
