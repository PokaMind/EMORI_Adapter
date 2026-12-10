"""Readycheck's ``audio_realtime`` gate: the threads that carry the voice, at real-time priority.

Under a busy CPU an audio thread at normal priority misses its deadline and the voice breaks
up. PipeWire raises its own data threads once its limits allow it, and
``emori-kiosk-audio-rt.service`` raises the kiosk browser's. The gate WARNs, never FAILs, when
either is still at normal priority, and names the fix. These pin its decisions, the ``/proc``
reading behind it, and that it names the same threads as the watcher.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

from emori_adapter.hostapp import readycheck
from emori_adapter.hostapp.readycheck import (
    PASS,
    SKIP,
    WARN,
    AudioThreads,
    SystemProbe,
    collect,
    evaluate,
    exit_code,
    gate_audio_realtime,
    thread_stat,
)
from tests.test_readycheck import _FakeProbe, _healthy

_WATCHER = Path(__file__).resolve().parents[1] / "deploy" / "robot" / "audio-rt-watch.py"
OTHER, FIFO, RR = 0, 1, 2


def _audio(*, pipewire=(("pipewire", "data-loop.0", FIFO),
                        ("pipewire-pulse", "data-loop.0", FIFO)),
           kiosk=(("AudioOutputDevi", FIFO),), **evidence):
    return _healthy(audio_threads=AudioThreads(probed=True, pipewire=pipewire, kiosk=kiosk),
                    **evidence)


# ------------------------------------------------------------------ the gate


def test_every_audio_thread_real_time_passes():
    gate = gate_audio_realtime(_audio())
    assert (gate.status, gate.code) == (PASS, "audio_realtime")


def test_chromiums_own_round_robin_and_a_reset_on_fork_flag_count_as_real_time():
    gate = gate_audio_realtime(_audio(
        pipewire=(("pipewire", "data-loop.0", FIFO | 0x40000000),),
        kiosk=(("AudioOutputDevi", RR), ("threaded-ml", FIFO))))
    assert gate.status == PASS


def test_a_record_without_the_threads_skips_and_never_passes():
    gate = gate_audio_realtime(_healthy(audio_threads=AudioThreads()))
    assert (gate.status, gate.code) == (SKIP, "audio_threads_unreadable")
    gate = gate_audio_realtime(_audio(pipewire=()))
    assert (gate.status, gate.code) == (SKIP, "pipewire_not_running")


def test_pipewire_at_normal_priority_warns_with_the_limits_and_the_reboot():
    gate = gate_audio_realtime(_audio(pipewire=(
        ("pipewire", "data-loop.0", OTHER), ("pipewire-pulse", "data-loop.0", FIFO),
        ("pw-loopback", "data-loop.0", OTHER))))
    assert (gate.status, gate.code) == (WARN, "audio_not_realtime")
    assert "(pipewire, pw-loopback)" in gate.hint
    assert "/etc/systemd/system/user@1000.service.d/90-emori-audio-rt.conf" in gate.hint
    assert "emori-voice-delay.service" in gate.hint
    assert "next boot" in gate.hint


def test_a_warning_never_turns_the_check_red():
    results = evaluate(_audio(pipewire=(("pipewire", "data-loop.0", OTHER),)))
    assert exit_code(results) == 0
    assert exit_code(results, strict=True) == 0


def test_the_kiosks_audio_at_normal_priority_names_the_watcher():
    gate = gate_audio_realtime(_audio(kiosk=(("AudioOutputDevi", FIFO), ("threaded-ml", OTHER))))
    assert (gate.status, gate.code) == (WARN, "kiosk_audio_not_realtime")
    assert "systemctl status emori-kiosk-audio-rt" in gate.hint
    assert "EMORI_AUDIO_RT_WATCH" not in gate.hint


def test_a_watcher_switched_off_says_so():
    gate = gate_audio_realtime(_audio(kiosk=(("threaded-ml", OTHER),), audio_rt_watch="0"))
    assert gate.code == "kiosk_audio_not_realtime"
    assert "EMORI_AUDIO_RT_WATCH is off in .env" in gate.hint


def test_pipewire_is_named_first_when_both_are_slow():
    gate = gate_audio_realtime(_audio(pipewire=(("pipewire", "data-loop.0", OTHER),),
                                      kiosk=(("threaded-ml", OTHER),)))
    assert gate.code == "audio_not_realtime"


def test_no_kiosk_audio_thread_yet_is_not_a_finding():
    assert gate_audio_realtime(_audio(kiosk=())).status == PASS


def test_the_gate_sits_with_the_voice_gates():
    names = [gate.__name__ for gate in readycheck.GATES]
    assert names.index("gate_audio_realtime") == names.index("gate_voice_tap") + 1


def test_it_names_the_threads_the_watcher_raises():
    spec = importlib.util.spec_from_file_location("audio_rt_watch", _WATCHER)
    watcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(watcher)
    assert readycheck._KIOSK_AUDIO_THREADS == watcher.AUDIO_THREADS
    assert readycheck._KIOSK_CGROUP == watcher.CGROUPS[0]
    assert readycheck._AUDIO_RT_WATCH_OFF == watcher._OFF


# ------------------------------------------------------------------ collecting the evidence


def test_collect_asks_a_probe_that_can_read_the_threads_and_reads_the_switch():
    class Probe(_FakeProbe):
        def audio_threads(self):
            return AudioThreads(probed=True, pipewire=(("pipewire", "data-loop.0", FIFO),))

    evidence = collect(Probe({"EMORI_AUDIO_RT_WATCH": " 0 "}))
    assert evidence.audio_threads.pipewire == (("pipewire", "data-loop.0", FIFO),)
    assert evidence.audio_rt_watch == "0"


def test_collect_degrades_on_a_probe_without_it_or_one_that_raises():
    assert collect(_FakeProbe({})).audio_threads == AudioThreads()

    class Broken(_FakeProbe):
        def audio_threads(self):
            raise RuntimeError("no /proc")

    assert collect(Broken({})).audio_threads == AudioThreads()


def _stat(tid: int, name: str, *, policy: int, start_ticks: int) -> str:
    """A ``stat`` line: fields 3 to 52, all zero but the state, start time and policy."""

    rest = ["0"] * 50
    rest[0] = "S"
    rest[19] = str(start_ticks)
    rest[38] = str(policy)
    return f"{tid} ({name}) " + " ".join(rest) + "\n"


def test_a_stat_line_is_read_from_its_last_parenthesis():
    line = _stat(7, "odd) name (x", policy=RR, start_ticks=12345)
    assert thread_stat(line) == readycheck.ThreadStat("odd) name (x", RR, 12345)
    assert thread_stat("") is None
    assert thread_stat("7 (short) S 1 2") is None


def _ticks() -> int:
    try:
        return os.sysconf("SC_CLK_TCK")
    except (AttributeError, ValueError, OSError):
        return 100


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def test_the_probe_reads_pipewires_data_threads_and_the_kiosks_settled_audio_threads(tmp_path):
    proc, cgroup, now = tmp_path / "proc", tmp_path / "kiosk", 1000.0
    _write(proc / "uptime", f"{now:.2f} 3000.00\n")
    old, young = int((now - 10) * _ticks()), int((now - 1) * _ticks())
    threads = {
        # PipeWire's server: its data thread is judged, its main thread is not.
        ("10", "pipewire"): [("10", "pipewire", OTHER), ("11", "data-loop.0", FIFO)],
        ("20", "pw-loopback"): [("21", "data-loop.0", OTHER)],
        # Not on the voice's way to the speaker.
        ("30", "wireplumber"): [("31", "data-loop.0", OTHER)],
        # The kiosk browser.
        ("40", "chromium"): [("40", "chromium", OTHER), ("41", "AudioOutputDevi", RR),
                             ("42", "threaded-ml", OTHER), ("43", "AudioOutputDevi", OTHER),
                             ("44", "Compositor", OTHER)],
    }
    for (pid, process), tasks in threads.items():
        _write(proc / pid / "comm", process + "\n")
        for tid, name, policy in tasks:
            start = young if tid == "43" else old
            line = _stat(int(tid), name, policy=policy, start_ticks=start)
            _write(proc / pid / "task" / tid / "stat", line)
            # /proc/<tid>/task/<tid>/stat is how a thread is reached by its id alone.
            _write(proc / tid / "task" / tid / "stat", line)
    _write(cgroup / "cgroup.threads", "40\n41\n42\n43\n44\n")

    found = SystemProbe().audio_threads(proc=str(proc), kiosk_cgroup=str(cgroup))

    assert found.probed is True
    assert found.pipewire == (("pipewire", "data-loop.0", FIFO),
                              ("pw-loopback", "data-loop.0", OTHER))
    # 43 started a second ago: the watcher may not have looked yet.
    assert found.kiosk == (("AudioOutputDevi", RR), ("threaded-ml", OTHER))
    assert gate_audio_realtime(_healthy(audio_threads=found)).code == "audio_not_realtime"


def test_the_probe_without_a_proc_says_it_could_not_read(tmp_path):
    found = SystemProbe().audio_threads(proc=str(tmp_path / "absent"),
                                        kiosk_cgroup=str(tmp_path / "kiosk"))
    assert found == AudioThreads()


def test_the_probe_with_no_kiosk_running_still_judges_pipewire(tmp_path):
    proc = tmp_path / "proc"
    _write(proc / "uptime", "50.00 100.00\n")
    _write(proc / "10" / "comm", "pipewire-pulse\n")
    _write(proc / "10" / "task" / "11" / "stat", _stat(11, "data-loop.0", policy=FIFO,
                                                       start_ticks=1))
    found = SystemProbe().audio_threads(proc=str(proc), kiosk_cgroup=str(tmp_path / "none"))
    assert found == AudioThreads(probed=True,
                                 pipewire=(("pipewire-pulse", "data-loop.0", FIFO),))
