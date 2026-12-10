"""Real-time audio on the robot: the kiosk watcher, the limits, and how install.sh installs them.

Under a busy CPU an audio thread at normal priority misses its deadline and the voice breaks
up. PipeWire, the voice delay and the hub raise their own audio threads once their limits
allow it (``deploy/robot/emori-audio-rt.conf``, the units, the hub's compose file); Chromium
leaves its audio threads at normal priority, so ``deploy/robot/audio-rt-watch.py`` raises
those. These pin which threads the watcher moves and when, that it is idempotent and cheap,
its off switch, and the deploy files, all without root.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[1]
_ROBOT = _ROOT / "deploy" / "robot"
_COMPOSE = _ROOT / "deploy" / "hub" / "docker-compose.hub.robot.yml"


def _load():
    spec = importlib.util.spec_from_file_location("audio_rt_watch", _ROBOT / "audio-rt-watch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rt = _load()
OTHER, FIFO, RR = 0, 1, 2


class _Kiosk:
    """The kiosk's threads as the watcher sees them: tid -> [name, policy]. Counts every read."""

    def __init__(self, threads: dict[int, tuple[str, int]], *, now: float = 100.0) -> None:
        self.threads = {tid: list(value) for tid, value in threads.items()}
        self.now = now
        self.name_reads: list[int] = []
        self.promoted: list[int] = []
        self.lines: list[str] = []
        self.refuse: set[int] = set()

    def watcher(self):
        return rt.Watcher(threads=lambda: set(self.threads), name_of=self.name_of,
                          policy_of=self.policy_of, promote=self.promote,
                          owner_of=lambda tid: 4000, log=self.lines.append,
                          clock=lambda: self.now)

    def name_of(self, tid):
        self.name_reads.append(tid)
        return self.threads[tid][0] if tid in self.threads else None

    def policy_of(self, tid):
        return self.threads[tid][1] if tid in self.threads else None

    def promote(self, tid):
        if tid in self.refuse or tid not in self.threads:
            raise ProcessLookupError(3, "No such process")
        self.threads[tid][1] = FIFO
        self.promoted.append(tid)


# ------------------------------------------------------------------ which threads, and when


def test_both_kinds_of_audio_thread_go_to_fifo_70_and_each_move_is_logged():
    kiosk = _Kiosk({1: ("AudioOutputDevi", OTHER), 2: ("threaded-ml", OTHER)})
    assert kiosk.watcher().tick() == 2
    assert kiosk.promoted == [1, 2]
    assert kiosk.lines == ["promoted 1 AudioOutputDevi pid=4000 was-policy=0 -> FIFO 70",
                           "promoted 2 threaded-ml pid=4000 was-policy=0 -> FIFO 70"]
    assert rt.PRIORITY == 70


def test_a_thread_already_real_time_is_left_as_it_is():
    """Chromium's own SCHED_RR 8 is kept, and so is a move made before a restart."""

    kiosk = _Kiosk({1: ("AudioOutputDevi", RR), 2: ("threaded-ml", FIFO),
                    3: ("threaded-ml", FIFO | rt.SCHED_RESET_ON_FORK)})
    assert kiosk.watcher().tick() == 0
    assert kiosk.promoted == [] and kiosk.lines == []


@pytest.mark.parametrize("name", ["chromium", "ThreadPoolForeg", "AudioThread", "Compositor",
                                  "AudioWorklet", "data-loop.0", "pw-data-loop", "Xvfb",
                                  "audiooutputdevi", "threaded-ml2"])
def test_no_other_thread_is_touched(name):
    kiosk = _Kiosk({1: (name, OTHER)})
    watcher = kiosk.watcher()
    for _ in range(5):
        watcher.tick()
        kiosk.now += 1.0
    assert kiosk.promoted == [] and kiosk.lines == []


def test_running_again_changes_nothing_and_reads_nothing_it_has_judged():
    kiosk = _Kiosk({tid: ("ThreadPoolForeg", OTHER) for tid in range(10, 600)})
    kiosk.threads[5] = ["AudioOutputDevi", OTHER]
    watcher = kiosk.watcher()
    watcher.tick()
    kiosk.now += rt.NAME_GRACE_S
    watcher.tick()
    kiosk.name_reads.clear()
    for _ in range(3):
        kiosk.now += 1.0
        assert watcher.tick() == 0
    assert kiosk.name_reads == []
    assert kiosk.promoted == [5]
    # A new watcher (the unit restarted) over the same threads moves nothing.
    kiosk.lines.clear()
    assert kiosk.watcher().tick() == 0 and kiosk.lines == []


def test_a_thread_named_after_it_was_first_seen_is_still_moved():
    kiosk = _Kiosk({1: ("chromium", OTHER)})
    watcher = kiosk.watcher()
    watcher.tick()
    kiosk.threads[1][0] = "AudioOutputDevi"
    kiosk.now += 1.0
    assert watcher.tick() == 1


