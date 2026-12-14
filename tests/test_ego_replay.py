"""Barge-in's confirm-in-quiet rule replayed on robot 1's own motor-noise bench (2026-12-14).

The fixture (fixtures/barge_in/ego_bench_robot1.json.gz, numbers only) holds every chip read
of the bench's voice-on segments, each commanded move and each 10 Hz pose sample, times in
seconds from the run's first read. The bench fed the deployed detector every read while the
robot talked (a recorded reply at 0.75) and moved, a face assumed present, nobody speaking:
every duck in it is the robot hearing itself.

* EMORI_BARGE_EGO off: the replay reproduces the bench's own decisions read for read (4 ducks
  in run 1, 2 in run 2's V1_shapes_noant).
* EGO on: every duck that fell inside an antenna move or a fast head move is gone; the one
  duck with the robot still (a voice in the lab ahead of it) stays, as it must.
* A person interrupting while the robot moves is still heard: synthetic speech is laid over
  the motion segments, and the player's quiet mode is simulated from the moment the rule
  asks for it. Taking effect within 0.35 s (the spec): duck within ~0.6 s and stop within
  ~1.4 s of the speech's onset. With the beat under way allowed to finish (worst realistic
  case) it still stops, a little later.
"""

from __future__ import annotations

import gzip
import json
import math
import statistics
from pathlib import Path

import pytest

from emori_adapter.hostapp import ego_noise
from emori_adapter.hostapp.barge_in import (
    DUCK, QUIET, STOP, BargeConfig, BargeDetector, ChipReading)
from emori_adapter.hostapp.ego_noise import EgoLayer, EgoRead, MotionContext
from emori_adapter.hostapp.mic_gate import FRONT_RAD
from emori_adapter.models import HeadPose, MotionIntent

FIXTURE = Path(__file__).parent / "fixtures" / "barge_in" / "ego_bench_robot1.json.gz"
# The fixture's codes.
SEGMENTS = ["V1_still", "V1_flow", "V1_flow_noant", "V1_shapes", "V1_ant", "V1_shapes_noant"]
INTERP = ["linear", "minjerk", "ease_in_out", "cartoon"]
ACTIONS = [None, "duck", "release", "stop"]
MOTION_SEGMENTS = ("V1_flow", "V1_flow_noant", "V1_shapes", "V1_ant", "V1_shapes_noant")

# A person talking over the robot, facing it: the chip's first near read 0.1 s after they
# start, then near reads at 75 % (the gaps between words), 2.5 s of speech.
SPEECH_LATENCY_S = 0.1
SPEECH_S = 2.5
SPEECH_PATTERN = (1, 1, 1, 0, 1, 1, 1, 1, 0, 1, 1, 0)
QUIET_HEAD_DPS = 15.0


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("EMORI_BARGE_EGO", "EMORI_BARGE_QUIET", "EMORI_BARGE_EGO_MODEL",
                 "EMORI_BARGE_EGO_HEAD_DPS", "EMORI_BARGE_EGO_SETTLE_S"):
        monkeypatch.delenv(name, raising=False)
    ego_noise.reset_shared_motion()
    yield
    ego_noise.reset_shared_motion()


_DATA: dict = {}


def _data() -> dict:
    if not _DATA:
        with gzip.open(FIXTURE, "rt", encoding="utf-8") as fh:
            _DATA.update(json.load(fh))
    return _DATA


def _intent(row) -> MotionIntent:
    _t, dur, interp, head, ant, body = row
    return MotionIntent(
        kind="goto", duration=dur, interpolation=INTERP[interp],
        head=None if head is None else HeadPose(pitch=head[0], yaw=head[1], roll=head[2],
                                                z=head[3]),
        antennas=None if ant is None else (ant[0], ant[1]), body_yaw=body)


def _reading(row) -> ChipReading:
    _t, _seg, _sp, angle, speech, e0, e1, az0, az1 = row[:9]
    return ChipReading(angle=angle, speech=bool(speech), energies=(e0, e1), azimuths=(az0, az1))


def _voice() -> ChipReading:
    return ChipReading(angle=FRONT_RAD, speech=True, energies=(1.1e6, 0.0),
                       azimuths=(FRONT_RAD, FRONT_RAD - math.radians(58)))


def _onsets(reads) -> list[float]:
    """Interruption onsets: every 6 s through each motion segment, 3 s in from its edges."""

    spans: dict[int, list] = {}
    for row in reads:
        lo_hi = spans.setdefault(row[1], [row[0], row[0]])
        lo_hi[1] = row[0]
    out = []
    for seg, (lo, hi) in spans.items():
        if SEGMENTS[seg] not in MOTION_SEGMENTS:
            continue
        t = lo + 3.0
        while t < hi - 3.0:
            out.append(round(t, 3))
            t += 6.0
    return out


