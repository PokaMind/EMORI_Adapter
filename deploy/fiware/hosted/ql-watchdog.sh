#!/usr/bin/env bash
# Probe QuantumLeap's WRITE path and restart it when it stops answering. Run by
# emori-ql-watchdog.timer every 5 minutes (host-setup.sh installs both).
#
# Why: Orion-LD sends each notification once and never retries it, so while QuantumLeap is
# stuck every robot update in that window is lost from the time series (the broker still
# holds each entity's latest state). Seen once on 2026-12-10: a worker hung after its first
# robot notification, idle and holding no database lock, until the container restarted.
# /health kept answering, so the probe is a real write: one tiny Probe entity into the
# "watchdog" tenant, a schema no company view reads.
set -u
now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
body='{"subscriptionId":"watchdog","data":[{"id":"urn:ngsi-ld:Probe:quantumleap","type":"Probe","seen":{"type":"Property","value":"'"$now"'"}}]}'
code=000
for attempt in 1 2; do
  code="$(docker exec emori-orion curl -s -o /dev/null -m 20 -w '%{http_code}' -X POST \
          -H 'Content-Type: application/json' -H 'Fiware-Service: watchdog' \
          --data "$body" http://quantumleap:8668/v2/notify 2>/dev/null || true)"
  [ "$code" = 200 ] && exit 0
  sleep 15
done
logger -t emori-ql-watchdog "QuantumLeap did not answer two write probes (http=$code): restarting it"
docker restart emori-quantumleap >/dev/null
