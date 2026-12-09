"""THE canonical NGSI-LD data model for EMORI sessions — single source of truth.

Every FIWARE writer (the Python :class:`~emori_adapter.fiware.FiwareClient` on the
live/hostapp path AND the ROS 2 ``fiware_bridge``) and every static deploy fixture
(``deploy/fiware/entities/*.json``, the QuantumLeap subscription) derives from this
module, so the Session entity has exactly ONE schema — historically there were three
divergent attribute sets and the dashboard could never rely on any of them.

QuantumLeap/TimescaleDB note: float attributes are seeded 0.001 (never 0.0) —
Orion-LD normalises a stored 0.0 back to integer 0 in notifications, which makes
QuantumLeap infer a BIGINT column and then reject every real float.
"""

from __future__ import annotations

import datetime as dt

CORE_CTX = "https://uri.etsi.org/ngsi-ld/v1/ngsi-ld-core-context-v1.8.jsonld"

# Per-cycle metric attributes (name -> python type). engagementLevel is the only
# genuine int (REP-155 enum 0..4); everything else numeric is a float.
METRIC_ATTRS: dict[str, type] = {
    "engagementLevel": int,
    "engagementScore": float,
    "attention": float,
    "engagementTrend": float,
    "dominantStyle": str,
}

# End-of-session summary attributes. recoveryAttempts/recoverySuccesses are the
# NGSI-LD half of the engagement-recovery KPI: a consumer
# reading only Orion/QuantumLeap (no access to the robot's local store) can compute
# it from these two counters alone. Genuine ints, so QuantumLeap's BIGINT inference
# is correct and the FLOAT_SEED gotcha does not apply.
SUMMARY_ATTRS: dict[str, type] = {
    "sessionSummary": str,
    "avgEngagement": float,
    "recoveryAttempts": int,
    "recoverySuccesses": int,
}

# Session classification. A Property (not a type split) so one Session entity type
# keeps serving every EMORI mode; 'training' is what the practice roleplay is.
DEFAULT_SESSION_TYPE = "training"

# Everything QuantumLeap should historize.
WATCHED_ATTRS: list[str] = [*METRIC_ATTRS, *SUMMARY_ATTRS]

# Session descriptors that ride on EVERY notification without being watched: they never
# change, so they must not trigger rows of their own, but each QuantumLeap row then says
# which robot, module and (pseudonymous) learner it belongs to -- what a per-robot,
# per-client usage dashboard groups by. `robot` is the robot's Pokamind id.
CONTEXT_ATTRS: list[str] = ["robot", "topic", "sessionType", "learner"]
NOTIFY_ATTRS: list[str] = [*WATCHED_ATTRS, *CONTEXT_ATTRS]

SESSION_DESCRIPTION = "EMORI QuantumLeap historization"

# Concierge usage (translation, staff policy) as content-free COUNTS per robot per
# hour: one entity per robot-hour, written once the hour has closed, so no row ever
# times a single conversation. No words, languages or people -- how many, how long.
USAGE_TYPE = "ConciergeUsage"
USAGE_ATTRS: dict[str, type] = {
    "translations": int,
    "translationSeconds": int,
    "policyQuestions": int,
    "policyAnswered": int,
}
USAGE_CONTEXT_ATTRS: list[str] = ["robot", "periodStart"]
USAGE_DESCRIPTION = "EMORI QuantumLeap concierge usage historization"

FLOAT_SEED = 0.001  # see module docstring


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def session_urn(session_id: str) -> str:
    return f"urn:ngsi-ld:Session:{session_id}"


def person_urn(person_id: str) -> str:
    return f"urn:ngsi-ld:Person:{person_id}"


def person_entity(person_id: str, *, name: str = "", role: str = "learner") -> dict:
    entity = {
        "id": person_urn(person_id),
        "type": "Person",
        "role": {"type": "Property", "value": role},
        "@context": CORE_CTX,
    }
    if name:
        entity["name"] = {"type": "Property", "value": name}
    return entity


