#!/usr/bin/env python3
"""Keep the kiosk browser's audio threads at real-time priority.

PipeWire, the voice delay and the hub raise their own audio threads to real-time priority once
their limits allow it (emori-audio-rt.conf and the units and compose file that carry the same
limits). Chromium does not do it reliably. Its audio service never raises the thread that hands
its sound to PipeWire ("threaded-ml", libpulse's), and on a robot its renderers' output threads
("AudioOutputDevi", the kernel's 15-character cut of AudioOutputDevice) came up at normal
priority, with a new one every few seconds of a session. Under a busy CPU a normal-priority
audio thread misses its deadline and the voice breaks up.

Run by emori-kiosk-audio-rt.service, as the kiosk's user with CAP_SYS_NICE and nothing else.
About once a second it reads the thread list of the kiosk unit's control group (one file) and
the name of each thread it has not seen yet. Those two kinds of thread, when they are not
real-time already, go to SCHED_FIFO 70: below PipeWire's own threads (88 for the server, 83 for
a client), above everything at normal priority. Each move is one line, with the policy the
thread had (0 normal, 1 FIFO, 2 RR). A thread that is already real-time (Chromium's own SCHED_RR
8, or one moved before this script restarted) is left as it is, so running it again changes
nothing. No other thread and no other process is touched.

EMORI_AUDIO_RT_WATCH=0 in /opt/emori/.env turns it off: it then exits at once.
"""

from __future__ import annotations

import os
import sys
import time

ENV_FILE = "/opt/emori/.env"
SWITCH = "EMORI_AUDIO_RT_WATCH"
# The kiosk unit's control group: the unified hierarchy, then the older one.
CGROUPS = ("/sys/fs/cgroup/system.slice/emori-kiosk.service",
           "/sys/fs/cgroup/systemd/system.slice/emori-kiosk.service")
# Thread names as the kernel keeps them (15 characters at most).
AUDIO_THREADS = frozenset({"AudioOutputDevi", "threaded-ml"})
PRIORITY = 70
PERIOD_S = 1.0
# A thread is named just after it starts. One still not named as an audio thread this long
# after it was first seen never will be, and its name is not read again.
NAME_GRACE_S = 2.0
# Failures are rare (a thread that ended between the read and the move is not one); past this
# many, they are counted and no longer printed.
MAX_FAILURE_LINES = 20

# Linux's values, spelled out so the decisions run (and are tested) anywhere.
SCHED_FIFO = 1
SCHED_RR = 2
SCHED_RESET_ON_FORK = 0x40000000
_OFF = frozenset({"0", "false", "no", "off"})


