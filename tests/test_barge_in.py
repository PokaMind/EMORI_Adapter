"""Barge-in (hostapp/barge_in.py): the decision replayed on real chip readings, the duck that
must always come back up, and the watcher's gates."""

from __future__ import annotations

import gzip
import json
import logging
import math
import statistics
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from emori_adapter.hostapp import barge_in, pages, server
from emori_adapter.hostapp.barge_in import (
    DUCK, OBSERVE, OFF, ON, RELEASE, STOP, BargeConfig, BargeDetector, BargeWatcher,
    ChipReading, VoiceDucker, barge_mode, undo_leftover_duck)
from emori_adapter.hostapp.mic_gate import FRONT_RAD

FIXTURES = Path(__file__).parent / "fixtures" / "barge_in"
FRONT = FRONT_RAD


def _near(angle: float = FRONT) -> ChipReading:
    """A person speaking from ``angle``: the flag on, and beam 0 pointing there carrying
    their speech energy (beam 1 elsewhere and quiet)."""
    return ChipReading(angle=angle, speech=True, energies=(5.0e5, 0.0),
                       azimuths=(angle, FRONT - math.radians(58)))


def _quiet(angle: float = FRONT) -> ChipReading:
    return ChipReading(angle=angle, speech=False, energies=(10.0, 10.0),
                       azimuths=(angle, FRONT - math.radians(58)))


# --- the decision, replayed on the recorded chip readings --------------------------------

def _load(run: str) -> list[tuple[float, ChipReading]]:
    with gzip.open(FIXTURES / f"{run}.csv.gz", "rt", encoding="utf-8") as fh:
        next(fh)
        rows = [line.strip().split(",") for line in fh if line.strip()]
    return [(float(t), ChipReading(angle=float(a), speech=s == "1", energies=(float(e0), float(e1))))
            for t, a, s, e0, e1 in rows]


def _replay(run: str, config: BargeConfig = BargeConfig()) -> dict:
    """The robot speaks through the run; after a stop it is silent (the page stopped the
    reply) until the person's speech has ended, as on the robot."""

    meta = json.loads((FIXTURES / "events.json").read_text(encoding="utf-8"))
    offset = meta["runs"][run]["offset"]
    lo, hi = (edge + offset for edge in meta["speech_window"])
    detector = BargeDetector(config)
    ducks, stops = [], []
    silenced, last_near = False, -9.0
    for t, reading in _load(run):
        if detector.near_speech(reading):
            last_near = t
        if silenced and t - last_near > config.gap_s:
            silenced = False
        speaking = lo <= t <= hi and not silenced
        action = detector.feed(t, reading if speaking else None, speaking, 1.0)
        if action == DUCK:
            ducks.append(t)
        elif action == STOP:
            stops.append(t)
            silenced = True
    windows = [(e["robot_t"] + 1.6 + offset, e["robot_t"] + 1.6 + offset + e["dur"] + 0.6, e["kind"])
               for e in meta["events"]]

    def inside(t: float) -> bool:
        return any(a <= t <= b for a, b, _ in windows)

    latencies, backchannel_stops = [], 0
    for a, b, kind in windows:
        hit = [s for s in stops if a <= s <= b]
        if kind == "I" and hit:
            latencies.append(hit[0] - a)
        if kind == "B" and hit:
            backchannel_stops += 1
    return {"interruptions": sum(k == "I" for *_, k in windows),
            "backchannels": sum(k == "B" for *_, k in windows),
            "stopped": len(latencies), "latencies": latencies,
            "backchannel_stops": backchannel_stops,
            "false_stops": sum(not inside(s) for s in stops),
            "false_ducks": sum(not inside(d) for d in ducks),
            "disabled": detector.disabled}


def test_at_speaker_75_it_stops_nearly_every_interruption_and_no_backchannel():
    runs = [_replay("speaker75_a"), _replay("speaker75_b")]
    stopped = sum(r["stopped"] for r in runs)
    latencies = [x for r in runs for x in r["latencies"]]
    assert sum(r["interruptions"] for r in runs) == 20
    # 0.9 s / 0.5 s of speech / 0.5 s gaps: every interruption, including the 1.8 s one with
    # word pauses that the old 0.33 s gap broke in both runs. The front gate needs speech
    # energy in a beam ahead and the voice within 12 deg (a laptop voice, quieter than a
    # person at 1 m and not quite on the axis): a little later than the wide gate's 1.25 s
    # median, never a miss.
    assert stopped == 20
    assert statistics.median(latencies) <= 1.4
    assert max(latencies) <= 3.1
    assert sum(r["backchannel_stops"] for r in runs) == 0
    assert sum(r["false_stops"] for r in runs) == 0
    assert sum(r["false_ducks"] for r in runs) <= 1
    assert not any(r["disabled"] for r in runs)


def _directions(run: str) -> dict[str, list[tuple[float, ChipReading, float | None]]]:
    """The owner's direction bench: per trial, (t, reading, face age) while the robot talked."""

    def num(v: str) -> float | None:
        return float(v) if v else None

    trials: dict[str, list] = {}
    with gzip.open(FIXTURES / f"{run}.csv.gz", "rt", encoding="utf-8") as fh:
        next(fh)
        for line in fh:
            trial, t, doa, flag, e0, e1, az0, az1, face = line.rstrip("\n").split(",")
            reading = None
            if doa:
                reading = ChipReading(
                    angle=float(doa), speech=flag == "1",
                    energies=(float(e0), float(e1)) if e0 and e1 else None,
                    azimuths=(float(az0), float(az1)) if az0 and az1 else None)
            trials.setdefault(trial, []).append((float(t), reading, num(face)))
    return trials