def session_entity(session_id: str, person_id: str, *, topic: str = "",
                   session_type: str = DEFAULT_SESSION_TYPE,
                   observed_at: str | None = None, robot: str = "") -> dict:
    """A freshly seeded Session entity (all metric attrs present so QuantumLeap's
    column types are right from row one). ``robot`` (the robot's Pokamind id) is
    omitted when unknown rather than written empty."""
    now = observed_at or _now()
    entity: dict = {
        "id": session_urn(session_id),
        "type": "Session",
        "learner": {"type": "Relationship", "object": person_urn(person_id)},
        "topic": {"type": "Property", "value": topic or "training"},
        "sessionType": {"type": "Property", "value": session_type or DEFAULT_SESSION_TYPE},
        "@context": CORE_CTX,
    }
    if robot:
        entity["robot"] = {"type": "Property", "value": robot}
    for attr, typ in METRIC_ATTRS.items():
        if typ is int:
            value: object = 0
        elif typ is float:
            value = FLOAT_SEED
        else:
            value = "neutral"
        entity[attr] = {"type": "Property", "value": value, "observedAt": now}
    return entity


def metric_values(signals) -> dict:
    """Flatten DerivedSignals into the canonical attribute dict (one TS row)."""
    return {
        "engagementLevel": int(signals.engagement_level),
        "engagementScore": float(signals.engagement_score),
        "attention": float(signals.context.attention),
        "engagementTrend": float(signals.context.engagement_trend),
        "dominantStyle": signals.context.dominant_style or "neutral",
    }


def subscription_body(ql_notify_url: str, tenant: str,
                      description: str = SESSION_DESCRIPTION) -> dict:
    """The Session QuantumLeap subscription. ``description`` doubles as the
    idempotency key: writers look for an existing subscription with this
    description + endpoint before POSTing a new one.

    Rows are triggered by the WATCHED attributes only; the notification also carries
    :data:`CONTEXT_ATTRS`, so every row names its robot, module and learner. A broker
    that registered this subscription before those were added keeps its old attribute
    list (same description, so it is not re-registered): delete it there once and
    the next session registers this one."""
    return _subscription(description, "Session", WATCHED_ATTRS, NOTIFY_ATTRS,
                         ql_notify_url, tenant)


def usage_subscription_body(ql_notify_url: str, tenant: str) -> dict:
    """The ConciergeUsage QuantumLeap subscription (one row per robot-hour)."""
    return _subscription(USAGE_DESCRIPTION, USAGE_TYPE, list(USAGE_ATTRS),
                         [*USAGE_ATTRS, *USAGE_CONTEXT_ATTRS], ql_notify_url, tenant)


def usage_period_key(period_start: dt.datetime) -> str:
    """``20261209T14Z``: the UTC hour a usage entity counts."""
    return period_start.astimezone(dt.timezone.utc).strftime("%Y%m%dT%HZ")


def usage_urn(robot: str, period_start: dt.datetime) -> str:
    return f"urn:ngsi-ld:{USAGE_TYPE}:{robot}:{usage_period_key(period_start)}"


def usage_entity(robot: str, period_start: dt.datetime, counts: dict) -> dict:
    """One robot-hour of concierge counts. ``observedAt`` is the END of the hour, the
    moment the totals became final; unknown keys in ``counts`` are dropped and every
    value is a non-negative int."""
    start = period_start.astimezone(dt.timezone.utc)
    end = (start + dt.timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    entity: dict = {
        "id": usage_urn(robot, start),
        "type": USAGE_TYPE,
        "robot": {"type": "Property", "value": robot},
        "periodStart": {"type": "Property",
                        "value": start.isoformat().replace("+00:00", "Z")},
        "@context": CORE_CTX,
    }
    for attr in USAGE_ATTRS:
        value = max(0, int(counts.get(attr, 0) or 0))
        entity[attr] = {"type": "Property", "value": value, "observedAt": end}
    return entity


def _subscription(description: str, entity_type: str, watched: list[str],
                  notified: list[str], ql_notify_url: str, tenant: str) -> dict:
    return {
        "type": "Subscription",
        "description": description,
        "entities": [{"type": entity_type}],
        "watchedAttributes": list(watched),
        "notification": {
            "attributes": list(notified),
            "format": "normalized",
            "endpoint": {
                "uri": ql_notify_url,
                "accept": "application/json",
                "receiverInfo": [{"key": "fiware-service", "value": tenant}],
            },
        },
        "@context": CORE_CTX,
    }
