#!/usr/bin/env python3
"""Operate the hosted EMORI FIWARE (deploy/fiware/hosted/) from an operator's machine.

The hosted server learns its robots and companies from Pokamind, never by hand:

    python scripts/fiware_hosted.py sync              # fleet -> server: companies, logins
    python scripts/fiware_hosted.py configure-robot --robot-host reachy-mini.local
    python scripts/fiware_hosted.py status

``sync`` reads every robot record with Pokamind's own tool
(``backend/scripts/emori_robot_tokens.py list`` and ``show``: ids, company, status and
PUBLIC keys -- that tool needs Google application-default credentials for the
Pokamind project), and pipes one JSON document over SSH to
``fiware_admin.py sync`` on the server. There, each Pokamind company (a robot's
``org``) gets its NGSI-LD tenant, its tables, its figures-only views, a Grafana
organization with the "All robots" and "Robot" dashboards, and ONE viewer login. A new
login's password is shown once by the server and saved here, in a file only this
user can read (``~/.emori/fiware/<tenant>.login.json``); nothing prints it.

A robot needs nothing new but one setting: ``ORION_URL=https://<server>``. Its
Pokamind token is its credential (it signs a short-lived assertion per request) and
its Pokamind company decides where its rows go; ``configure-robot`` writes that one
line into the robot's ``/opt/emori/.env``.

Settings (flags win over the environment):

    EMORI_FIWARE_HOST      the server's DNS name, e.g. analytics.example.org
    EMORI_FIWARE_SSH       user@address for SSH (default ubuntu@<host>)
    EMORI_FIWARE_SSH_KEY   private key for the server (default ~/.ssh/emori_fiware_ed25519)
    POKAMIND_BACKEND       the Pokamind backend checkout (holds scripts/emori_robot_tokens.py)
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import getpass
import json
import os
import re
import shlex
import subprocess
import sys
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from emori_adapter import fiware_schema as schema  # noqa: E402

REMOTE_DIR = "/opt/emori-fiware"
QL_NOTIFY_URL = "http://quantumleap:8668/v2/notify"  # Orion -> QuantumLeap, compose network
SEED_ROBOT = "zz-seed"
DS = {"type": "grafana-postgresql-datasource", "uid": "emori-ts"}
SESSION_DASHBOARD = REPO / "deploy" / "fiware" / "grafana" / "provisioning" / "dashboards" \
    / "emori-session.json"
LOGIN_DIR = Path.home() / ".emori" / "fiware"


def tenant_for(org: str) -> str:
    """Must match fiware_admin.tenant_for and verifier.tenant_for."""

    return re.sub(r"[^a-z0-9]", "", (org or "").lower())[:40]


def say(text: str = "") -> None:
    print(text, flush=True)


# --- the fleet, from Pokamind ----------------------------------------------------------

def pokamind_tool(backend: Path) -> list[str]:
    script = backend / "scripts" / "emori_robot_tokens.py"
    if not script.is_file():
        raise SystemExit(f"no {script}: set POKAMIND_BACKEND or --pokamind-backend")
    for python in (backend / ".venv" / "Scripts" / "python.exe", backend / ".venv" / "bin" / "python"):
        if python.is_file():
            return [str(python), str(script)]
    return [sys.executable, str(script)]


def read_fleet(backend: Path) -> list[dict]:
    tool = pokamind_tool(backend)
    listed = subprocess.run(tool + ["list"], capture_output=True, text=True, cwd=backend,
                            encoding="utf-8", errors="replace")
    if listed.returncode != 0:
        raise SystemExit("Pokamind robot list failed:\n" + listed.stderr.strip()[-800:])
    robots = []
    for line in listed.stdout.splitlines():
        robot_id = line.split("\t", 1)[0].strip()
        if not robot_id:
            continue
        shown = subprocess.run(tool + ["show", robot_id], capture_output=True, text=True,
                               cwd=backend, encoding="utf-8", errors="replace")
        if shown.returncode != 0:
            say(f"  !! {robot_id}: show failed, skipped")
            continue
        record = json.loads(shown.stdout)
        if not record.get("org") or not record.get("public_key"):
            say(f"  !! {robot_id}: no company or no key in its record, skipped")
            continue
        robots.append({"robot_id": robot_id, "org": record["org"],
                       "status": record.get("status") or "",
                       "public_key": record["public_key"],
                       "display_name": record.get("display_name") or robot_id})
    return robots


# --- what the server registers per company ----------------------------------------------

def seeds() -> dict:
    now = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    session = schema.session_entity(SEED_ROBOT, SEED_ROBOT, topic="seed", robot=SEED_ROBOT)
    for attr, typ in schema.SUMMARY_ATTRS.items():
        value = {str: "seed", float: schema.FLOAT_SEED, int: 0}[typ]
        session[attr] = {"type": "Property", "value": value, "observedAt": now}
    usage = schema.usage_entity(SEED_ROBOT, dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc), {})
    return {"session": session, "usage": usage}


def subscriptions() -> list[dict]:
    return [schema.subscription_body(QL_NOTIFY_URL, "__TENANT__"),
            schema.usage_subscription_body(QL_NOTIFY_URL, "__TENANT__")]


# --- dashboards ---------------------------------------------------------------------------
# Written once with __S__ for the views schema: a client's dashboards get its own
# cv_<tenant>, the staff copies a ${company} picker over every company.

def _target(sql: str, fmt: str = "table", ref: str = "A") -> dict:
    return {"refId": ref, "datasource": DS, "editorMode": "code", "format": fmt,
            "rawQuery": True, "rawSql": " ".join(sql.split())}


def _stat(pid, title, sql, unit, x, y, *, w=3, h=4, decimals=None, desc=""):
    defaults = {"unit": unit, "color": {"mode": "fixed", "fixedColor": "#5b6ee1"},
                "noValue": "0"}
    if decimals is not None:
        defaults["decimals"] = decimals
    return {"id": pid, "type": "stat", "title": title, "description": desc,
            "datasource": DS, "gridPos": {"x": x, "y": y, "w": w, "h": h},
            "targets": [_target(sql)],
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "",
                                          "values": False},
                        "colorMode": "none", "graphMode": "none", "textMode": "value",
                        "justifyMode": "center"}}


def _bars(pid, title, sql, x, y, *, w=12, h=8, unit="short", stack=True, line=False):
    custom = {"drawStyle": "line" if line else "bars", "fillOpacity": 10 if line else 80,
              "lineWidth": 2 if line else 1, "pointSize": 5, "showPoints": "auto",
              "barAlignment": 0, "stacking": {"mode": "normal" if stack else "none"},
              "spanNulls": True}
    return {"id": pid, "type": "timeseries", "title": title, "datasource": DS,
            "gridPos": {"x": x, "y": y, "w": w, "h": h},
            "targets": [_target(sql, "time_series")],
            "fieldConfig": {"defaults": {"unit": unit, "custom": custom, "min": 0,
                                         "color": {"mode": "palette-classic"}},
                            "overrides": []},
            "options": {"legend": {"displayMode": "list", "placement": "bottom",
                                   "showLegend": True},
                        "tooltip": {"mode": "multi", "sort": "desc"}}}


def _table(pid, title, sql, x, y, *, w=24, h=9, overrides=None):
    return {"id": pid, "type": "table", "title": title, "datasource": DS,
            "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": [_target(sql)],
            "fieldConfig": {"defaults": {"custom": {"align": "auto"}},
                            "overrides": overrides or []},
            "options": {"showHeader": True, "cellHeight": "sm"}}


def _unit(name, unit, decimals=None):
    props = [{"id": "unit", "value": unit}]
    if decimals is not None:
        props.append({"id": "decimals", "value": decimals})
    return {"matcher": {"id": "byName", "options": name}, "properties": props}


# Per session, inside the dashboard's time range: the building block of most figures.
def _sessions(where: str = "") -> str:
    return (f"SELECT session, min(robot) AS robot, min(topic) AS topic,"
            f" min(learner) AS learner, min(time_index) AS started,"
            f" max(time_index) AS ended,"
            f" coalesce(max(avg_engagement), avg(engagement)) AS engagement,"
            f" max(recovery_attempts) AS ra, max(recovery_successes) AS rs"
            f" FROM __S__.session_rows WHERE $__timeFilter(time_index) {where}"
            f" GROUP BY session")


def _figures(robot_filter: str, x0: int = 0, y: int = 0, first_id: int = 1) -> list[dict]:
    s = _sessions(robot_filter)
    usage_where = f"WHERE $__timeFilter(period_start) {robot_filter}"
    specs = [
        ("Sessions", f"SELECT count(*) FROM ({s}) s", "short", 0,
         "Training sessions that ran in the chosen period."),
        ("Training hours", f"SELECT coalesce(sum(extract(epoch FROM ended - started)), 0)"
         f" / 3600.0 FROM ({s}) s", "short", 1, "Time spent in training sessions."),
        ("Learners", f"SELECT count(DISTINCT learner) FROM ({s}) s", "short", 0,
         "Different learners (counted by pseudonymous code, never by name)."),
        ("Avg engagement", f"SELECT avg(engagement) FROM ({s}) s", "percentunit", 0,
         "Average engagement across sessions."),
        ("Recovery rate", f"SELECT sum(rs)::float / nullif(sum(ra), 0) FROM ({s}) s",
         "percentunit", 0, "How often the robot won back a learner whose engagement dropped."),
        ("Translations", f"SELECT coalesce(sum(translations), 0) FROM __S__.usage_hours"
         f" {usage_where}", "short", 0, "Live translation conversations."),
        ("Translation hours", f"SELECT coalesce(sum(translation_seconds), 0) / 3600.0"
         f" FROM __S__.usage_hours {usage_where}", "short", 1, "Time spent translating."),
        ("Staff questions", f"SELECT coalesce(sum(policy_questions), 0) FROM"
         f" __S__.usage_hours {usage_where}", "short", 0,
         "Questions staff asked about their workplace policies."),
    ]
    panels = []
    for i, (title, sql, unit, decimals, desc) in enumerate(specs):
        panels.append(_stat(first_id + i, title, sql, unit, x0 + 3 * i, y,
                            decimals=decimals, desc=desc))
    return panels


def all_robots_dashboard() -> dict:
    s = _sessions()
    per_robot = (
        f"WITH s AS ({s}),"
        " per AS (SELECT robot, count(*) AS sessions,"
        " sum(extract(epoch FROM ended - started)) / 3600.0 AS hours,"
        " count(DISTINCT learner) AS learners, avg(engagement) AS engagement,"
        " sum(rs)::float / nullif(sum(ra), 0) AS recovery, max(ended) AS last_session"
        " FROM s GROUP BY robot),"
        " u AS (SELECT robot, sum(translations) AS translations,"
        " sum(translation_seconds) / 3600.0 AS translation_hours,"
        " sum(policy_questions) AS questions, sum(policy_answered) AS answered"
        " FROM __S__.usage_hours WHERE $__timeFilter(period_start) GROUP BY robot)"
        " SELECT r.robot AS robot_id, r.display_name AS \"Robot\","
        " coalesce(per.sessions, 0) AS \"Sessions\","
        " coalesce(per.hours, 0) AS \"Training hours\","
        " coalesce(per.learners, 0) AS \"Learners\","
        " per.engagement AS \"Avg engagement\", per.recovery AS \"Recovery rate\","
        " coalesce(u.translations, 0) AS \"Translations\","
        " coalesce(u.translation_hours, 0) AS \"Translation hours\","
        " coalesce(u.questions, 0) AS \"Staff questions\","
        " coalesce(u.answered, 0) AS \"Answered\","
        " per.last_session AS \"Last session\""
        " FROM __S__.robots r LEFT JOIN per ON per.robot = r.robot"
        " LEFT JOIN u ON u.robot = r.robot ORDER BY 2")
    link = {"title": "Open this robot", "url":
            "/d/emori-robot/robot?var-robot=${__data.fields.robot_id}&${__url_time_range}"
            "__COMPANY_URL__"}
    overrides = [
        {"matcher": {"id": "byName", "options": "robot_id"},
         "properties": [{"id": "custom.hidden", "value": True}]},
        {"matcher": {"id": "byName", "options": "Robot"},
         "properties": [{"id": "links", "value": [link]}]},
        _unit("Training hours", "short", 1), _unit("Translation hours", "short", 1),
        _unit("Avg engagement", "percentunit", 0), _unit("Recovery rate", "percentunit", 0),
        _unit("Last session", "dateTimeFromNow"),
    ]
    sessions_per_day = (
        f"SELECT date_trunc('day', s.started) AS time,"
        f" coalesce(r.display_name, s.robot, 'unknown robot') AS metric, count(*) AS value"
        f" FROM ({s}) s LEFT JOIN __S__.robots r ON r.robot = s.robot"
        f" GROUP BY 1, 2 ORDER BY 1")
    concierge_per_day = (
        "SELECT date_trunc('day', period_start) AS time,"
        " sum(translations) AS \"Translations\", sum(policy_questions) AS \"Staff questions\""
        " FROM __S__.usage_hours WHERE $__timeFilter(period_start) GROUP BY 1 ORDER BY 1")
    panels = _figures("")
    panels += [
        _table(20, "Robots", per_robot, 0, 4, overrides=overrides),
        _bars(21, "Sessions per day, by robot", sessions_per_day, 0, 13),
        _bars(22, "Translations and staff questions per day", concierge_per_day, 12, 13,
              stack=False),
    ]
    return _dashboard("emori-all-robots", "All robots", panels,
                      "Every robot of this company. Click a robot for its own view.")


def robot_dashboard() -> dict:
    where = "AND robot = ${robot:sqlstring}"
    s = _sessions(where)
    per_day = (f"SELECT date_trunc('day', started) AS time, count(*) AS \"Sessions\""
               f" FROM ({s}) s GROUP BY 1 ORDER BY 1")
    minutes_per_day = (f"SELECT date_trunc('day', started) AS time,"
                       f" sum(extract(epoch FROM ended - started)) / 60.0 AS \"Minutes\""
                       f" FROM ({s}) s GROUP BY 1 ORDER BY 1")
    engagement = (f"SELECT date_trunc('day', started) AS time,"
                  f" avg(engagement) AS \"Avg engagement\" FROM ({s}) s GROUP BY 1 ORDER BY 1")
    concierge = ("SELECT date_trunc('day', period_start) AS time,"
                 " sum(translations) AS \"Translations\","
                 " sum(policy_questions) AS \"Staff questions\","
                 " sum(policy_answered) AS \"Answered\""
                 f" FROM __S__.usage_hours WHERE $__timeFilter(period_start) {where}"
                 " GROUP BY 1 ORDER BY 1")
    modules = (f"SELECT coalesce(topic, 'unknown') AS \"Module\", count(*) AS \"Sessions\","
               f" sum(extract(epoch FROM ended - started)) / 3600.0 AS \"Hours\","
               f" avg(engagement) AS \"Avg engagement\""
               f" FROM ({s}) s GROUP BY 1 ORDER BY 2 DESC")
    recent = (f"SELECT started AS \"Started\","
              f" round(extract(epoch FROM ended - started) / 60.0) AS \"Minutes\","
              f" topic AS \"Module\", engagement AS \"Avg engagement\","
              f" rs::float / nullif(ra, 0) AS \"Recovery rate\""
              f" FROM ({s}) s ORDER BY started DESC LIMIT 50")
    eng = _bars(33, "Engagement by day", engagement, 0, 20, unit="percentunit",
                stack=False, line=True)
    eng["fieldConfig"]["defaults"]["max"] = 1
    panels = _figures(where)
    panels += [
        _bars(31, "Sessions per day", per_day, 0, 4),
        _bars(32, "Training minutes per day", minutes_per_day, 12, 4),
        _table(34, "Modules used", modules, 0, 12, w=12, h=8,
               overrides=[_unit("Hours", "short", 1),
                          _unit("Avg engagement", "percentunit", 0)]),
        _bars(35, "Translations and staff questions per day", concierge, 12, 12,
              stack=False),
        eng,
        _table(36, "Recent sessions", recent, 12, 20, w=12, h=8,
               overrides=[_unit("Avg engagement", "percentunit", 0),
                          _unit("Recovery rate", "percentunit", 0)]),
    ]
    board = _dashboard("emori-robot", "Robot", panels,
                       "One robot. Pick it at the top.")
    board["templating"]["list"].append({
        "name": "robot", "label": "Robot", "type": "query", "datasource": DS,
        "query": "SELECT display_name AS __text, robot AS __value FROM __S__.robots"
                 " ORDER BY 1",
        "definition": "robots", "refresh": 1, "includeAll": False, "multi": False,
        "sort": 0})
    return board


def _dashboard(uid: str, title: str, panels: list[dict], description: str) -> dict:
    return {"uid": uid, "title": title, "description": description,
            "tags": ["emori"], "timezone": "browser", "editable": False,
            "graphTooltip": 1, "refresh": "5m", "schemaVersion": 39,
            "time": {"from": "now-30d", "to": "now"},
            "links": [{"title": "All robots", "type": "link", "icon": "dashboard",
                       "url": "/d/emori-all-robots/all-robots", "keepTime": True,
                       "includeVars": False, "targetBlank": False}],
            "templating": {"list": []}, "panels": panels}


def staff_session_dashboard() -> dict:
    """The robot-local session dashboard, for Pokamind staff: any company, any session,
    summaries included (staff only: client organizations never get this one)."""

    board = json.loads(SESSION_DASHBOARD.read_text(encoding="utf-8"))
    text = json.dumps(board).replace("mtpokamind.", "${tenant:raw}.")
    board = json.loads(text)
    board.update({"uid": "emori-session-staff", "title": "Session (staff)",
                  "time": {"from": "now-7d", "to": "now"}, "editable": False})
    for panel in board.get("panels", []):
        panel["datasource"] = DS
        for target in panel.get("targets", []):
            target["datasource"] = DS
    variables = board.setdefault("templating", {}).setdefault("list", [])
    for var in variables:
        var["datasource"] = DS
        if var.get("name") == "session":
            var["query"] = ("SELECT entity_id FROM ${tenant:raw}.etsession"
                            " WHERE coalesce(robot, '') <> 'zz-seed'"
                            " GROUP BY entity_id ORDER BY max(time_index) DESC LIMIT 200")
    variables.insert(0, {
        "name": "tenant", "label": "Company", "type": "query", "datasource": DS,
        "query": "SELECT substring(nspname from 3) AS __text, nspname AS __value"
                 " FROM pg_namespace WHERE nspname LIKE 'mt%'"
                 " AND EXISTS (SELECT 1 FROM pg_tables WHERE schemaname = nspname"
                 " AND tablename = 'emori_robots') ORDER BY 1",
        "refresh": 1, "includeAll": False, "multi": False, "sort": 0})
    return board


def dashboards() -> dict:
    client = [all_robots_dashboard(), robot_dashboard()]
    text = json.dumps(client).replace("__S__", "__SCHEMA__").replace("__COMPANY_URL__", "")
    client = json.loads(text)
    company = {"name": "company", "label": "Company", "type": "query", "datasource": DS,
               "query": "SELECT substring(nspname from 4) AS __text, nspname AS __value"
                        " FROM pg_namespace WHERE nspname LIKE 'cv\\_%' ORDER BY 1",
               "refresh": 1, "includeAll": False, "multi": False, "sort": 0}
    staff = []
    for board in (all_robots_dashboard(), robot_dashboard()):
        text = json.dumps(board).replace("__S__", "${company:raw}") \
            .replace("__COMPANY_URL__", "&var-company=${company}")
        board = json.loads(text)
        board["templating"]["list"].insert(0, copy.deepcopy(company))
        for link in board["links"]:
            link["includeVars"] = True
        staff.append(board)
    staff.append(staff_session_dashboard())
    return {"client": client, "staff": staff}


# --- SSH --------------------------------------------------------------------------------

def ssh_base(args) -> list[str]:
    key = Path(os.path.expanduser(args.ssh_key))
    known = Path.home() / ".ssh" / "emori_known_hosts"
    return ["ssh", "-i", str(key), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", f"UserKnownHostsFile={known}", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=15", args.ssh]


def lock_down(path: Path) -> None:
    """Readable by this user only."""

    if os.name == "nt":
        user = os.environ.get("USERNAME") or getpass.getuser()
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(R,W)"],
                       capture_output=True, check=False)
    else:
        os.chmod(path, 0o600)


def save_login(host: str, company: dict) -> Path:
    LOGIN_DIR.mkdir(parents=True, exist_ok=True)
    path = LOGIN_DIR / f"{company['tenant']}.login.json"
    record = {"url": f"https://{host}/", "company": company["org"],
              "grafana_org": company["grafana_org"], "login": company["new_login"]["login"],
              "password": company["new_login"]["password"],
              "created": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
    if path.exists():
        path.unlink()
    path.touch()
    lock_down(path)
    path.write_text(json.dumps(record, indent=1), encoding="utf-8")
    return path


# --- commands -----------------------------------------------------------------------------

def cmd_sync(args) -> int:
    if args.fleet_json:
        robots = json.loads(Path(args.fleet_json).read_text(encoding="utf-8"))["robots"]
    else:
        say("reading the robot fleet from Pokamind")
        robots = read_fleet(Path(args.pokamind_backend))
    names = dict(item.split("=", 1) for item in args.company_name)
    companies = {}
    for robot in robots:
        org = robot["org"]
        tenant = tenant_for(org)
        if not tenant:
            say(f"  !! {robot['robot_id']}: company {org!r} has no usable id, skipped")
            continue
        companies[org] = {"tenant": tenant, "name": names.get(org, org)}
    for org, info in sorted(companies.items()):
        members = [r["robot_id"] for r in robots if r["org"] == org]
        say(f"  {org} -> tenant {info['tenant']}: {', '.join(members)}")
    payload = {"robots": robots, "companies": companies, "subscriptions": subscriptions(),
               "seeds": seeds(), "dashboards": dashboards()}
    if args.dry_run:
        say(f"dry run: {len(robots)} robot(s), {len(companies)} company(ies); nothing sent")
        return 0
    say(f"sending to {args.ssh}")
    done = subprocess.run(ssh_base(args) + [f"sudo python3 {REMOTE_DIR}/fiware_admin.py sync"],
                          input=json.dumps(payload), capture_output=True, text=True,
                          encoding="utf-8")
    if done.returncode != 0:
        say("the server refused the sync:")
        say(done.stderr.strip()[-1500:])
        return 1
    answer = json.loads(done.stdout)
    for company in answer["companies"]:
        line = (f"  {company['grafana_org']}: {company['robots']} robot(s),"
                f" login {company['login']}")
        if company.get("new_login"):
            path = save_login(args.host, company)
            line += f" (new: saved to {path})"
            company["new_login"] = None
        say(line)
    say(f"done: https://{args.host}/")
    return 0


def cmd_configure_robot(args) -> int:
    url = f"https://{args.host}"
    key = Path(os.path.expanduser(args.robot_ssh_key))
    known = Path.home() / ".ssh" / "emori_known_hosts"
    robot = ["ssh", "-i", str(key), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
             "-o", f"UserKnownHostsFile={known}", "-o", "StrictHostKeyChecking=yes",
             "-o", "ConnectTimeout=15", f"{args.robot_user}@{args.robot_host}"]
    script = f"""set -e
