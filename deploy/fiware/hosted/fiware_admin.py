#!/usr/bin/env python3
"""Host-side admin for the hosted EMORI FIWARE (runs ON the server, stdlib only).

Driven by ``scripts/fiware_hosted.py sync`` on an operator's machine, which reads the
robot fleet from Pokamind and pipes one JSON document to ``fiware_admin.py sync`` over
SSH. Everything here is idempotent: a second sync with the same fleet changes nothing.

For every Pokamind COMPANY (a robot record's ``org``) that has a robot:

* an NGSI-LD tenant ``<tenant>`` (the company id, letters and digits only) with the two
  QuantumLeap subscriptions registered in advance -- a robot never registers one here
  (the gateway refuses it), it finds these;
* its QuantumLeap tables created up front, every column included (a seed entity, then
  deleted), so a new company's dashboards show zeros, not errors, before its first
  session;
* ``mt<tenant>.emori_robots``: its robots by Pokamind id and display name;
* ``cv_<tenant>``: figures-only views over those tables (no session summary text);
* a read-only Postgres role that can read those views and nothing else -- a Grafana
  viewer can send any SQL its datasource allows, so the role, not the dashboard, is
  what keeps summaries and other companies out of reach;
* a Grafana organization with that role as its datasource, the "All robots" and
  "Robot" dashboards (figures only: no session summaries), and ONE viewer login for
  the client. A login's password is generated on first creation and printed once in
  the JSON answer; it is never stored here in plain text.

Pokamind staff use Grafana's organization 1, "Pokamind staff" (the admin login): the same two
dashboards for any company, plus the per-session dashboard.

``state/robots.json`` -- robot id, company, status, PUBLIC key -- is what the
verifier admits robots by.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE = HERE / "state"
ORION = "http://127.0.0.1:1026"
GRAFANA = "http://127.0.0.1:3000"
DS_UID = "emori-ts"
DS_TYPE = "grafana-postgresql-datasource"
SEED_ROBOT = "zz-seed"
STAFF_ORG = "Pokamind staff"


def tenant_for(org: str) -> str:
    """Must match verifier.tenant_for and scripts/fiware_hosted.py."""

    return re.sub(r"[^a-z0-9]", "", (org or "").lower())[:40]


def env() -> dict:
    values = {}
    path = HERE / ".env"
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


# --- Postgres (through the container; no client on the host) -------------------------

def psql(sql: str, *, tuples: bool = True) -> str:
    args = ["docker", "exec", "-i", "emori-timescale", "psql", "-U", "postgres", "-d",
            "quantumleap", "-v", "ON_ERROR_STOP=1", "-q"]
    if tuples:
        args += ["-tA"]
    out = subprocess.run(args, input=sql, capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise RuntimeError(f"psql failed: {out.stderr.strip()[:300]}")
    return out.stdout.strip()


def ident(name: str) -> str:
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", name):
        raise ValueError(f"unsafe identifier {name!r}")
    return name


def lit(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def table_exists(schema: str, table: str) -> bool:
    return psql(f"SELECT to_regclass({lit(schema + '.' + table)}) IS NOT NULL") == "t"


# --- HTTP ---------------------------------------------------------------------------

def http(method: str, url: str, body=None, headers=None, auth=None, ok=(200, 201, 204)):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    if auth:
        token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
        request.add_header("Authorization", f"Basic {token}")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            text = response.read().decode() or "null"
            return response.status, json.loads(text) if text.strip()[:1] in "[{" else text
    except urllib.error.HTTPError as error:
        text = error.read().decode()
        if error.code in ok:
            return error.code, text
        return error.code, text


def orion(method: str, path: str, tenant: str, body=None):
    headers = {"NGSILD-Tenant": tenant}
    if body is not None:
        headers["Content-Type"] = "application/ld+json"
    request = urllib.request.Request(f"{ORION}{path}", method=method,
                                     data=None if body is None else json.dumps(body).encode())
    for key, value in headers.items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            text = response.read().decode()
            return response.status, json.loads(text) if text else None
    except urllib.error.HTTPError as error:
        return error.code, None


class Grafana:
    def __init__(self, password: str) -> None:
        self.auth = ("admin", password)

    def call(self, method, path, body=None, org=None):
        headers = {"X-Grafana-Org-Id": str(org)} if org else {}
        return http(method, f"{GRAFANA}{path}", body, headers, self.auth)

    def wait(self) -> None:
        for _ in range(60):
            try:
                status, _ = http("GET", f"{GRAFANA}/api/health")
                if status == 200:
                    return
            except OSError:
                pass
            time.sleep(2)
        raise RuntimeError("Grafana is not answering on 127.0.0.1:3000")


# --- per company ---------------------------------------------------------------------

def ensure_subscriptions(tenant: str, subscriptions: list[dict]) -> None:
    status, existing = orion("GET", "/ngsi-ld/v1/subscriptions/", tenant)
    existing = existing if status == 200 and isinstance(existing, list) else []
    have = {(s.get("description"), s.get("notification", {}).get("endpoint", {}).get("uri"))
            for s in existing}
    for template in subscriptions:
        body = json.loads(json.dumps(template).replace("__TENANT__", tenant))
        key = (body["description"], body["notification"]["endpoint"]["uri"])
        if key in have:
            continue
        status, _ = orion("POST", "/ngsi-ld/v1/subscriptions/", tenant, body)
        if status not in (201, 204):
            raise RuntimeError(f"subscription for {tenant}: HTTP {status}")


# The QuantumLeap columns the views read. QuantumLeap adds a column the first time it
# sees the attribute, so a company whose robots never finished a session would lack the
# summary columns: the seed carries every attribute, and is sent whenever one is missing.
SESSION_COLUMNS = ("robot", "topic", "sessiontype", "learner", "engagementlevel",
                   "engagementscore", "attention", "engagementtrend", "dominantstyle",
                   "avgengagement", "recoveryattempts", "recoverysuccesses", "sessionsummary")
USAGE_COLUMNS = ("robot", "periodstart", "translations", "translationseconds",
                 "policyquestions", "policyanswered")


def missing_columns(schema: str, table: str, wanted: tuple[str, ...]) -> set[str]:
    if not table_exists(schema, table):
        return set(wanted)
    have = psql("SELECT column_name FROM information_schema.columns WHERE"
                f" table_schema = {lit(schema)} AND table_name = {lit(table)}").split()
    return set(wanted) - set(have)


def ensure_tables(tenant: str, seeds: dict) -> None:
    """Create QuantumLeap's tables, with every column the views read, through the real
    path (a seed entity), then remove the seed: so a new company's dashboards show
    zeros, never a missing table or column."""

    schema = "mt" + tenant
    for table, entity, columns in (("etsession", seeds["session"], SESSION_COLUMNS),
                                   ("etconciergeusage", seeds["usage"], USAGE_COLUMNS)):
        if not missing_columns(schema, table, columns):
            continue
        orion("DELETE", f"/ngsi-ld/v1/entities/{entity['id']}", tenant)
        orion("POST", "/ngsi-ld/v1/entities/", tenant, entity)
        for _ in range(30):
            if not missing_columns(schema, table, columns):
                break
            time.sleep(1)
        orion("DELETE", f"/ngsi-ld/v1/entities/{entity['id']}", tenant)
        missing = missing_columns(schema, table, columns)
        if missing:
            raise RuntimeError(f"QuantumLeap did not create {schema}.{table}"
                               f" columns {sorted(missing)}")
        psql(f"DELETE FROM {schema}.{table} WHERE entity_id = {lit(entity['id'])};")


def view_schema(tenant: str) -> str:
    """What a company's Grafana reads: views over its QuantumLeap tables."""

    return ident("cv_" + tenant)