def _direction_stops(run: str, config: BargeConfig, *, use_face: bool = True) -> dict[str, int]:
    """Stops per trial. The bench was duck-only (a would-be stop kept the voice ducked and the
    person talking), so each stop starts a new listen, and the self-check -- which on the
    robot only ever sees speech up to a stop -- is out of the way."""

    config = BargeConfig(**{**config.__dict__, "selfcheck_speech_s": 1e9})
    stops = {}
    for trial, rows in _directions(run).items():
        d = BargeDetector(config)
        n = 0
        for t, reading, face in rows:
            if d.feed(t, reading, True, face if use_face else None) == STOP:
                n += 1
                d.state, d._run = BargeDetector.LISTEN, 0
        stops[trial] = n
    return stops


def _expect(run: str) -> dict[str, str]:
    meta = json.loads((FIXTURES / "events.json").read_text(encoding="utf-8"))
    return meta["directions"]["expect"][run]


def test_only_a_person_facing_the_robot_from_the_front_stops_it():
    # Run a: the robot's head stayed near level, so the face tracker never held the owner
    # (the state before EMORI_GAZE_AFTER_LOOKUP): replayed as no face signal, the beam alone
    # decides.
    stops = _direction_stops("owner_directions_a", BargeConfig(face_window_s=0.0), use_face=False)
    expect = _expect("owner_directions_a")
    for trial, n in stops.items():
        if expect[trial] == "stop" and "45" not in trial:
            assert n >= 1, trial          # facing the robot, from the front
        elif expect[trial] != "stop":
            assert n == 0, trial          # back turned, sideways, side, behind, far, words, music
    # At 45 deg the person is outside the beam ahead until the head turns to them.
    assert stops["t05_left45_face"] == 0 and stops["t06_right45_face"] == 0


def test_the_wide_gate_stopped_for_voices_not_facing_the_robot():
    stops = _direction_stops("owner_directions_a", BargeConfig(gate="wide", face_window_s=0.0),
                             use_face=False)
    expect = _expect("owner_directions_a")
    false = sum(n for trial, n in stops.items() if expect[trial] != "stop")
    assert false >= 10


def test_a_voice_behind_the_robot_is_told_apart_only_by_the_face():
    # Run b: the head looked up first, so the face tracker held the owner while they faced it.
    expect = _expect("owner_directions_b")
    with_face = _direction_stops("owner_directions_b", BargeConfig(face_window_s=3.0))
    for trial in ("s01_front_face", "s07_front_face"):
        assert with_face[trial] >= 1
    for trial, n in with_face.items():
        if expect[trial] != "stop":
            assert n == 0, trial
    # Without the face signal, the front beam hears a voice right behind the robot as ahead.
    no_face = _direction_stops("owner_directions_b", BargeConfig(face_window_s=0.0), use_face=False)
    assert no_face["s06_behind"] >= 1


def test_at_speaker_100_without_a_duck_it_misses_but_never_stops_wrongly():
    # Recorded with no duck: the robot's full voice masks most of an interruption, so the
    # live duck is what makes the stop. What must hold whatever the volume: nothing stops
    # the robot that should not, and its own voice never switches barge-in off.
    r = _replay("speaker100")
    assert r["backchannel_stops"] == 0
    assert r["false_stops"] == 0
    assert r["false_ducks"] <= 1
    assert not r["disabled"]


# --- the decision, step by step ----------------------------------------------------------

def _feed(detector: BargeDetector, start: float, readings, *, speaking: bool = True,
          step: float = 0.055, face_age=1.0):
    actions, t = [], start
    for reading in readings:
        actions.append(detector.feed(t, reading, speaking, face_age))
        t += step
    return actions, t


def _beams(e0, e1, az0=FRONT, az1=FRONT - math.radians(58), *, flag=False, angle=FRONT):
    return ChipReading(angle=angle, speech=flag, energies=(e0, e1), azimuths=(az0, az1))


def test_what_counts_as_near_speech():
    # The front gate: a focused beam that points ahead of the head carries the speech.
    d = BargeDetector(BargeConfig())
    assert d.near_speech(_near())
    assert d.near_speech(_beams(2.0e4, 0.0, flag=True))           # flag + a little energy
    assert not d.near_speech(_beams(5.0e3, 0.0, flag=True))       # flag over nothing
    assert d.near_speech(_beams(4.0e5, 0.0))                      # strong energy alone
    assert not d.near_speech(_beams(2.0e5, 0.0))                  # weaker energy alone
    assert d.near_speech(_beams(0.0, 4.0e5, az0=FRONT + 1.0, az1=FRONT))   # beam 1 ahead
    assert not d.near_speech(ChipReading(FRONT, True, None))
    assert not d.near_speech(None)
    # A beam is judged at its OWN azimuth: the energy of a beam at the side never counts,
    # whatever the overall direction says (robot 1: a voice at 90 deg read ~55 deg overall).
    assert d.near_speech(_beams(5.0e5, 0.0, az0=FRONT + math.radians(29), flag=True))
    assert not d.near_speech(_beams(5.0e5, 0.0, az0=FRONT + math.radians(31), flag=True))
    # The dominant voice must come from where the face is (within 12 deg): a phone talking
    # 15 deg beside the learner (live, 2026-12-13) is not the learner, whatever the beams say.
    assert d.near_speech(_beams(1.5e6, 0.0, flag=True, angle=FRONT + math.radians(11)))
    assert not d.near_speech(_beams(1.5e6, 0.0, flag=True, angle=FRONT + math.radians(15)))
    assert not d.near_speech(_beams(0.0, 9.0e5, flag=True, angle=FRONT))   # side beam loud
    # No azimuth read: the overall direction stands in for both beams.
    assert d.near_speech(ChipReading(FRONT, True, (5.0e5, 0.0), None))
    assert not d.near_speech(ChipReading(FRONT + math.radians(50), True, (5.0e5, 0.0), None))


def test_the_wide_gate_is_the_old_rule():
    d = BargeDetector(BargeConfig(gate="wide"))
    assert d.near_speech(ChipReading(FRONT, True, (0.0, 0.0)))
    assert d.near_speech(ChipReading(FRONT, False, (2.0e5, 0.0)))   # energy alone
    assert d.near_speech(ChipReading(FRONT, False, (0.0, 2.0e5)))
    assert not d.near_speech(ChipReading(FRONT, False, (9.0e4, 9.0e4)))
    assert not d.near_speech(ChipReading(FRONT, False, None))
    assert d.near_speech(ChipReading(FRONT + math.radians(59), True, (0.0, 0.0)))
    assert not d.near_speech(ChipReading(FRONT + math.radians(61), True, (0.0, 0.0)))


