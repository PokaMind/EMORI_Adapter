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
    actions, t = _feed(d, 0.0, [_near()] * 6 + [_quiet()] * 18)    # gap_s 0.5, duck_hold_s 1.0
    assert actions.count(DUCK) == 1
    assert actions.count(RELEASE) == 1
    assert STOP not in actions
    assert d.state == BargeDetector.LISTEN
    # The dip lasts duck_hold_s from the read that earned it, not just gap_s past the last word.
    assert (actions.index(RELEASE) - actions.index(DUCK)) * 0.055 >= 1.0 - 1e-9


def test_a_duck_holds_long_enough_for_the_chip_to_hear_the_person_at_the_lower_level():
    # Live, robot 1, 2026-12-14: the duck went down 0.28-0.34 s after its read (the speech
    # gate) and came back up 0.5 s after the last near read, so the chip heard almost nothing
    # at the lower level. Two near reads, then the robot's loud syllables mask the person for
    # 0.6 s (zero energy), then the person is heard again: one run, and it stops.
    d = BargeDetector(BargeConfig())
    actions, _ = _feed(d, 0.0, [_near()] * 3 + [_quiet()] * 11 + [_near()] * 12)
    assert DUCK in actions and RELEASE not in actions and STOP in actions
    # The rule before: released inside the masked stretch, then a fresh run from scratch.
    d = BargeDetector(BargeConfig(duck_hold_s=0.0))
    actions, _ = _feed(d, 0.0, [_near()] * 3 + [_quiet()] * 11 + [_near()] * 12)
    assert RELEASE in actions and actions.index(RELEASE) < 14
    # A word and nothing after it still comes back up, just not before the hold.
    d = BargeDetector(BargeConfig())
    actions, _ = _feed(d, 0.0, [_near()] * 2 + [_quiet()] * 25)
    assert actions.count(RELEASE) == 1 and STOP not in actions
    assert actions.index(RELEASE) * 0.055 >= 0.055 + 1.0 - 1e-9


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


def test_a_face_seen_as_the_reply_began_counts_for_the_whole_reply():
    # Live, robot 1, 2026-12-14: the face was last seen just after a reply began (a recorded
    # move then took the camera off the learner) and the owner's interruptions 7-13 s later
    # were refused. Seen at most face_reply_s (3 s) before the reply began, or during it:
    # it counts for that reply.
    d = BargeDetector(BargeConfig())
    actions = [d.feed(0.055 * i, _near(), True, 12.0, reply_age=12.4 + 0.055 * i)
               for i in range(20)]
    assert DUCK in actions and STOP in actions
    # Last seen 4 s before this reply began: not this exchange's face.
    d = BargeDetector(BargeConfig())
    actions = [d.feed(0.055 * i, _near(), True, 14.0, reply_age=10.0) for i in range(20)]
    assert actions == [None] * 20 and d.face_blocks == 1
    # A long reply: a face older than face_reply_max_s (30 s) never counts this way.
    d = BargeDetector(BargeConfig())
    actions = [d.feed(0.055 * i, _near(), True, 31.0, reply_age=32.0) for i in range(20)]
    assert actions == [None] * 20
    # Never a face this session: still refused; no reply known: the 3 s rule alone.
    d = BargeDetector(BargeConfig())
    assert [d.feed(0.055 * i, _near(), True, None, reply_age=5.0) for i in range(20)] == [None] * 20
    d = BargeDetector(BargeConfig())
    assert [d.feed(0.055 * i, _near(), True, 12.0) for i in range(20)] == [None] * 20
    # face_reply_s 0: the rule before.
    d = BargeDetector(BargeConfig(face_reply_s=0.0))
    actions = [d.feed(0.055 * i, _near(), True, 12.0, reply_age=12.4) for i in range(20)]
    assert actions == [None] * 20


def test_the_watcher_times_each_reply_from_its_first_voice():
    # The face is seen once, 0.5 s into a reply; the robot talks on for 10 s while the camera is
    # off the learner, who then interrupts: it stops. The next reply (after 4 s of quiet, the
    # learner's turn) has not seen the face, now 14 s old: refused.
    clock = {"t": 0.0}
    w, state, chip, ducker = _watcher(face_age=lambda: max(0.0, clock["t"] - 0.5))

    def reading(t):
        clock["t"] = t
        state.voice = not 12.0 <= t < 16.0
        return _near() if 10.0 <= t < 12.0 or t >= 16.5 else _quiet()

    acts = _script(w, chip, 19.0, reading)
    first = [a for t, a in acts if t < 12.0]
    later = [a for t, a in acts if t >= 16.0]
    assert DUCK in first and STOP in first and state.stops == 1
    assert DUCK not in later and STOP not in later
    assert w.counters.face_blocked == 1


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
    assert len(lines) == 1
    assert lines[0].startswith("[BARGE] speech ahead (direction 90 deg) but no face for 12.0 s "
                               "(reply 0.")
    assert "s in, head still): not ducking reads=" in lines[0]
    # ...with the run's reads, as an episode logs them (+t/angle/flag/.../near/moving/speech)
    reads = lines[0].split("reads=", 1)[1].split()
    assert reads and all(len(r.split("/")) == 10 for r in reads)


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
    """The speech gate's double: every frame is speech (``heard`` True), none is (False), or
    the detector is not running (None); it has always heard up to ``now``."""

    def __init__(self, heard=True):
        self.heard = heard
        self.active: list[bool] = []

    def set_active(self, active):
        self.active.append(active)

    def speech_count(self, t0, t1, now):
        if self.heard is None:
            return None
        return (99 if self.heard else 0), now

    def status(self):
        return {"available": self.heard is not None}


class _Timeline(_Speech):
    """The speech gate as Silero behaves on the robot: 32 ms frames, speech frames from 0.2 s
    after a voice starts (in the chip's time) to 0.15 s after it ends, heard ``behind`` s
    late. ``voices``: (start, end) of each voice, anyone's, anywhere in the room."""

    LAG, HANG, FRAME = 0.2, 0.15, 0.032

    def __init__(self, voices=(), behind=0.03):
        super().__init__(True)
        self.voices = list(voices)
        self.behind = behind

    def speech_count(self, t0, t1, now):
        heard_to = now - self.behind
        if self.behind > 0.5:
            return None                      # stale: not running
        hits, k = 0, math.ceil(t0 / self.FRAME)
        while k * self.FRAME <= min(t1, heard_to):
            f = k * self.FRAME
            if any(s + self.LAG <= f <= e + self.HANG for s, e in self.voices):
                hits += 1
            k += 1
        return hits, heard_to


def _side(deg: float = 40.0) -> ChipReading:
    """Someone talking off to the side: the flag on, the overall direction ``deg`` away."""
    a = FRONT + math.radians(deg)
    return ChipReading(angle=a, speech=True, energies=(2.0e5, 0.0), azimuths=(a, a))


