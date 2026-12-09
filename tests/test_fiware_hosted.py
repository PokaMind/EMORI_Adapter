"""The hosted FIWARE server's rules (deploy/fiware/hosted/): who the gateway admits and
where it sends them, and what the sync builds for each company.

The gateway is checked with a REAL robot assertion (robot_token.fiware_assertion), so a
change on either side of the contract fails here, not on a robot.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

from emori_adapter import fiware_schema as schema
from emori_adapter import robot_token
from tests.test_robot_token_hostapp import GOLDEN_TOKEN

ROOT = Path(__file__).resolve().parents[1]
HOSTED = ROOT / "deploy" / "fiware" / "hosted"

pytest.importorskip("jwt")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


verifier = _load("emori_hosted_verifier", HOSTED / "verifier" / "verifier.py")
admin = _load("emori_hosted_admin", HOSTED / "fiware_admin.py")
hosted = _load("emori_fiware_hosted", ROOT / "scripts" / "fiware_hosted.py")

TOKEN = robot_token.parse_token(GOLDEN_TOKEN)
SESSION_ATTRS = "/ngsi-ld/v1/entities/urn:ngsi-ld:Session:S-abc123/attrs"


@pytest.fixture
def robots(tmp_path):
    def make(**record):
        entry = {"robot_id": TOKEN.robot_id, "org": "Acme-Health", "status": "active",
                 "public_key": TOKEN.public_key_b64u, "display_name": "Front desk"}
        entry.update(record)
        path = tmp_path / "robots.json"
        path.write_text(json.dumps({"robots": [entry]}), encoding="utf-8")
        return verifier.Robots(str(path))
    return make


def _bearer(now=None) -> str:
    return "Bearer " + TOKEN.fiware_assertion(now=now)


def test_an_active_robot_is_admitted_into_its_companys_tenant(robots):
    status, tenant, who = verifier.decide(robots(), "POST", SESSION_ATTRS, _bearer())

    assert (status, tenant, who) == (200, "acmehealth", TOKEN.robot_id)


@pytest.mark.parametrize("method,uri", [
    ("POST", "/ngsi-ld/v1/entities/"),
    ("POST", "/ngsi-ld/v1/entities/urn:ngsi-ld:ConciergeUsage:test-robot-01:20261209T14Z/attrs"),
    ("GET", "/ngsi-ld/v1/subscriptions/"),
])
def test_the_writers_three_calls_are_allowed(robots, method, uri):
    assert verifier.decide(robots(), method, uri, _bearer())[0] == 200


@pytest.mark.parametrize("method,uri", [
    ("POST", "/ngsi-ld/v1/subscriptions/"),        # subscriptions are the server's
    ("GET", "/ngsi-ld/v1/entities/"),               # no reading data back
    ("GET", "/ngsi-ld/v1/entities/urn:ngsi-ld:Session:S-abc123"),
    ("DELETE", "/ngsi-ld/v1/entities/urn:ngsi-ld:Session:S-abc123"),
    ("POST", "/ngsi-ld/v1/entities/urn:ngsi-ld:Person:S-abc123/attrs"),
    ("PATCH", SESSION_ATTRS),
])
def test_anything_else_is_refused_before_the_assertion_is_read(robots, method, uri):
    assert verifier.decide(robots(), method, uri, _bearer()) == (403, None, "call_not_allowed")


def test_a_revoked_robot_is_refused(robots):
    assert verifier.decide(robots(status="revoked"), "POST", SESSION_ATTRS,
                           _bearer())[:2] == (401, None)


def test_a_robot_pokamind_does_not_know_is_refused(robots):
    assert verifier.decide(robots(robot_id="someone-else"), "POST", SESSION_ATTRS,
                           _bearer())[2] == "unknown_robot"


def test_a_key_that_is_not_the_robots_is_refused(robots):
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    other = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    record = robots(public_key=base64.urlsafe_b64encode(other).decode().rstrip("="))
    assert verifier.decide(record, "POST", SESSION_ATTRS, _bearer())[2] == \
        "bad_signature_or_expired"


def test_an_expired_assertion_is_refused(robots):
    old = int(time.time()) - 3600
    assert verifier.decide(robots(), "POST", SESSION_ATTRS, _bearer(now=old))[2] == \
        "bad_signature_or_expired"


def test_no_assertion_is_refused(robots):
    assert verifier.decide(robots(), "POST", SESSION_ATTRS, "")[:2] == (401, None)


def test_the_tenant_rule_is_the_same_in_all_three_places():
    for org in ("emori-robot", "Acme Health", "BSA_2026", ""):
        assert verifier.tenant_for(org) == admin.tenant_for(org) == hosted.tenant_for(org)


def test_the_seed_creates_every_column_the_views_read():
    seeds = hosted.seeds()
    session_attrs = {k.lower() for k in seeds["session"] if k not in ("id", "type", "@context")}
    usage_attrs = {k.lower() for k in seeds["usage"] if k not in ("id", "type", "@context")}

    assert set(admin.SESSION_COLUMNS) <= session_attrs
    assert set(admin.USAGE_COLUMNS) <= usage_attrs
    # ...and the subscriptions notify all of them, or QuantumLeap never sees them.
    notified = {a.lower() for a in schema.NOTIFY_ATTRS}
    assert set(admin.SESSION_COLUMNS) <= notified
    assert set(admin.USAGE_COLUMNS) <= {a.lower() for a in
                                        [*schema.USAGE_ATTRS, *schema.USAGE_CONTEXT_ATTRS]}


def test_the_robot_finds_the_servers_subscriptions():
    """A robot never registers one on the hosted server (the gateway refuses it): it
    must recognise the server's by description + endpoint, as fiware.py looks."""

    server = hosted.subscriptions()
    robot = [schema.subscription_body("http://quantumleap:8668/v2/notify", "anything"),
             schema.usage_subscription_body("http://quantumleap:8668/v2/notify", "anything")]
    key = lambda s: (s["description"], s["notification"]["endpoint"]["uri"])  # noqa: E731
    assert [key(s) for s in server] == [key(s) for s in robot]


def test_client_dashboards_read_only_the_figures_views():
    client = json.dumps(hosted.dashboards()["client"])

    assert "__SCHEMA__.session_rows" in client and "__SCHEMA__.usage_hours" in client
    for forbidden in ("sessionsummary", "sessionSummary", "etsession", "mt", "__S__"):
        assert f"{forbidden}." not in client.replace("__SCHEMA__.", "")
    assert "summary" not in client.lower()


def test_staff_get_the_session_dashboard_and_clients_do_not():
    boards = hosted.dashboards()

    assert "emori-session-staff" in [b["uid"] for b in boards["staff"]]
    assert "emori-session-staff" not in [b["uid"] for b in boards["client"]]