def ensure_schema_objects(tenant: str, robots: list[dict]) -> str:
    """The robot list, the company's figures-only views and its read-only role, which
    can read those views and nothing else -- not the QuantumLeap tables (they hold the
    spoken session summary), not another company. Returns the role name."""

    schema = ident("mt" + tenant)
    views = view_schema(tenant)
    role = ident("ro_" + tenant)
    rows = ",".join(f"({lit(r['robot_id'])},{lit(r.get('display_name') or r['robot_id'])},"
                    f"{lit(r.get('status') or '')})" for r in robots) or None
    sql = ["BEGIN;",
           f"CREATE TABLE IF NOT EXISTS {schema}.emori_robots (robot text PRIMARY KEY,"
           " display_name text NOT NULL, status text NOT NULL);",
           f"DELETE FROM {schema}.emori_robots;"]
    if rows:
        sql.append(f"INSERT INTO {schema}.emori_robots VALUES {rows};")
    sql += [
        f"CREATE SCHEMA IF NOT EXISTS {views};",
        f"DROP VIEW IF EXISTS {views}.session_rows, {views}.usage_hours, {views}.robots;",
        # One row per analysis cycle; no summary text, no stored original entity.
        f"CREATE VIEW {views}.session_rows AS SELECT time_index, entity_id AS session,"
        " robot, topic, sessiontype AS session_type, learner,"
        " engagementlevel AS engagement_level, engagementscore AS engagement, attention,"
        " engagementtrend AS engagement_trend, dominantstyle AS dominant_style,"
        " avgengagement AS avg_engagement, recoveryattempts AS recovery_attempts,"
        " recoverysuccesses AS recovery_successes"
        f" FROM {schema}.etsession WHERE coalesce(robot, '') <> {lit(SEED_ROBOT)};",
        # One row per robot-hour: the newest, should an hour have been sent twice.
        f"CREATE VIEW {views}.usage_hours AS SELECT DISTINCT ON (entity_id) robot,"
        " periodstart::timestamptz AS period_start,"
        " coalesce(translations, 0) AS translations,"
        " coalesce(translationseconds, 0) AS translation_seconds,"
        " coalesce(policyquestions, 0) AS policy_questions,"
        " coalesce(policyanswered, 0) AS policy_answered"
        f" FROM {schema}.etconciergeusage WHERE coalesce(robot, '') <> {lit(SEED_ROBOT)}"
        " ORDER BY entity_id, time_index DESC;",
        f"CREATE VIEW {views}.robots AS SELECT robot, display_name, status"
        f" FROM {schema}.emori_robots;",
        f"DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = {lit(role)}) THEN"
        f" CREATE ROLE {role} LOGIN CONNECTION LIMIT 5; END IF; END $$;",
        f"REVOKE ALL ON SCHEMA {schema} FROM {role};",
        f"REVOKE ALL ON ALL TABLES IN SCHEMA {schema} FROM {role};",
        f"GRANT CONNECT ON DATABASE quantumleap TO {role};",
        f"GRANT USAGE ON SCHEMA {views} TO {role};",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA {views} TO {role};",
        f"ALTER ROLE {role} SET statement_timeout = '15s';",
        "COMMIT;",
    ]
    psql("\n".join(sql))
    return role


