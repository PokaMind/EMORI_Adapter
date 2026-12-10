#!/usr/bin/env bash
# One-time (and safe to re-run) set-up of a fresh Ubuntu 24.04 host for the hosted
# EMORI FIWARE: swap, Docker, the host firewall, the .env with random passwords, and the
# stack. Run as a sudo user from the directory holding these files:
#     sudo bash host-setup.sh <dns-name>        # e.g. analytics.example.org or 1-2-3-4.sslip.io
set -euo pipefail
FIWARE_HOST="${1:?usage: sudo bash host-setup.sh <dns-name>}"
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

say() { printf '== %s\n' "$*"; }

# 1. Swap: the stack fits in 1 GB of memory with little to spare; 2 GB of swap absorbs
#    a dashboard burst instead of the kernel killing a database.
if ! swapon --show=NAME --noheadings | grep -qx /swapfile; then
  say "adding 2 GB swap"
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap -q /swapfile && swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
sysctl -q vm.swappiness=10
echo 'vm.swappiness=10' > /etc/sysctl.d/90-emori-fiware.conf

# 2. Docker (Ubuntu's own packages) and automatic security updates.
if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
  say "installing Docker"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q
  apt-get install -y -q docker.io docker-compose-v2 unattended-upgrades iptables-persistent openssl
fi
systemctl enable --now docker >/dev/null

# 3. Host firewall. Oracle's Ubuntu images REJECT every inbound port but 22 at the host
#    (on top of the cloud security list): open 80 (certificate challenges, redirect) and 443.
for port in 80 443; do
  iptables -C INPUT -p tcp --dport "$port" -m state --state NEW -j ACCEPT 2>/dev/null \
    || iptables -I INPUT 1 -p tcp --dport "$port" -m state --state NEW -j ACCEPT
done
netfilter-persistent save >/dev/null 2>&1 || true

# 4. .env: generated once, never overwritten (the databases keep these passwords).
if [ ! -f .env ]; then
  say "writing .env with fresh passwords"
  umask 077
  sed -e "s#^FIWARE_HOST=.*#FIWARE_HOST=${FIWARE_HOST}#" \
      -e "s#^POSTGRES_PASSWORD=.*#POSTGRES_PASSWORD=$(openssl rand -hex 24)#" \
      -e "s#^GRAFANA_ADMIN_PASSWORD=.*#GRAFANA_ADMIN_PASSWORD=$(openssl rand -base64 18 | tr -d '/+=')#" \
      .env.example > .env
else
  sed -i "s#^FIWARE_HOST=.*#FIWARE_HOST=${FIWARE_HOST}#" .env
fi
chmod 600 .env
mkdir -p state
[ -f state/robots.json ] || echo '{"robots": []}' > state/robots.json
chmod 755 state && chmod 644 state/robots.json

# 5. The QuantumLeap watchdog (ql-watchdog.sh says why): every 5 minutes, from boot.
install -m 755 ql-watchdog.sh /usr/local/sbin/emori-ql-watchdog
cat > /etc/systemd/system/emori-ql-watchdog.service <<'UNIT'
[Unit]
Description=Restart QuantumLeap when it stops accepting writes
After=docker.service
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/emori-ql-watchdog
UNIT
cat > /etc/systemd/system/emori-ql-watchdog.timer <<'UNIT'
[Unit]
Description=Probe QuantumLeap's write path every 5 minutes
[Timer]
OnBootSec=5min
OnUnitActiveSec=5min
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now emori-ql-watchdog.timer >/dev/null

# 6. The stack.
say "starting the stack (the first pull is about 6 GB)"
docker compose up -d --build --quiet-pull
docker compose ps --format 'table {{.Name}}\t{{.Status}}'
say "done: https://${FIWARE_HOST}/  (Grafana admin password: sudo grep GRAFANA_ADMIN_PASSWORD $DIR/.env)"
