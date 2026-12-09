"""hostapp/usage.py: content-free add-on usage, kept locally, published per closed hour."""

from __future__ import annotations

import asyncio
import datetime as dt

from emori_adapter.hostapp import metrics_store
from emori_adapter.hostapp.usage import KINDS, UsageReporter

H = 3600
T0 = 1_765_288_800.0  # 2025-12-09T14:00:00Z, an hour boundary


class _Clock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class _Publisher:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.sent: list[tuple[str, dt.datetime, dict]] = []
        self.closed = 0

    def publish(self, robot, period_start, counts) -> bool:
        if self.ok:
            self.sent.append((robot, period_start, dict(counts)))
        return self.ok

    def close(self) -> None:
        self.closed += 1


def _reporter(tmp_path, clock, publisher=None, robot="emori-test-01"):
    store = metrics_store.MetricsStore(path=str(tmp_path / "dash.db"))
    pub = publisher if publisher is not None else _Publisher()
    rep = UsageReporter(store, robot_id=lambda: robot, publisher_factory=lambda: pub,
                        clock=clock)
    return rep, store, pub


def test_only_known_kinds_and_whole_seconds_are_stored(tmp_path):
    clock = _Clock(T0 + 60)
    rep, store, _ = _reporter(tmp_path, clock)
    rep.report("translation", 183.6)
    rep.report("policy_answered")
    rep.report("the visitor said hello", 3)     # not a kind: dropped
    rep.report("translation", float("nan"))     # not a duration: counted as 0 s
    rows = store.query("SELECT kind, detail FROM events WHERE kind = 'usage' ORDER BY rowid")
    assert [r["detail"] for r in rows] == ["translation:184", "policy_answered:0",
                                           "translation:0"]
    assert set(KINDS) == {"translation", "policy_question", "policy_answered"}


def test_an_open_hour_is_never_published_a_closed_one_once(tmp_path):
    clock = _Clock(T0 + 10 * 60)
    rep, _, pub = _reporter(tmp_path, clock)
    rep.report("translation", 120)
    rep.report("translation", 60)
    rep.report("policy_question")
    rep.report("policy_answered")
    assert rep.publish_due() == 0 and pub.sent == [], "the hour is still open"
    clock.t = T0 + H + 5
    assert rep.publish_due() == 1
    robot, start, counts = pub.sent[0]
    assert robot == "emori-test-01"
    assert start == dt.datetime.fromtimestamp(T0, dt.timezone.utc)
    assert counts == {"translations": 2, "translationSeconds": 180,
                      "policyQuestions": 1, "policyAnswered": 1}
    assert rep.publish_due() == 0, "a published hour is not sent again"
    assert pub.closed == 1


def test_a_broker_that_refuses_keeps_the_hour_for_the_next_pass(tmp_path):
    clock = _Clock(T0 + 60)
    pub = _Publisher(ok=False)
    rep, _, _ = _reporter(tmp_path, clock, publisher=pub)
    rep.report("translation", 30)
    clock.t = T0 + H + 1
    assert rep.publish_due() == 0
    pub.ok = True
    assert rep.publish_due() == 1 and len(pub.sent) == 1


def test_hours_older_than_two_days_are_not_chased(tmp_path):
    clock = _Clock(T0 + 60)
    rep, _, pub = _reporter(tmp_path, clock)
    rep.report("policy_answered")
    clock.t = T0 + 49 * H
    assert rep.publish_due() == 0 and pub.sent == []


def test_no_robot_id_publishes_nothing(tmp_path):
    clock = _Clock(T0 + 60)
    rep, _, pub = _reporter(tmp_path, clock, robot="")
    rep.report("translation", 10)
    clock.t = T0 + H + 1
    assert rep.publish_due() == 0 and pub.sent == []


def test_no_fiware_still_keeps_the_local_record(tmp_path):
    store = metrics_store.MetricsStore(path=str(tmp_path / "dash.db"))
    rep = UsageReporter(store, robot_id=lambda: "r", publisher_factory=None,
                        clock=_Clock(T0))
    rep.report("translation", 5)
    assert rep.publish_due(now=T0 + 2 * H) == 0
    assert store.query("SELECT count(*) AS n FROM events WHERE kind = 'usage'")[0]["n"] == 1


def test_a_report_from_the_event_loop_does_not_write_on_it(tmp_path):
    clock = _Clock(T0 + 60)
    rep, store, _ = _reporter(tmp_path, clock)

    async def main():
        rep.report("translation", 42)
        await asyncio.sleep(0.2)  # the executor's write lands off the loop

    asyncio.run(main())
    assert store.query("SELECT detail FROM events WHERE kind = 'usage'")[0]["detail"] \
        == "translation:42"