def test_a_thread_not_named_as_audio_within_the_grace_is_never_read_again():
    kiosk = _Kiosk({1: ("chromium", OTHER)})
    watcher = kiosk.watcher()
    watcher.tick()
    kiosk.now += rt.NAME_GRACE_S
    watcher.tick()
    kiosk.threads[1][0] = "threaded-ml"
    kiosk.name_reads.clear()
    kiosk.now += 1.0
    assert watcher.tick() == 0 and kiosk.name_reads == []


def test_a_new_audio_thread_mid_session_is_moved_on_the_next_look():
    kiosk = _Kiosk({1: ("AudioOutputDevi", OTHER)})
    watcher = kiosk.watcher()
    watcher.tick()
    kiosk.threads[2] = ["AudioOutputDevi", OTHER]
    kiosk.now += 1.0
    assert watcher.tick() == 1 and kiosk.promoted == [1, 2]


def test_a_thread_that_ends_between_the_list_and_the_move_is_no_error():
    kiosk = _Kiosk({1: ("threaded-ml", OTHER)})
    kiosk.refuse.add(1)
    watcher = kiosk.watcher()
    assert watcher.tick() == 0
    assert kiosk.lines == ["could not promote 1 threaded-ml: [Errno 3] No such process"]
    # Judged once: it is not tried again while it lasts.
    kiosk.now += 1.0
    watcher.tick()
    assert len(kiosk.lines) == 1


def test_failures_stop_being_printed_past_a_cap():
    kiosk = _Kiosk({tid: ("AudioOutputDevi", OTHER) for tid in range(1, 40)})
    kiosk.refuse.update(kiosk.threads)
    kiosk.watcher().tick()
    assert len(kiosk.lines) == rt.MAX_FAILURE_LINES + 1
    assert "further failures are not logged" in kiosk.lines[-1]


def test_threads_that_ended_are_forgotten():
    kiosk = _Kiosk({tid: ("ThreadPoolForeg", OTHER) for tid in range(1, 50)})
    watcher = kiosk.watcher()
    watcher.tick()
    kiosk.threads = {100: ["chromium", OTHER]}
    kiosk.now += 1.0
    watcher.tick()
    assert set(watcher.pending) | watcher.settled == {100}


def test_the_reset_on_fork_flag_is_not_reported_as_the_policy():
    kiosk = _Kiosk({1: ("threaded-ml", OTHER | rt.SCHED_RESET_ON_FORK)})
    kiosk.watcher().tick()
    assert kiosk.lines == ["promoted 1 threaded-ml pid=4000 was-policy=0 -> FIFO 70"]


def test_the_move_is_fifo_70_reset_on_fork(monkeypatch):
    calls = []
    monkeypatch.setattr(os, "sched_param", lambda priority: ("param", priority), raising=False)
    monkeypatch.setattr(os, "sched_setscheduler",
                        lambda tid, policy, param: calls.append((tid, policy, param)),
                        raising=False)
    rt.promote(123)
    assert calls == [(123, 1 | 0x40000000, ("param", 70))]


# ------------------------------------------------------------------ the kiosk's thread list


def test_the_thread_list_is_the_kiosk_groups_and_any_group_below_it(tmp_path):
    group = tmp_path / "emori-kiosk.service"
    (group / "sub").mkdir(parents=True)
    (group / "cgroup.threads").write_text("10\n11\n\n", encoding="ascii")
    (group / "sub" / "cgroup.threads").write_text("12\n", encoding="ascii")
    assert rt.parse_threads(" 1\n2 \nx\n") == {1, 2}
    assert rt.kiosk_threads((str(tmp_path / "absent"), str(group))) == {10, 11, 12}
    assert rt.kiosk_threads((str(tmp_path / "absent"),)) == set()


def test_the_unified_hierarchy_is_looked_at_first():
    assert rt.CGROUPS[0] == "/sys/fs/cgroup/system.slice/emori-kiosk.service"


def test_the_older_hierarchy_lists_its_threads_in_tasks(tmp_path):
    group = tmp_path / "systemd" / "system.slice" / "emori-kiosk.service"
    group.mkdir(parents=True)
    (group / "tasks").write_text("20\n21\n", encoding="ascii")
    (group / "cgroup.procs").write_text("20\n", encoding="ascii")
    assert rt.kiosk_threads((str(tmp_path / "absent"), str(group))) == {20, 21}


# ------------------------------------------------------------------ the off switch