def find_org(grafana: Grafana, name: str):
    status, body = grafana.call("GET", f"/api/orgs/name/{urllib.request.quote(name)}")
    return body.get("id") if status == 200 and isinstance(body, dict) else None


def ensure_datasource(grafana: Grafana, org: int, *, user: str, password: str | None) -> None:
    status, existing = grafana.call("GET", f"/api/datasources/uid/{DS_UID}", org=org)
    body = {"uid": DS_UID, "name": "EMORI", "type": DS_TYPE, "access": "proxy",
            "url": "timescale:5432", "user": user, "isDefault": True,
            "jsonData": {"database": "quantumleap", "sslmode": "disable",
                         "postgresVersion": 1400, "timescaledb": True}}
    if status == 200 and isinstance(existing, dict):
        if password is None:
            return
        body["secureJsonData"] = {"password": password}
        grafana.call("PUT", f"/api/datasources/uid/{DS_UID}", body, org=org)
        return
    if password is None:
        raise RuntimeError("datasource missing and no password to create it with")
    body["secureJsonData"] = {"password": password}
    status, answer = grafana.call("POST", "/api/datasources", body, org=org)
    if status not in (200, 201):
        raise RuntimeError(f"datasource in org {org}: HTTP {status} {str(answer)[:200]}")


def put_dashboard(grafana: Grafana, org: int, dashboard: dict) -> None:
    status, answer = grafana.call("POST", "/api/dashboards/db",
                                  {"dashboard": dashboard, "overwrite": True}, org=org)
    if status not in (200, 201):
        raise RuntimeError(f"dashboard {dashboard.get('uid')}: HTTP {status} {str(answer)[:200]}")


def ensure_company(grafana: Grafana, org_id: str, info: dict, payload: dict) -> dict:
    tenant = info["tenant"]
    robots = [r for r in payload["robots"] if r.get("org") == org_id]
    ensure_subscriptions(tenant, payload["subscriptions"])
    ensure_tables(tenant, payload["seeds"])
    role = ensure_schema_objects(tenant, robots)

    name = info.get("name") or org_id
    org_name = f"EMORI · {name}"
    created_login = None
    org = find_org(grafana, org_name)
    if org is None:
        status, body = grafana.call("POST", "/api/orgs", {"name": org_name})
        if status not in (200, 201):
            raise RuntimeError(f"org {org_name}: HTTP {status} {str(body)[:200]}")
        org = body["orgId"]
    status, _ = grafana.call("GET", f"/api/datasources/uid/{DS_UID}", org=org)
    password = None
    if status != 200:
        password = secrets.token_urlsafe(24)
        psql(f"ALTER ROLE {role} PASSWORD {lit(password)};")
    ensure_datasource(grafana, org, user=role, password=password)

    for dashboard in payload["dashboards"]["client"]:
        put_dashboard(grafana, org, json.loads(
            json.dumps(dashboard).replace("__SCHEMA__", view_schema(tenant))))
    grafana.call("PUT", "/api/org/preferences",
                 {"homeDashboardUID": "emori-all-robots"}, org=org)

    login = f"client-{tenant}"
    status, user = grafana.call("GET", f"/api/users/lookup?loginOrEmail={login}")
    if status != 200:
        client_password = secrets.token_urlsafe(18)
        status, body = grafana.call("POST", "/api/admin/users",
                                    {"name": name, "login": login, "email": f"{login}@emori.local",
                                     "password": client_password, "OrgId": org})
        if status not in (200, 201):
            raise RuntimeError(f"login {login}: HTTP {status} {str(body)[:200]}")
        user_id = body["id"]
        created_login = {"login": login, "password": client_password}
    else:
        user_id = user["id"]
    place_client(grafana, user_id, login, org)
    return {"org": org_id, "tenant": tenant, "grafana_org": org_name,
            "robots": len(robots), "login": login, "new_login": created_login}