class _QuietSim:
    """The player's quiet mode as the replay sees it: from the rule's first QUIET, until the
    request lapses, every move keeps its head slowed under 15 deg/s (cartoon eased) with the
    antennas and body held, and the bench's poses (taken while the robot did NOT go quiet)
    are not fed. ``effect_s``: the moves under way are cut so the rule judges the body quiet
    that long after the request (the spec's assumption); None: they finish (the player's
    behaviour: the beat under way ends within 0.34 s)."""

    def __init__(self, motion: MotionContext, effect_s):
        self.motion = motion
        self.effect_s = effect_s
        self.until = -1.0
        self.head = None            # the head the hub last sent (deg)

    def active(self, t: float) -> bool:
        return t < self.until

    def ask(self, t: float, seconds: float) -> None:
        fresh = not self.active(t)
        self.until = max(self.until, t + seconds)
        if fresh and self.effect_s is not None:
            m = self.motion
            ant_cut = t + self.effect_s - m.settle_s - 0.01
            head_cut = t + self.effect_s - m.delta_s - 0.10 - 0.01
            with m._lock:
                for track, cut in ((m._antennas, ant_cut), (m._head, head_cut),
                                   (m._body, head_cut)):
                    pos = track.position(cut)
                    if pos is not None:
                        track.push(cut, 0.0, pos, "linear")

    def intent(self, t: float, it: MotionIntent):
        if it.head is not None:
            ref = self.head
            if self.active(t) and ref is not None:
                span = math.dist((it.head.roll, it.head.pitch, it.head.yaw), ref)
                limit = QUIET_HEAD_DPS * it.duration
                if span > limit:
                    f = limit / span
                    it = it.model_copy(update={"head": HeadPose(
                        roll=ref[0] + (it.head.roll - ref[0]) * f,
                        pitch=ref[1] + (it.head.pitch - ref[1]) * f,
                        yaw=ref[2] + (it.head.yaw - ref[2]) * f, z=it.head.z)})
            self.head = (it.head.roll, it.head.pitch, it.head.yaw)
        if not self.active(t):
            return it
        if it.head is None:
            return None
        return it.model_copy(update={"antennas": None, "body_yaw": None,
                                     "interpolation": "ease_in_out"
                                     if it.interpolation == "cartoon" else it.interpolation})


def _replay(run: str, *, inject: bool = False, effect_s=0.35):
    """One run through today's rule and the ego rule side by side, both fed every read as the
    bench fed its detector (face present, its own motion guard). Returns per-read actions,
    the ego rule's views, and with ``inject`` the interruption latencies."""

    data = _data()["runs"][run]
    reads = data["reads"]
    onsets = _onsets(reads) if inject else []
    motion = MotionContext()
    layer = EgoLayer(ego_noise.EGO_ON, motion=motion)
    sim = _QuietSim(motion, effect_s) if inject else None
    config = BargeConfig()
    today, ego = BargeDetector(config), BargeDetector(config)
    events = sorted([(row[0], 0, row) for row in data["intents"]]
                    + [(row[0], 1, row) for row in data["pose"]]
                    + [(row[0], 2, row) for row in reads], key=lambda e: (e[0], e[1]))
    out = {"today": [], "ego": [], "views": [], "latency": [], "quiet": 0}
    seg = None
    next_onset = 0
    speech = None               # [onset, index, duck_at, stop_at, today_duck, today_stop]
    for t, kind, row in events:
        if kind == 0:
            it = _intent(row)
            if sim is not None:
                it = sim.intent(t, it)
                if it is None:
                    continue
            motion.note_command(it, at=t, latency=0.01)
            continue
        if kind == 1:
            if sim is not None and t < sim.until + 0.3:
                continue
            motion.note_pose(t, row[1:4], antennas=row[4:6], body_yaw=row[6])
            continue
        if row[1] != seg:
            seg = row[1]
            today.new_session()
            ego.new_session()
        speaking = bool(row[2])
        reading = _reading(row)
        motion_age = 0.0 if row[9] else 99.0
        if inject:
            if speech is None and next_onset < len(onsets) and t >= onsets[next_onset]:
                # Each interruption starts at another place in the pattern of word gaps.
                speech = [onsets[next_onset], (5 * next_onset) % len(SPEECH_PATTERN),
                          None, None, None, None]
                next_onset += 1
            if speech is not None:
                since = t - speech[0]
                if SPEECH_LATENCY_S <= since <= SPEECH_LATENCY_S + SPEECH_S:
                    if SPEECH_PATTERN[speech[1] % len(SPEECH_PATTERN)]:
                        reading = _voice()
                    speech[1] += 1
                if since > 3.0:
                    out["latency"].append(tuple(speech))
                    speech = None
                    today.new_session()
                    ego.new_session()
        a_today = today.feed(t, reading if speaking else None, speaking, 0.0, motion_age)
        view = layer.read(t, ego.front_energy(reading)) if speaking else EgoRead()
        a_ego = ego.feed(t, reading if speaking else None, speaking, 0.0, motion_age, ego=view)
        if sim is not None and ego.quiet_request is not None:
            sim.ask(t, ego.quiet_request)
        out["quiet"] += a_ego == QUIET
        if speech is not None:
            k = {DUCK: 2, STOP: 3}
            if a_ego in k and speech[k[a_ego]] is None:
                speech[k[a_ego]] = round(t - speech[0], 3)
            if a_today in k and speech[k[a_today] + 2] is None:
                speech[k[a_today] + 2] = round(t - speech[0], 3)
        out["today"].append((t, SEGMENTS[row[1]], a_today, ACTIONS[row[11]], row[10],
                             int(today.near_speech(reading, motion_age == 0.0))))
        out["ego"].append((t, SEGMENTS[row[1]], a_ego))
        out["views"].append(view)
    return out