def test_two_near_reads_duck_and_continued_speech_stops():
    d = BargeDetector(BargeConfig())
    actions, _ = _feed(d, 0.0, [_near()] * 20)
    assert actions[0] is None
    assert actions[1] == DUCK
    assert actions.count(STOP) == 1
    stop_at = actions.index(STOP) * 0.055
    assert 0.9 <= stop_at < 1.0
    assert d.state == BargeDetector.STOPPED


def test_a_backchannel_only_dips_the_voice():
    d = BargeDetector(BargeConfig())
    actions, t = _feed(d, 0.0, [_near()] * 6 + [_quiet()] * 12)    # gap_s is 0.5 s
    assert actions.count(DUCK) == 1
    assert actions.count(RELEASE) == 1
    assert STOP not in actions
    assert d.state == BargeDetector.LISTEN


def test_short_gaps_inside_a_sentence_keep_the_run():
    d = BargeDetector(BargeConfig())
    pattern = ([_near()] * 4 + [_quiet()] * 3 + [_near()] * 3 + [_quiet()] * 2 + [_near()] * 4
               + [_quiet()] * 3 + [_near()] * 3)
    actions, _ = _feed(d, 0.0, pattern)
    assert RELEASE not in actions
    assert STOP in actions


def test_a_word_pause_under_half_a_second_keeps_the_sentence_whole():
    # Bench: a 1.8 s interruption with pauses between its words was missed in both runs
    # while 0.33 s ended the run; 0.4 s of silence must not.
    d = BargeDetector(BargeConfig())
    pattern = [_near()] * 8 + [_quiet()] * 7 + [_near()] * 8
    actions, _ = _feed(d, 0.0, pattern)
    assert RELEASE not in actions
    assert STOP in actions


def test_a_sparse_burst_that_spans_the_window_does_not_stop():
    # "vale ... si": it lasts past stop_span_s but holds under stop_min_speech_s of speech.
    d = BargeDetector(BargeConfig())
    pattern = [_near()] * 3 + [_quiet()] * 8 + [_near()] * 2 + [_quiet()] * 8 + [_near()] * 2
    actions, _ = _feed(d, 0.0, pattern)
    assert DUCK in actions
    assert STOP not in actions


def test_a_short_burst_only_dips_the_voice():
    # The live false stop of 2026-12-11 was a burst of about 0.6 s: now only a dip.
    d = BargeDetector(BargeConfig())
    actions, _ = _feed(d, 0.0, [_near()] * 11 + [_quiet()] * 12)
    assert actions.count(DUCK) == 1 and actions.count(RELEASE) == 1
    assert STOP not in actions


def test_one_stray_read_does_nothing():
    d = BargeDetector(BargeConfig())
    actions, _ = _feed(d, 0.0, [_near(), _quiet(), _near(), _quiet(), _near(), _quiet()])
    assert actions == [None] * 6


def test_stopped_stays_quiet_until_the_voice_ends_then_starts_clean():
    d = BargeDetector(BargeConfig())
    _, t = _feed(d, 0.0, [_near()] * 20)
    actions, t = _feed(d, t, [_near()] * 20)
    assert actions == [None] * 20
    assert d.feed(t, None, False) is None           # the voice ended
    assert d.state == BargeDetector.LISTEN
    actions, _ = _feed(d, t + 1.0, [_near()] * 2)
    assert actions[-1] == DUCK


def test_the_voice_ending_while_ducked_releases():
    d = BargeDetector(BargeConfig())
    _feed(d, 0.0, [_near()] * 3)
    assert d.state == BargeDetector.DUCKED
    assert d.feed(1.0, None, False) == RELEASE


def test_only_a_person_the_robot_can_see_looking_at_it_may_stop_it():
    # Owner, 2026-12-13: no face looking at the robot, no barge-in -- a face turned away or
    # the back of a head is not a face to the detector.
    d = BargeDetector(BargeConfig())
    assert d.config.face_window_s == 3.0 and d.config.face_required
    actions, _ = _feed(d, 0.0, [_near()] * 20, face_age=None)       # never saw a face
    assert actions == [None] * 20
    d = BargeDetector(BargeConfig())
    actions, _ = _feed(d, 0.0, [_near()] * 20, face_age=9.1)        # turned away 9 s ago
    assert actions == [None] * 20
    d = BargeDetector(BargeConfig())
    actions, _ = _feed(d, 0.0, [_near()] * 20, face_age=0.2)        # looking at it
    assert STOP in actions


def test_a_face_lost_to_the_robots_own_move_keeps_for_a_while():
    # The camera moved, not the person: a fast head move within 2 s keeps a face 6 s old.
    d = BargeDetector(BargeConfig())
    actions = [d.feed(0.055 * i, _near(), True, 5.0, motion_age=0.5) for i in range(20)]
    assert STOP in actions
    d = BargeDetector(BargeConfig())                # ...but not once the head has been still
    actions = [d.feed(0.055 * i, _near(), True, 5.0, motion_age=3.0) for i in range(20)]
    assert STOP not in actions
    d = BargeDetector(BargeConfig())                # ...nor a face gone longer than that
    actions = [d.feed(0.055 * i, _near(), True, 7.0, motion_age=0.5) for i in range(20)]
    assert STOP not in actions


def test_without_a_face_requirement_the_beam_alone_decides():
    d = BargeDetector(BargeConfig(face_required=False))
    actions, _ = _feed(d, 0.0, [_near()] * 20, face_age=None)
    assert STOP in actions
    d = BargeDetector(BargeConfig(face_window_s=0.0))
    actions, _ = _feed(d, 0.0, [_near()] * 20, face_age=30.0)
    assert STOP in actions