@pytest.mark.parametrize("text, off", [
    ("", False),
    ("EMORI_AUDIO_RT_WATCH=1\n", False),
    ("EMORI_AUDIO_RT_WATCH=0\n", True),
    ("EMORI_AUDIO_RT_WATCH=\"off\"\n", True),
    ("EMORI_AUDIO_RT_WATCH=False\r\n", True),
    ("EMORI_AUDIO_RT_WATCH=no\n", True),
    ("EMORI_AUDIO_RT_WATCH=0\nEMORI_AUDIO_RT_WATCH=1\n", False),
    ("EMORI_AUDIO_RT_WATCH=1\nEMORI_AUDIO_RT_WATCH=0\n", True),
    ("#EMORI_AUDIO_RT_WATCH=0\n", False),
    ("OTHER_EMORI_AUDIO_RT_WATCH=0\n", False),
])
def test_the_switch_is_the_last_line_dotenv_would_read(tmp_path, text, off):
    env = tmp_path / ".env"
    env.write_bytes(text.encode("utf-8"))
    assert rt.switched_off(str(env)) is off


def test_no_env_file_leaves_it_on(tmp_path):
    assert rt.switched_off(str(tmp_path / "absent")) is False


def test_switched_off_it_exits_at_once_and_touches_nothing(tmp_path, monkeypatch, capsys):
    env = tmp_path / ".env"
    env.write_text("EMORI_AUDIO_RT_WATCH=0\n", encoding="utf-8")
    monkeypatch.setattr(rt, "kiosk_threads", lambda *args: pytest.fail("watched"))
    assert rt.main(str(env)) == 0
    assert "EMORI_AUDIO_RT_WATCH is off" in capsys.readouterr().out


# ------------------------------------------------------------------ the units and the limits


def _unit(name: str) -> str:
    return (_ROBOT / name).read_text(encoding="utf-8")


def _directives(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


def _section(text: str, name: str) -> list[str]:
    lines, inside = [], False
    for line in _directives(text):
        if line.startswith("["):
            inside = line == f"[{name}]"
        elif inside:
            lines.append(line)
    return lines


def test_the_watcher_runs_the_shipped_script_as_the_kiosk_user_with_one_capability():
    unit = _unit("emori-kiosk-audio-rt.service")
    service = _section(unit, "Service")
    assert "ExecStart=/usr/bin/python3 -I /opt/emori/deploy/robot/audio-rt-watch.py" in service
    assert "User=pollen" in service
    assert "AmbientCapabilities=CAP_SYS_NICE" in service
    assert "CapabilityBoundingSet=CAP_SYS_NICE" in service
    assert "NoNewPrivileges=yes" in service
    assert "Restart=on-failure" in service
    # It refuses the very call the watcher makes.
    assert not [line for line in service if line.startswith("RestrictRealtime")]
    # The kiosk's restarts neither stop it nor wait for it.
    unit_section = _section(unit, "Unit")
    assert "After=emori-kiosk.service" in unit_section
    assert not [line for line in unit_section
                if line.split("=")[0] in ("PartOf", "Requires", "BindsTo", "Wants")]
    assert "WantedBy=multi-user.target" in _section(unit, "Install")


def test_the_user_managers_limits_let_pipewire_raise_its_server_threads():
    service = _section(_unit("emori-audio-rt.conf"), "Service")
    assert service == ["LimitRTPRIO=95", "LimitNICE=-19", "LimitMEMLOCK=64M"]
    # PipeWire asks for 88 on its server threads and 83 on a client's.
    assert int(service[0].split("=")[1]) >= 88


def test_the_voice_delay_carries_the_same_limits():
    service = _section(_unit("emori-voice-delay.service"), "Service")
    for line in ("LimitRTPRIO=95", "LimitNICE=-19", "LimitMEMLOCK=64M"):
        assert line in service


def test_the_kiosk_may_raise_its_audio_threads_and_not_its_nice_value():
    """With LimitNICE Chromium would also lower the nice value of its display threads."""

    service = _section(_unit("kiosk.service"), "Service")
    assert "LimitRTPRIO=95" in service and "LimitMEMLOCK=64M" in service
    assert not [line for line in service if line.startswith("LimitNICE")]


def test_the_hub_container_gets_the_limit_and_no_capability():
    hub = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))["services"]["hub"]
    assert hub["ulimits"]["rtprio"] == {"soft": 95, "hard": 95}
    assert hub["ulimits"]["nice"] == {"soft": 40, "hard": 40}
    assert hub["cap_drop"] == ["ALL"] and "cap_add" not in hub and "privileged" not in hub
    assert hub["security_opt"] == ["no-new-privileges:true"]


def test_the_kiosk_drops_the_back_forward_cache_and_keeps_chromiums_audio_buffer():
    text = (_ROBOT / "start-kiosk.sh").read_text(encoding="utf-8")
    features = re.search(r"--disable-features=(\S+)", text).group(1).split(",")
    assert features == ["PipeWireCamera", "WebRtcPipeWireCapturer", "WebRtcPipeWireCamera",
                        "BackForwardCache"]
    assert "--audio-buffer-size" not in text


