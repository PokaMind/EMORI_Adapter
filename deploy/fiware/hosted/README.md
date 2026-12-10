# EMORI FIWARE, hosted: one server for every robot of every client

`deploy/fiware/docker-compose.yml` is the analytics stack for one site's network. This
folder is the same stack behind HTTPS on one small server, so robots anywhere can send to
it with no laptop involved, and each client company can log in to see its own robots.

```
robot ──HTTPS + Pokamind-signed assertion──▶ Caddy :443 ──▶ verifier (is this robot active? which company?)
                                                │
                                                └──▶ Orion-LD ──▶ QuantumLeap ──▶ TimescaleDB
client ──HTTPS──▶ Caddy :443 ──▶ Grafana (one login per company) ───────────────────────▲
```

Only Caddy publishes ports (80 for certificates, 443). Orion-LD and Grafana also listen
on the server's loopback for the admin tool. Nothing else leaves the compose network.

## What a robot needs

One setting, `ORION_URL=https://<server>`, in its `/opt/emori/.env`. Write it with
`python scripts/fiware_hosted.py configure-robot --robot-host <robot>`:

* **No new credential.** Over `https://` the robot signs a 120-second assertion with its
  Pokamind robot token (`audience=emori-fiware-ingest`) on every request. The verifier
  checks it against the robot's public key, which comes from Pokamind.
* **No tenant setting.** The verifier puts the robot's Pokamind company (`org`) in
  `NGSILD-Tenant`, whatever the robot sent. A robot cannot write into another company.
* **Only three kinds of call get through:** creating an entity, appending attributes to a
  `Session` or `ConciergeUsage` entity, and reading the subscriptions. Everything else
  is refused, including registering a subscription, deleting anything, and reading data
  back.

## Set-up

Any Ubuntu 24.04 machine with a public address and a DNS name works. The stack fits in
1 GB of memory with 2 GB of swap.

1. Open TCP 80 and 443 to the world in the cloud firewall, and 22 to wherever you
   administer from.
2. Copy this folder to `/opt/emori-fiware` and run `sudo bash host-setup.sh <dns-name>`.
   It adds swap, installs Docker and automatic security updates, opens 80 and 443 in the
   host firewall, writes `.env` with fresh random passwords (once, never again), and
   starts the stack. The first image pull is about 6 GB. Caddy obtains the certificate on
   the first request.
3. From an operator's machine with Pokamind access, run
   `python scripts/fiware_hosted.py --host <dns-name> sync --pokamind-backend <backend>`.
   It reads every robot record (ids, company, status, public key; no secret) and sets up
   every company that has a robot (details below).
   Run it again whenever a robot is issued, revoked or moved to another company. A second
   run with the same fleet changes nothing.

**For each company, `sync` sets up:**

* **Its own NGSI-LD tenant**, with both QuantumLeap subscriptions registered.
* **Its tables**, with every column created up front so new dashboards show zeros, not
  errors.
* **Figures-only views** (`cv_<tenant>`).
* **A read-only database role** that can read those views and nothing else.
* **A Grafana organization** with the *All robots* and *Robot* dashboards and one viewer
  login. The first `sync` prints only the file that holds the login. The password is
  saved under `~/.emori/fiware/<tenant>.login.json`, readable by this user only, and the
  server never stores it in plain text.

**Free hosting on Oracle Cloud:** a `VM.Standard.E2.1.Micro` (1 GB, 1/8 OCPU) is an
Always Free shape. Keep its boot volume within the account's free 200 GB in total. Oracle's
Ubuntu images block every port but 22 in the host firewall as well as the security list,
which is why `host-setup.sh` opens 80 and 443 itself. On a Pay As You Go account, set a
budget alert so any charge shows up.

## What clients see

Each company's login lands on **All robots**, which shows:

* **Totals:** sessions, training hours, learners (pseudonymous codes, never names),
  average engagement, recovery rate, translations, translation hours and staff questions.
* **A table, one row per robot,** with the same figures. Clicking a robot opens its own
  view.
* **Daily charts:** sessions per day by robot, and translations and staff questions per
  day.

**Robot** shows the same figures for one robot, its sessions and minutes per day, an
engagement trend, the modules used and its recent sessions.

They show figures only. The spoken session summary is visible to Pokamind staff alone,
on the *Session (staff)* dashboard in the Grafana organization *Pokamind staff* (the
`admin` login, password in the server's `.env`). Staff also get *All robots* and *Robot* with a company
picker.

A Grafana viewer can send any SQL its datasource allows, whatever the dashboards show.
That's why the company's database role, not the dashboard, keeps summaries and other
companies out of reach.

## Limits

* **Capacity.** On the free micro the broker spends about 14 ms of CPU per write, and a
  robot in session writes every 2 s. That's about 6 robots in session at the same time,
  and any number of robots in total. Grafana and the robots share the same small CPU, so
  a busy dashboard slows writes for a moment; nothing is lost.
* **Catalogue names.** PostgreSQL's catalogue lists every schema name (`mt<tenant>`,
  `cv_<tenant>`) to every role. A client using the API by hand can therefore see other
  companies' ids, never their data.
* **Restarts.** Orion-LD 1.12 has been seen to exit once under load. Every service
  restarts itself (`restart: unless-stopped`), and a robot that finds the broker gone
  skips that session's analytics rather than failing.
* **A stuck QuantumLeap.** Seen once: QuantumLeap idle and answering `/health`, but
  never answering a write. Orion-LD does not resend a failed notification, so updates
  in that window are missing from the dashboards (the broker keeps each entity's latest
  state). `emori-ql-watchdog.timer` (installed by `host-setup.sh`) sends a real write
  every 5 minutes and restarts QuantumLeap after two that go unanswered:
  `journalctl -t emori-ql-watchdog` lists each restart.
* **No backups yet.** The databases live in Docker volumes on the boot volume. Snapshot
  the boot volume (also free within the allowance) if the history matters.
