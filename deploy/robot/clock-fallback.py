#!/usr/bin/env python3
"""Keep the robot's clock right on a network where NTP does not get through.

The robot has no battery-backed clock: after a power-off it starts from the time
systemd-timesyncd saved at shutdown and waits for NTP. Pokamind refuses everything a
robot signs once its clock is more than 2 s ahead or 47 s behind (readycheck's ``clock``
gate), so on a site that blocks NTP (UDP 123, common on hospital and corporate networks)
the robot would come up unable to start a single session.

Run by ``emori-clock.service`` (as root: it may set the clock), at boot, when a network
comes up (``emori-dhcp-ntp`` dispatcher) and every 15 minutes (``emori-clock.timer``).
While NTP is synchronized it does nothing. Otherwise it reads the ``Date`` header of a
few HTTPS answers from Pokamind -- the one clock the robot must agree with -- and sets
the clock when it is more than a second off. One header only says the second; a dozen
answers spread over 1.5 s narrow it to about half a round trip.

TLS is always verified: the chain to a trusted root and the host name. Only when that
fails BECAUSE of the clock (a robot switched off for months reads every certificate as
not yet valid) is the check repeated without the certificate's dates -- still the same
chain and the same name, so only Pokamind can answer -- and that reading may only move
the clock FORWARD, after which a fully checked reading must confirm it. Nothing is sent
but ``HEAD /health``; nothing is stored.
"""

from __future__ import annotations

import email.utils
import http.client
import ssl
import subprocess
import sys
import time
from urllib.parse import urlsplit

ENV_FILE = "/opt/emori/.env"
DEFAULT_BASE = "https://api.pokamind.com"
SAMPLES = 13
SPACING_S = 0.12
CORRECT_ABOVE_S = 1.0
MAX_UNCERTAINTY_S = 0.6
PATH = "/health"
# OpenSSL's X509_V_FLAG_NO_CHECK_TIME: verify the chain and the name, not the dates.
_NO_CHECK_TIME = 0x200000


def base_url(env_file: str = ENV_FILE) -> str:
    """POKAMIND_BASE as .env sets it (the last line wins, as dotenv reads it)."""

    value = ""
    try:
        with open(env_file, encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("POKAMIND_BASE="):
                    value = line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return value or DEFAULT_BASE


def ntp_synchronized() -> bool:
    result = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                            capture_output=True, text=True, check=False)
    return result.stdout.strip() == "yes"


def read_samples(url: str, context: ssl.SSLContext, *, count: int = SAMPLES,
                 spacing_s: float = SPACING_S) -> list[tuple[float, float, float]]:
    """(sent, received, Date) per answer, the first two on the monotonic clock."""

    parts = urlsplit(url if "//" in url else "https://" + url)
    connection = http.client.HTTPSConnection(parts.hostname or "", parts.port or 443,
                                             timeout=8, context=context)
    rows: list[tuple[float, float, float]] = []
    try:
        for _ in range(count):
            sent = time.monotonic()
            connection.request("HEAD", PATH, headers={"Cache-Control": "no-cache"})
            response = connection.getresponse()
            response.read()
            received = time.monotonic()
            date = response.getheader("Date")
            # An answer from a cache says when the cache stored it, not what time it is.
            if date and not response.getheader("Age"):
                rows.append((sent, received, email.utils.parsedate_to_datetime(date).timestamp()))
            time.sleep(spacing_s)
    finally:
        connection.close()
    return rows


def offset_bounds(rows: list[tuple[float, float, float]]) -> tuple[float, float] | None:
    """Bounds on ``server_time - monotonic``, or None when the answers disagree.

    An answer stamped D was written at some instant in [sent, received] while the server's
    clock read somewhere in [D, D + 1), so the offset lies in (D - received, D + 1 - sent).
    Every answer must hold at once.
    """

    if not rows:
        return None
    low = max(date - received for _sent, received, date in rows)
    high = min(date + 1.0 - sent for sent, _received, date in rows)
    return (low, high) if low <= high else None


def estimate(url: str, context: ssl.SSLContext) -> tuple[float, float] | None:
    """(Pokamind's time now, uncertainty), or None when it cannot be read well enough."""

    bounds = offset_bounds(read_samples(url, context))
    if bounds is None:
        return None
    low, high = bounds
    uncertainty = (high - low) / 2
    if uncertainty > MAX_UNCERTAINTY_S:
        return None
    return time.monotonic() + (low + high) / 2, uncertainty


def set_clock(epoch: float) -> bool:
    result = subprocess.run(["date", "-u", "-s", "@%.3f" % epoch],
                            capture_output=True, text=True, check=False)
    return result.returncode == 0


def checked_context(*, dates: bool = True) -> ssl.SSLContext:
    context = ssl.create_default_context()
    if not dates:
        context.verify_flags |= _NO_CHECK_TIME
    return context


def _clock_made_tls_fail(error: BaseException) -> bool:
    text = str(error).lower()
    return isinstance(error, ssl.SSLCertVerificationError) and (
        "not yet valid" in text or "expired" in text)


def run() -> str:
    if ntp_synchronized():
        return "ntp_synchronized"
    url = base_url()
    try:
        reading = estimate(url, checked_context())
    except ssl.SSLError as error:
        if not _clock_made_tls_fail(error):
            return "tls_failed"
        # The clock is so far off that no certificate looks valid: same checks, no dates.
        try:
            reading = estimate(url, checked_context(dates=False))
        except (OSError, ssl.SSLError):
            return "tls_failed"
        if reading is None:
            return "unmeasurable"
        now, _uncertainty = reading
        before = time.time()
        if now <= before:
            return "undated_would_go_back"
        if not set_clock(now):
            return "set_failed"
        print("clock: moved forward by %.0f s, certificate dates unchecked; confirming"
              % (now - before), flush=True)
        try:
            reading = estimate(url, checked_context())
        except (OSError, ssl.SSLError):
            return "unconfirmed"
    except OSError:
        return "unreachable"
    if reading is None:
        return "unmeasurable"
    now, uncertainty = reading
    skew = time.time() - now
    if abs(skew) <= CORRECT_ABOVE_S:
        return "ok skew=%+.2fs" % skew
    if not set_clock(now):
        return "set_failed"
    return "corrected skew=%+.2fs (+/-%.2fs)" % (skew, uncertainty)


def main() -> int:
    outcome = run()
    print("clock: %s" % outcome, flush=True)
    return 0 if outcome.split()[0] in ("ntp_synchronized", "ok", "corrected") else 1


if __name__ == "__main__":
    sys.exit(main())