@pytest.mark.parametrize("name", ["audio-rt-watch.py", "emori-kiosk-audio-rt.service",
                                  "emori-audio-rt.conf", "kiosk.service",
                                  "emori-voice-delay.service"])
def test_what_runs_on_the_robot_has_unix_line_endings(name):
    assert b"\r" not in (_ROBOT / name).read_bytes()


@pytest.mark.parametrize("name", ["audio-rt-watch.py", "emori-kiosk-audio-rt.service",
                                  "emori-audio-rt.conf"])
def test_the_new_files_name_no_machine(name):
    text = (_ROBOT / name).read_text(encoding="utf-8")
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text)
    assert "emori-test" not in text and ".local" not in text


# ------------------------------------------------------------------ install.sh


def _install() -> str:
    return (_ROBOT / "install.sh").read_text(encoding="utf-8")


def test_install_puts_the_limits_and_the_watcher_in_place_before_the_reload():
    text = _install()
    for needle in ("sudo mkdir -p /etc/systemd/system/user@1000.service.d",
                   "deploy/robot/emori-audio-rt.conf \\\n"
                   "     /etc/systemd/system/user@1000.service.d/90-emori-audio-rt.conf",
                   "deploy/robot/emori-kiosk-audio-rt.service "
                   "/etc/systemd/system/emori-kiosk-audio-rt.service"):
        assert needle in text
    step9 = text[text.index('echo "== [9/10] systemd units =="'):
                 text.index('echo "== [10/10] superadmin service =="')]
    reload = step9.index("sudo systemctl daemon-reload")
    assert step9.index("90-emori-audio-rt.conf") < reload
    assert step9.index("/etc/systemd/system/emori-kiosk-audio-rt.service") < reload
    assert reload < step9.index("sudo systemctl enable emori-kiosk-audio-rt")
    assert step9.index("sudo systemctl enable emori-kiosk-audio-rt") \
        < step9.index("sudo systemctl restart emori-kiosk-audio-rt")


def test_install_never_restarts_the_user_manager_under_a_running_robot():
    """It would restart PipeWire under the hub, the kiosk and the voice delay."""

    assert not re.search(r"systemctl[^\n]*(?:re|try-re)start[^\n]*user@", _install())


def _bash():
    found = shutil.which("bash")
    if found is None or "system32" in found.lower():  # the WSL launcher is not a shell here
        return None
    return found


def _report(tmp_path, *, pid: str, limits: str | None) -> subprocess.CompletedProcess:
    bash = _bash()
    if bash is None:
        pytest.skip("no bash")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    stub = stubs / "systemctl"
    stub.write_text(f'#!/bin/sh\n[ "$1" = show ] && printf "%s\\n" "{pid}"\nexit 0\n',
                    encoding="ascii", newline="\n")
    stub.chmod(0o755)
    proc = tmp_path / "proc"
    if limits is not None:
        (proc / pid).mkdir(parents=True)
        (proc / pid / "limits").write_text(limits, encoding="ascii", newline="\n")
    text = _install()
    body = text[text.index("audio_rt_in_force() {"):text.index("# mDNS advert")]
    script = tmp_path / "report.sh"
    script.write_text("set -euo pipefail\n" + body, encoding="utf-8", newline="\n")
    return subprocess.run(
        [bash, script.as_posix()], capture_output=True, encoding="utf-8", errors="replace",
        timeout=60, check=False, cwd=tmp_path,
        env={**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
             "EMORI_PROC_ROOT": proc.as_posix()})


def _limits(rtprio: str) -> str:
    return ("Limit                     Soft Limit           Hard Limit           Units     \n"
            "Max nice priority         39                   39                   \n"
            f"Max realtime priority     {rtprio:<21}{rtprio:<21}\n"
            "Max realtime timeout      unlimited            unlimited            us        \n")


@pytest.mark.parametrize("rtprio, in_force", [("95", True), ("unlimited", True), ("88", True),
                                              ("0", False), ("20", False)])
def test_install_says_whether_the_limits_are_in_force(tmp_path, rtprio, in_force):
    result = _report(tmp_path, pid="1234", limits=_limits(rtprio))
    assert result.returncode == 0, result.stderr
    expected = ("real-time audio: in force\n" if in_force
                else "real-time audio: installed; in force from the next boot")
    assert expected in result.stdout


def test_install_with_no_user_manager_to_ask_says_next_boot(tmp_path):
    result = _report(tmp_path, pid="", limits=None)
    assert result.returncode == 0, result.stderr
    assert "in force from the next boot" in result.stdout