def test_an_interruption_refused_for_a_stale_face_is_counted_once_per_run():
    d = BargeDetector(BargeConfig(face_window_s=3.0))
    actions, t = _feed(d, 0.0, [_near()] * 20, face_age=30.0)
    assert actions == [None] * 20 and d.face_blocks == 1
    _, t = _feed(d, t, [_quiet()] * 3, face_age=30.0)
    _feed(d, t, [_near()] * 5, face_age=30.0)
    assert d.face_blocks == 2


def test_the_watcher_logs_an_interruption_the_face_check_refused(caplog):
    w, state, chip, ducker = _watcher(face_age=lambda: 12.0, config=BargeConfig(face_window_s=3.0))
    caplog.set_level(logging.WARNING, logger="emori.hostapp.barge_in")
    chip.reading = _near()
    _ticks(w, 0.0, 20)
    assert not any(e.startswith("duck") for e in ducker.events)
    assert w.counters.face_blocked == 1
    assert w.status()["face_blocked"] == 1
    lines = [r.getMessage() for r in caplog.records if "no face for" in r.getMessage()]
    assert lines == ["[BARGE] speech ahead (direction 90 deg) but no face for 12.0 s: not ducking"]


def _motor_noise(n: int, flagged=(3, 9)) -> list:
    """Live roleplay 2026-12-13, 10:30:48: a recorded move snapping the head out of a
    face-tracked -28 deg pitch. Strong energy in a beam ahead, the flag on in 2 of 16 reads."""
    return [ChipReading(FRONT, i in flagged, (0.0, 2.0e6),
                        (FRONT + 0.7, FRONT - math.radians(10))) for i in range(n)]


def test_motor_noise_while_the_head_moves_fast_never_stops_the_robot():
    d = BargeDetector(BargeConfig(face_window_s=0.0))
    actions, _ = _feed_moving(d, 0.0, _motor_noise(20), motion_age=0.1)
    assert DUCK not in actions and STOP not in actions
    # The same reads with the head still: the strong beam alone used to stop the robot.
    d = BargeDetector(BargeConfig(face_window_s=0.0))
    actions, _ = _feed_moving(d, 0.0, _motor_noise(20), motion_age=None)
    assert STOP in actions


def test_a_voice_while_the_head_moves_fast_still_stops_the_robot():
    voice = [ChipReading(FRONT, True, (5.0e5, 0.0), (FRONT, FRONT - 1.0))] * 20
    d = BargeDetector(BargeConfig(face_window_s=0.0))
    actions, _ = _feed_moving(d, 0.0, voice, motion_age=0.0)
    assert STOP in actions
    # ...but the flag over too little energy does not, while moving.
    weak = [ChipReading(FRONT, True, (5.0e4, 0.0), (FRONT, FRONT - 1.0))] * 20
    d = BargeDetector(BargeConfig(face_window_s=0.0))
    actions, _ = _feed_moving(d, 0.0, weak, motion_age=0.0)
    assert STOP not in actions


def test_the_guard_lets_go_once_the_head_has_been_still_for_the_hold():
    d = BargeDetector(BargeConfig())
    assert d.near_speech(_beams(4.0e5, 0.0), moving=False)
    assert not d.near_speech(_beams(4.0e5, 0.0), moving=True)
    d.feed(0.0, _beams(4.0e5, 0.0), True, None, motion_age=0.4)
    assert d.moving is True
    d.feed(0.1, _beams(4.0e5, 0.0), True, None, motion_age=0.6)
    assert d.moving is False


def _feed_moving(detector, start, readings, *, motion_age, step=0.055):
    actions, t = [], start
    for reading in readings:
        actions.append(detector.feed(t, reading, True, None, motion_age=motion_age))
        t += step
    return actions, t


def test_the_watcher_passes_the_heads_motion_to_the_decision():
    w, state, chip, ducker = _watcher(self_motion=lambda: 0.05)
    chip.reading = _motor_noise(1, flagged=())[0]
    _ticks(w, 0.0, 20)
    assert state.stops == 0 and not any(e.startswith("duck") for e in ducker.events)
    w2, state2, chip2, _d2 = _watcher(self_motion=lambda: None)
    chip2.reading = _motor_noise(1, flagged=())[0]
    _ticks(w2, 0.0, 20)
    assert state2.stops == 1


def test_a_robot_that_hears_itself_switches_barge_in_off_for_the_session():
    d = BargeDetector(BargeConfig())
    # A person who keeps saying "mm-hmm": a fifth of the reads, never enough to switch off.
    burst = [_near(), _near(), _quiet(), _quiet(), _quiet(), _quiet(), _quiet(), _quiet(),
             _quiet(), _quiet()]
    t = 0.0
    for _ in range(80):
        _, t = _feed(d, t, burst)
    assert not d.disabled
    d = BargeDetector(BargeConfig())
    heavy = [_near(), _near(), _quiet(), _quiet()]
    actions_all = []
    t = 0.0
    for _ in range(200):
        actions, t = _feed(d, t, heavy)
        actions_all += actions
        if d.disabled:
            break
    # An echo leaking through: half the reads hear "speech" while the voice stays ducked.
    # Over the limit once 10 s of the robot's speech have been read.
    assert d.disabled
    assert 10.0 <= t <= 11.0
    actions, _ = _feed(d, t, [_near()] * 20)
    assert all(a in (None, RELEASE) for a in actions)
    d.new_session()
    assert not d.disabled


# --- the duck ----------------------------------------------------------------------------