def switched_off(env_file: str = ENV_FILE) -> bool:
    """EMORI_AUDIO_RT_WATCH as .env sets it (the last line wins, as dotenv reads it)."""

    value = ""
    try:
        with open(env_file, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith(SWITCH + "="):
                    value = line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return value.lower() in _OFF


def parse_threads(text: str) -> set[int]:
    """The thread ids of a cgroup.threads (or tasks) file."""

    return {int(word) for word in text.split() if word.isdigit()}


def is_realtime(policy: int) -> bool:
    return (policy & ~SCHED_RESET_ON_FORK) in (SCHED_FIFO, SCHED_RR)


def wants_promotion(name: str, policy: int) -> bool:
    return name in AUDIO_THREADS and not is_realtime(policy)


class Watcher:
    """What to move and when, with every read and write passed in.

    ``threads()`` lists the kiosk's thread ids; ``name_of(tid)`` and ``policy_of(tid)`` return
    None for a thread that has ended; ``promote(tid)`` raises OSError when it cannot.
    """

    def __init__(self, *, threads, name_of, policy_of, promote, log,
                 owner_of=lambda tid: None, clock=time.monotonic) -> None:
        self._threads = threads
        self._name_of = name_of
        self._policy_of = policy_of
        self._promote = promote
        self._owner_of = owner_of
        self._log = log
        self._clock = clock
        # Judged once and never read again, while they last.
        self.settled: set[int] = set()
        # Seen, not (yet) named as an audio thread: when each was first seen.
        self.pending: dict[int, float] = {}
        self.failures = 0

    def tick(self) -> int:
        """One look at the kiosk's threads. Returns how many were moved."""

        current = self._threads()
        # Forget the threads that ended, so neither set grows with the kiosk's history.
        self.settled &= current
        for tid in [tid for tid in self.pending if tid not in current]:
            del self.pending[tid]
        now = self._clock()
        moved = 0
        for tid in sorted(current - self.settled):
            first = self.pending.setdefault(tid, now)
            name = self._name_of(tid)
            if name is None:
                del self.pending[tid]
                continue
            if name not in AUDIO_THREADS:
                if now - first >= NAME_GRACE_S:
                    del self.pending[tid]
                    self.settled.add(tid)
                continue
            del self.pending[tid]
            self.settled.add(tid)
            policy = self._policy_of(tid)
            if policy is None or not wants_promotion(name, policy):
                continue
            try:
                self._promote(tid)
            except OSError as error:
                self.failures += 1
                if self.failures <= MAX_FAILURE_LINES:
                    self._log(f"could not promote {tid} {name}: {error}")
                elif self.failures == MAX_FAILURE_LINES + 1:
                    self._log("could not promote more threads; further failures are not logged")
                continue
            owner = self._owner_of(tid)
            self._log(f"promoted {tid} {name} pid={owner if owner is not None else '?'} "
                      f"was-policy={policy & ~SCHED_RESET_ON_FORK} -> FIFO {PRIORITY}")
            moved += 1
        return moved


# --- what runs on the robot ------------------------------------------------------------


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


def kiosk_threads(roots: tuple[str, ...] = CGROUPS) -> set[int]:
    """Every thread in the kiosk unit's control group (and any group below it)."""

    for root in roots:
        if not os.path.isdir(root):
            continue
        found: set[int] = set()
        for directory, _subdirectories, files in os.walk(root):
            name = "cgroup.threads" if "cgroup.threads" in files else "tasks"
            text = _read(os.path.join(directory, name))
            if text:
                found |= parse_threads(text)
        return found
    return set()


def thread_name(tid: int) -> str | None:
    text = _read(f"/proc/{tid}/task/{tid}/comm")
    return None if text is None else text.strip()


def thread_policy(tid: int) -> int | None:
    try:
        return os.sched_getscheduler(tid)
    except OSError:
        return None


def thread_owner(tid: int) -> int | None:
    for line in (_read(f"/proc/{tid}/status") or "").splitlines():
        if line.startswith("Tgid:"):
            value = line.split(":", 1)[1].strip()
            return int(value) if value.isdigit() else None
    return None


def promote(tid: int) -> None:
    # Reset on fork, as PipeWire does: a thread it starts begins at normal priority.
    os.sched_setscheduler(tid, SCHED_FIFO | SCHED_RESET_ON_FORK, os.sched_param(PRIORITY))


def main(env_file: str = ENV_FILE) -> int:
    if switched_off(env_file):
        print(f"audio-rt-watch: {SWITCH} is off in .env, nothing is watched", flush=True)
        return 0
    if not hasattr(os, "sched_setscheduler"):
        print("audio-rt-watch: this system has no sched_setscheduler", flush=True)
        return 1
    watcher = Watcher(threads=kiosk_threads, name_of=thread_name, policy_of=thread_policy,
                      promote=promote, owner_of=thread_owner,
                      log=lambda line: print(f"audio-rt-watch: {line}", flush=True))
    print(f"audio-rt-watch: watching the kiosk's {', '.join(sorted(AUDIO_THREADS))} threads"
          f" (SCHED_FIFO {PRIORITY})", flush=True)
    while True:
        watcher.tick()
        time.sleep(PERIOD_S)


if __name__ == "__main__":
    sys.exit(main())
