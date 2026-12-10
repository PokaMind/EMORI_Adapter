"""The clock fallback: Pokamind's HTTPS time where NTP cannot get through.

The robot has no battery clock and Pokamind refuses a robot whose clock is more than
2 s ahead or 47 s behind, so on a site that blocks NTP the robot would start no session
at all. ``deploy/robot/clock-fallback.py`` reads the ``Date`` of a few HTTPS answers and
sets the clock; ``emori-dhcp-ntp.dispatcher`` hands the site's DHCP time server to
timesyncd. These pin the arithmetic, every decision ``run()`` takes, the certificate
checks, and how install.sh puts the pieces in place.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import random
import shutil
import ssl
import subprocess

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_ROBOT = _ROOT / "deploy" / "robot"


def _load():
    spec = importlib.util.spec_from_file_location("clock_fallback", _ROBOT / "clock-fallback.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cf = _load()


def _answers(offset: float, *, count: int = 13, start: float = 1000.0, seed: int = 1):
    """What the server would stamp, given ``server_time = monotonic + offset``."""

    rng = random.Random(seed)
    rows, now = [], start
    for _ in range(count):
        rtt = rng.uniform(0.02, 0.15)
        written = now + rng.uniform(0.0, rtt)
        rows.append((now, now + rtt, float(int(written + offset))))
        now += rtt + cf.SPACING_S
    return rows


@pytest.mark.parametrize("offset", [1_765_000_000.0, 1_765_000_000.37, 1_765_000_000.99])
def test_the_bounds_hold_the_true_offset_to_a_fraction_of_a_second(offset):
    low, high = cf.offset_bounds(_answers(offset))
    assert low <= offset <= high
    assert (high - low) / 2 < 0.2


def test_answers_that_cannot_all_be_true_give_no_reading():
    rows = _answers(1_765_000_000.5) + [(2000.0, 2000.05, 1_765_000_000.0)]
    assert cf.offset_bounds(rows) is None
    assert cf.offset_bounds([]) is None


def test_a_reading_too_vague_to_trust_is_refused(monkeypatch):
    # One answer only says the second: +/-0.5 s at best, more than the 0.6 s allowed
    # once the round trip is added.
    monkeypatch.setattr(cf, "read_samples", lambda url, ctx: [(10.0, 10.3, 1_765_000_000.0)])
    assert cf.estimate("https://example.invalid", None) is None


def test_the_base_url_is_the_last_line_dotenv_would_read(tmp_path):
    env = tmp_path / ".env"
    env.write_text('POKAMIND_BASE=https://a.example\nX=1\nPOKAMIND_BASE="https://b.example"\n',
                   encoding="utf-8")
    assert cf.base_url(str(env)) == "https://b.example"
    env.write_text("POKAMIND_BASE=\n", encoding="utf-8")
    assert cf.base_url(str(env)) == cf.DEFAULT_BASE
    assert cf.base_url(str(tmp_path / "missing")) == cf.DEFAULT_BASE


def test_the_relaxed_check_still_checks_the_chain_and_the_name():
    strict, undated = cf.checked_context(), cf.checked_context(dates=False)
    for context in (strict, undated):
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname is True
    assert not int(strict.verify_flags) & cf._NO_CHECK_TIME
    assert int(undated.verify_flags) & cf._NO_CHECK_TIME


class _Robot:
    """The clock the script reads and sets, and what Pokamind would answer."""

    def __init__(self, monkeypatch, *, skew: float, synced: bool = False):
        self.wall = 1_765_000_000.0 + skew
        self.server = 1_765_000_000.0
        self.set_to: list[float] = []
        self.contexts: list[bool] = []
        self.failures: list[BaseException] = []
        monkeypatch.setattr(cf, "ntp_synchronized", lambda: synced)
        monkeypatch.setattr(cf, "base_url", lambda: "https://api.example")
        monkeypatch.setattr(cf.time, "time", lambda: self.wall)
        monkeypatch.setattr(cf, "estimate", self._estimate)
        monkeypatch.setattr(cf, "set_clock", self._set)

    def _estimate(self, url, context):
        dated = not int(context.verify_flags) & cf._NO_CHECK_TIME
        self.contexts.append(dated)
        if self.failures:
            raise self.failures.pop(0)
        return self.server, 0.1

    def _set(self, epoch):
        self.set_to.append(epoch)
        self.wall = epoch
        return True


def _date_error():
    return ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate "
                                           "verify failed: certificate is not yet valid")


def test_nothing_is_read_or_set_while_ntp_is_synchronized(monkeypatch):
    robot = _Robot(monkeypatch, skew=300.0, synced=True)
    assert cf.run() == "ntp_synchronized"
    assert robot.contexts == [] and robot.set_to == []


def test_a_clock_within_a_second_is_left_alone(monkeypatch):
    robot = _Robot(monkeypatch, skew=0.4)
    assert cf.run().startswith("ok skew=+0.40")
    assert robot.set_to == []


@pytest.mark.parametrize("skew", [-120.0, -1.5, 2.5, 3600.0])
def test_a_clock_off_by_more_than_a_second_is_set_from_a_checked_reading(monkeypatch, skew):
    robot = _Robot(monkeypatch, skew=skew)
    assert cf.run().startswith("corrected")
    assert robot.set_to == [robot.server]
    assert robot.contexts == [True]


def test_a_clock_months_behind_moves_forward_and_is_then_confirmed(monkeypatch):
    robot = _Robot(monkeypatch, skew=-90 * 86400.0)
    robot.failures = [_date_error()]
    assert cf.run().startswith("ok")
    assert robot.set_to == [robot.server]
    assert robot.contexts == [True, False, True]


def test_an_undated_reading_never_moves_the_clock_back(monkeypatch):
    robot = _Robot(monkeypatch, skew=90 * 86400.0)
    robot.failures = [_date_error()]
    assert cf.run() == "undated_would_go_back"
    assert robot.set_to == []


def test_any_other_certificate_failure_sets_nothing(monkeypatch):
    robot = _Robot(monkeypatch, skew=-600.0)
    robot.failures = [ssl.SSLCertVerificationError(1, "hostname mismatch")]
    assert cf.run() == "tls_failed"
    assert robot.contexts == [True] and robot.set_to == []


def test_an_unreachable_pokamind_sets_nothing(monkeypatch):
    robot = _Robot(monkeypatch, skew=-600.0)
    robot.failures = [OSError("Name or service not known")]
    assert cf.run() == "unreachable"
    assert robot.set_to == []


def test_the_exit_status_says_whether_the_clock_is_now_right(monkeypatch, capsys):
    for outcome, code in (("ntp_synchronized", 0), ("ok skew=+0.10s", 0),
                          ("corrected skew=-5.00s (+/-0.10s)", 0), ("unreachable", 1),
                          ("tls_failed", 1), ("undated_would_go_back", 1)):
        monkeypatch.setattr(cf, "run", lambda outcome=outcome: outcome)
        assert cf.main() == code
    assert "clock: unreachable" in capsys.readouterr().out


# ------------------------------------------------------------------ units and install


def _unit(name: str) -> str:
    return (_ROBOT / name).read_text(encoding="utf-8")


def test_the_service_runs_the_script_that_ships_and_may_only_set_the_clock():
    service = _unit("emori-clock.service")
    assert "ExecStart=/usr/bin/python3 -I /opt/emori/deploy/robot/clock-fallback.py" in service
    assert "Type=oneshot" in service
    assert "CapabilityBoundingSet=CAP_SYS_TIME\n" in service
    assert "ProtectClock" not in service
    assert "User=" not in service  # setting the clock takes root
    timer = _unit("emori-clock.timer")
    assert "OnUnitActiveSec=15min" in timer and "WantedBy=timers.target" in timer


def test_install_puts_the_units_and_the_hook_in_place_and_starts_the_timer():
    text = (_ROBOT / "install.sh").read_text(encoding="utf-8")
    for needle in ("deploy/robot/emori-clock.service /etc/systemd/system/emori-clock.service",
                   "deploy/robot/emori-clock.timer   /etc/systemd/system/emori-clock.timer",
                   "install -o root -g root -m 0755 deploy/robot/emori-dhcp-ntp.dispatcher",
                   "/etc/NetworkManager/dispatcher.d/90-emori-dhcp-ntp"):
        assert needle in text
    copied = text.index("/etc/systemd/system/emori-clock.timer")
    reload_after = text.index("sudo systemctl daemon-reload", copied)
    assert reload_after < text.index("sudo systemctl enable --now emori-clock.timer")


@pytest.mark.parametrize("name", ["clock-fallback.py", "emori-clock.service",
                                  "emori-clock.timer", "emori-dhcp-ntp.dispatcher"])
def test_what_runs_on_the_robot_has_unix_line_endings(name):
    assert b"\r" not in (_ROBOT / name).read_bytes()


# ------------------------------------------------------------------ the DHCP hook

_SH = shutil.which("sh")


@pytest.fixture
def hook(tmp_path):
    """The hook with its paths moved into tmp_path and systemctl/timedatectl faked."""

    if _SH is None:
        pytest.skip("no POSIX sh on this machine")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.txt"
    for tool, body in (("systemctl", 'echo "systemctl $*" >> "%s"' % calls.as_posix()),
                       ("timedatectl", "echo 'pool-a pool-b'")):
        path = bin_dir / tool
        path.write_text("#!/bin/sh\n%s\n" % body, encoding="utf-8", newline="\n")
        path.chmod(0o755)
    dropin_dir = tmp_path / "timesyncd.conf.d"
    text = (_ROBOT / "emori-dhcp-ntp.dispatcher").read_text(encoding="utf-8")
    assert "DROPIN_DIR=/run/systemd/timesyncd.conf.d\n" in text
    script = tmp_path / "90-emori-dhcp-ntp"
    script.write_text(text.replace("DROPIN_DIR=/run/systemd/timesyncd.conf.d",
                                   "DROPIN_DIR=%s" % dropin_dir.as_posix()),
                      encoding="utf-8", newline="\n")

    def run(action, **env):
        full = {"PATH": bin_dir.as_posix() + os.pathsep + os.environ.get("PATH", "")}
        full.update(env)
        subprocess.run([_SH, script.as_posix(), "wlan0", action], env=full, check=True,
                       timeout=30)
        dropin = dropin_dir / "50-emori-dhcp-ntp.conf"
        logged = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
        calls.unlink(missing_ok=True)
        return (dropin.read_text(encoding="utf-8") if dropin.exists() else None), logged

    return run


def test_the_sites_time_servers_go_to_timesyncd_ahead_of_the_pool(hook):
    dropin, calls = hook("up", DHCP4_IP_ADDRESS="10.0.0.5", DHCP4_NTP_SERVERS="10.0.0.1 10.0.0.2")
    assert "[Time]\nNTP=10.0.0.1 10.0.0.2 pool-a pool-b\n" in dropin
    assert calls == ["systemctl --no-block try-restart systemd-timesyncd.service",
                     "systemctl --no-block start emori-clock.service"]
    # The same lease again (a renewal) does not restart timesyncd.
    dropin_again, calls = hook("dhcp4-change", DHCP4_IP_ADDRESS="10.0.0.5",
                               DHCP4_NTP_SERVERS="10.0.0.1 10.0.0.2")
    assert dropin_again == dropin
    assert calls == ["systemctl --no-block start emori-clock.service"]


def test_a_network_without_a_time_server_clears_the_last_sites(hook):
    hook("up", DHCP4_IP_ADDRESS="10.0.0.5", DHCP4_NTP_SERVERS="10.0.0.1")
    dropin, calls = hook("up", DHCP4_IP_ADDRESS="10.1.0.20")
    assert dropin is None
    assert calls[0] == "systemctl --no-block try-restart systemd-timesyncd.service"


def test_the_hotspot_and_other_events_change_nothing(hook):
    hook("up", DHCP4_IP_ADDRESS="10.0.0.5", DHCP4_NTP_SERVERS="10.0.0.1")
    for action, env in (("up", {}), ("down", {"DHCP4_IP_ADDRESS": "10.0.0.5"}),
                        ("connectivity-change", {"DHCP4_IP_ADDRESS": "10.0.0.5"})):
        dropin, calls = hook(action, **env)
        assert "NTP=10.0.0.1 pool-a pool-b" in dropin
        assert calls == []


def test_a_lease_cannot_write_anything_but_server_names(hook):
    dropin, _calls = hook("up", DHCP4_IP_ADDRESS="10.0.0.5",
                          DHCP4_NTP_SERVERS="10.0.0.1 evil;rm$IFS-rf ntp.site.example")
    assert "NTP=10.0.0.1 ntp.site.example pool-a pool-b\n" in dropin
