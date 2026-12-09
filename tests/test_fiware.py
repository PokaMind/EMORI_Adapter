"""FiwareClient tests over an httpx MockTransport — no Orion needed.

Cover the canonical schema (one attribute set everywhere), the idempotent
subscription (a restart must NOT duplicate it), the 0.001 float seeding that
keeps QuantumLeap's column types right, and the disable-on-failure latch.
"""

from __future__ import annotations

import json

import httpx

from emori_adapter import fiware_schema as schema
from emori_adapter.fiware import FiwareClient
from emori_adapter.models import ContextSignal, DerivedSignals, EngagementLevel


def _signals(**kw) -> DerivedSignals:
    base = dict(timestamp="2026-06-11T10:00:00Z", session_id="s1", person_id="p1", seq=3,
                engagement_score=0.74, engagement_level=EngagementLevel.ENGAGED,
                top_styles=[("mirroring", 0.2)],
                context=ContextSignal(engagement_trend=0.12, attention=0.74, dominant_style="mirroring"))
    base.update(kw)
    return DerivedSignals(**base)


class _OrionRecorder:
    """Fake Orion: records requests, scriptable subscription listing."""

    def __init__(self, existing_subs: list | None = None):
        self.requests: list[tuple[str, str, dict | None]] = []
        self.existing_subs = existing_subs or []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, body))
        if request.method == "GET" and request.url.path == "/ngsi-ld/v1/subscriptions/":
            return httpx.Response(200, json=self.existing_subs)
        if request.method == "POST" and request.url.path == "/ngsi-ld/v1/entities/":
            return httpx.Response(201)
        return httpx.Response(204)


def _client(recorder: _OrionRecorder, **kw) -> FiwareClient:
    c = FiwareClient(session_id="anna-001-20260611", person_id="anna-001",
                     person_name="Anna", **kw)
    c._http = httpx.Client(transport=httpx.MockTransport(recorder.handler))
    return c


def test_ensure_session_creates_canonical_entities_and_subscription():
    rec = _OrionRecorder()
    c = _client(rec)
    c.ensure_session(topic="Difficult Conversations")

    posts = [(p, b) for m, p, b in rec.requests if m == "POST"]
    entities = [b for p, b in posts if p == "/ngsi-ld/v1/entities/"]
    subs = [b for p, b in posts if p == "/ngsi-ld/v1/subscriptions/"]
    assert len(entities) == 2 and len(subs) == 1

    person = next(e for e in entities if e["type"] == "Person")
    session = next(e for e in entities if e["type"] == "Session")
    assert person["id"] == "urn:ngsi-ld:Person:anna-001"
    assert person["name"]["value"] == "Anna"
    assert session["id"] == "urn:ngsi-ld:Session:anna-001-20260611"
    assert session["topic"]["value"] == "Difficult Conversations"
    assert session["sessionType"]["value"] == schema.DEFAULT_SESSION_TYPE == "training"
    # every canonical metric attr is seeded, floats with 0.001 (BIGINT bug guard)
    for attr, typ in schema.METRIC_ATTRS.items():
        assert attr in session, f"missing seed for {attr}"
        if typ is float:
            assert session[attr]["value"] == schema.FLOAT_SEED
    assert session["engagementLevel"]["value"] == 0
    # the subscription watches the full canonical set incl. the summary attrs
    assert set(subs[0]["watchedAttributes"]) == set(schema.WATCHED_ATTRS)


def test_subscription_is_idempotent_across_restarts():
    sub = schema.subscription_body("http://quantumleap:8668/v2/notify", "pokamind")
    rec = _OrionRecorder(existing_subs=[{
        "id": "urn:ngsi-ld:Subscription:abc",
        "description": sub["description"],
        "notification": {"endpoint": {"uri": "http://quantumleap:8668/v2/notify"}},
    }])
    c = _client(rec)
    c.ensure_session()
    sub_posts = [p for m, p, _ in rec.requests if m == "POST" and "subscriptions" in p]
    assert sub_posts == [], "duplicate subscription POSTed despite an existing one"