cd /opt/emori
[ -f .env ] || {{ echo "no /opt/emori/.env: deploy EMORI first"; exit 3; }}
cp -p .env .env.bak-$(date +%Y%m%d-%H%M%S)
for key in ORION_URL EMORI_FIWARE; do sed -i "/^$key=/d" .env; done
printf '%s\\n' {shlex.quote('ORION_URL=' + url)} 'EMORI_FIWARE=1' >> .env
echo "robot: $(grep -E '^EMORI_ROBOT_ID=' .env | cut -d= -f2-)"
for f in configs/site/settings.env secrets/admin.env; do
  [ -f "$f" ] && grep -qE '^(ORION_URL|EMORI_FIWARE)=' "$f" \\
    && echo "!! $f sets the analytics broker too, and wins over .env: clear it on the admin page"
done
echo "ORION_URL set"
"""
    if args.restart:
        script += """if systemctl is-active --quiet emori-hub; then sh deploy/hub/hub-refresh.sh restart
else sudo -n systemctl restart emori-hostapp; fi
echo restarted
"""
    # Bytes, not text: a text-mode pipe on Windows turns every \n into \r\n, and bash then
    # reads "set -e\r" and "cd /opt/emori\r".
    done = subprocess.run(robot + ["bash -s"], input=script.replace("\r\n", "\n").encode(),
                          capture_output=True)
    say(done.stdout.decode("utf-8", "replace").strip())
    if done.returncode != 0:
        say(done.stderr.decode("utf-8", "replace").strip()[-800:])
        return 1
    if not args.restart:
        say("in force from the next restart of the robot's EMORI service (a deploy does it)")
    return 0


def cmd_status(args) -> int:
    try:
        with urllib.request.urlopen(f"https://{args.host}/version", timeout=15) as response:
            version = json.loads(response.read().decode())
        say(f"broker: answering over HTTPS ({version.get('orionld version') or 'orion-ld'})")
    except Exception as exc:  # noqa: BLE001
        say(f"broker: !! not answering over HTTPS ({type(exc).__name__}: {exc})")
    try:
        with urllib.request.urlopen(f"https://{args.host}/api/health", timeout=15) as response:
            say(f"dashboards: {json.loads(response.read().decode()).get('database')}")
    except Exception as exc:  # noqa: BLE001
        say(f"dashboards: !! {type(exc).__name__}: {exc}")
    done = subprocess.run(ssh_base(args) + [
        f"cd {REMOTE_DIR} && sudo docker compose ps --format '{{{{.Name}}}} {{{{.Status}}}}'"
        " && free -m | sed -n 2,3p && df -h / | tail -1"], capture_output=True, text=True)
    say(done.stdout.strip() or done.stderr.strip()[-400:])
    return 0 if done.returncode == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default=os.environ.get("EMORI_FIWARE_HOST"),
                        help="the server's DNS name (EMORI_FIWARE_HOST)")
    parser.add_argument("--ssh", default=os.environ.get("EMORI_FIWARE_SSH"),
                        help="user@address for SSH (EMORI_FIWARE_SSH; default ubuntu@<host>)")
    parser.add_argument("--ssh-key", default=os.environ.get(
        "EMORI_FIWARE_SSH_KEY", "~/.ssh/emori_fiware_ed25519"))
    sub = parser.add_subparsers(dest="command", required=True)
    sync = sub.add_parser("sync", help="robots and companies from Pokamind to the server")
    sync.add_argument("--pokamind-backend", default=os.environ.get("POKAMIND_BACKEND", ""))
    sync.add_argument("--fleet-json", help="robots from a file instead of Pokamind (tests)")
    sync.add_argument("--company-name", action="append", default=[], metavar="ORG=NAME",
                      help="the name a company's dashboards show (default: its id)")
    sync.add_argument("--dry-run", action="store_true")
    robot = sub.add_parser("configure-robot", help="point one robot at the server")
    robot.add_argument("--robot-host", required=True)
    robot.add_argument("--robot-user", default="pollen")
    robot.add_argument("--robot-ssh-key", default="~/.ssh/emori_robot_ed25519")
    robot.add_argument("--restart", action="store_true",
                       help="restart the robot's EMORI service now (ends a running session)")
    sub.add_parser("status", help="is the server answering")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not args.host:
        raise SystemExit("set --host or EMORI_FIWARE_HOST")
    args.ssh = args.ssh or f"ubuntu@{args.host}"
    if args.command == "sync" and not (args.fleet_json or args.pokamind_backend):
        raise SystemExit("set --pokamind-backend or POKAMIND_BACKEND (or --fleet-json)")
    return {"sync": cmd_sync, "configure-robot": cmd_configure_robot,
            "status": cmd_status}[args.command](args)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except AttributeError:
            pass
    sys.exit(main())