class _FakeRun:
    def __init__(self, node_id: int = 40, fail_set: int = 0):
        self.calls: list[list[str]] = []
        self.node_id = node_id
        self.fail_set = fail_set
        self.lock = threading.Lock()

    def __call__(self, argv, **_kwargs):
        with self.lock:
            self.calls.append(list(argv))
        if argv[0] == "pw-dump":
            objs = [{"id": 7, "info": {"props": {"node.name": "other"}}},
                    {"id": self.node_id, "info": {"props": {"node.name": "emori_voice.output"}}}]
            return SimpleNamespace(stdout=json.dumps(objs), returncode=0)
        if self.fail_set > 0:
            self.fail_set -= 1
            return SimpleNamespace(stdout="", returncode=1)
        return SimpleNamespace(stdout="", returncode=0)

    def volumes(self) -> list[str]:
        with self.lock:
            return [c[3] for c in self.calls if c[:2] == ["wpctl", "set-volume"]]


def _wait(predicate, timeout: float = 2.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_the_duck_sets_the_voice_stream_and_marks_it_until_restored(tmp_path):
    run = _FakeRun()
    marker = tmp_path / "barge_ducked"
    ducker = VoiceDucker(marker=str(marker), run=run)
    ducker.duck(0.6)
    assert _wait(lambda: run.volumes() == ["0.60"])
    assert ["wpctl", "set-volume", "40", "0.60"] in run.calls
    assert marker.exists() and ducker.ducked
    ducker.restore()
    assert _wait(lambda: run.volumes() == ["0.60", "1.00"])
    assert _wait(lambda: not marker.exists())
    assert not ducker.ducked
    ducker.close()
    assert run.volumes()[-1] == "1.00"


def test_a_failed_wpctl_looks_the_node_up_again_and_retries(tmp_path):
    run = _FakeRun(fail_set=1)
    ducker = VoiceDucker(marker=str(tmp_path / "m"), run=run)
    ducker.duck(0.6)
    assert _wait(lambda: run.volumes().count("0.60") == 2, timeout=3.0)
    assert sum(c[0] == "pw-dump" for c in run.calls) == 2
    ducker.close()


def test_no_voice_node_never_raises(tmp_path):
    def run(argv, **_kwargs):
        if argv[0] == "pw-dump":
            return SimpleNamespace(stdout="[]", returncode=0)
        raise AssertionError("no wpctl without a node")

    ducker = VoiceDucker(marker=str(tmp_path / "m"), run=run)
    assert ducker.restore_now() is False
    ducker.duck(0.6)
    ducker.close()


def test_a_duck_left_by_a_dead_run_is_undone_at_start(tmp_path):
    marker = tmp_path / "barge_ducked"
    marker.write_text("emori_voice.output\n", encoding="utf-8")
    run = _FakeRun()
    assert undo_leftover_duck(str(marker), run=run) is True
    assert run.volumes() == ["1.00"]
    assert not marker.exists()


def test_nothing_left_behind_costs_nothing(tmp_path):
    run = _FakeRun()
    assert undo_leftover_duck(str(tmp_path / "absent"), run=run) is False
    assert run.calls == []


# --- the watcher -------------------------------------------------------------------------

def test_the_beam_azimuths_are_read_only_when_a_beam_could_count(monkeypatch):
    # The chip's one control endpoint also carries the host's USB audio set-up: a third
    # polled read on every tick starved it and killed the robot's audio (2026-12-13).
    chip = barge_in.ChipSpeech.__new__(barge_in.ChipSpeech)
    calls = []

    def floats(resid, cmd, count):
        calls.append(cmd)
        if cmd == barge_in._DOA_CMD:
            return (FRONT, 1.0)
        if cmd == barge_in._ENERGY_CMD:
            return energy
        return (FRONT, FRONT, FRONT, FRONT)

    monkeypatch.setattr(chip, "_floats", floats, raising=False)
    energy = (0.0, 5.0e3, 0.0, 0.0)
    r = chip.read_all(azimuth_floor=1.0e4)
    assert barge_in._AZIMUTH_CMD not in calls and r.azimuths is None
    calls.clear()
    energy = (2.0e4, 0.0, 0.0, 0.0)
    r = chip.read_all(azimuth_floor=1.0e4)
    assert barge_in._AZIMUTH_CMD in calls and r.azimuths == (FRONT, FRONT)


def test_each_retry_waits_so_the_chip_is_not_polled_back_to_back(monkeypatch):
    chip = barge_in.ChipSpeech.__new__(barge_in.ChipSpeech)
    answers = iter([bytes([barge_in._STATUS_RETRY])] * 3 + [bytes([0]) + b"\x00" * 8])

    class _Dev:
        def ctrl_transfer(self, *a):
            return next(answers)

    class _Util:
        CTRL_IN = CTRL_TYPE_VENDOR = CTRL_RECIPIENT_DEVICE = 0

        @staticmethod
        def build_request_type(*a):
            return 0

    monkeypatch.setattr(chip, "_open", lambda: _Dev(), raising=False)
    monkeypatch.setattr(chip, "_usb", SimpleNamespace(util=_Util), raising=False)
    sleeps = []
    monkeypatch.setattr(barge_in.time, "sleep", lambda s: sleeps.append(s))
    assert chip._floats(1, 2, 2) == (0.0, 0.0)
    assert sleeps == [barge_in._USB_RETRY_PAUSE_S] * 3


def test_the_watcher_tells_the_chip_the_lowest_energy_that_could_count():
    class _FloorChip(_Chip):
        def read_all(self, azimuth_floor=0.0):
            self.floor = azimuth_floor
            return super().read_all()

    chip = _FloorChip()
    w = BargeWatcher(ON, session_live=lambda: True, robot_speaking=lambda: True,
                     send_stop=lambda: None, config=BargeConfig(), chip=chip, ducker=_Ducker(),
                     vad=_Speech())
    w.tick(0.0)
    assert chip.floor == 1.0e4


class _Chip:
    def __init__(self):
        self.reading: ChipReading | None = _quiet()
        self.reads = 0

    def read_all(self):
        self.reads += 1
        return self.reading


class _Speech:
    """The speech gate's double: ``speech`` answers ``heard`` (True, False or None)."""

    def __init__(self, heard=True):
        self.heard = heard
        self.active: list[bool] = []

    def set_active(self, active):
        self.active.append(active)

    def speech(self, now=None):
        return self.heard

    def status(self):
        return {"available": self.heard is not None}


class _Ducker:
    def __init__(self):
        self.events: list[str] = []
        self._ducked = False
        self.base = 1.0

    def set_base(self, volume):
        self.events.append(f"base {volume}")
        self.base = volume

    @property
    def ducked(self):
        return self._ducked

    def duck(self, volume):
        self.events.append(f"duck {volume}")
        self._ducked = True

    def restore(self):
        self.events.append("restore")
        self._ducked = False

    def close(self):
        self.events.append("close")
        self._ducked = False


def _watcher(mode=ON, page_can_stop=True, **kw):
    state = SimpleNamespace(live=True, voice=True, stops=0, dropped=0)

    def send_stop():
        state.stops += 1

    def drop_stop():
        state.dropped += 1

    chip, ducker = _Chip(), _Ducker()
    w = BargeWatcher(mode, session_live=lambda: state.live, robot_speaking=lambda: state.voice,
                     send_stop=kw.pop("send_stop", send_stop), drop_stop=drop_stop,
                     face_age=kw.pop("face_age", lambda: 1.0),
                     config=kw.pop("config", BargeConfig()), chip=chip, ducker=ducker,
                     vad=kw.pop("vad", _Speech()), **kw)
    if page_can_stop:
        w.on_page_stage("caps", {"type": "pokamind_emori_dbg", "stage": "caps", "endAck": 1,
                                 "reprompt": 1, "barge": 1})
    return w, state, chip, ducker


def _ticks(w, start, n, step=0.055):
    actions, t = [], start
    for _ in range(n):
        actions.append(w.tick(t))
        t += step
    return actions, t


def test_on_it_ducks_then_asks_the_page_to_stop():
    w, state, chip, ducker = _watcher()
    _, t = _ticks(w, 0.0, 3)
    chip.reading = _near()
    actions, t = _ticks(w, t, 20)
    assert DUCK in actions and STOP in actions
    assert state.stops == 1
    assert "duck 0.6" in ducker.events
    # The page stopped the reply: the voice ends and the volume comes back up.
    state.voice = False
    chip.reading = _quiet()
    _ticks(w, t, 12)
    assert ducker.events[-1] == "restore"
    assert not ducker.ducked


def test_a_page_that_ignores_the_stop_gets_the_voice_back_after_the_grace():
    w, state, chip, ducker = _watcher()
    chip.reading = _near()
    _, t = _ticks(w, 0.0, 20)
    assert state.stops == 1 and ducker.ducked
    chip.reading = _quiet()
    _, t = _ticks(w, t, int(2.5 / 0.055))
    assert ducker.ducked            # still inside the grace, voice still playing
    _, t = _ticks(w, t, int(1.0 / 0.055))
    assert not ducker.ducked
    chip.reading = _near()
    _, t = _ticks(w, t, 20)
    assert state.stops == 1         # one stop per reply


def test_observe_decides_and_touches_nothing():
    w, state, chip, ducker = _watcher(OBSERVE)
    chip.reading = _near()
    actions, _ = _ticks(w, 0.0, 20)
    assert DUCK in actions and STOP in actions
    assert state.stops == 0
    assert ducker.events == []


def test_on_does_nothing_until_the_page_says_it_can_stop_a_reply():
    w, state, chip, ducker = _watcher(page_can_stop=False)
    chip.reading = _near()
    actions, t = _ticks(w, 0.0, 20)
    assert DUCK in actions and STOP in actions     # decided and logged ...
    assert state.stops == 0                          # ... but no stop
    assert not any(e.startswith("duck") for e in ducker.events)   # and no dip
    # A page without barge_v1 (or an older build) answers caps without `barge`.
    w.on_page_stage("caps", {"stage": "caps", "endAck": 1, "reprompt": 1})
    assert w.status()["page_can_stop"] is False
    w.on_page_stage("caps", {"stage": "caps", "endAck": 1, "reprompt": 1, "barge": 1})
    assert w.status()["page_can_stop"] is True


def test_a_barge_the_page_skips_brings_the_voice_straight_back():
    w, state, chip, ducker = _watcher()
    chip.reading = _near()
    _, t = _ticks(w, 0.0, 20)
    assert state.stops == 1 and ducker.ducked
    w.on_page_stage("barge-skipped", {"stage": "barge-skipped", "why": "intro"})
    assert not ducker.ducked
    assert w.status()["skipped_by_page"] == 1
    w.on_page_stage("barge-cut", {"stage": "barge-cut", "heard": 7})
    assert w.status()["cut_by_page"] == 1


def test_the_speech_api_relays_only_the_barge_stages(monkeypatch):
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    from emori_adapter.hostapp import speech_api

    seen = []
    app = FastAPI()
    speech_api.mount(app, tts=None, stt=None, on_barge_stage=lambda st, body: seen.append((st, body.get("barge"))))
    client = TestClient(app)
    for stage in ("caps", "barge-cut", "barge-skipped", "opening-intro-first-play", "vad"):
        client.post("/api/emori-debug", json={"type": "pokamind_emori_dbg", "stage": stage, "barge": 1})
    client.post("/api/emori-debug", json={"type": "other", "stage": "caps", "barge": 1})
    assert seen == [("caps", 1), ("barge-cut", 1), ("barge-skipped", 1)]


def test_no_reading_outside_a_live_roleplay_or_while_the_robot_is_quiet():
    w, state, chip, ducker = _watcher()
    state.live = False
    _ticks(w, 0.0, 20)
    assert chip.reads == 0
    state.live, state.voice = True, False
    _ticks(w, 2.0, 20)
    assert chip.reads == 0


def test_a_pause_between_sentences_is_still_the_same_reply():
    w, state, chip, ducker = _watcher()
    chip.reading = _near()
    _, t = _ticks(w, 0.0, 4)
    assert ducker.ducked
    state.voice = False               # 0.3 s between two sentences
    actions, t = _ticks(w, t, 5)
    assert RELEASE not in actions
    state.voice = True
    actions, t = _ticks(w, t, 10)
    assert STOP in actions


def test_the_session_ending_drops_an_uncollected_stop_and_restores():
    w, state, chip, ducker = _watcher()
    chip.reading = _near()
    _, t = _ticks(w, 0.0, 20)
    assert state.stops == 1
    state.live = False
    w.tick(t)
    assert state.dropped == 1
    assert not ducker.ducked
    state.live = True
    w.tick(t + 0.1)
    assert w.counters.sessions == 2


def test_a_stop_that_cannot_be_queued_restores_the_voice():
    def send_stop():
        raise RuntimeError("slot")

    w, state, chip, ducker = _watcher(send_stop=send_stop)
    chip.reading = _near()
    _ticks(w, 0.0, 20)
    assert not ducker.ducked


def test_status_reports_mode_and_counts():
    w, state, chip, ducker = _watcher()
    chip.reading = _near()
    _ticks(w, 0.0, 20)
    st = w.status()
    assert st["mode"] == ON and st["stops"] == 1 and st["ducks"] == 1
    assert st["last"]["action"] == STOP


def test_off_starts_no_thread():
    w, *_ = _watcher(OFF)
    w.start()
    assert w._thread is None
    w.stop()


@pytest.mark.parametrize("raw,expected", [("", ON), ("off", OFF), (" Off ", OFF), ("0", OFF),
                                          ("false", OFF), ("no", OFF), ("on", ON), (" ON ", ON),
                                          ("observe", OBSERVE), ("yes", ON), ("1", ON)])
def test_barge_in_is_on_unless_turned_off(monkeypatch, raw, expected):
    monkeypatch.setenv("EMORI_BARGE_IN", raw)
    assert barge_mode() == expected


def test_tuning_values_out_of_range_fall_back(monkeypatch):
    monkeypatch.setenv("EMORI_BARGE_STOP_SPAN_S", "0.8")
    monkeypatch.setenv("EMORI_BARGE_GAP_S", "nonsense")
    monkeypatch.setenv("EMORI_BARGE_DUCK_VOLUME", "4")
    cfg = BargeConfig.from_env()
    assert cfg.stop_span_s == 0.8
    assert cfg.gap_s == BargeConfig().gap_s
    assert cfg.duck_volume == BargeConfig().duck_volume


# --- the hub wiring ----------------------------------------------------------------------

def _driver():
    queued: list[str] = []
    d = SimpleNamespace(tracker=SimpleNamespace(active=True), end_requested_at=None)
    d.enqueue_cmd_if_empty = lambda cmd: (queued.append(cmd), True)[1]
    d.pop_cmd = lambda only=None: queued.pop() if queued and (only is None or queued[-1] in only) else None
    return d, queued


def test_the_hub_builds_nothing_when_off(monkeypatch):
    monkeypatch.setenv("EMORI_BARGE_IN", "off")
    d, _ = _driver()
    assert server._build_barge(d, SimpleNamespace(active=False), lambda: None) is None


def test_the_hub_needs_the_voice_link(monkeypatch):
    monkeypatch.setenv("EMORI_BARGE_IN", "on")
    d, _ = _driver()
    assert server._build_barge(d, None, lambda: None) is None


def test_the_hub_listens_only_in_a_live_roleplay_and_queues_an_advisory_verb(monkeypatch):
    monkeypatch.setenv("EMORI_BARGE_IN", "on")
    d, queued = _driver()
    voice = SimpleNamespace(active=True)
    w = server._build_barge(d, voice, lambda: 1.0)
    assert isinstance(w, BargeWatcher) and w.mode == ON
    assert w.session_live() is True
    d.end_requested_at = 12.0
    assert w.session_live() is False          # the goodbye and summary are never cut
    d.end_requested_at = None
    d.tracker.active = False
    assert w.session_live() is False          # an add-on mode
    assert w.robot_speaking() is True
    w.send_stop()
    assert queued == ["barge"]
    w.drop_stop()
    assert queued == []


def test_the_session_shell_relays_the_verb_to_the_frame():
    assert "d.cmd==='barge'" in pages.SESSION_HTML
    assert "emoriCmd('barge')" in pages.SESSION_HTML
    assert barge_in.BARGE_CMD == "barge"


# --- the quieter voice and the episode log (2026-12-11) ------------------------------------

def test_on_plays_the_voice_at_voice_volume_and_dips_relative_to_it():
    w, state, chip, ducker = _watcher()
    w.start()
    w.stop()
    assert ducker.events[:2] == ["base 1.0", "restore"]
    assert w._duck_level() == 0.6


def test_observe_never_touches_the_volume():
    w, state, chip, ducker = _watcher(OBSERVE)
    w.start()
    w.stop()
    assert not any(e.startswith("base") for e in ducker.events)


def test_voice_volume_comes_from_the_env_and_is_bounded(monkeypatch):
    monkeypatch.setenv("EMORI_BARGE_VOICE_VOLUME", "0.8")
    monkeypatch.setenv("EMORI_BARGE_STOP_SPEECH_S", "0.7")
    cfg = BargeConfig.from_env()
    assert cfg.voice_volume == 0.8 and cfg.stop_min_speech_s == 0.7
    monkeypatch.setenv("EMORI_BARGE_VOICE_VOLUME", "0.05")
    assert BargeConfig.from_env().voice_volume == BargeConfig().voice_volume


def test_the_ducker_restores_to_its_base_and_shuts_down_at_full_volume():
    calls = []

    def run(args, **_kw):
        if args[0] == "pw-dump":
            return SimpleNamespace(stdout=json.dumps([{"id": 40, "info": {"props": {
                "node.name": "emori_voice.output"}}}]), returncode=0)
        calls.append(args[-1])
        return SimpleNamespace(stdout="", returncode=0)

    d = VoiceDucker(marker=None, run=run)
    d.set_base(0.75)
    assert d._apply(0.75)
    assert not d.ducked
    d.set_target(0.45)
    assert d.ducked
    d.restore()
    assert d._target == 0.75
    assert d.restore_now()
    assert calls[-1] == "1.00"


def test_each_duck_is_logged_with_its_reads_numbers_only(caplog):
    w, state, chip, ducker = _watcher()
    caplog.set_level(logging.WARNING, logger="emori.hostapp.barge_in")
    _, t = _ticks(w, 0.0, 3)
    chip.reading = _near()
    _, t = _ticks(w, t, 20)
    lines = [r.getMessage() for r in caplog.records if "[BARGE] episode" in r.getMessage()]
    assert len(lines) == 1 and lines[0].startswith("[BARGE] episode stop near_rate=")
    assert " face=1.0 " in lines[0]
    reads = lines[0].split(" ", 6)[6].split()
    assert len(reads) >= 17
    # +t/angle/flag/beam0/beam1/az0/az1/near/moving
    assert all(len(r.split("/")) == 10 for r in reads)
    # a backchannel: logged as a release
    w2, _s2, chip2, _d2 = _watcher()
    caplog.clear()
    chip2.reading = _near()
    _, t2 = _ticks(w2, 0.0, 5)
    chip2.reading = _quiet()
    _ticks(w2, t2, 12)
    assert any("[BARGE] episode release" in r.getMessage() for r in caplog.records)


# --- the speech gate (2026-12-14): only speech may dip or stop the robot ---------------------

def test_a_sound_ahead_that_is_not_speech_never_ducks_or_stops(caplog):
    # A chair dragged in front of the robot: the chip reads speech energy ahead with its flag
    # on, the speech detector hears no speech.
    w, state, chip, ducker = _watcher(vad=_Speech(False))
    _, t = _ticks(w, 0.0, 3)
    chip.reading = _near()
    with caplog.at_level(logging.WARNING, logger="emori.hostapp.barge_in"):
        actions, t = _ticks(w, t, 40)
    assert DUCK not in actions and STOP not in actions
    assert state.stops == 0 and not any(e.startswith("duck") for e in ducker.events)
    assert w.counters.not_speech == 1                     # one run, logged once
    assert sum("is not speech" in r.getMessage() for r in caplog.records) == 1
    assert w.detector.near_rate == 0.0                    # the self-check never sees it either


def test_speech_ahead_still_ducks_then_stops():
    w, state, chip, ducker = _watcher(vad=_Speech(True))
    _, t = _ticks(w, 0.0, 3)
    chip.reading = _near()
    actions, _ = _ticks(w, t, 20)
    assert DUCK in actions and STOP in actions and state.stops == 1


def test_speech_without_the_chip_hearing_it_ahead_does_nothing():
    # Someone talking beside the robot: the detector hears speech, the chip puts it off-front.
    w, state, chip, ducker = _watcher(vad=_Speech(True))
    chip.reading = _quiet()
    actions, _ = _ticks(w, 0.0, 30)
    assert not any(actions)


def test_no_speech_gate_running_means_no_barge_in(caplog):
    w, state, chip, ducker = _watcher(vad=_Speech(None))
    _, t = _ticks(w, 0.0, 3)
    chip.reading = _near()
    with caplog.at_level(logging.WARNING, logger="emori.hostapp.barge_in"):
        actions, _ = _ticks(w, t, 30)
    assert not any(actions) and state.stops == 0
    assert w.counters.no_speech_gate == 1
    assert any("speech gate is not running" in r.getMessage() for r in caplog.records)


def test_the_gate_runs_only_while_a_session_is_live():
    vad = _Speech(True)
    w, state, chip, ducker = _watcher(vad=vad)
    _ticks(w, 0.0, 2)
    state.live = False
    _ticks(w, 1.0, 2)
    state.live = True
    _ticks(w, 2.0, 2)
    w.stop()
    assert vad.active == [True, False, True, False]


def test_a_gate_that_turns_speech_on_mid_run_counts_from_then():
    vad = _Speech(False)
    w, state, chip, ducker = _watcher(vad=vad)
    chip.reading = _near()
    actions, t = _ticks(w, 0.0, 10)
    assert not any(actions)
    vad.heard = True                                       # the person's words reach the mic
    actions, _ = _ticks(w, t, 25)
    assert actions.index(DUCK) <= 2 and STOP in actions


def test_the_status_reports_the_gate():
    w, *_ = _watcher(vad=_Speech(True))
    assert w.status()["speech_gate"] == {"available": True}
    off = BargeWatcher(ON, session_live=lambda: True, robot_speaking=lambda: True,
                       send_stop=lambda: None, config=BargeConfig(vad="off"), chip=_Chip(),
                       ducker=_Ducker())
    assert off.vad is None and off.status()["speech_gate"] == "off"


def test_the_gate_is_on_by_default_and_can_be_turned_off(monkeypatch):
    assert BargeConfig().vad == "silero" and BargeConfig().voice_volume == 1.0
    monkeypatch.setenv("EMORI_BARGE_VAD", "off")
    assert BargeConfig.from_env().vad == "off"
    monkeypatch.setenv("EMORI_BARGE_VAD", "nonsense")
    assert BargeConfig.from_env().vad == "silero"
    monkeypatch.setenv("EMORI_BARGE_VAD", "silero")
    monkeypatch.setenv("EMORI_BARGE_VAD_THRESHOLD", "0.7")
    monkeypatch.setenv("EMORI_BARGE_VAD_FRAMES", "3")
    monkeypatch.setenv("EMORI_BARGE_VAD_WINDOW_S", "0.4")
    cfg = BargeConfig.from_env()
    assert (cfg.vad_threshold, cfg.vad_min_frames, cfg.vad_window_s) == (0.7, 3, 0.4)


def test_with_the_gate_off_the_chip_alone_decides():
    w, state, chip, ducker = _watcher(config=BargeConfig(vad="off"), vad=_Speech(False))
    assert w.vad is None
    chip.reading = _near()
    actions, _ = _ticks(w, 0.0, 20)
    assert DUCK in actions and STOP in actions
