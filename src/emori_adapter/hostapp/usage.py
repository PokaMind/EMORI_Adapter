"""Content-free usage counts an add-on reports, historized per robot per hour.

The concierge (translation, staff policy) holds no FIWARE code and hands nothing to
it. At the end of a translation conversation, and for each staff question, it calls
``ExtensionContext.report_usage(kind, seconds)``, and this module does the rest:

* every report is ONE local row (metrics_store ``events``, kind ``usage``, detail
  ``<kind>:<whole seconds>``), so a restart loses nothing and the robot keeps its own
  record whether or not a broker exists;
* once an hour has CLOSED, its totals go to Orion-LD as one ``ConciergeUsage`` entity
  for (this robot, that hour) -- never per conversation, so no broker row times a
  single visitor or a single staff question;
* a published hour is marked locally (kind ``usage_published``), so it is sent once.
  A broker that is down is retried on the next pass, for up to 48 hours.

Nothing here can carry content: a kind is one of :data:`KINDS` and the only number
is a duration in whole seconds. Anything else is dropped, not stored.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import math
import os
import time
from typing import Callable, Optional, Protocol

log = logging.getLogger("emori.hostapp.usage")

# What an add-on may report. `translation` carries the conversation's length; the two
# policy kinds count one question each (heard; answered).
KINDS = ("translation", "policy_question", "policy_answered")

_HOUR_S = 3600
_PUBLISH_WINDOW_H = 48
_MAX_SECONDS = 24 * _HOUR_S


class _Store(Protocol):
    def log_event(self, kind: str, *, session_id: str = "", detail: str = "",
                  ts: Optional[float] = None) -> bool: ...

    def query(self, sql: str, params: tuple = ()) -> list[dict]: ...


class _Publisher(Protocol):
    def publish(self, robot: str, period_start: dt.datetime, counts: dict) -> bool: ...

    def close(self) -> None: ...


def publish_interval_s() -> float:
    """How often closed hours are sent (``EMORI_USAGE_PUBLISH_S``, default 300; 0 = never)."""

    try:
        value = float(os.environ.get("EMORI_USAGE_PUBLISH_S", "300"))
    except (TypeError, ValueError):
        return 300.0
    if not math.isfinite(value) or value <= 0:
        return 0.0
    return max(30.0, value)


def default_publisher() -> Optional[_Publisher]:
    """The broker this robot's FIWARE settings name, or None when there is none.

    BLOCKING (a 1 s probe): called only from :func:`publish_loop`'s worker thread.
    """

    if os.environ.get("EMORI_FIWARE", "1") == "0":
        return None
    from emori_adapter.config import load_settings
    from emori_adapter.fiware import FiwareUsageClient, broker_reachable

    s = load_settings()
    if not broker_reachable(s.orion_url):
        return None
    return FiwareUsageClient(orion_url=s.orion_url, tenant=s.ngsild_tenant,
                             ql_notify_url=os.environ.get(
                                 "QL_NOTIFY_URL", "http://quantumleap:8668/v2/notify"))


def _hour_start(ts: float) -> int:
    return int(ts // _HOUR_S) * _HOUR_S


def _hour_key(hour: int) -> str:
    return dt.datetime.fromtimestamp(hour, dt.timezone.utc).strftime("%Y%m%dT%HZ")


class UsageReporter:
    """Records add-on usage locally and publishes closed hours to FIWARE."""

    def __init__(self, store: _Store, *, robot_id: Callable[[], str],
                 publisher_factory: Optional[Callable[[], Optional[_Publisher]]] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._store = store
        self._robot_id = robot_id
        self._publisher_factory = publisher_factory
        self._clock = clock
        self._warned_no_robot = False

    # --- the add-on hook (ExtensionContext.report_usage) ---
    def report(self, kind: str, seconds: float = 0.0) -> None:
        """One use. Never raises, never blocks an event loop on the SD card."""

        try:
            if kind not in KINDS:
                log.debug("usage report of an unknown kind dropped")
                return
            secs = float(seconds or 0.0)
            if not math.isfinite(secs) or secs < 0:
                secs = 0.0
            whole = int(round(min(secs, _MAX_SECONDS)))
            ts = self._clock()
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is None:
                self._write(kind, whole, ts)
            else:
                loop.run_in_executor(None, self._write, kind, whole, ts)
        except Exception:  # noqa: BLE001 - a count must never break a conversation
            log.debug("usage report failed", exc_info=True)

    def _write(self, kind: str, whole: int, ts: float) -> None:
        try:
            self._store.log_event("usage", detail=f"{kind}:{whole}", ts=ts)
        except Exception:  # noqa: BLE001
            log.debug("usage row not written", exc_info=True)

    # --- publishing ---
    def totals(self, *, now: Optional[float] = None) -> dict[int, dict[str, int]]:
        """Closed hours of the last 48 h that have not been published: hour -> counts."""

        current = _hour_start(self._clock() if now is None else now)
        since = current - _PUBLISH_WINDOW_H * _HOUR_S
        rows = self._store.query(
            "SELECT ts, detail FROM events WHERE kind = 'usage' AND ts >= ? AND ts < ?",
            (float(since), float(current)))
        if not rows:
            return {}
        done = {r.get("detail") for r in self._store.query(
            "SELECT detail FROM events WHERE kind = 'usage_published' AND ts >= ?",
            (float(since),))}
        hours: dict[int, dict[str, int]] = {}
        for row in rows:
            kind, _, secs = str(row.get("detail") or "").partition(":")
            if kind not in KINDS:
                continue
            hour = _hour_start(float(row.get("ts") or 0.0))
            if _hour_key(hour) in done:
                continue
            counts = hours.setdefault(hour, {"translations": 0, "translationSeconds": 0,
                                             "policyQuestions": 0, "policyAnswered": 0})
            if kind == "translation":
                counts["translations"] += 1
                try:
                    counts["translationSeconds"] += max(0, int(secs))
                except ValueError:
                    pass
            elif kind == "policy_question":
                counts["policyQuestions"] += 1
            else:
                counts["policyAnswered"] += 1
        return hours

    def publish_due(self, *, now: Optional[float] = None) -> int:
        """Send every closed, unsent hour, oldest first. Returns how many went.

        BLOCKING (SQLite reads, a broker probe, HTTP): run it on a worker thread.
        Stops at the first hour the broker does not take, so hours stay in order.
        """

        if self._publisher_factory is None:
            return 0
        hours = self.totals(now=now)
        if not hours:
            return 0
        robot = (self._robot_id() or "").strip()
        if not robot:
            if not self._warned_no_robot:
                log.warning("concierge usage not published: this robot has no Pokamind "
                            "id (no robot token, EMORI_ROBOT_ID unset)")
                self._warned_no_robot = True
            return 0
        publisher = self._publisher_factory()
        if publisher is None:
            return 0
        sent = 0
        try:
            for hour in sorted(hours):
                start = dt.datetime.fromtimestamp(hour, dt.timezone.utc)
                if not publisher.publish(robot, start, hours[hour]):
                    break
                self._store.log_event("usage_published", detail=_hour_key(hour))
                sent += 1
        finally:
            try:
                publisher.close()
            except Exception:  # noqa: BLE001
                pass
        if sent:
            log.info("concierge usage: %d hour(s) published", sent)
        return sent


async def publish_loop(reporter: UsageReporter, *, interval_s: float) -> None:
    """Publish closed hours every ``interval_s`` until cancelled (never raises)."""

    while True:
        await asyncio.sleep(interval_s)
        try:
            await asyncio.to_thread(reporter.publish_due)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - contract: never break the app lifespan
            log.warning("concierge usage publish failed")