def test_push_writes_all_canonical_metrics_including_trend():
    rec = _OrionRecorder()
    c = _client(rec)
    c.push(_signals())
    method, path, body = rec.requests[-1]
    assert path.endswith("/entities/urn:ngsi-ld:Session:anna-001-20260611/attrs")
    sent = {k for k in body if k != "@context"}
    assert sent == set(schema.METRIC_ATTRS), "push diverged from the canonical schema"
    assert body["engagementTrend"]["value"] == 0.12  # historically never written
    assert body["engagementLevel"]["value"] == 3
    # one shared observedAt per call = one time-series row
    stamps = {v["observedAt"] for k, v in body.items() if k != "@context"}
    assert len(stamps) == 1


def test_write_summary():
    rec = _OrionRecorder()
    c = _client(rec)
    c.write_summary("Great session.", 0.71)
    _, _, body = rec.requests[-1]
    assert body["sessionSummary"]["value"] == "Great session."
    assert body["avgEngagement"]["value"] == 0.71
    # Uncounted recovery must stay ABSENT, not be published as a fabricated 0.
    assert "recoveryAttempts" not in body and "recoverySuccesses" not in body


def test_write_summary_publishes_recovery_counters():
    rec = _OrionRecorder()
    c = _client(rec)
    c.write_summary("Great session.", 0.71, recovery_attempts=3, recovery_successes=2)
    _, _, body = rec.requests[-1]
    assert body["recoveryAttempts"]["value"] == 3
    assert body["recoverySuccesses"]["value"] == 2
    # The engagement-recovery KPI must be answerable from Orion/QuantumLeap alone.
    assert {"recoveryAttempts", "recoverySuccesses"} <= set(schema.WATCHED_ATTRS)


def test_broker_reachable_probe_is_cheap_and_fails_closed():

    seen: list[str] = []

    def up(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"Orion-LD version": "1.5.1"})

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    import emori_adapter.fiware as fiware_module

    real_get = httpx.get
    try:
        httpx.get = lambda url, timeout=None: httpx.Client(  # type: ignore[assignment]
            transport=httpx.MockTransport(up)).get(url)
        assert fiware_module.broker_reachable("http://orion:1026") is True
        assert seen == ["/version"]
        httpx.get = lambda url, timeout=None: httpx.Client(  # type: ignore[assignment]
            transport=httpx.MockTransport(down)).get(url)
        assert fiware_module.broker_reachable("http://orion:1026") is False
    finally:
        httpx.get = real_get


