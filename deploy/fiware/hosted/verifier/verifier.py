"""Robot admission for the hosted FIWARE ingest (Caddy ``forward_auth``).

A robot proves itself with what it already has: its Pokamind token. Each request
carries ``Authorization: Bearer <JWT>``, EdDSA-signed by the robot's token under
``aud`` = ``emori-fiware-ingest`` with ``kid`` = ``sub`` = the robot id and a life of
at most 300 s (the robot mints 120 s). This checks the signature against the PUBLIC
key Pokamind holds for that robot -- ``robots.json``, written by
``scripts/fiware_hosted.py sync`` from Pokamind's fleet records -- and requires the
record to be ``active``, so revoking a robot in Pokamind ends its FIWARE access at
the next sync.

It answers 2xx with ``X-Emori-Tenant``: the tenant of the robot's Pokamind company
(``org``). Caddy copies that over the request's own ``NGSILD-Tenant``, so where a
robot's data lands is decided by Pokamind, never by the robot.

Only the calls the robot's writer makes are admitted (``fiware.FiwareClient`` and
``FiwareUsageClient``): create an entity, append attributes, list subscriptions.
Anything else -- reading entities, deleting, registering subscriptions -- is 403.
Never logs a token or an assertion: robot id, method, path and the decision only.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

AUDIENCE = "emori-fiware-ingest"
MAX_LIFE_S = 300
LEEWAY_S = 60
ROBOT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")

# (method, path) the writer uses. The entity id in /attrs is a URN.
_ALLOWED = (
    ("POST", re.compile(r"^/ngsi-ld/v1/entities/?$")),
    ("POST", re.compile(r"^/ngsi-ld/v1/entities/urn:ngsi-ld:(Session|ConciergeUsage):[^/?#]{1,200}/attrs/?$")),
    ("GET", re.compile(r"^/ngsi-ld/v1/subscriptions/?$")),
)

log = logging.getLogger("emori.fiware.verifier")


def tenant_for(org: str) -> str:
    """A Pokamind company id as an NGSI-LD tenant: lowercase letters and digits only,
    so QuantumLeap's schema ``mt<tenant>`` needs no quoting. Must match
    ``scripts/fiware_hosted.py``."""

    return re.sub(r"[^a-z0-9]", "", (org or "").lower())[:40]


def _b64u(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Robots:
    """robots.json, re-read when it changes on disk."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._mtime = -1.0
        self._robots: dict[str, dict] = {}
        self._lock = threading.Lock()

    def get(self, robot_id: str) -> Optional[dict]:
        with self._lock:
            try:
                mtime = os.path.getmtime(self.path)
            except OSError:
                return None
            if mtime != self._mtime:
                try:
                    with open(self.path, encoding="utf-8") as handle:
                        data = json.load(handle)
                    self._robots = {r["robot_id"]: r for r in data.get("robots", [])
                                    if isinstance(r, dict) and r.get("robot_id")}
                    self._mtime = mtime
                    log.info("robots.json loaded: %d robot(s)", len(self._robots))
                except (OSError, ValueError, KeyError, TypeError):
                    log.warning("robots.json unreadable; keeping the previous list")
            return self._robots.get(robot_id)


def decide(robots: Robots, method: str, uri: str, authorization: str,
           now: Optional[float] = None) -> tuple[int, Optional[str], str]:
    """(status, tenant, reason) for one forwarded request."""

    path = (uri or "").split("?", 1)[0]
    if not any(method == m and rx.match(path) for m, rx in _ALLOWED):
        return 403, None, "call_not_allowed"
    if not authorization.startswith("Bearer "):
        return 401, None, "no_assertion"
    assertion = authorization[7:].strip()
    try:
        header = jwt.get_unverified_header(assertion)
    except jwt.PyJWTError:
        return 401, None, "malformed"
    robot_id = header.get("kid")
    if header.get("alg") != "EdDSA" or not isinstance(robot_id, str) \
            or not ROBOT_ID_RE.match(robot_id):
        return 401, None, "malformed"
    record = robots.get(robot_id)
    if record is None:
        return 401, None, "unknown_robot"
    if record.get("status") != "active":
        return 401, None, "robot_not_active"
    tenant = tenant_for(record.get("org", ""))
    if not tenant:
        return 401, None, "robot_has_no_company"
    try:
        key = Ed25519PublicKey.from_public_bytes(_b64u(record["public_key"]))
        claims = jwt.decode(assertion, key, algorithms=["EdDSA"], audience=AUDIENCE,
                            leeway=LEEWAY_S,
                            options={"require": ["exp", "iat", "sub", "aud"]})
    except (jwt.PyJWTError, KeyError, ValueError, TypeError):
        return 401, None, "bad_signature_or_expired"
    if claims.get("sub") != robot_id:
        return 401, None, "subject_mismatch"
    if int(claims["exp"]) - int(claims["iat"]) > MAX_LIFE_S:
        return 401, None, "assertion_too_long"
    if int(claims["iat"]) > (now or time.time()) + LEEWAY_S:
        return 401, None, "assertion_from_the_future"
    return 200, tenant, robot_id


class Handler(BaseHTTPRequestHandler):
    robots: Robots

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        if self.path.startswith("/healthz"):
            self._answer(200)
            return
        method = self.headers.get("X-Forwarded-Method", "")
        uri = self.headers.get("X-Forwarded-Uri", "")
        status, tenant, reason = decide(self.robots, method, uri,
                                        self.headers.get("Authorization", ""))
        path = uri.split("?", 1)[0][:120]
        if status == 200:
            log.debug("admit %s %s %s", reason, method, path)
        else:
            log.info("refuse %s %s (%s)", method, path, reason)
        self._answer(status, tenant)

    def _answer(self, status: int, tenant: Optional[str] = None) -> None:
        self.send_response(status)
        if tenant:
            self.send_header("X-Emori-Tenant", tenant)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args) -> None:  # silence the default access log
        pass


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    Handler.robots = Robots(os.environ.get("ROBOTS_FILE", "/state/robots.json"))
    server = ThreadingHTTPServer(("0.0.0.0", 9000), Handler)
    log.info("verifier listening on :9000")
    server.serve_forever()


if __name__ == "__main__":
    main()