def place_client(grafana: Grafana, user_id: int, login: str, org: int) -> None:
    """A client login belongs to its company's organization ONLY, as a Viewer, and lands
    there. Grafana (with auto-assignment off) gives a new user a personal organization
    of its own, where it is the only Admin and cannot be removed: that organization is
    deleted instead. Any other organization only loses the membership."""

    grafana.call("POST", f"/api/orgs/{org}/users", {"loginOrEmail": login, "role": "Viewer"})
    grafana.call("PATCH", f"/api/orgs/{org}/users/{user_id}", {"role": "Viewer"})
    status, _ = grafana.call("POST", f"/api/users/{user_id}/using/{org}")
    if status != 200:
        raise RuntimeError(f"login {login}: cannot make org {org} its own (HTTP {status})")
    status, orgs = grafana.call("GET", f"/api/users/{user_id}/orgs")
    for other in orgs if status == 200 and isinstance(orgs, list) else []:
        other_id = other.get("orgId")
        if other_id == org:
            continue
        status, members = grafana.call("GET", f"/api/orgs/{other_id}/users")
        alone = status == 200 and isinstance(members, list) and \
            all(m.get("userId") == user_id for m in members)
        if alone and other_id != 1:
            grafana.call("DELETE", f"/api/orgs/{other_id}")
        else:
            grafana.call("DELETE", f"/api/orgs/{other_id}/users/{user_id}")
    status, orgs = grafana.call("GET", f"/api/users/{user_id}/orgs")
    placed = [(o.get("orgId"), o.get("role")) for o in orgs] if status == 200 else None
    if placed != [(org, "Viewer")]:
        raise RuntimeError(f"login {login}: memberships are {placed}, not only org {org}")


def ensure_database() -> None:
    """Once per sync: PostgreSQL 14 lets every role create tables in ``public``; no
    client role may write anything anywhere."""

    psql("REVOKE CREATE ON SCHEMA public FROM PUBLIC;")


def ensure_staff(grafana: Grafana, payload: dict, pg_password: str) -> None:
    # Organization 1 holds the staff dashboards and is where the admin lands. With
    # auto-assignment off, Grafana names it after the admin and adds an empty
    # "Main Org.": the first is renamed, any organization with no member that is not a
    # company's is removed.
    grafana.call("PUT", "/api/orgs/1", {"name": STAFF_ORG})
    status, me = grafana.call("GET", "/api/user")
    if status == 200 and isinstance(me, dict):
        grafana.call("POST", f"/api/users/{me['id']}/using/1")
    status, orgs = grafana.call("GET", "/api/orgs")
    for other in orgs if status == 200 and isinstance(orgs, list) else []:
        if other.get("id") == 1 or str(other.get("name", "")).startswith("EMORI · "):
            continue
        status, members = grafana.call("GET", f"/api/orgs/{other['id']}/users")
        if status == 200 and members == []:
            grafana.call("DELETE", f"/api/orgs/{other['id']}")
    ensure_datasource(grafana, 1, user="postgres", password=pg_password)
    for dashboard in payload["dashboards"]["staff"]:
        put_dashboard(grafana, 1, dashboard)
    grafana.call("PUT", "/api/org/preferences", {"homeDashboardUID": "emori-all-robots"}, org=1)


def write_robots(robots: list[dict]) -> None:
    STATE.mkdir(exist_ok=True)
    public = [{k: r.get(k) for k in ("robot_id", "org", "status", "public_key", "display_name")}
              for r in robots]
    fd, tmp = tempfile.mkstemp(dir=STATE, prefix=".robots-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"robots": public, "written_at": int(time.time())}, handle, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, STATE / "robots.json")


def cmd_sync() -> int:
    payload = json.load(sys.stdin)
    values = env()
    grafana = Grafana(values["GRAFANA_ADMIN_PASSWORD"])
    grafana.wait()
    ensure_database()
    write_robots(payload["robots"])
    results = [ensure_company(grafana, org, info, payload)
               for org, info in sorted(payload["companies"].items())]
    ensure_staff(grafana, payload, values["POSTGRES_PASSWORD"])
    json.dump({"companies": results, "robots": len(payload["robots"])}, sys.stdout, indent=1)
    return 0


def main(argv: list[str]) -> int:
    if argv[1:2] == ["sync"]:
        return cmd_sync()
    print("usage: fiware_admin.py sync < payload.json", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
