"""Ego-noise for barge-in: how likely was the robot's own motion to make a chip read look
like a person talking?

The antennas swing during nearly every sentence the robot says (talking beats: about
2 rad/s, accents about 4 rad/s), and the head's servos sit next to the microphones. A
read that barge-in's gate calls "near speech" (``near0``, the rule in barge_in.py, which
this module never changes) may then be the motors, not a person. Raising the energy
floor while the robot moves would also hide a person who talks softly over it, so this
module does not touch any threshold. It says, for each near0 read, how likely motor noise
alone was to produce a read that strong in the motion state of that moment, and
barge_in.py counts the read as ``1 - q`` of a read (its credit).

Three parts:

* ``MotionContext``: what the robot's body is doing, on the hub's own clock
  (``time.monotonic``). Its sources, best first: the hub's own commanded moves (target,
  duration and easing are known before the motion starts), Pollen recorded moves (name,
  start, cut), and the 10 Hz state poll (measured head pose, antennas and body yaw, which
  also sees the face follower that the hub does not command). A context is binned as
  antenna speed A0-A3, head speed H0-H2 (body yaw counts as head motion: it turns the array),
  voice level V0-V2, time since the antennas last moved S0-S2, or a recorded move's
  (name, offset).
* ``MotorNoiseModel``: per robot, for each context, the survival table
  S_m(E | c) = P(a read is near0 with front-beam energy >= E | c, nobody talking), at the
  energies ``ENERGY_BUCKETS``. Measured robot-only (R1) and stored at
  ``/home/pollen/.cache/emori/ego_noise.json``; a robot without one uses the built-in
  fleet fallback (``_fleet_fallback``), a conservative placeholder until R1 has run on the
  fleet. A still robot is S_m = 0 in every table, so its reads keep full credit.
* ``RoomRate``: the room's own share, r = an EWMA (120 s) of ISOLATED near0 reads (not in a
  run of two or more, never within 1 s before a stop) among the reads taken in quiet motor
  contexts while barge-in listens. Capped at 0.15; reaching the cap logs
  ``[BARGE] room desensitised``. It learns nothing from a run of speech, so a learner who
  talks over the robot a lot cannot teach it to ignore them.

The per-read noise probability is q(E, c) = 1 - (1 - S_m(E|c)) (1 - r).

``EMORI_BARGE_EGO``: ``off`` (default: nothing here is created, fed or read; barge-in is
exactly the rule in barge_in.py), ``observe`` (compute and log what the ego layer would do,
act as today), ``on`` (the ego layer decides). ``on`` needs ``EMORI_BARGE_QUIET`` on, else it
only observes: without quiet mode, a long motion would need a long run of discounted reads to
stop, which costs interruption quality.

Everything here is numbers only: motion speeds, bins, probabilities. No audio, no person.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

log = logging.getLogger("emori.hostapp.ego_noise")

EGO_OFF = "off"
EGO_OBSERVE = "observe"
EGO_ON = "on"

DEFAULT_MODEL_PATH = "/home/pollen/.cache/emori/ego_noise.json"
MODEL_VERSION = 1

# Front-beam speech energies the survival tables are given at (the chip's AEC_SPENERGY
# units). A read's energy uses the highest bucket at or below it: S falls with E, so that is
# the larger (more cautious) value.
ENERGY_BUCKETS: tuple[float, ...] = (1.0e4, 1.0e5, 3.0e5, 1.0e6, 3.0e6, 1.0e7)
_ZERO: tuple[float, ...] = (0.0,) * len(ENERGY_BUCKETS)

# Context bins (lower edges of bins 1, 2, ...).
ANTENNA_EDGES = (0.3, 1.5, 3.0)      # rad/s: A0 < 0.3 <= A1 < 1.5 <= A2 < 3 <= A3
HEAD_EDGES = (10.0, 30.0)            # deg/s: H0 < 10 <= H1 < 30 <= H2
VOICE_EDGES = (0.33, 0.66)           # voice level 0..1: V0, V1, V2
SETTLE_EDGES = (0.2, 0.5)            # s since the antennas last moved: S0, S1, S2
_ANTENNA_MOVING = ANTENNA_EDGES[0]
_HEAD_MOVING = HEAD_EDGES[0]

# The motion window a read is judged on: [t - delta - 0.10, t - delta + 0.05], max over it.
# delta is the lag from motion to the chip's energy (from the model file once R1 fits it).
DEFAULT_DELTA_S = 0.08
_WINDOW_BEFORE_S = 0.10
_WINDOW_AFTER_S = 0.05
_WINDOW_STEP_S = 0.025
# The 10 Hz poll and the node's 50 ms cache make measured motion 100-150 ms stale.
_POLL_LAG_S = 0.15
# How far back "the antennas last moved" is looked for (beyond it: S2).
_SETTLE_SCAN_S = 0.6
_SETTLE_SCAN_STEP_S = 0.05

_SEGMENTS_KEPT = 48
_POLL_KEPT = 48
_MOVES_KEPT = 8


def _env_raw(name: str) -> str:
    return (os.environ.get(name, "") or "").strip().lower()


def ego_mode() -> str:
    """``EMORI_BARGE_EGO`` as set: off (default), observe or on."""

    raw = _env_raw("EMORI_BARGE_EGO")
    if raw in ("", EGO_OFF, "0", "false", "no"):
        return EGO_OFF
    if raw in (EGO_OBSERVE, EGO_ON):
        return raw
    log.warning("EMORI_BARGE_EGO=%r is not off, observe or on; using off", raw)
    return EGO_OFF


QUIET_ANTENNAS = "antennas"
QUIET_HOLD = "hold"


def quiet_style() -> Optional[str]:
    """``EMORI_BARGE_QUIET``: how the body goes quiet to judge a voice. ``antennas`` (1, on,
    true, yes): antennas and body yaw held, head beats and gaze go on. ``hold``: the hub's
    head beats are held too (gaze, the node's face follower, still goes on). None: off."""

    raw = _env_raw("EMORI_BARGE_QUIET")
    if raw in ("1", "on", "true", "yes", QUIET_ANTENNAS):
        return QUIET_ANTENNAS
    if raw == QUIET_HOLD:
        return QUIET_HOLD
    return None


def quiet_enabled() -> bool:
    """``EMORI_BARGE_QUIET``: the body may go quiet (antennas parked) to judge a voice."""

    return quiet_style() is not None


def effective_ego_mode() -> str:
    """The mode the ego layer runs in: ``on`` without quiet mode only observes."""

    mode = ego_mode()
    if mode == EGO_ON and not quiet_enabled():
        log.warning("[BARGE] EMORI_BARGE_EGO=on needs EMORI_BARGE_QUIET=1: the ego layer only "
                    "observes")
        return EGO_OBSERVE
    return mode


def _bin(value: float, edges: Sequence[float]) -> int:
    return sum(1 for edge in edges if value >= edge)


# --- easing ------------------------------------------------------------------------------

def _progress(interp: str, u: float) -> float:
    u = min(1.0, max(0.0, u))
    if interp == "linear":
        return u
    if interp == "ease_in_out":
        return 0.5 - 0.5 * math.cos(math.pi * u)
    return u * u * u * (10.0 - 15.0 * u + 6.0 * u * u)     # minjerk, cartoon


def _rate(interp: str, u: float) -> float:
    """d(progress)/du. Cartoon is authored on accents with a sharper attack than minjerk;
    its 1.4 x minjerk peak (2.6 x the mean speed) is an assumption until R1 measures it."""

    if not 0.0 <= u <= 1.0:
        return 0.0
    if interp == "linear":
        return 1.0
    if interp == "ease_in_out":
        return 0.5 * math.pi * math.sin(math.pi * u)
    minjerk = 30.0 * u * u * (1.0 - u) * (1.0 - u)
    return 1.4 * minjerk if interp == "cartoon" else minjerk


class _Track:
    """One commanded joint group (antennas, head, body yaw): segments (t0, dur, start, end,
    interp), each starting where the trajectory before it was at t0."""

    def __init__(self, norm: str) -> None:
        self._segments: deque = deque(maxlen=_SEGMENTS_KEPT)
        self._norm = norm      # "max": the faster of the joints; "l2": angular speed

    def _segment_at(self, t: float):
        for seg in reversed(self._segments):
            if seg[0] <= t:
                return seg
        return None

    def position(self, t: float) -> Optional[tuple[float, ...]]:
        seg = self._segment_at(t)
        if seg is None:
            return None
        t0, dur, start, end, interp = seg
        p = _progress(interp, (t - t0) / dur) if dur > 0 else 1.0
        return tuple(a + (b - a) * p for a, b in zip(start, end))

    def push(self, t0: float, dur: float, target: tuple[float, ...], interp: str,
             fallback_start: Optional[tuple[float, ...]] = None) -> None:
        start = self.position(t0)
        if start is None or len(start) != len(target):
            start = fallback_start if fallback_start is not None and len(
                fallback_start) == len(target) else target
        # A segment that starts before older ones (clock skew) still supersedes them from t0.
        while self._segments and self._segments[-1][0] > t0:
            self._segments.pop()
        self._segments.append((t0, max(0.0, dur), start, target, interp))

    def speed(self, t: float) -> float:
        seg = self._segment_at(t)
        if seg is None:
            return 0.0
        t0, dur, start, end, interp = seg
        if dur <= 0 or t > t0 + dur:
            return 0.0
        rate = _rate(interp, (t - t0) / dur) / dur
        deltas = [abs(b - a) for a, b in zip(start, end)]
        if not deltas:
            return 0.0
        span = max(deltas) if self._norm == "max" else math.sqrt(sum(d * d for d in deltas))
        return span * rate

    def moving_until(self, t: float, threshold: float) -> Optional[float]:
        """The latest time <= t at which this track's peak speed reached ``threshold``
        (the end of that segment, or t if it is still under way), else None."""

        for t0, dur, start, end, interp in reversed(self._segments):
            if t0 > t:
                continue
            if dur <= 0:
                continue
            deltas = [abs(b - a) for a, b in zip(start, end)]
            span = max(deltas) if self._norm == "max" else math.sqrt(sum(d * d for d in deltas))
            peak = span * max(_rate(interp, 0.5), 1.0) / dur
            if peak >= threshold:
                return min(t, t0 + dur)
        return None


@dataclass(frozen=True)
class Context:
    """The body's state behind one read. ``move``/``offset``: a Pollen recorded move playing
    (offset from its start, rounded to 0.1 s). ``slew``: the head turns with no hub move
    behind it (the face follower)."""

    a: int = 0
    h: int = 0
    v: int = 0
    s: int = 2
    move: Optional[str] = None
    offset: Optional[float] = None
    slew: bool = False

    @property
    def key(self) -> str:
        if self.move is not None:
            return f"R:{self.move}@{self.offset or 0.0:.1f}"
        return f"A{self.a}H{self.h}V{self.v}S{self.s}"

    @property
    def coarse(self) -> str:
        """The pool a sparse cell falls into: A x S, or the recorded move."""

        if self.move is not None:
            return f"R:{self.move}"
        return f"A{self.a}S{self.s}"

    def cell_keys(self) -> tuple[str, ...]:
        """Table cells for the body's own motion, most specific first."""

        return (f"A{self.a}H{self.h}V{self.v}S{self.s}", f"A{self.a}H{self.h}S{self.s}",
                f"A{self.a}S{self.s}", f"A{self.a}")


STILL = Context()


class MotionContext:
    """What the body is doing, fed by the hub's player and state poll (driver.py), read by
    barge-in once per chip read. Thread-safe; every feed is a few appends, never I/O."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 delta_s: float = DEFAULT_DELTA_S,
                 settle_edges: Sequence[float] = SETTLE_EDGES) -> None:
        self.clock = clock
        self.delta_s = delta_s
        self.settle_edges = tuple(settle_edges)
        self._lock = threading.Lock()
        self._antennas = _Track("max")     # rad
        self._head = _Track("l2")          # deg (roll, pitch, yaw)
        self._body = _Track("max")         # deg
        # Measured: (t, antennas (rad, 2) | None, head rpy (deg) | None, body yaw (deg) | None)
        self._poll: deque = deque(maxlen=_POLL_KEPT)
        # Recorded moves: [name, start, end]
        self._moves: deque = deque(maxlen=_MOVES_KEPT)
        self._reaim_at: Optional[float] = None
        # The node's face: when it last saw one, and where the head pointed then (deg), the
        # direction quiet mode turns the head back to after cutting a recorded move.
        self._face_seen_at: Optional[float] = None
        self._face_dir: Optional[tuple] = None      # (t, (roll, pitch, yaw) deg)
        self._voice_level: Optional[Callable[[], float]] = None
        self._quiet_handler: Optional[Callable[[float], Any]] = None

    # -- feeds (driver.py) ---------------------------------------------------------------
    def note_command(self, intent: Any, at: float, latency: float = 0.0) -> None:
        """A hub move was sent at ``at``; it starts about ``latency`` later (the apply call)."""

        kind = getattr(intent, "kind", "")
        if kind not in ("goto", "antennas", "look_at", "set_target"):
            return
        t0 = at + max(0.0, min(0.3, float(latency or 0.0)))
        dur = float(getattr(intent, "duration", 0.0) or 0.0)
        if kind == "set_target":
            dur = max(dur, 0.05)      # a jump: as fast as the servos go over one tick
        interp = str(getattr(intent, "interpolation", "minjerk") or "minjerk")
        last = self._last_measured()
        with self._lock:
            antennas = getattr(intent, "antennas", None)
            if antennas is not None and kind in ("goto", "antennas"):
                self._antennas.push(t0, dur, (float(antennas[0]), float(antennas[1])), interp,
                                    last[0])
            head = getattr(intent, "head", None)
            if head is not None and kind != "antennas":
                self._head.push(t0, dur, (float(head.roll), float(head.pitch), float(head.yaw)),
                                interp, last[1])
            body = getattr(intent, "body_yaw", None)
            if body is not None and kind == "goto":
                self._body.push(t0, dur, (math.degrees(float(body)),), interp, last[2])

    def note_recorded(self, name: str, at: float, duration: float) -> None:
        with self._lock:
            self._moves.append([str(name or "move"), at, at + max(0.0, float(duration or 0.0))])

    def note_recorded_end(self, at: float) -> None:
        with self._lock:
            if self._moves and self._moves[-1][2] > at:
                self._moves[-1][2] = at

    def note_pose(self, at: float, rpy_rad: Optional[Sequence[float]] = None,
                  antennas: Optional[Sequence[float]] = None,
                  body_yaw: Optional[float] = None) -> None:
        """One state-poll sample: head roll/pitch/yaw, antennas_position ([right, left]) and
        body yaw, all in radians."""

        def finite(values) -> bool:
            return all(isinstance(v, (int, float)) and math.isfinite(v) for v in values)

        # The commands are authored (left, right); the state reports [right, left].
        ant = (float(antennas[1]), float(antennas[0])) if (
            antennas is not None and len(antennas) >= 2 and finite(antennas[:2])) else None
        rpy = tuple(math.degrees(float(a)) for a in rpy_rad) if (
            rpy_rad is not None and len(rpy_rad) == 3 and finite(rpy_rad)) else None
        body = math.degrees(float(body_yaw)) if (
            body_yaw is not None and finite([body_yaw])) else None
        if ant is None and rpy is None and body is None:
            return
        with self._lock:
            self._poll.append((at, ant, rpy, body))

    def note_face(self, seen_at: float, rpy_rad: Optional[Sequence[float]] = None) -> None:
        """The node's face age from the same poll: it last saw a face at ``seen_at``. With
        ``rpy_rad`` (the head pose of a poll that saw the face just now), that is where the
        face is: the follower keeps a seen face near the camera's centre."""

        rpy = None
        if rpy_rad is not None and len(rpy_rad) == 3 and all(
                isinstance(v, (int, float)) and math.isfinite(v) for v in rpy_rad):
            rpy = tuple(math.degrees(float(a)) for a in rpy_rad)
        with self._lock:
            if self._face_seen_at is None or seen_at > self._face_seen_at:
                self._face_seen_at = float(seen_at)
            if rpy is not None:
                self._face_dir = (float(seen_at), rpy)

    def face_seen_age(self, t: Optional[float] = None) -> Optional[float]:
        """Seconds since the node last saw a face; None if it never said."""

        t = self.clock() if t is None else t
        with self._lock:
            seen = self._face_seen_at
        return None if seen is None else max(0.0, t - seen)

    def face_direction(self, t: Optional[float] = None,
                       max_age: float = 30.0) -> Optional[tuple[float, float, float]]:
        """Where the head pointed (roll, pitch, yaw deg) the last time the node saw a face,
        if that was at most ``max_age`` ago."""

        t = self.clock() if t is None else t
        with self._lock:
            face = self._face_dir
        if face is None or t - face[0] > max_age:
            return None
        return face[1]

    def head_now(self, t: Optional[float] = None,
                 max_age: float = 0.5) -> Optional[tuple[float, float, float]]:
        """The latest measured head pose (roll, pitch, yaw deg), if polled at most
        ``max_age`` ago."""

        t = self.clock() if t is None else t
        with self._lock:
            for at, _ant, rpy, _body in reversed(self._poll):
                if rpy is not None:
                    return rpy if t - at <= max_age else None
        return None

    def note_reaim(self, at: float) -> None:
        """Quiet mode turned the head back toward the face (keeps the face for barge-in)."""

        with self._lock:
            self._reaim_at = at

    def set_voice_level(self, fn: Optional[Callable[[], float]]) -> None:
        self._voice_level = fn

    def set_quiet_handler(self, fn: Optional[Callable[[float], Any]]) -> None:
        """The player's quiet mode (driver.py ``RobotPlayer.quiet_motion``, registered by the
        player itself when ``EMORI_BARGE_QUIET`` is on): ``fn(seconds)`` parks the antennas
        for that long and says whether it did. None: no quiet mode on this hub."""

        self._quiet_handler = fn

    @property
    def quiet_available(self) -> bool:
        return self._quiet_handler is not None

    def quiet_motion(self, seconds: float) -> bool:
        fn = self._quiet_handler
        if fn is None:
            return False
        try:
            return bool(fn(float(seconds)))
        except Exception:  # noqa: BLE001 - quiet mode is a nicety, never a fault
            log.debug("quiet mode failed", exc_info=True)
            return False

    # -- queries (barge_in.py) ----------------------------------------------------------
    def _last_measured(self) -> tuple:
        with self._lock:
            ant = rpy = body = None
            for _t, a, r, b in reversed(self._poll):
                ant = ant if ant is not None else a
                rpy = rpy if rpy is not None else r
                body = body if body is not None else (None if b is None else (b,))
                if ant is not None and rpy is not None and body is not None:
                    break
        return ant, rpy, body

    def _measured_speeds(self, lo: float, hi: float) -> tuple[float, float, float]:
        """Peak measured (antenna rad/s, head deg/s, body deg/s) over sample intervals that
        end inside [lo, hi]."""

        ant = head = body = 0.0
        prev = None
        for sample in self._poll:
            if prev is not None:
                t0, t1 = prev[0], sample[0]
                dt = t1 - t0
                if 0.02 < dt < 0.5 and lo <= t1 <= hi:
                    if prev[1] is not None and sample[1] is not None:
                        ant = max(ant, max(abs(a - b) for a, b in zip(sample[1], prev[1])) / dt)
                    if prev[2] is not None and sample[2] is not None:
                        head = max(head, math.sqrt(sum((a - b) ** 2 for a, b in zip(
                            sample[2], prev[2]))) / dt)
                    if prev[3] is not None and sample[3] is not None:
                        body = max(body, abs(sample[3] - prev[3]) / dt)
            prev = sample
        return ant, head, body

    def _last_antenna_motion(self, c: float) -> Optional[float]:
        """The latest time <= c the antennas moved at A1 speed or more (commanded, measured,
        or a recorded move)."""

        latest = self._antennas.moving_until(c, _ANTENNA_MOVING)
        prev = None
        for sample in self._poll:
            if prev is not None and sample[0] <= c + _POLL_LAG_S:
                dt = sample[0] - prev[0]
                if (0.02 < dt < 0.5 and prev[1] is not None and sample[1] is not None
                        and max(abs(a - b) for a, b in zip(sample[1], prev[1])) / dt
                        >= _ANTENNA_MOVING):
                    at = min(c, sample[0] - _POLL_LAG_S)
                    latest = at if latest is None else max(latest, at)
            prev = sample
        for _name, start, end in self._moves:
            if start <= c:
                at = min(c, end)
                latest = at if latest is None else max(latest, at)
        return latest

    def context(self, t: Optional[float] = None) -> Context:
        t = self.clock() if t is None else t
        c = t - self.delta_s
        lo, hi = c - _WINDOW_BEFORE_S, c + _WINDOW_AFTER_S
        steps = int(round((hi - lo) / _WINDOW_STEP_S))
        samples = [lo + k * _WINDOW_STEP_S for k in range(steps + 1)]
        with self._lock:
            ant_cmd = max(self._antennas.speed(x) for x in samples)
            head_cmd = max(self._head.speed(x) for x in samples)
            body_cmd = max(self._body.speed(x) for x in samples)
            ant_m, head_m, body_m = self._measured_speeds(lo, hi + _POLL_LAG_S)
            move = None
            for name, start, end in reversed(self._moves):
                if start <= c <= end:
                    move = (name, round(c - start, 1))
                    break
            ant = max(ant_cmd, ant_m)
            head = max(head_cmd, head_m, body_cmd, body_m)
            if ant >= _ANTENNA_MOVING or move is not None:
                since = 0.0
            else:
                last = self._last_antenna_motion(c)
                since = math.inf if last is None else max(0.0, c - last)
        level = 0.0
        fn = self._voice_level
        if fn is not None:
            try:
                level = float(fn() or 0.0)
            except Exception:  # noqa: BLE001
                level = 0.0
        slew = move is None and head_m >= _HEAD_MOVING and max(head_cmd, body_cmd) < _HEAD_MOVING
        return Context(a=_bin(ant, ANTENNA_EDGES), h=_bin(head, HEAD_EDGES),
                       v=_bin(level, VOICE_EDGES), s=_bin(since, self.settle_edges),
                       move=None if move is None else move[0],
                       offset=None if move is None else move[1], slew=slew)

    def face_motion_age(self, t: Optional[float] = None) -> Optional[float]:
        """Seconds since the camera itself moved: the head over 10 deg/s (commanded or
        measured), a recorded move playing, or a quiet-mode re-aim. None: never."""

        t = self.clock() if t is None else t
        with self._lock:
            latest = self._head.moving_until(t, _HEAD_MOVING)
            body = self._body.moving_until(t, _HEAD_MOVING)
            if body is not None:
                latest = body if latest is None else max(latest, body)
            prev = None
            for sample in self._poll:
                if prev is not None and sample[0] <= t:
                    dt = sample[0] - prev[0]
                    if 0.02 < dt < 0.5 and prev[2] is not None and sample[2] is not None:
                        dps = math.sqrt(sum((a - b) ** 2 for a, b in zip(sample[2], prev[2]))) / dt
                        if dps >= _HEAD_MOVING:
                            latest = sample[0] if latest is None else max(latest, sample[0])
                prev = sample
            for _name, start, end in self._moves:
                if start <= t:
                    at = min(t, end)
                    latest = at if latest is None else max(latest, at)
            if self._reaim_at is not None and self._reaim_at <= t:
                latest = self._reaim_at if latest is None else max(latest, self._reaim_at)
        return None if latest is None else max(0.0, t - latest)


# --- the motor term ----------------------------------------------------------------------

# Fleet fallback, used by a robot with no R1 table (and for any cell its table lacks). An
# ASSUMPTION, not a measurement: the 2026-12-13 motor bench never read the chip, so no fleet
# number exists yet. Chosen cautious (a moving antenna discounts a read a lot, which quiet
# mode then recovers), with a still robot at exactly 0 so it is today's rule. Replace with
# the fleet maximum over R1 tables once robots 1 and 2 have them.
_FALLBACK_ANTENNA = {
    1: (0.15, 0.12, 0.08, 0.05, 0.02, 0.005),
    2: (0.35, 0.30, 0.22, 0.12, 0.05, 0.01),
    3: (0.50, 0.45, 0.35, 0.20, 0.08, 0.02),
}
_FALLBACK_HEAD = {
    1: (0.02, 0.015, 0.01, 0.005, 0.0, 0.0),     # talking-beat head speeds: at the quiet edge
    2: _FALLBACK_ANTENNA[3],                     # big head snaps (today's motion guard)
}
_FALLBACK_RECORDED = _FALLBACK_ANTENNA[3]


def _fleet_fallback(ctx: Context) -> tuple[float, ...]:
    if ctx.move is not None:
        return _FALLBACK_RECORDED
    if ctx.a > 0:
        ant = _FALLBACK_ANTENNA[min(3, ctx.a)]
    elif ctx.s == 0:
        ant = _FALLBACK_ANTENNA[1]                    # the antennas stopped < 0.2 s ago
    elif ctx.s == 1:
        ant = tuple(0.5 * v for v in _FALLBACK_ANTENNA[1])
    else:
        ant = _ZERO
    head = _FALLBACK_HEAD.get(min(2, ctx.h), _ZERO)
    return tuple(max(a, h) for a, h in zip(ant, head))


def _clean_table(values: Any) -> Optional[tuple[float, ...]]:
    """A survival row from the file: one number in [0, 1] per bucket, made non-increasing."""

    if not isinstance(values, (list, tuple)) or len(values) != len(ENERGY_BUCKETS):
        return None
    out, lowest = [], 1.0
    for v in values:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return None
        lowest = min(lowest, max(0.0, min(1.0, float(v))))
        out.append(lowest)
    return tuple(out)


class MotorNoiseModel:
    """Per-context survival tables S_m(E | c). ``fallback``: cells the table lacks use the
    fleet fallback (True) or 0 (False, the zero model of the identity replays)."""

    def __init__(self, cells: Optional[dict] = None, *, fallback: bool = True,
                 delta_s: float = DEFAULT_DELTA_S,
                 settle_edges: Sequence[float] = SETTLE_EDGES,
                 source: str = "fleet fallback") -> None:
        self.cells: dict[str, tuple[float, ...]] = dict(cells or {})
        self.fallback = fallback
        self.delta_s = delta_s
        self.settle_edges = tuple(settle_edges)
        self.source = source

    @classmethod
    def zero(cls) -> "MotorNoiseModel":
        return cls({}, fallback=False, source="zero")

    @classmethod
    def load(cls, path: Optional[str] = None) -> "MotorNoiseModel":
        """The robot's R1 table, or the fleet fallback when there is none or it is unusable."""

        path = path or os.environ.get("EMORI_BARGE_EGO_MODEL", "") or DEFAULT_MODEL_PATH
        try:
            with open(path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError):
            log.warning("[BARGE] ego noise table unreadable: using the fleet fallback")
            return cls()
        if not isinstance(raw, dict) or raw.get("version") != MODEL_VERSION or list(
                raw.get("buckets") or []) != list(ENERGY_BUCKETS):
            log.warning("[BARGE] ego noise table has another version or buckets: using the "
                        "fleet fallback")
            return cls()
        cells = {}
        for key, values in (raw.get("cells") or {}).items():
            row = _clean_table(values)
            if isinstance(key, str) and row is not None:
                cells[key] = row
        delta = raw.get("delta_s", DEFAULT_DELTA_S)
        if not isinstance(delta, (int, float)) or not 0.0 <= float(delta) <= 0.5:
            delta = DEFAULT_DELTA_S
        settle = raw.get("settle_s", list(SETTLE_EDGES))
        if not (isinstance(settle, list) and len(settle) == 2 and all(
                isinstance(v, (int, float)) for v in settle) and 0 < settle[0] < settle[1] <= 3):
            settle = list(SETTLE_EDGES)
        return cls(cells, fallback=True, delta_s=float(delta),
                   settle_edges=tuple(float(v) for v in settle),
                   source=f"robot table ({len(cells)} cells)")

    def to_json(self) -> dict:
        return {"version": MODEL_VERSION, "buckets": list(ENERGY_BUCKETS),
                "delta_s": self.delta_s, "settle_s": list(self.settle_edges),
                "cells": {k: list(v) for k, v in sorted(self.cells.items())}}

    def save(self, path: str) -> None:
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(self.to_json(), fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)

    def _missing(self, ctx: Context) -> tuple[float, ...]:
        return _fleet_fallback(ctx) if self.fallback else _ZERO

    def _own(self, ctx: Context) -> tuple[float, ...]:
        for key in ctx.cell_keys():
            row = self.cells.get(key)
            if row is not None:
                return row
        return self._missing(ctx)

    def survival(self, ctx: Context) -> tuple[float, ...]:
        if ctx.move is None:
            return self._own(ctx)
        for key in (ctx.key, ctx.coarse):
            row = self.cells.get(key)
            if row is not None:
                return row          # playback is deterministic: the move's own template
        generic = self.cells.get("R")
        if generic is None:
            generic = self._missing(ctx)
        own = self._own(Context(a=ctx.a, h=ctx.h, v=ctx.v, s=ctx.s))
        return tuple(max(a, b) for a, b in zip(generic, own))

    @staticmethod
    def at_energy(row: Sequence[float], energy: Optional[float]) -> float:
        if energy is None or not math.isfinite(energy):
            return row[0]
        index = 0
        for i, edge in enumerate(ENERGY_BUCKETS):
            if energy >= edge:
                index = i
        return row[index]


class RoomRate:
    """The room's share of near0 reads: an EWMA of isolated near0 reads among quiet-context
    listening reads, never fed by runs of speech, never by the second before a stop."""

    def __init__(self, *, tau_s: float = 120.0, cap: float = 0.15, exclude_s: float = 1.0,
                 enabled: bool = True) -> None:
        self.tau_s = tau_s
        self.cap = cap
        self.exclude_s = exclude_s
        self.enabled = enabled
        self._rate = 0.0
        self._pending: deque = deque()      # [t, near, eligible]
        self._prev_near = False
        self._last_commit: Optional[float] = None
        self._at_cap = False

    @property
    def rate(self) -> float:
        return self._rate if self.enabled else 0.0

    def observe(self, t: float, near: bool, eligible: bool) -> None:
        if not self.enabled:
            return
        self._pending.append((t, bool(near), bool(eligible)))
        while len(self._pending) >= 2 and self._pending[0][0] < t - self.exclude_s:
            entry = self._pending.popleft()
            self._commit(entry, self._pending[0][1])

    def stopped(self, t: float) -> None:
        """A stop: the reads of the second before it were a person, not the room."""

        self._pending = deque(e for e in self._pending if e[0] < t - self.exclude_s)
        self._prev_near = True

    def _commit(self, entry: tuple, next_near: bool) -> None:
        t, near, eligible = entry
        prev_near, self._prev_near = self._prev_near, near
        if not eligible:
            return
        if near and (prev_near or next_near):
            return                          # part of a run: speech, not the room
        dt = 0.055 if self._last_commit is None else max(0.0, min(1.0, t - self._last_commit))
        self._last_commit = t
        alpha = 1.0 - math.exp(-dt / self.tau_s)
        self._rate += ((1.0 if near else 0.0) - self._rate) * alpha
        if self._rate >= self.cap:
            self._rate = self.cap
            if not self._at_cap:
                self._at_cap = True
                log.warning("[BARGE] room desensitised: isolated near reads at the cap (%.2f) "
                            "of quiet reads", self.cap)
        elif self._at_cap and self._rate < 0.8 * self.cap:
            self._at_cap = False


@dataclass(frozen=True)
class EgoRead:
    """What the ego layer says about one read: its context, q, whether the motor context is
    quiet, the camera's own motion age (face continuity) and a face-follower slew."""

    key: str = STILL.key
    coarse: str = STILL.coarse
    q: float = 0.0
    quiet: bool = True
    face_motion_age: Optional[float] = None
    slew: bool = False


class EgoLayer:
    """The pieces barge_in.py's watcher uses: the shared motion context, the robot's table,
    the room rate and the mode."""

    def __init__(self, mode: str, *, motion: MotionContext, model: MotorNoiseModel,
                 room: RoomRate, quiet_q_max: float = 0.02) -> None:
        self.mode = mode
        self.motion = motion
        self.model = model
        self.room = room
        self.quiet_q_max = quiet_q_max
        if motion.delta_s != model.delta_s or motion.settle_edges != model.settle_edges:
            motion.delta_s = model.delta_s
            motion.settle_edges = model.settle_edges

    @property
    def acting(self) -> bool:
        return self.mode == EGO_ON

    @classmethod
    def from_env(cls, *, room_cap: float = 0.15, quiet_q_max: float = 0.02,
                 motion: Optional[MotionContext] = None) -> Optional["EgoLayer"]:
        mode = effective_ego_mode()
        if mode == EGO_OFF:
            return None
        motion = motion if motion is not None else shared_motion(create=True)
        model = MotorNoiseModel.load()
        log.warning("[BARGE] ego noise layer: %s, %s, quiet mode %s", mode, model.source,
                    "on" if quiet_enabled() else "off")
        return cls(mode, motion=motion, model=model, room=RoomRate(cap=room_cap),
                   quiet_q_max=quiet_q_max)

    def read(self, now: float, energy: Optional[float]) -> EgoRead:
        ctx = self.motion.context(now)
        row = self.model.survival(ctx)
        s_m = MotorNoiseModel.at_energy(row, energy)
        r = self.room.rate
        q = 1.0 - (1.0 - s_m) * (1.0 - r)
        return EgoRead(key=ctx.key, coarse=ctx.coarse, q=q, quiet=row[0] <= self.quiet_q_max,
                       face_motion_age=self.motion.face_motion_age(now), slew=ctx.slew)


# --- the one motion context of this hub process ------------------------------------------

_shared: Optional[MotionContext] = None
_shared_lock = threading.Lock()


def shared_motion(*, create: bool = False) -> Optional[MotionContext]:
    """The process's motion context, which the player and the state poll feed. None while
    ``EMORI_BARGE_EGO`` is off (nothing is recorded then), unless ``create``."""

    global _shared
    with _shared_lock:
        if _shared is None and (create or ego_mode() != EGO_OFF):
            _shared = MotionContext()
        return _shared


def reset_shared_motion() -> None:
    global _shared
    with _shared_lock:
        _shared = None