def test_entity_create_failure_disables_client():
    def failing(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ngsi-ld/v1/entities/":
            return httpx.Response(422, text="bad entity")
        return httpx.Response(200, json=[])

    c = FiwareClient(session_id="s", person_id="p")
    c._http = httpx.Client(transport=httpx.MockTransport(failing))
    c.ensure_session()
    assert c.enabled is False
    c.push(_signals())  # must be a silent no-op, not a network call


# ----- what the JOURNAL learns about a session -----
#
# Root logging reaches journald, and journald on this appliance is world-readable
# to anyone holding the box and survives reboots.  These lines fire twice per
# session start on every robot with a broker.

def test_the_entity_lines_name_the_type_not_the_person(caplog):
    import logging

    rec = _OrionRecorder()
    c = _client(rec)
    caplog.set_level(logging.INFO, logger="emori.fiware")

    c.ensure_session(topic="Difficult Conversations")

    logged = "\n".join(caplog.messages)
    # `ensure_session` creates exactly one of each, so the TYPE is the whole
    # diagnostic -- "did entity creation work" never needed to know who.
    assert "entity Person created" in logged
    assert "entity Session created" in logged
    assert "anna-001" not in logged and "urn:ngsi-ld:Person" not in logged


def test_a_rejected_entity_never_prints_the_body_the_broker_echoed(caplog):
    """An NGSI-LD broker returns the OFFENDING PAYLOAD in ProblemDetails.detail,
    and for the Person entity that payload holds the staff member's name."""

    import logging

    def rejecting(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ngsi-ld/v1/entities/":
            return httpx.Response(400, json={
                "type": "https://uri.etsi.org/ngsi-ld/errors/BadRequestData",
                "title": "Invalid attribute",
                "detail": '{"id": "urn:ngsi-ld:Person:anna-001", '
                          '"name": {"type": "Property", "value": "Anna Example"}}',
            })
        return httpx.Response(200, json=[])

    c = FiwareClient(session_id="20260611-103000", person_id="S-ab12cd", person_name="Anna Example")
    c._http = httpx.Client(transport=httpx.MockTransport(rejecting))
    caplog.set_level(logging.WARNING, logger="emori.fiware")

    c.ensure_session()

    logged = "\n".join(caplog.messages)
    assert c.enabled is False               # the latch still latches
    assert "create Person -> 400" in logged  # ...and still says what happened
    assert "BadRequestData" in logged        # from a FIXED error registry
    assert "Anna Example" not in logged and "anna-001" not in logged


def test_a_non_json_error_body_degrades_to_its_content_type(caplog):
    """A proxy's HTML error page is not a problem document; it is also not
    something to paste into a journal."""

    import logging

    def html_error(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ngsi-ld/v1/entities/":
            return httpx.Response(502, text="<html>anna@example.org</html>",
                                  headers={"content-type": "text/html"})
        return httpx.Response(200, json=[])

    c = FiwareClient(session_id="s", person_id="p")
    c._http = httpx.Client(transport=httpx.MockTransport(html_error))
    caplog.set_level(logging.WARNING, logger="emori.fiware")

    c.ensure_session()

    logged = "\n".join(caplog.messages)
    assert "text/html" in logged
    assert "example.org" not in logged


def test_a_partial_attribute_append_never_prints_the_body_either(caplog):
    """The 207 branch was the last `r.text` in this module, and it is the worst
    one: `notUpdated` quotes the attribute VALUE the broker refused, and one of
    the attributes travelling through `_set_attrs` is `sessionSummary` -- the
    session's own summary text."""

    import logging

    summary = "Anna Example calmed a worried relative in room 4"

    def partial(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/attrs"):
            return httpx.Response(207, json={
                "type": "https://uri.etsi.org/ngsi-ld/errors/BadRequestData",
                "notUpdated": [{"attributeName": "sessionSummary",
                                "reason": "value rejected: " + summary}],
            })
        return httpx.Response(204)

    c = FiwareClient(session_id="20260611-103000", person_id="S-ab12cd")
    c._http = httpx.Client(transport=httpx.MockTransport(partial))
    caplog.set_level(logging.WARNING, logger="emori.fiware")

    c.write_summary(summary, 0.62)

    logged = "\n".join(caplog.messages)
    assert "207" in logged                      # still says what happened
    assert "sessionSummary" in logged           # ...and which attributes went
    assert "BadRequestData" in logged           # ...and what the broker called it
    assert "Anna Example" not in logged and "room 4" not in logged


def test_a_rejected_attribute_append_below_warning_is_body_free_too(caplog):
    """The 4xx branch logs at DEBUG, which EMORI_LOG_LEVEL=DEBUG makes visible on
    a deployed robot -- so it is bound by the same rule, not a weaker one."""

    import logging

    def rejected(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/attrs"):
            return httpx.Response(400, json={
                "type": "https://uri.etsi.org/ngsi-ld/errors/BadRequestData",
                "detail": "Anna Example em va dir que se sent insegura",
            })
        return httpx.Response(204)

    c = FiwareClient(session_id="s", person_id="p")
    c._http = httpx.Client(transport=httpx.MockTransport(rejected))
    caplog.set_level(logging.DEBUG, logger="emori.fiware")

    c.push_attrs({"avgEngagement": 0.5})

    logged = "\n".join(caplog.messages)
    assert "BadRequestData" in logged
    assert "Anna Example" not in logged and "insegura" not in logged


def test_an_attribute_name_from_outside_this_file_is_a_shape_not_a_string(caplog):
    """`push_attrs` is the ROS-bridge path: the only caller that does not build
    the key set here.  A name is an identifier or it is reported as `?`."""

    import logging

    def partial(request: httpx.Request) -> httpx.Response:
        return httpx.Response(207, json={"type": "urn:x:Problem"}) \
            if request.url.path.endswith("/attrs") else httpx.Response(204)

    c = FiwareClient(session_id="s", person_id="p")
    c._http = httpx.Client(transport=httpx.MockTransport(partial))
    caplog.set_level(logging.WARNING, logger="emori.fiware")

    c.push_attrs({"avgEngagement": 0.5,
                  "Anna Example em va dir que se sent insegura": 1})

    logged = "\n".join(caplog.messages)
    assert "avgEngagement" in logged
    assert "Anna Example" not in logged and "insegura" not in logged
    assert "?" in logged


def test_static_fixtures_match_canonical_schema():
    """deploy/fiware JSONs are generated from the schema — verify no drift."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "deploy" / "fiware"
    session = json.loads((root / "entities" / "session.json").read_text(encoding="utf-8"))
    sub = json.loads((root / "subscriptions" / "quantumleap-subscription.json").read_text(encoding="utf-8"))

    for attr, typ in schema.METRIC_ATTRS.items():
        assert attr in session, f"fixture missing {attr} (run scripts/gen_fiware_fixtures.py)"
        if typ is float:
            assert session[attr]["value"] == schema.FLOAT_SEED, f"{attr} seeded 0.0 (BIGINT bug)"
    assert session["sessionType"]["value"] == schema.DEFAULT_SESSION_TYPE
    assert set(sub["watchedAttributes"]) == set(schema.WATCHED_ATTRS)


# --- per-robot attribution and concierge usage (the per-client usage dashboard) ---

def test_session_carries_the_robot_and_every_row_names_it():
    rec = _OrionRecorder()
    c = _client(rec, robot="emori-test-01")
    c.ensure_session(topic="Check-in")
    posts = [(p, b) for m, p, b in rec.requests if m == "POST"]
    session = next(b for p, b in posts if p == "/ngsi-ld/v1/entities/" and b["type"] == "Session")
    sub = next(b for p, b in posts if "subscriptions" in p)
    assert session["robot"] == {"type": "Property", "value": "emori-test-01"}
    # rows are TRIGGERED by the metrics only; the descriptors ride along on each one
    assert sub["watchedAttributes"] == schema.WATCHED_ATTRS
    assert set(schema.CONTEXT_ATTRS) <= set(sub["notification"]["attributes"])
    assert not set(schema.CONTEXT_ATTRS) & set(sub["watchedAttributes"])


def test_a_robot_without_an_id_writes_no_empty_robot_attribute():
    rec = _OrionRecorder()
    _client(rec).ensure_session()
    session = next(b for m, p, b in rec.requests
                   if m == "POST" and p == "/ngsi-ld/v1/entities/" and b["type"] == "Session")
    assert "robot" not in session


def test_usage_entity_is_counts_only_and_keyed_by_robot_hour():
    import datetime as dt

    start = dt.datetime(2026, 12, 9, 14, tzinfo=dt.timezone.utc)
    e = schema.usage_entity("emori-test-01", start,
                            {"translations": 3, "translationSeconds": 412.7,
                             "policyAnswered": 2, "words": "never", "policyQuestions": -4})
    assert e["id"] == "urn:ngsi-ld:ConciergeUsage:emori-test-01:20261209T14Z"
    assert e["type"] == schema.USAGE_TYPE
    data = {k for k in e if k not in ("id", "type", "@context")}
    assert data == {"robot", "periodStart", *schema.USAGE_ATTRS}, "only counts and their key"
    assert e["translations"]["value"] == 3 and e["translationSeconds"]["value"] == 412
    assert e["policyQuestions"]["value"] == 0, "a negative count is clamped, not stored"
    assert all(isinstance(e[a]["value"], int) for a in schema.USAGE_ATTRS)
    assert e["translations"]["observedAt"] == "2026-12-09T15:00:00Z", "stamped at hour END"


def test_usage_client_creates_then_updates_the_same_hour():
    import datetime as dt

    from emori_adapter.fiware import FiwareUsageClient

    seen: list[tuple[str, str]] = []
    created: set[str] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/ngsi-ld/v1/subscriptions/":
            return httpx.Response(200, json=[]) if request.method == "GET" else httpx.Response(201)
        if request.url.path == "/ngsi-ld/v1/entities/":
            eid = json.loads(request.content)["id"]
            if eid in created:
                return httpx.Response(409)
            created.add(eid)
            return httpx.Response(201)
        return httpx.Response(204)

    c = FiwareUsageClient(orion_url="http://orion:1026", tenant="lab")
    c._http = httpx.Client(transport=httpx.MockTransport(handler))
    start = dt.datetime(2026, 12, 9, 14, tzinfo=dt.timezone.utc)
    assert c.publish("emori-test-01", start, {"translations": 1}) is True
    assert c.publish("emori-test-01", start, {"translations": 1}) is True  # a retry
    assert sum(1 for m, p in seen if m == "POST" and p.endswith("/attrs")) == 1
    assert sum(1 for m, p in seen if m == "POST" and "subscriptions" in p) == 1


def test_usage_subscription_watches_the_counts_and_carries_the_key():
    sub = schema.usage_subscription_body("http://quantumleap:8668/v2/notify", "lab")
    assert sub["entities"] == [{"type": schema.USAGE_TYPE}]
    assert sub["watchedAttributes"] == list(schema.USAGE_ATTRS)
    assert {"robot", "periodStart"} <= set(sub["notification"]["attributes"])
    assert sub["description"] != schema.subscription_body("x", "lab")["description"]


def test_an_https_broker_gets_a_fresh_robot_assertion_a_lan_one_none(monkeypatch):
    import jwt
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    from emori_adapter import fiware, robot_token

    token = robot_token.generate("emori-test-01")

    class _Load:
        def __init__(self, t):
            self.token = t

    monkeypatch.setattr(robot_token, "configured", lambda: _Load(token))
    assert fiware._ingest_auth("http://10.0.0.5:1026") is None
    auth = fiware._ingest_auth("https://analytics.example.org")
    assert auth is not None
    request = next(auth.auth_flow(httpx.Request("POST", "https://analytics.example.org/x")))
    bearer = request.headers["Authorization"].removeprefix("Bearer ")
    claims = jwt.decode(bearer, Ed25519PublicKey.from_public_bytes(token.public_key),
                        algorithms=["EdDSA"], audience=robot_token.FIWARE_AUDIENCE)
    assert claims["sub"] == "emori-test-01"
    assert claims["exp"] - claims["iat"] == robot_token.FIWARE_ASSERTION_TTL_S
    # the FIWARE audience is not the control plane's: neither accepts the other
    assert robot_token.FIWARE_AUDIENCE not in (robot_token.CONTROL_AUDIENCE,
                                               robot_token.SSO_AUDIENCE)
    monkeypatch.setattr(robot_token, "configured", lambda: _Load(None))
    assert fiware._ingest_auth("https://analytics.example.org") is None


def test_a_hosted_https_broker_gets_a_longer_probe(monkeypatch):
    from emori_adapter import fiware

    seen = []

    class _Answer:
        status_code = 200

    def fake_get(url, timeout):
        seen.append((url, timeout))
        return _Answer()

    monkeypatch.setattr(fiware.httpx, "get", fake_get)
    assert fiware.broker_reachable("http://orion.local:1026")
    assert fiware.broker_reachable("https://analytics.example.org/")
    assert seen == [("http://orion.local:1026/version", 1.0),
                    ("https://analytics.example.org/version", 3.0)]