def _script(w, chip, until, reading_at, step=0.055, start=0.0):
    """Tick from ``start`` to ``until``, the chip reading ``reading_at(t)``; (t, action) list."""
    out, t = [], start
    while t < until:
        chip.reading = reading_at(t)
        a = w.tick(t)
        if a:
            out.append((round(t, 3), a))
        t += step
    return out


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
    # The watcher's own tests run with an instant speech detector; the talk-elsewhere look-ahead
    # (free on the robot, where Silero's verdict comes later than it) has its own tests below.
    default = (BargeConfig(vad_elsewhere_ahead_s=0.0) if "vad" not in kw else BargeConfig())
    w = BargeWatcher(mode, session_live=lambda: state.live, robot_speaking=lambda: state.voice,
                     send_stop=kw.pop("send_stop", send_stop), drop_stop=drop_stop,
                     face_age=kw.pop("face_age", lambda: 1.0),
                     config=kw.pop("config", default), chip=chip, ducker=ducker,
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


def test_the_chip_is_read_through_the_robots_pauses_where_it_hears_best():
    # Live, robot 1, 2026-12-14: the owner began talking 0.6-0.7 s into a 0.9-1.3 s pause
    # between two sentences, and the watcher stopped reading 0.7 s into it. Now a pause up to
    # speaking_hold_s (1.6 s) is read like the speech around it: the interruption ducks and
    # stops inside the pause (the page then drops the rest of the reply).
    w, state, chip, ducker = _watcher()

    def reading(t):
        state.voice = not 1.0 <= t < 2.4          # a 1.4 s pause
        return _near() if 1.4 <= t < 2.4 else _quiet()

    acts = _script(w, chip, 2.5, reading)
    assert [a for _t, a in acts] == [DUCK, STOP]
    assert all(1.4 <= t < 2.4 for t, _a in acts) and state.stops == 1
    # The rule before (0.5 s): deaf from 0.7 s into the pause -- a duck, then a release with
    # the person still talking, exactly as live (A1 and A5, 2026-12-14).
    w, state, chip, ducker = _watcher(config=BargeConfig(vad_elsewhere_ahead_s=0.0,
                                                         speaking_hold_s=0.5))
    assert [a for _t, a in _script(w, chip, 2.5, reading)] == [DUCK, RELEASE]


def test_after_the_hold_the_reply_is_over_and_nothing_is_read():
    w, state, chip, ducker = _watcher()
    _, t = _ticks(w, 0.0, 4)
    state.voice = False
    before = chip.reads
    _, t = _ticks(w, t, int(1.4 / 0.055))
    assert chip.reads >= before + 20           # still the same reply: read on
    _, t = _ticks(w, t, 10)                    # past speaking_hold_s (1.6 s)
    reads = chip.reads
    _ticks(w, t, 30)
    assert chip.reads == reads                 # the reply is over: no more reads


def test_reads_in_the_robots_pauses_never_count_for_the_self_check():
    # The self-check asks whether the robot hears ITSELF; in a pause there is no voice to hear,
    # and the person talking there (now read) must not switch barge-in off.
    d = BargeDetector(BargeConfig(selfcheck_speech_s=1.0))
    for i in range(100):
        d.feed(0.055 * i, _near(), True, 1.0, voice=False)
    assert d.near_rate == 0.0 and not d.disabled
    d = BargeDetector(BargeConfig(selfcheck_speech_s=1.0))
    for i in range(100):
        d.feed(0.055 * i, _near(), True, 1.0, voice=True)
    assert d.disabled                            # the robot's own voice still counts


def test_the_learner_talking_in_every_pause_does_not_switch_barge_in_off():
    w, state, chip, ducker = _watcher(vad=_Speech(False))     # nobody's speech is confirmed

    def reading(t):
        state.voice = (t % 4.0) < 2.6             # 2.6 s sentences, 1.4 s pauses (35 %)
        return _quiet() if state.voice else _near()

    _script(w, chip, 40.0, reading)
    assert not w.detector.disabled and w.counters.disabled_sessions == 0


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


def test_the_reply_pause_duck_and_face_settings(monkeypatch):
    d = BargeConfig()
    assert (d.speaking_hold_s, d.duck_hold_s, d.face_reply_s, d.face_reply_max_s,
            d.reply_gap_s) == (1.6, 1.0, 3.0, 30.0, 3.0)
    monkeypatch.setenv("EMORI_BARGE_SPEAKING_HOLD_S", "0.5")
    monkeypatch.setenv("EMORI_BARGE_DUCK_HOLD_S", "0")
    monkeypatch.setenv("EMORI_BARGE_FACE_REPLY_S", "0")
    monkeypatch.setenv("EMORI_BARGE_FACE_REPLY_MAX_S", "20")
    monkeypatch.setenv("EMORI_BARGE_REPLY_GAP_S", "5")
    cfg = BargeConfig.from_env()
    assert (cfg.speaking_hold_s, cfg.duck_hold_s, cfg.face_reply_s, cfg.face_reply_max_s,
            cfg.reply_gap_s) == (0.5, 0.0, 0.0, 20.0, 5.0)
    monkeypatch.setenv("EMORI_BARGE_SPEAKING_HOLD_S", "9")       # out of range
    monkeypatch.setenv("EMORI_BARGE_DUCK_HOLD_S", "-1")
    cfg = BargeConfig.from_env()
    assert (cfg.speaking_hold_s, cfg.duck_hold_s) == (1.6, 1.0)


def test_a_voice_exactly_at_the_edge_counts_on_both_sides():
    # The chip's directions are float32: 12 deg off read 11.9999 on one side and 12.0001 on
    # the other (live, 2026-12-14: 78 deg counted, 102 deg did not).
    import struct

    def f32(x):
        return struct.unpack("<f", struct.pack("<f", x))[0]

    d = BargeDetector(BargeConfig())
    for deg in (12.0, -12.0):
        a = f32(FRONT + math.radians(deg))
        assert d.near_speech(_beams(5.0e5, 0.0, az0=a, flag=True, angle=a)), deg
    for deg in (12.5, -12.5):
        a = f32(FRONT + math.radians(deg))
        assert not d.near_speech(_beams(5.0e5, 0.0, az0=a, flag=True, angle=a)), deg
    for deg in (30.0, -30.0):                  # the beam's own azimuth, the same way
        az = f32(FRONT + math.radians(deg))
        assert d.near_speech(_beams(5.0e5, 0.0, az0=az, flag=True)), deg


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
    # how far into the reply its first near read came, and when (UTC, to the millisecond)
    head = lines[0].split()
    assert head[6].startswith("reply=0.1") and head[7].startswith("at=") and len(head[7]) == 15
    reads = lines[0].split(" ", 8)[8].split()
    assert len(reads) >= 17
    # +t/angle/flag/beam0/beam1/az0/az1/near/moving/speech
    assert all(len(r.split("/")) == 10 for r in reads)
    # a backchannel: logged as a release once the reads after it are in (did they go on?)
    w2, _s2, chip2, _d2 = _watcher()
    caplog.clear()
    chip2.reading = _near()
    _, t2 = _ticks(w2, 0.0, 5)
    chip2.reading = _quiet()
    _, t2 = _ticks(w2, t2, 25)
    assert not any("[BARGE] episode" in r.getMessage() for r in caplog.records)
    _ticks(w2, t2, 30)
    lines = [r.getMessage() for r in caplog.records if "[BARGE] episode" in r.getMessage()]
    assert len(lines) == 1 and lines[0].startswith("[BARGE] episode release(gap) ")
    tail = lines[0].split(" | ", 1)[1].split()
    assert len(tail) == 27 and all(r.split("/")[7] == "0" for r in tail)


def test_a_duck_right_after_a_release_logs_both_episodes(caplog):
    w, state, chip, ducker = _watcher()
    caplog.set_level(logging.WARNING, logger="emori.hostapp.barge_in")
    chip.reading = _near()
    _, t = _ticks(w, 0.0, 3)
    chip.reading = _quiet()
    _, t = _ticks(w, t, 22)                    # released (duck_hold_s), after-roll running
    chip.reading = _near()
    _, t = _ticks(w, t, 3)                     # ducks again inside the after-roll
    chip.reading = _quiet()
    _ticks(w, t, 60)
    lines = [r.getMessage() for r in caplog.records if "[BARGE] episode" in r.getMessage()]
    assert [line.split()[2] for line in lines] == ["release(gap)", "release(gap)"]
    assert w.counters.ducks == 2


def test_the_end_of_a_session_writes_an_open_episode(caplog):
    w, state, chip, ducker = _watcher()
    caplog.set_level(logging.WARNING, logger="emori.hostapp.barge_in")
    chip.reading = _near()
    _, t = _ticks(w, 0.0, 3)
    chip.reading = _quiet()
    _, t = _ticks(w, t, 22)                    # released, inside its after-roll
    state.live = False
    w.tick(t)
    assert sum("[BARGE] episode release" in r.getMessage() for r in caplog.records) == 1


def test_a_robot_pause_past_the_hold_shows_in_the_log_as_q(caplog):
    w, state, chip, ducker = _watcher()
    caplog.set_level(logging.WARNING, logger="emori.hostapp.barge_in")
    chip.reading = _near()
    _, t = _ticks(w, 0.0, 3)
    state.voice = False                         # the reply ends while the voice is ducked
    chip.reading = _quiet()
    _ticks(w, t, 60)
    lines = [r.getMessage() for r in caplog.records if "[BARGE] episode" in r.getMessage()]
    assert len(lines) == 1 and lines[0].rstrip().endswith("/q")
    assert lines[0].startswith("[BARGE] episode release(gap) ")   # the run ended before the voice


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
    lines = [r.getMessage() for r in caplog.records if "is not speech" in r.getMessage()]
    assert len(lines) == 1
    # ...with the reads before it (here: the quiet ones, then the refused one: speech 0)
    reads = lines[0].split("reads=", 1)[1].split()
    assert all(len(r.split("/")) == 10 for r in reads) and reads[-1].endswith("/0")
    # The self-check judges the chip's own reads, gate or no gate (an echo that leaks into
    # the chip must still turn barge-in off).
    assert w.detector.near_rate > 0.5


def test_speech_ahead_still_ducks_then_stops():
    w, state, chip, ducker = _watcher(vad=_Speech(True))
    _, t = _ticks(w, 0.0, 3)
    chip.reading = _near()
    actions, _ = _ticks(w, t, 26)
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


def test_noise_ahead_long_before_the_words_gets_no_credit():
    # 1 s of a chair ahead, then the learner speaks from 1.0 s to 3.0 s: the reads of the chair
    # more than ~0.2 s before the voice stay out, so the stop clock starts with the voice.
    vad = _Timeline([(1.0, 3.0)])
    w, state, chip, ducker = _watcher(vad=vad)
    acts = _script(w, chip, 3.5, lambda t: _near() if t < 3.0 else _quiet())
    duck = next(t for t, a in acts if a == DUCK)
    stop = next(t for t, a in acts if a == STOP)
    assert w.detector._run_start >= 0.8
    assert 1.15 <= duck <= 1.7 and stop >= w.detector._run_start + 0.9


def test_a_short_word_right_after_a_chair_only_ducks():
    # A 0.3 s chair ahead, then a 0.65 s answer ("vale, d'acord"): before 2026-12-14 evening the
    # chair's reads counted as speech and the two together lasted long enough to stop the robot.
    vad = _Timeline([(1.35, 2.0)])
    w, state, chip, ducker = _watcher(vad=vad)
    acts = _script(w, chip, 3.5, lambda t: _near() if 1.0 <= t < 2.0 else _quiet())
    assert DUCK in [a for _t, a in acts] and STOP not in [a for _t, a in acts]
    assert state.stops == 0


def test_a_short_word_right_before_a_chair_only_ducks():
    vad = _Timeline([(1.0, 1.6)])
    w, state, chip, ducker = _watcher(vad=vad)
    acts = _script(w, chip, 3.5, lambda t: _near() if 1.0 <= t < 2.0 else _quiet())
    assert STOP not in [a for _t, a in acts] and state.stops == 0


def test_someone_talking_at_the_side_does_not_let_a_chair_in_front_through(caplog):
    # Two people chat beside the robot (the chip puts them 40 deg off) from 0.5 s to 4 s; a
    # chair is dragged in front of it from 1.5 s to 2.6 s. The detector hears speech the whole
    # time -- someone else's.
    vad = _Timeline([(0.5, 4.0)])
    w, state, chip, ducker = _watcher(vad=vad)

    def reading(t):
        if 1.5 <= t < 2.6:
            return _near()
        return _side() if 0.5 <= t < 4.0 else _quiet()

    with caplog.at_level(logging.WARNING, logger="emori.hostapp.barge_in"):
        acts = _script(w, chip, 5.0, reading)
    assert acts == [] and state.stops == 0
    assert w.counters.elsewhere == 1 and w.status()["elsewhere"] == 1
    assert w.status()["elsewhere_reads"] > 10
    assert sum("someone else is talking" in r.getMessage() for r in caplog.records) == 1


def test_once_the_other_person_stops_the_learner_can_interrupt():
    vad = _Timeline([(0.5, 1.5), (4.0, 6.0)])
    w, state, chip, ducker = _watcher(vad=vad)

    def reading(t):
        if 0.5 <= t < 1.5:
            return _side()
        return _near() if 4.0 <= t < 6.0 else _quiet()

    acts = [a for _t, a in _script(w, chip, 6.5, reading)]
    assert DUCK in acts and STOP in acts and state.stops == 1


def test_the_learner_alone_still_ducks_then_stops():
    vad = _Timeline([(1.0, 3.0)])
    w, state, chip, ducker = _watcher(vad=vad)
    acts = _script(w, chip, 3.5, lambda t: _near() if 1.0 <= t < 3.0 else _quiet())
    duck = next(t for t, a in acts if a == DUCK)
    stop = next(t for t, a in acts if a == STOP)
    assert duck <= 1.7 and stop <= 2.3 and state.stops == 1


def test_talk_elsewhere_needs_three_reads_and_not_a_moving_head():
    # Two stray reads off to the side (robot 1: a learner facing it from the front once gave
    # two in a row) do not block the learner; nor do side reads taken while the head turns fast.
    vad = _Timeline([(0.9, 3.0)])
    w, state, chip, ducker = _watcher(vad=vad)
    acts = [a for _t, a in _script(w, chip, 3.5, lambda t: _side() if 1.0 <= t < 1.11 else
                                   (_near() if 1.11 <= t < 3.0 else _quiet()))]
    assert STOP in acts and w.counters.elsewhere_reads == 2
    moving = {"age": None}
    vad2 = _Timeline([(0.5, 3.0)])
    w2, state2, chip2, _d = _watcher(vad=vad2, self_motion=lambda: moving["age"])

    def reading(t):
        moving["age"] = 0.1 if t < 1.0 else None
        return _side() if t < 1.0 else (_near() if t < 3.0 else _quiet())

    acts2 = [a for _t, a in _script(w2, chip2, 3.5, reading, start=0.5)]
    assert STOP in acts2 and w2.counters.elsewhere == 0


def test_talk_elsewhere_can_be_turned_off():
    vad = _Timeline([(0.5, 4.0)])
    w, state, chip, ducker = _watcher(vad=vad, config=BargeConfig(vad_elsewhere_deg=0.0))
    acts = [a for _t, a in _script(w, chip, 5.0, lambda t: _near() if 1.5 <= t < 2.6 else
                                   (_side() if 0.5 <= t < 4.0 else _quiet()))]
    assert DUCK in acts                     # the old room-wide gate
    assert w.counters.elsewhere == 0


def test_a_detector_that_runs_late_still_judges_each_read_by_its_audio_time():
    # The capture fell 0.45 s behind: its frames still carry the time their audio arrived, so
    # the verdicts come late but right -- the voice counts, the chair before it does not.
    vad = _Timeline([(1.0, 3.0)], behind=0.45)
    w, state, chip, ducker = _watcher(vad=vad)
    acts = _script(w, chip, 4.0, lambda t: _near() if t < 3.0 else _quiet())
    assert STOP in [a for _t, a in acts] and w.detector._run_start >= 0.8
    # ...and a chair alone is refused: too late to call it "not speech" within vad_hold_s,
    # so it counts as no gate -- refused all the same.
    vad2 = _Timeline([], behind=0.45)
    w2, state2, chip2, _d = _watcher(vad=vad2)
    assert _script(w2, chip2, 3.0, lambda t: _near()) == [] and w2.counters.no_speech_gate == 1


def test_a_stale_detector_counts_as_not_running(caplog):
    vad = _Timeline([(0.0, 5.0)], behind=0.6)
    w, state, chip, ducker = _watcher(vad=vad)
    with caplog.at_level(logging.WARNING, logger="emori.hostapp.barge_in"):
        acts = _script(w, chip, 3.0, lambda t: _near())
    assert acts == [] and w.counters.no_speech_gate == 1


def test_a_robot_that_hears_itself_still_turns_barge_in_off():
    # The robot's echo leaks into the chip ahead on every read; the detector (rightly) hears
    # no speech in it. The self-check must still see those reads and switch barge-in off, or
    # the first word from anyone would credit a run of echo.
    w, state, chip, ducker = _watcher(vad=_Speech(False))
    chip.reading = _near()
    _ticks(w, 0.0, 330)                                  # 18 s of robot speech: not judged yet
    assert not w.detector.disabled
    _ticks(w, 18.15, 60)                                 # past selfcheck_gated_s (20 s)
    assert w.detector.disabled and w.counters.disabled_sessions == 1


def test_noise_while_people_sit_down_does_not_switch_barge_in_off():
    # The intro: 4 s of chairs and steps ahead in the first 11 s, then a quiet room. Counted by
    # the self-check (raw reads), but with the gate on it judges only after 20 s.
    w, state, chip, ducker = _watcher(vad=_Speech(False))
    _script(w, chip, 30.0, lambda t: _near() if t < 4.0 else _quiet())
    assert not w.detector.disabled


def test_single_read_blips_are_not_logged_as_refused_runs(caplog):
    w, state, chip, ducker = _watcher(vad=_Speech(False))
    with caplog.at_level(logging.WARNING, logger="emori.hostapp.barge_in"):
        acts = _script(w, chip, 4.0, lambda t: _near() if round(t / 0.055) % 2 else _quiet())
    assert acts == [] and w.counters.not_speech == 0
    assert not any("is not speech" in r.getMessage() for r in caplog.records)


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
    monkeypatch.setenv("EMORI_BARGE_VAD_BEFORE_S", "0.1")
    monkeypatch.setenv("EMORI_BARGE_VAD_AFTER_S", "0.5")
    monkeypatch.setenv("EMORI_BARGE_VAD_HOLD_S", "0.8")
    monkeypatch.setenv("EMORI_BARGE_VAD_ELSEWHERE_DEG", "30")
    monkeypatch.setenv("EMORI_BARGE_VAD_ELSEWHERE_S", "1.5")
    monkeypatch.setenv("EMORI_BARGE_VAD_ELSEWHERE_AHEAD_S", "0.3")
    monkeypatch.setenv("EMORI_BARGE_VAD_ELSEWHERE_BURSTS", "3")
    monkeypatch.setenv("EMORI_BARGE_SELFCHECK_GATED_S", "30")
    cfg = BargeConfig.from_env()
    assert (cfg.vad_threshold, cfg.vad_min_frames, cfg.vad_window_s) == (0.7, 3, 0.4)
    assert (cfg.vad_before_s, cfg.vad_after_s, cfg.vad_hold_s) == (0.1, 0.5, 0.8)
    assert (cfg.vad_elsewhere_deg, cfg.vad_elsewhere_s, cfg.vad_elsewhere_ahead_s,
            cfg.vad_elsewhere_bursts, cfg.selfcheck_gated_s) == (30.0, 1.5, 0.3, 3, 30.0)
    d = BargeConfig()
    assert (d.vad_before_s, d.vad_after_s, d.vad_hold_s) == (0.05, 0.4, 0.7)
    assert (d.vad_elsewhere_deg, d.vad_elsewhere_s, d.vad_elsewhere_ahead_s,
            d.vad_elsewhere_bursts, d.selfcheck_gated_s) == (25.0, 2.0, 0.25, 2, 20.0)


def test_gate_settings_that_cannot_work_together_fall_back(monkeypatch, caplog):
    monkeypatch.setenv("EMORI_BARGE_VAD_AFTER_S", "0.1")
    monkeypatch.setenv("EMORI_BARGE_VAD_HOLD_S", "0.2")
    monkeypatch.setenv("EMORI_BARGE_VAD_BEFORE_S", "0.0")
    monkeypatch.setenv("EMORI_BARGE_VAD_FRAMES", "30")
    with caplog.at_level(logging.WARNING, logger="emori.hostapp.barge_in"):
        cfg = BargeConfig.from_env()
    assert cfg.vad_hold_s == 0.4                 # after + 0.3: time for a verdict
    assert cfg.vad_min_frames == 3               # a 0.1 s window holds 3 frames
    assert sum("using" in r.getMessage() for r in caplog.records) == 2


def test_with_the_gate_off_the_chip_alone_decides():
    w, state, chip, ducker = _watcher(config=BargeConfig(vad="off"), vad=_Speech(False))
    assert w.vad is None
    chip.reading = _near()
    actions, _ = _ticks(w, 0.0, 20)
    assert DUCK in actions and STOP in actions


def test_side_talk_that_starts_with_a_chair_in_front_does_not_stop_the_robot():
    # The other person starts talking just as a chair is dragged in front (1.5-2.6 s): they win
    # the chip's direction now and then during the scrape, and all of it afterwards. Their
    # speech must not carry the chair to a stop (the review's v2 case: it did, 5-34 of 40).
    vad = _Timeline([(1.45, 4.0)])
    w, state, chip, ducker = _watcher(vad=vad)
    k = {"n": 0}

    def reading(t):
        k["n"] += 1
        if 1.5 <= t < 2.6:
            return _side() if k["n"] % 6 == 0 else _near()
        return _side() if 2.6 <= t < 4.0 else _quiet()

    acts = [a for _t, a in _script(w, chip, 5.0, reading)]
    assert STOP not in acts and state.stops == 0
    assert w.counters.elsewhere >= 1


def test_a_capture_that_stalls_for_a_moment_still_counts_the_learner():
    # The capture stalls 0.6 s mid-interruption (no frames: "not running"), then its backlog
    # arrives stamped with its own times: the reads held meanwhile are judged on it.
    class _Stall(_Timeline):
        def speech_count(self, t0, t1, now):
            if 1.3 <= now < 1.9:
                return None
            return super().speech_count(t0, t1, now)

    w, state, chip, ducker = _watcher(vad=_Stall([(1.0, 3.0)]))
    acts = [a for _t, a in _script(w, chip, 3.5, lambda t: _near() if 1.0 <= t < 3.0 else _quiet())]
    assert STOP in acts                # (reads older than vad_hold_s by then are refused)


def test_steps_beside_the_robot_during_the_learners_words_hold_the_stop_back():
    # The documented price of talk elsewhere: the detector cannot tell whose speech it hears,
    # so steps beside the robot that win the chip's direction (with the flag) while the learner
    # talks look like a second talker, and the robot is not stopped for that moment.
    vad = _Timeline([(1.0, 3.0)])
    w, state, chip, ducker = _watcher(vad=vad)
    k = {"n": 0}

    def reading(t):
        k["n"] += 1
        if 1.0 <= t < 3.0:
            return _side(60.0) if k["n"] % 7 == 0 else _near()
        return _quiet()

    acts = [a for _t, a in _script(w, chip, 3.5, reading)]
    assert STOP not in acts
    # ...one step alone (a single burst) does not
    vad2 = _Timeline([(1.0, 3.0)])
    w2, state2, chip2, _d = _watcher(vad=vad2)
    acts2 = [a for _t, a in _script(w2, chip2, 3.5, lambda t: _side(60.0) if 1.5 <= t < 1.56 else
                                    (_near() if 1.0 <= t < 3.0 else _quiet()))]
    assert STOP in acts2


# --- yield_v1 (2026-12-15): pause, listen, then resume or commit ---------------------------

from emori_adapter.hostapp.barge_in import (  # noqa: E402
    COMMIT, PAUSE, RESUME, STYLE_DUCK, STYLE_YIELD, BargeEvents)

_EVENT_KEYS = {"seq", "kind", "episode", "onset_ms", "at_ms", "speech_ms"}


class _SimClock:
    """The watcher's clock, set by the test to each tick's time (for the epoch ms stamps)."""

    def __init__(self, t: float = 0.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _yield_watcher(caps=True, config=None, **kw):
    clock = kw.pop("clock", _SimClock())
    cfg = config or BargeConfig(vad_elsewhere_ahead_s=0.0, style=STYLE_YIELD)
    w, state, chip, ducker = _watcher(config=cfg, clock=clock, **kw)
    if caps:
        w.on_page_stage("caps", {"stage": "caps", "endAck": 1, "reprompt": 1, "barge": 1,
                                 "yield": 1})
    body: list[str] = []
    w.set_body(body.append)
    return w, state, chip, ducker, clock, body


def _yticks(w, clock, start, n, step=0.055):
    actions, t = [], start
    for _ in range(n):
        clock.t = t
        actions.append(w.tick(t))
        t += step
    return actions, t


def _page(w, clock, t, stage, **fields):
    clock.t = t
    w.on_page_stage(stage, {"type": "pokamind_emori_dbg", "stage": stage, **fields})


def _kinds(w):
    return [(e["kind"], e["episode"]) for e in w.events.since(0)[1]]


def _pause(w, state, chip, clock):
    """Robot talking, two near reads -> the pause (at t = 0.22). Returns the next tick time."""

    _, t = _yticks(w, clock, 0.0, 3)
    chip.reading = _near()
    actions, t = _yticks(w, clock, t, 2)
    assert actions[-1] == PAUSE and _kinds(w) == [("pause", 1)]
    return t


def test_yield_pauses_and_commits_when_the_learner_goes_on_talking():
    w, state, chip, ducker, clock, body = _yield_watcher()
    t = _pause(w, state, chip, clock)
    assert body == ["pause"]
    assert ducker.events[-1] == "duck 0.6"  # yield_v2: the voice dips the moment it pauses
    _page(w, clock, t + 0.01, "yield-paused", episode=1, gap=0, pos_ms=2310)
    state.voice = False                     # the page faded the reply out
    _, t = _yticks(w, clock, t, 1)
    assert ducker.events[-2:] == ["duck 0.6", "restore"]   # silent now: back at full
    actions, t = _yticks(w, clock, t, 13)
    assert COMMIT in actions
    assert _kinds(w) == [("pause", 1), ("commit", 1)]
    assert w.detector.state == BargeDetector.STOPPED                   # today's stop
    assert body == ["pause", "end"]
    assert state.stops == 0                 # the commit went on the event channel ...
    _page(w, clock, t, "yield-committed", episode=1, heard_chars=40, onset_chars=31,
          preroll_ms=812)
    _yticks(w, clock, t, 20)
    assert state.stops == 0                 # ... and the page answered: no barge verb
    st = w.status()
    assert st["yield"]["pauses"] == 1 and st["yield"]["commits"] == 1 and st["stops"] == 0


def test_the_commit_needs_confirm_s_of_speech_after_the_voice_went_silent():
    w, state, chip, ducker, clock, body = _yield_watcher(config=BargeConfig(
        vad_elsewhere_ahead_s=0.0, style=STYLE_YIELD, yield_commit_total_s=3.0))
    t = _pause(w, state, chip, clock)
    quiet_at = t + 0.01
    _page(w, clock, quiet_at, "yield-paused", episode=1, gap=0, pos_ms=900)
    out, t2 = [], t
    while not out or out[-1][1] != COMMIT:
        clock.t = t2
        out.append((t2, w.tick(t2)))
        t2 += 0.055
    first_after = min(tt for tt, _a in out if tt >= quiet_at)
    assert out[-1][0] - first_after == pytest.approx(0.385, abs=0.001)   # 0.35 s, read by read


def test_yield_resumes_after_a_backchannel_and_listens_again():
    w, state, chip, ducker, clock, body = _yield_watcher()
    t = _pause(w, state, chip, clock)
    chip.reading = _quiet()                 # "mm-hmm": over
    quiet_at = t + 0.02
    _page(w, clock, quiet_at, "yield-paused", episode=1, gap=0, pos_ms=1500)
    state.voice = False
    out = []
    while not out or out[-1][1] != RESUME:
        clock.t = t
        out.append((t, w.tick(t)))
        t += 0.055
        assert t < 3.0
    resumed_at = out[-1][0]
    silence = BargeConfig().yield_silence_s
    assert silence == 0.8
    assert resumed_at - quiet_at >= silence and resumed_at - quiet_at < silence + 0.06
    assert _kinds(w) == [("pause", 1), ("resume", 1)]
    assert w.detector.state == BargeDetector.LISTEN                     # never deaf
    assert body == ["pause", "end"]
    assert ducker.events[-2:] == ["duck 0.6", "restore"]   # the dip, back up once silent
    assert state.stops == 0
    events = w.events.since(0)[1]
    assert all(set(e) == _EVENT_KEYS for e in events)
    assert all(isinstance(e[k], int) for e in events for k in _EVENT_KEYS - {"kind"})


def test_a_second_interruption_right_after_a_resume_commits_at_once():
    w, state, chip, ducker, clock, body = _yield_watcher()
    t = _pause(w, state, chip, clock)
    chip.reading = _quiet()
    _page(w, clock, t, "yield-paused", episode=1, gap=0, pos_ms=1500)
    actions, t = _yticks(w, clock, t, 20)
    assert RESUME in actions
    state.voice = True                      # the reply goes on ...
    _, t = _yticks(w, clock, t, 10)
    chip.reading = _near()                  # ... and the learner starts again, 1 s later
    actions, t = _yticks(w, clock, t, 3)
    assert COMMIT in actions and PAUSE not in actions
    assert _kinds(w) == [("pause", 1), ("resume", 1), ("commit", 2)]
    assert w.counters.rearm_commits == 1
    # the page's endpointer is told both tries' speech (2 + 2 near reads of 55 ms), so the
    # turn the commit opens is not thrown away as too short
    assert w.events.since(0)[1][-1]["speech_ms"] == 220
    assert ducker.events[-1] == "duck 0.6"  # still sounding: it dips at once
    # ...but not after yield_rearm_s: a new reply, a new pause
    w2, state2, chip2, _d, clock2, _b = _yield_watcher()
    t = _pause(w2, state2, chip2, clock2)
    chip2.reading = _quiet()
    _page(w2, clock2, t, "yield-paused", episode=1, gap=0, pos_ms=1500)
    _, t = _yticks(w2, clock2, t, 20 + int(4.2 / 0.055))
    chip2.reading = _near()
    actions, t = _yticks(w2, clock2, t, 3)
    assert PAUSE in actions and _kinds(w2)[-1] == ("pause", 2)


def test_no_pause_from_the_page_and_the_learner_goes_on_commits_on_their_speech_in_all():
    # Live 2026-12-15 (robot 3): the page took 0.4-0.8 s to say the voice was silent; the
    # learner's speech before that counts now (yield_commit_total_s, the trigger's run in).
    w, state, chip, ducker, clock, body = _yield_watcher()
    t = _pause(w, state, chip, clock)       # 2 near reads
    assert ducker.events[-1] == "duck 0.6"
    actions, t = _yticks(w, clock, t, 5)    # 7 reads: 0.385 s
    assert COMMIT not in actions
    actions, t = _yticks(w, clock, t, 1)    # 8 reads: 0.44 s >= 0.4 s
    assert actions == [COMMIT] and w.counters.fallback_ducks == 0
    assert _kinds(w) == [("pause", 1), ("commit", 1)]
    assert state.stops == 0                 # the commit went on the event channel ...
    _yticks(w, clock, t, int(1.5 / 0.055) + 2)
    assert state.stops == 1 and w.counters.commit_fallbacks == 1   # ... unanswered: the verb
    state.voice = False
    chip.reading = _quiet()
    _yticks(w, clock, t + 2, 3)
    assert ducker.events[-1] == "restore"   # the dip comes back up when the voice ends


def test_no_pause_from_the_page_with_little_speech_falls_back_to_todays_duck():
    w, state, chip, ducker, clock, body = _yield_watcher()
    t = _pause(w, state, chip, clock)
    chip.reading = _quiet()
    actions, t = _yticks(w, clock, t, int(BargeConfig().yield_ack_s / 0.055) + 1)
    assert w.counters.fallback_ducks == 1 and ducker.ducked
    assert body == ["pause", "end"]         # the voice still plays: the body moves with it


def test_a_fallback_duck_that_hears_nothing_more_resumes_and_restores():
    w, state, chip, ducker, clock, body = _yield_watcher()
    t = _pause(w, state, chip, clock)
    chip.reading = _quiet()
    actions, t = _yticks(w, clock, t, 30)
    assert RESUME in actions and "duck 0.6" in ducker.events
    assert ducker.events[-1] == "restore" and not ducker.ducked
    assert _kinds(w) == [("pause", 1), ("resume", 1)]
    assert w.detector.state == BargeDetector.LISTEN


def test_a_late_pause_from_the_page_is_decided_as_paused_at_full_volume():
    w, state, chip, ducker, clock, body = _yield_watcher()
    t = _pause(w, state, chip, clock)
    chip.reading = _quiet()
    _, t = _yticks(w, clock, t, 19)         # fallback ducked (1.0 s)
    assert ducker.ducked and w.counters.fallback_ducks == 1
    _page(w, clock, t, "yield-paused", episode=1, gap=1, pos_ms=0)
    actions, t = _yticks(w, clock, t, 20)
    assert not ducker.ducked and RESUME in actions
    assert body == ["pause", "end", "pause", "end"]


def test_a_skipped_pause_ends_the_episode_and_waits_for_the_voice_to_rise_again():
    w, state, chip, ducker, clock, body = _yield_watcher()
    t = _pause(w, state, chip, clock)
    _page(w, clock, t, "yield-skipped", episode=1, why="intro")
    actions, t = _yticks(w, clock, t, 20)   # the learner talks on over the intro
    assert PAUSE not in actions and COMMIT not in actions
    assert w.detector.state != BargeDetector.STOPPED                    # listening, not deaf
    assert w.counters.yield_skips == 1 and body == ["pause", "end"]
    state.voice = False                     # the intro's sentence ends ...
    _, t = _yticks(w, clock, t, 2)
    state.voice = True                      # ... the next one starts
    actions, t = _yticks(w, clock, t, 3)
    assert PAUSE in actions and _kinds(w)[-1] == ("pause", 2)


def test_reads_while_paused_stay_out_of_the_self_check():
    w, state, chip, ducker, clock, body = _yield_watcher(
        config=BargeConfig(vad_elsewhere_ahead_s=0.0, style=STYLE_YIELD, yield_confirm_s=1.5,
                           yield_max_s=2.0))
    t = _pause(w, state, chip, clock)
    before = (w.detector._speech_s, w.detector._near_s)
    _page(w, clock, t, "yield-paused", episode=1, gap=0, pos_ms=700)
    state.voice = True                      # even with the link still reporting the voice
    _, t = _yticks(w, clock, t, 20)
    assert (w.detector._speech_s, w.detector._near_s) == before
    assert not w.detector.disabled


def test_the_paused_reply_is_still_read_after_the_voice_has_gone_quiet():
    w, state, chip, ducker, clock, body = _yield_watcher(
        config=BargeConfig(vad_elsewhere_ahead_s=0.0, style=STYLE_YIELD, yield_confirm_s=1.5,
                           yield_silence_s=1.5, yield_max_s=2.0))
    t = _pause(w, state, chip, clock)
    _page(w, clock, t, "yield-paused", episode=1, gap=0, pos_ms=700)
    state.voice = False
    chip.reading = _quiet()
    reads = chip.reads
    _, t = _yticks(w, clock, t, int(1.9 / 0.055))   # past speaking_hold_s (1.6 s)
    assert chip.reads - reads >= int(1.9 / 0.055) - 1


def test_the_max_rule_commits_on_late_speech_and_resumes_on_none():
    cfg = BargeConfig(vad_elsewhere_ahead_s=0.0, style=STYLE_YIELD, yield_confirm_s=1.5,
                      yield_silence_s=1.5, yield_max_s=1.0, yield_commit_total_s=3.0)
    w, state, chip, ducker, clock, body = _yield_watcher(config=cfg)
    t = _pause(w, state, chip, clock)
    paused_at = t - 0.055
    _page(w, clock, t, "yield-paused", episode=1, gap=0, pos_ms=700)
    chip.reading = _quiet()
    _, t = _yticks(w, clock, t, 9)          # ~0.5 s of silence
    chip.reading = _near()                  # then speech, inside the last 0.4 s
    out = []
    while COMMIT not in [a for _t, a in out]:
        clock.t = t
        out.append((t, w.tick(t)))
        t += 0.055
        assert t < 2.0
    assert out[-1][0] >= paused_at + 1.0 and w.events.since(0)[1][-1]["kind"] == "commit"
    w2, state2, chip2, _d, clock2, _b = _yield_watcher(config=cfg)
    t = _pause(w2, state2, chip2, clock2)
    _page(w2, clock2, t, "yield-paused", episode=1, gap=0, pos_ms=700)
    chip2.reading = _quiet()
    actions, t = _yticks(w2, clock2, t, 20)
    assert RESUME in actions and _kinds(w2) == [("pause", 1), ("resume", 1)]


def test_reads_while_the_head_moves_are_not_silence():
    # Live 2026-12-15 (robot 3, episode 4): the head moved for 0.4 s of the pause; those reads
    # could not hear the learner, and the reply resumed over them. Heard silence only now.
    motion = {"age": None}
    w, state, chip, ducker, clock, body = _yield_watcher(self_motion=lambda: motion["age"])
    t = _pause(w, state, chip, clock)
    chip.reading = _quiet()
    quiet_at = t
    _page(w, clock, quiet_at, "yield-paused", episode=1, gap=0, pos_ms=1500)
    state.voice = False
    motion["age"] = 0.0                     # the head moves for 0.6 s ...
    actions, t = _yticks(w, clock, t, 11)
    assert RESUME not in actions
    motion["age"] = None                    # ... then is still
    out = []
    while not out or out[-1][1] != RESUME:
        clock.t = t
        out.append((t, w.tick(t)))
        t += 0.055
        assert t < 4.0
    # 0.8 s of heard silence after the move (one read's grace for the tick grid)
    assert out[-1][0] - quiet_at >= 0.6 + 0.8 - 0.06
    assert _kinds(w) == [("pause", 1), ("resume", 1)]


def test_the_max_rule_waits_out_a_moving_head_up_to_the_cap():
    from emori_adapter.hostapp.barge_in import YIELD_MAX_CAP_S

    cfg = BargeConfig(vad_elsewhere_ahead_s=0.0, style=STYLE_YIELD, yield_confirm_s=1.5,
                      yield_silence_s=1.5, yield_max_s=1.0, yield_commit_total_s=3.0)
    motion = {"age": 0.0}                   # the head moves the whole time
    w, state, chip, ducker, clock, body = _yield_watcher(config=cfg,
                                                         self_motion=lambda: motion["age"])
    t = _pause(w, state, chip, clock)
    paused_at = t - 0.055
    _page(w, clock, t, "yield-paused", episode=1, gap=0, pos_ms=700)
    chip.reading = _quiet()
    out = []
    while RESUME not in [a for _t, a in out]:
        clock.t = t
        out.append((t, w.tick(t)))
        t += 0.055
        assert t < 4.0
    decided = out[-1][0] - paused_at
    assert decided > 1.0 + 0.3              # waited past the max for the deaf time ...
    assert decided <= YIELD_MAX_CAP_S + 0.06   # ... but never past the cap
    assert YIELD_MAX_CAP_S + 0.3 < 3.0      # before the page's own 3.0 s backstop


def test_the_dip_at_once_can_be_turned_off():
    cfg = BargeConfig(vad_elsewhere_ahead_s=0.0, style=STYLE_YIELD, yield_duck_now=False)
    w, state, chip, ducker, clock, body = _yield_watcher(config=cfg)
    t = _pause(w, state, chip, clock)
    assert not any(e.startswith("duck") for e in ducker.events)
    _page(w, clock, t, "yield-paused", episode=1, gap=0, pos_ms=900)
    chip.reading = _quiet()
    actions, t = _yticks(w, clock, t, 20)
    assert RESUME in actions and not any(e.startswith("duck") for e in ducker.events)


def test_a_session_that_ends_inside_a_pause_brings_the_dipped_voice_back():
    w, state, chip, ducker, clock, body = _yield_watcher()
    t = _pause(w, state, chip, clock)
    assert ducker.ducked
    state.live = False
    _yticks(w, clock, t, 1)
    assert not ducker.ducked and ducker.events[-1] == "restore"


def test_yield_stamps_the_decision_time_and_the_onset_of_the_run():
    # The speech gate's verdict comes ~0.3 s after a read: the pause is decided then, and its
    # at_ms says so; onset_ms is the run's first near read.
    vad = _Timeline([(1.0, 1.4)])
    clock = _SimClock()
    w, state, chip, ducker, _c, body = _yield_watcher(vad=vad, clock=clock)
    t, decided = 0.0, None
    while decided is None and t < 2.0:
        clock.t = t
        chip.reading = _near() if 1.0 <= t < 1.4 else _quiet()
        if w.tick(t) == PAUSE:
            decided = t
        t += 0.055
    pause = w.events.since(0)[1][0]
    first_near = min(1.0 + k * 0.055 for k in range(20) if 1.0 + k * 0.055 >= 1.0 - 1e-9)
    assert decided - first_near > 0.2
    assert pause["at_ms"] - pause["onset_ms"] == pytest.approx((decided - 1.045) * 1000, abs=60)


def test_the_onset_moves_back_by_the_speech_detectors_lead():
    class _Lead(_Speech):
        def speech_lead(self, t, **kw):
            return 0.25

    w, state, chip, ducker, clock, body = _yield_watcher(vad=_Lead())
    _pause(w, state, chip, clock)
    pause = w.events.since(0)[1][0]
    # first near read at 0.165, decided at 0.22: onset = 0.165 - 0.25
    assert pause["at_ms"] - pause["onset_ms"] == pytest.approx((0.22 - (0.165 - 0.25)) * 1000,
                                                               abs=2)


def test_a_commit_the_page_never_answers_sends_todays_barge_verb_once():
    w, state, chip, ducker, clock, body = _yield_watcher()
    t = _pause(w, state, chip, clock)
    _page(w, clock, t, "yield-paused", episode=1, gap=0, pos_ms=1000)
    actions = []
    while COMMIT not in actions:
        actions, t = _yticks(w, clock, t, 1)
        assert t < 3.0
    assert state.stops == 0
    _, t = _yticks(w, clock, t, 25)         # 1.4 s, no yield-committed: still waiting
    assert state.stops == 0
    _, t = _yticks(w, clock, t, 3)          # past 1.5 s
    assert state.stops == 1 and w.counters.commit_fallbacks == 1
    _page(w, clock, t + 1, "yield-resumed", episode=1, from_ms=900, rewind_ms=120,
          why="timeout")
    _yticks(w, clock, t + 1, 2)
    assert state.stops == 1                 # once


def test_the_pages_own_timeout_after_an_unheard_commit_sends_the_verb():
    w, state, chip, ducker, clock, body = _yield_watcher()
    t = _pause(w, state, chip, clock)
    _page(w, clock, t, "yield-paused", episode=1, gap=0, pos_ms=1000)
    actions, t = _yticks(w, clock, t, 14)
    assert COMMIT in actions
    _page(w, clock, t, "yield-resumed", episode=1, from_ms=900, rewind_ms=120, why="timeout")
    _yticks(w, clock, t, 1)
    assert state.stops == 1 and w.counters.page_timeouts == 1


def test_style_duck_and_a_page_without_yield_stay_todays_duck():
    for cfg, caps in ((BargeConfig(vad_elsewhere_ahead_s=0.0), True),
                      (BargeConfig(vad_elsewhere_ahead_s=0.0, style=STYLE_YIELD), False)):
        w, state, chip, ducker, clock, body = _yield_watcher(config=cfg, caps=caps)
        _, t = _yticks(w, clock, 0.0, 3)
        chip.reading = _near()
        actions, t = _yticks(w, clock, t, 20)
        assert DUCK in actions and STOP in actions
        assert PAUSE not in actions and COMMIT not in actions
        assert state.stops == 1 and "duck 0.6" in ducker.events
        assert w.events.seq == 0 and body == []
    assert BargeConfig().style == STYLE_DUCK


def test_observe_mode_never_yields():
    w, state, chip, ducker, clock, body = _yield_watcher(mode=OBSERVE)
    chip.reading = _near()
    actions, _ = _yticks(w, clock, 0.0, 20)
    assert DUCK in actions and w.events.seq == 0 and ducker.events == []


def test_session_end_clears_the_events_and_keeps_counting():
    w, state, chip, ducker, clock, body = _yield_watcher()
    t = _pause(w, state, chip, clock)
    assert w.events.seq == 1
    state.live = False
    _yticks(w, clock, t, 1)
    assert w.events.since(0) == (1, []) and body == ["pause", "end"]
    assert w.status()["yield"]["episode"] is None
    state.live = True
    chip.reading = _quiet()
    _, t = _yticks(w, clock, t + 1, 3)
    w.on_page_stage("caps", {"stage": "caps", "barge": 1, "yield": 1})
    chip.reading = _near()
    _yticks(w, clock, t, 2)
    assert [e["seq"] for e in w.events.since(0)[1]] == [2]


def test_yield_logs_one_line_per_episode(caplog):
    caplog.set_level(logging.WARNING, logger="emori.hostapp.barge_in")
    w, state, chip, ducker, clock, body = _yield_watcher()
    t = _pause(w, state, chip, clock)
    chip.reading = _quiet()
    _page(w, clock, t, "yield-paused", episode=1, gap=0, pos_ms=1500)
    _yticks(w, clock, t, 20)
    lines = [r.getMessage() for r in caplog.records if "yield episode" in r.getMessage()]
    assert len(lines) == 1
    line = lines[0]
    assert line.startswith("[BARGE] yield episode 1 resume(silence) at=")
    for key in ("onset=", "first=", "quiet=+0.0", "gap=0", "decided=+0.", "onset_ms=",
                "at_ms=", "decided_ms=", "reads=", "duck=0", "deaf=0.00", "carried=0.00"):
        assert key in line
    assert "/500/0/90/32/1/0/1 " in line     # the near reads, as in the duck episodes


def test_yield_env_names(monkeypatch):
    monkeypatch.setenv("EMORI_BARGE_STYLE", " Yield ")
    monkeypatch.setenv("EMORI_BARGE_YIELD_CONFIRM_S", "0.4")
    monkeypatch.setenv("EMORI_BARGE_YIELD_SILENCE_S", "0.6")
    monkeypatch.setenv("EMORI_BARGE_YIELD_MAX_S", "1.5")
    monkeypatch.setenv("EMORI_BARGE_YIELD_REARM_S", "3")
    monkeypatch.setenv("EMORI_BARGE_YIELD_COMMIT_TOTAL_S", "0.6")
    monkeypatch.setenv("EMORI_BARGE_YIELD_ACK_S", "1.2")
    monkeypatch.setenv("EMORI_BARGE_YIELD_DUCK", "0")
    c = BargeConfig.from_env()
    assert (c.style, c.yield_confirm_s, c.yield_silence_s, c.yield_max_s, c.yield_rearm_s) == (
        STYLE_YIELD, 0.4, 0.6, 1.5, 3.0)
    assert (c.yield_commit_total_s, c.yield_ack_s, c.yield_duck_now) == (0.6, 1.2, False)
    monkeypatch.setenv("EMORI_BARGE_STYLE", "pause")
    monkeypatch.setenv("EMORI_BARGE_YIELD_MAX_S", "2.7")    # past the page's own 3.0 s backstop
    monkeypatch.setenv("EMORI_BARGE_YIELD_DUCK", "")
    c = BargeConfig.from_env()
    assert c.style == STYLE_DUCK and c.yield_max_s == 2.0 and c.yield_duck_now is True


def test_the_event_ring_keeps_the_last_32_and_counts_on():
    ev = BargeEvents()
    for k in range(40):
        ev.publish("pause", episode=k, onset_ms=1000 + k, at_ms=2000 + k, speech_ms=55)
    seq, events = ev.since(0)
    assert seq == 40 and [e["seq"] for e in events] == list(range(9, 41))
    assert ev.since(38)[1][0]["seq"] == 39 and ev.since(40) == (40, [])
    # a cursor from before a hub restart (past the latest seq) counts as 0
    assert len(ev.since(99)[1]) == 32
    ev.clear()
    assert ev.since(0) == (40, [])
    assert ev.publish("commit", episode=3, onset_ms=1, at_ms=2)["seq"] == 41


def test_the_event_ring_wakes_a_waiter_at_once():
    ev = BargeEvents()
    woke: list[float] = []
    ev.add_waiter(lambda: woke.append(time.monotonic()))
    threading.Timer(0.1, lambda: ev.publish("pause", episode=1, onset_ms=1, at_ms=2)).start()
    t0 = time.monotonic()
    seq, events = ev.wait(0, 5.0)
    assert seq == 1 and events[0]["kind"] == "pause" and time.monotonic() - t0 < 2.0
    assert woke
    t0 = time.monotonic()
    assert ev.wait(1, 0.05) == (1, []) and time.monotonic() - t0 >= 0.04