def _ducks(actions, seg=None) -> list[float]:
    return [row[0] for row in actions if row[2] == DUCK and (seg is None or row[1] == seg)]


@pytest.mark.parametrize("run,expected", [
    ("full1", {"V1_still": 1, "V1_shapes": 3}),
    ("full2", {"V1_shapes_noant": 2}),
])
def test_ego_off_reproduces_the_benchs_own_decisions_read_for_read(run, expected):
    out = _replay(run)
    for t, seg, action, recorded, near, near_now in out["today"]:
        assert action == recorded, (run, t)
        assert near_now == near, (run, t)
    counts: dict[str, int] = {}
    for t, seg, action, *_x in out["today"]:
        if action == DUCK:
            counts[seg] = counts.get(seg, 0) + 1
    assert counts == expected


def _inside_motion(views, actions) -> list[float]:
    """Today's ducks whose duck read the ego rule calls suspect (the motion could explain)."""

    return [row[0] for row, view in zip(actions, views) if row[2] == DUCK and view.suspect]


@pytest.mark.parametrize("run", ["full1", "full2"])
def test_ego_on_removes_every_duck_inside_an_antenna_or_fast_head_move(run):
    out = _replay(run)
    motion_ducks = _inside_motion(out["views"], out["today"])
    still = _ducks(out["today"], "V1_still")
    assert len(motion_ducks) + len(still) == len(_ducks(out["today"]))
    assert len(motion_ducks) == {"full1": 3, "full2": 2}[run]
    # Not one duck left during motion; the duck with the robot still (a voice ahead of it in
    # the lab) is not the robot's own noise and stays.
    assert _ducks(out["ego"]) == still
    assert all(seg == "V1_still" for _t, seg, a in out["ego"] if a == DUCK)
    assert not any(a == STOP for _t, _s, a in out["ego"])


def test_the_suspect_reads_are_the_antenna_and_fast_head_moves_and_ask_for_quiet():
    out = _replay("full1")
    by_seg: dict[str, list] = {}
    for (t, seg, *_x), view in zip(out["today"], out["views"]):
        by_seg.setdefault(seg, []).append(view)
    # The still segment is never suspect; talking with beats nearly always is.
    assert not any(v.suspect for v in by_seg["V1_still"])
    for seg in ("V1_flow", "V1_ant", "V1_shapes"):
        assert sum(v.suspect for v in by_seg[seg]) / len(by_seg[seg]) > 0.75
    assert any("A" in v.why for v in by_seg["V1_ant"])
    assert not any("A" in v.why for v in by_seg["V1_flow_noant"])
    assert any("H" in v.why for v in by_seg["V1_flow_noant"])
    assert out["quiet"] >= 5


def _latencies(effect_s):
    rows = []
    for run in ("full1", "full2"):
        rows += _replay(run, inject=True, effect_s=effect_s)["latency"]
    return rows


def test_a_person_interrupting_while_the_robot_moves_is_still_heard_in_time():
    rows = _latencies(0.35)
    assert len(rows) >= 25
    ducks = [r[2] for r in rows]
    stops = [r[3] for r in rows]
    assert None not in ducks and None not in stops          # never deaf
    # Duck within ~0.6 s, stop within ~1.4 s of the speech's onset (quiet mode taking effect
    # within 0.35 s of the rule's first request). Today's rule, deaf to nothing and blind to
    # the motors, ducks these at ~0.2 s and stops them at ~1.1 s: the stop costs ~0.1 s.
    assert statistics.median(ducks) <= 0.6 and max(ducks) <= 0.75
    assert statistics.median(stops) <= 1.3 and max(stops) <= 1.4
    today_stops = [r[5] for r in rows]
    assert statistics.median(stops) - statistics.median(today_stops) <= 0.15


def test_with_the_beat_under_way_left_to_finish_it_still_stops_a_little_later():
    rows = _latencies(None)
    ducks = [r[2] for r in rows]
    stops = [r[3] for r in rows]
    assert None not in ducks and None not in stops
    assert statistics.median(ducks) <= 0.65 and max(ducks) <= 1.0
    assert statistics.median(stops) <= 1.35 and max(stops) <= 1.6
