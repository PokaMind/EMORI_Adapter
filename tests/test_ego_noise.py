"""Barge-in's ego-noise layer (hostapp/ego_noise.py and the credit rule in barge_in.py).

The rule that must hold first: with EMORI_BARGE_EGO unset, or with the ego layer on but no
motor noise (S_m = 0) and no room term (r = 0), every action and its time are today's, on
every recorded fixture. Then: the motion context, the survival tables, the room rate, and
the credit / quiet / confirm decisions."""

from __future__ import annotations

import gzip
import json
import logging
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from emori_adapter.hostapp import barge_in, ego_noise
from emori_adapter.hostapp.barge_in import (
    DUCK, OBSERVE, ON, QUIET, RELEASE, STOP, BargeConfig, BargeDetector, BargeWatcher,
    ChipReading)
from emori_adapter.hostapp.ego_noise import (
    ENERGY_BUCKETS, Context, EgoLayer, EgoRead, MotionContext, MotorNoiseModel, RoomRate)
from emori_adapter.hostapp.mic_gate import FRONT_RAD
from emori_adapter.models import HeadPose, MotionIntent

FIXTURES = Path(__file__).parent / "fixtures" / "barge_in"
FRONT = FRONT_RAD
TICK = 0.055


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("EMORI_BARGE_EGO", "EMORI_BARGE_QUIET", "EMORI_BARGE_EGO_MODEL"):
        monkeypatch.delenv(name, raising=False)
    ego_noise.reset_shared_motion()
    yield
    ego_noise.reset_shared_motion()


def _near(angle: float = FRONT, energy: float = 5.0e5) -> ChipReading:
    return ChipReading(angle=angle, speech=True, energies=(energy, 0.0),
                       azimuths=(angle, FRONT - math.radians(58)))


def _quiet_read() -> ChipReading:
    return ChipReading(angle=FRONT, speech=False, energies=(10.0, 10.0),
                       azimuths=(FRONT, FRONT - math.radians(58)))


def _still_layer(model: MotorNoiseModel, mode: str = ego_noise.EGO_ON) -> EgoLayer:
    return EgoLayer(mode, motion=MotionContext(), model=model, room=RoomRate(enabled=False))


# --- P1: identical to today on every fixture ---------------------------------------------

def _speaker_rows(run: str) -> list[tuple[float, ChipReading]]:
    with gzip.open(FIXTURES / f"{run}.csv.gz", "rt", encoding="utf-8") as fh:
        next(fh)
        rows = [line.strip().split(",") for line in fh if line.strip()]
    return [(float(t), ChipReading(angle=float(a), speech=s == "1",
                                   energies=(float(e0), float(e1))))
            for t, a, s, e0, e1 in rows]


def _speaker_window(run: str) -> tuple[float, float]:
    meta = json.loads((FIXTURES / "events.json").read_text(encoding="utf-8"))
    offset = meta["runs"][run]["offset"]
    lo, hi = (edge + offset for edge in meta["speech_window"])
    return lo, hi


def _replay_speaker(run: str, ego=None) -> list[tuple[float, str]]:
    """Every action and its time, the robot silent after a stop until the speech ends."""

    config = BargeConfig()
    lo, hi = _speaker_window(run)
    d = BargeDetector(config)
    out, silenced, last_near = [], False, -9.0
    for t, reading in _speaker_rows(run):
        if d.near_speech(reading):
            last_near = t
        if silenced and t - last_near > config.gap_s:
            silenced = False
        speaking = lo <= t <= hi and not silenced
        r = reading if speaking else None
        view = None if ego is None else (ego(t, d, r) if r is not None else EgoRead())
        action = d.feed(t, r, speaking, 1.0, None, ego=view)
        if action is not None:
            out.append((t, action))
            if action == STOP:
                silenced = True
    return out


def _direction_rows(run: str):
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
            trials.setdefault(trial, []).append((float(t), reading, float(face) if face else None))
    return trials


def _replay_directions(run: str, config: BargeConfig, ego=None) -> list[tuple[str, float, str]]:
    config = BargeConfig(**{**config.__dict__, "selfcheck_speech_s": 1e9})
    out = []
    for trial, rows in _direction_rows(run).items():
        d = BargeDetector(config)
        for t, reading, face in rows:
            view = None if ego is None else (ego(t, d, reading) if reading is not None
                                             else EgoRead())
            action = d.feed(t, reading, True, face, None, ego=view)
            if action is not None:
                out.append((trial, t, action))
            if action == STOP:
                d.state, d._run = BargeDetector.LISTEN, 0
    return out


def _views():
    """Ego views that must all give today's actions: the still view, the zero model, and the
    fleet fallback on a robot that does not move (no motion fed), all with r = 0."""

    def layer_view(layer):
        return lambda t, d, r: layer.read(t, d.front_energy(r))

    return {"still": lambda t, d, r: EgoRead(),
            "zero": layer_view(_still_layer(MotorNoiseModel.zero())),
            "fleet_still": layer_view(_still_layer(MotorNoiseModel()))}


@pytest.mark.parametrize("run", ["speaker75_a", "speaker75_b", "speaker100"])
def test_p1_the_ego_layer_without_motor_noise_is_todays_rule_on_the_speaker_runs(run):
    today = _replay_speaker(run)
    assert today, run                      # the fixture does exercise the rule
    for name, view in _views().items():
        assert _replay_speaker(run, ego=view) == today, name


@pytest.mark.parametrize("run,config", [
    ("owner_directions_a", BargeConfig(face_window_s=0.0)),
    ("owner_directions_b", BargeConfig(face_window_s=3.0)),
    ("owner_directions_b", BargeConfig(face_window_s=0.0)),
    ("owner_directions_a", BargeConfig(gate="wide", face_window_s=0.0)),
])
def test_p1_the_ego_layer_without_motor_noise_is_todays_rule_on_the_direction_bench(run, config):
    today = _replay_directions(run, config)
    assert any(a == STOP for *_x, a in today)
    for name, view in _views().items():
        assert _replay_directions(run, config, ego=view) == today, name


class _SeqChip:
    def __init__(self, readings):
        self._readings = list(readings)
        self.reads = 0

    def read_all(self, azimuth_floor=0.0):
        r = self._readings[min(self.reads, len(self._readings) - 1)]
        self.reads += 1
        return r


class _Ducker:
    def __init__(self):
        self.events: list[str] = []
        self.ducked = False

    def set_base(self, v):
        self.events.append(f"base {v}")

    def duck(self, v):
        self.events.append(f"duck {v}")
        self.ducked = True

    def restore(self):
        self.events.append("restore")
        self.ducked = False

    def close(self):
        self.events.append("close")


def _watch_run(run: str, mode: str, ego) -> tuple[list, list, int, int]:
    """The speaker run through the watcher, ticked at the recorded times."""

    lo, hi = _speaker_window(run)
    rows = _speaker_rows(run)
    state = SimpleNamespace(t=0.0, stops=0)
    chip = _SeqChip([])
    ducker = _Ducker()

    def send_stop():
        state.stops += 1

    w = BargeWatcher(mode, session_live=lambda: True,
                     robot_speaking=lambda: lo <= state.t <= hi,
                     send_stop=send_stop, face_age=lambda: 1.0, config=BargeConfig(),
                     chip=chip, ducker=ducker, ego=ego)
    w.on_page_stage("caps", {"barge": 1})
    actions = []
    for t, reading in rows:
        state.t = t
        chip._readings = [reading]
        chip.reads = 0
        action = w.tick(t)
        if action is not None:
            actions.append((round(t, 4), action))
    return actions, ducker.events, state.stops, w.counters.reads


@pytest.mark.parametrize("run", ["speaker75_a", "speaker100"])
def test_p1_the_watcher_acts_identically_with_the_ego_layer_off_observing_or_on_without_noise(
        run):
    base = _watch_run(run, ON, None)
    assert base[0]
    # on, zero motor noise and no room term: identical actions, volume moves, stops and reads
    assert _watch_run(run, ON, _still_layer(MotorNoiseModel.zero())) == base
    # observe acts as today whatever the model says, the room term included
    noisy = EgoLayer(ego_noise.EGO_OBSERVE, motion=MotionContext(),
                     model=MotorNoiseModel({"A0": (0.9,) * 6}), room=RoomRate())
    assert _watch_run(run, ON, noisy) == base


def test_nothing_is_created_or_fed_while_the_flag_is_unset():
    assert ego_noise.ego_mode() == "off"
    assert ego_noise.shared_motion() is None
    w = BargeWatcher(ON, session_live=lambda: True, robot_speaking=lambda: True,
                     send_stop=lambda: None, chip=_SeqChip([None]), ducker=_Ducker())
    assert w.ego is None and w.shadow is None
    assert "ego" not in w.status()
    from emori_adapter.hostapp.driver import RobotPlayer
    player = RobotPlayer.__new__(RobotPlayer)
    player._ego = ego_noise.shared_motion()
    assert player._ego is None


def test_on_without_quiet_mode_only_observes(monkeypatch, caplog):
    monkeypatch.setenv("EMORI_BARGE_EGO", "on")
    caplog.set_level(logging.WARNING)
    assert ego_noise.effective_ego_mode() == ego_noise.EGO_OBSERVE
    assert any("needs EMORI_BARGE_QUIET=1" in r.getMessage() for r in caplog.records)
    monkeypatch.setenv("EMORI_BARGE_QUIET", "1")
    assert ego_noise.effective_ego_mode() == ego_noise.EGO_ON
    monkeypatch.setenv("EMORI_BARGE_EGO", "loud")
    assert ego_noise.ego_mode() == ego_noise.EGO_OFF


def test_the_watcher_builds_the_layer_from_the_env(monkeypatch, tmp_path):
    monkeypatch.setenv("EMORI_BARGE_EGO", "observe")
    monkeypatch.setenv("EMORI_BARGE_EGO_MODEL", str(tmp_path / "none.json"))
    w = BargeWatcher(ON, session_live=lambda: True, robot_speaking=lambda: True,
                     send_stop=lambda: None, chip=_SeqChip([None]), ducker=_Ducker())
    assert w.ego is not None and not w.ego.acting
    assert w.ego.motion is ego_noise.shared_motion()
    assert w.status()["ego"]["model"] == "fleet fallback"
    assert w.status()["ego"]["quiet_mode"] is False


# --- the motion context ------------------------------------------------------------------

def _antennas(target, d=0.34, interp="minjerk"):
    return MotionIntent(kind="antennas", antennas=target, duration=d, interpolation=interp)


def test_a_still_robot_is_the_still_context():
    ctx = MotionContext().context(10.0)
    assert ctx == Context() and ctx.key == "A0H0V0S2" and ctx.coarse == "A0S2"


def test_commanded_antenna_beats_set_the_antenna_bin_and_the_settle_after_them():
    m = MotionContext(delta_s=0.08)
    m.note_command(_antennas((0.0, 0.0), d=0.1), at=0.0)
    m.note_command(_antennas((0.75, 0.75)), at=1.0)          # a talking beat, 0.34 s
    mid = 1.0 + 0.17 + m.delta_s
    assert m.context(mid).a >= 2                             # ~2.2 rad/s mean, faster at peak
    assert m.context(mid).s == 0
    end = 1.0 + 0.34 + m.delta_s
    assert m.context(end + 0.30).a == 0 and m.context(end + 0.30).s == 1
    assert m.context(end + 0.70).s == 2
    accent = MotionContext()
    accent.note_command(_antennas((0.0, 0.0), d=0.1), at=0.0)
    accent.note_command(_antennas((1.15, 1.15), d=0.29, interp="cartoon"), at=1.0)
    assert accent.context(1.0 + 0.145 + accent.delta_s).a == 3


def test_a_command_starts_after_its_apply_latency_and_is_judged_delta_later():
    m = MotionContext(delta_s=0.08)
    m.note_command(_antennas((0.0, 0.0), d=0.1), at=0.0)
    m.note_command(_antennas((1.0, 1.0), d=0.5), at=1.0, latency=0.05)
    # The window reaches 0.05 s past t - delta: nothing before the move starts at 1.05 s.
    assert m.context(1.05 + m.delta_s - 0.06).a == 0
    assert m.context(1.05 + 0.25 + m.delta_s).a >= 1


def test_a_recorded_move_is_its_own_context_until_it_is_cut():
    m = MotionContext(delta_s=0.0)
    m.note_recorded("cheerful1", at=5.0, duration=3.0)
    ctx = m.context(6.23)
    assert ctx.move == "cheerful1" and ctx.key == "R:cheerful1@1.2" and ctx.coarse == "R:cheerful1"
    m.note_recorded_end(6.5)
    after = m.context(6.6)
    assert after.move is None and after.s == 0
    assert m.context(7.5).s == 2


def test_the_poll_adds_measured_antennas_body_yaw_and_the_face_followers_slew():
    m = MotionContext(delta_s=0.0)
    for k in range(6):
        m.note_pose(10.0 + 0.1 * k, (0.0, 0.0, 0.0), antennas=[0.25 * k, 0.0], body_yaw=0.0)
    assert m.context(10.5).a == 2                              # 2.5 rad/s, measured
    turn = MotionContext(delta_s=0.0)
    for k in range(6):
        turn.note_pose(20.0 + 0.1 * k, (0.0, 0.0, math.radians(2.0 * k)), antennas=[0.0, 0.0])
    ctx = turn.context(20.5)
    assert ctx.h == 1 and ctx.slew                             # 20 deg/s, nobody commanded it
    assert turn.face_motion_age(20.5) == pytest.approx(0.0)
    assert turn.face_motion_age(22.0) == pytest.approx(1.5)
    body = MotionContext(delta_s=0.0)
    for k in range(6):
        body.note_pose(30.0 + 0.1 * k, (0.0, 0.0, 0.0), body_yaw=math.radians(4.0 * k))
    assert body.context(30.5).h == 2                           # body yaw turns the array too


def test_a_commanded_head_turn_is_not_a_slew():
    m = MotionContext(delta_s=0.0)
    m.note_command(MotionIntent(kind="goto", head=HeadPose(), duration=0.1), at=0.0)
    m.note_command(MotionIntent(kind="goto", head=HeadPose(yaw=10.0), duration=0.5), at=20.0)
    for k in range(6):
        m.note_pose(20.0 + 0.1 * k, (0.0, 0.0, math.radians(4.0 * k)))
    ctx = m.context(20.3)
    assert ctx.h >= 1 and not ctx.slew


def test_the_voice_level_bins():
    m = MotionContext()
    m.set_voice_level(lambda: 0.8)
    assert m.context(1.0).v == 2
    m.set_voice_level(lambda: (_ for _ in ()).throw(RuntimeError()))
    assert m.context(1.0).v == 0


def test_quiet_mode_is_asked_through_the_handler_the_player_registers():
    m = MotionContext()
    assert m.quiet_available is False and m.quiet_motion(0.6) is False
    asked = []
    m.set_quiet_handler(lambda s: asked.append(s) or True)
    assert m.quiet_motion(0.6) is True and asked == [0.6]
    m.set_quiet_handler(lambda s: 1 / 0)
    assert m.quiet_motion(0.6) is False


# --- the motor term ----------------------------------------------------------------------

def test_the_fleet_fallback_gives_a_still_robot_no_noise_and_a_moving_one_some():
    model = MotorNoiseModel()
    assert model.survival(Context()) == (0.0,) * 6
    assert model.survival(Context(v=2)) == (0.0,) * 6
    beat = model.survival(Context(a=2, s=0))
    assert beat[0] > 0.02 and list(beat) == sorted(beat, reverse=True)
    assert model.survival(Context(a=0, s=1))[0] > 0                  # just settled
    assert model.survival(Context(h=1))[0] <= 0.02                    # head beats: quiet edge
    assert model.survival(Context(move="x", offset=0.3))[0] > 0.2


def test_the_survival_at_a_reads_energy_is_its_bucket_or_the_one_below():
    row = (0.5, 0.4, 0.3, 0.2, 0.1, 0.05)
    assert MotorNoiseModel.at_energy(row, 5.0e3) == 0.5
    assert MotorNoiseModel.at_energy(row, 1.0e5) == 0.4
    assert MotorNoiseModel.at_energy(row, 2.9e5) == 0.4
    assert MotorNoiseModel.at_energy(row, 5.0e7) == 0.05
    assert MotorNoiseModel.at_energy(row, None) == 0.5


def test_a_robot_table_is_loaded_pooled_and_saved(tmp_path):
    path = tmp_path / "ego_noise.json"
    model = MotorNoiseModel({"A2S0": (0.3, 0.2, 0.1, 0.05, 0.0, 0.0),
                             "R:cheerful1@1.2": (0.6, 0.5, 0.4, 0.3, 0.2, 0.1)}, delta_s=0.06)
    model.save(str(path))
    assert b"\r" not in path.read_bytes()
    loaded = MotorNoiseModel.load(str(path))
    assert loaded.source == "robot table (2 cells)" and loaded.delta_s == 0.06
    # a sparse cell pools into its A x S parent
    assert loaded.survival(Context(a=2, h=1, v=2, s=0)) == (0.3, 0.2, 0.1, 0.05, 0.0, 0.0)
    # the recorded move's own template
    assert loaded.survival(Context(move="cheerful1", offset=1.2))[0] == 0.6
    # a cell the table lacks: the fleet fallback
    assert loaded.survival(Context(a=3, s=0)) == MotorNoiseModel().survival(Context(a=3, s=0))


def test_an_unusable_table_falls_back_and_a_bad_row_is_cleaned(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    assert MotorNoiseModel.load(str(tmp_path / "missing.json")).source == "fleet fallback"
    bad = tmp_path / "bad.json"
    bad.write_text('{"version": 99}', encoding="utf-8")
    assert MotorNoiseModel.load(str(bad)).source == "fleet fallback"
    assert any("another version" in r.getMessage() for r in caplog.records)
    junk = tmp_path / "junk.json"
    junk.write_text("not json", encoding="utf-8")
    assert MotorNoiseModel.load(str(junk)).source == "fleet fallback"
    rows = tmp_path / "rows.json"
    rows.write_text(json.dumps({"version": 1, "buckets": list(ENERGY_BUCKETS), "cells": {
        "A1": [0.1, 0.3, 0.05, 2.0, 0.0, 0.0], "A2": [0.1, 0.1], "A3": [0.1, "x", 0, 0, 0, 0]}}),
        encoding="utf-8")
    loaded = MotorNoiseModel.load(str(rows))
    assert loaded.cells == {"A1": (0.1, 0.1, 0.05, 0.05, 0.0, 0.0)}


def test_q_combines_the_motor_term_and_the_room():
    layer = EgoLayer("on", motion=MotionContext(), model=MotorNoiseModel({"A0": (0.2,) * 6}),
                     room=RoomRate(enabled=False))
    assert layer.read(1.0, 5.0e5).q == pytest.approx(0.2)
    layer.room = SimpleNamespace(rate=0.1)
    assert layer.read(1.0, 5.0e5).q == pytest.approx(1 - 0.8 * 0.9)
    assert layer.read(1.0, 5.0e5).quiet is False


# --- the room term -----------------------------------------------------------------------

def test_the_room_learns_from_isolated_reads_only(caplog):
    caplog.set_level(logging.WARNING)
    room = RoomRate(tau_s=5.0, cap=0.15)
    t = 0.0
    # runs of speech (3 near reads in a row) teach it nothing
    for k in range(400):
        room.observe(t, k % 10 < 3, True)
        t += TICK
    assert room.rate == pytest.approx(0.0, abs=1e-9)
    # an isolated near read every 4th read: the room's own noise
    for k in range(400):
        room.observe(t, k % 4 == 0, True)
        t += TICK
    assert room.rate == pytest.approx(0.15)
    assert any("room desensitised" in r.getMessage() for r in caplog.records)
    assert RoomRate(enabled=False).rate == 0.0


def test_the_second_before_a_stop_never_feeds_the_room():
    room = RoomRate(tau_s=2.0)
    t = 0.0
    for k in range(18):
        room.observe(t, k % 4 == 0, True)
        t += TICK
    room.stopped(t)
    for _ in range(60):
        room.observe(t, False, True)
        t += TICK
    assert room.rate == 0.0
    ineligible = RoomRate(tau_s=2.0)
    for k in range(200):
        ineligible.observe(k * TICK, k % 4 == 0, False)
    assert ineligible.rate == 0.0


# --- the decision with credit --------------------------------------------------------------

def _ego_feed(d, start, readings, view, *, face=1.0, step=TICK):
    out, t = [], start
    for r in readings:
        out.append(d.feed(t, r, True, face, None, ego=view))
        t += step
    return out, t


MOVING = EgoRead(key="A2H0V1S0", coarse="A2S0", q=0.5, quiet=False)
QUIET_CTX = EgoRead(key="A0H0V1S2", coarse="A0S2", q=0.0, quiet=True)


def test_two_reads_the_motion_could_explain_do_not_duck_three_do():
    d = BargeDetector(BargeConfig())
    out, _ = _ego_feed(d, 0.0, [_near(), _near()], MOVING)
    assert out == [QUIET, None]                  # the first asks the body to go quiet
    out, _ = _ego_feed(d, 0.11, [_near()], MOVING)
    assert out == [DUCK]                         # credit 1.5 >= 1.4
    still = BargeDetector(BargeConfig())
    assert _ego_feed(still, 0.0, [_near(), _near()], QUIET_CTX)[0] == [None, DUCK]


def test_quiet_mode_is_asked_once_and_extended_while_the_voice_goes_on_up_to_its_cap():
    c = BargeConfig()
    d = BargeDetector(c)
    d.feed(0.0, _near(), True, 1.0, None, ego=MOVING)
    assert d.quiet_request == pytest.approx(c.quiet_s)
    requests, t = [], TICK
    for _ in range(60):
        action = d.feed(t, _near(), True, 1.0, None, ego=MOVING)
        assert action != QUIET
        if d.quiet_request is not None:
            requests.append(t + d.quiet_request)
        t += TICK
    assert requests and max(requests) == pytest.approx(c.quiet_max_s)
    # no face, no quiet mode: a voice the robot cannot see does not move its body
    blind = BargeDetector(c)
    blind.feed(0.0, _near(), True, None, None, ego=MOVING)
    assert blind.quiet_request is None
    # a quiet motor context never asks
    calm = BargeDetector(c)
    calm.feed(0.0, _near(), True, 1.0, None, ego=QUIET_CTX)
    assert calm.quiet_request is None


def test_a_person_talking_over_moving_motors_still_stops_the_robot():
    # No blanking: with no quiet mode at all, a full second of credit stops it.
    d = BargeDetector(BargeConfig())
    out, t = _ego_feed(d, 0.0, [_near()] * 40, EgoRead(q=0.3, quiet=False, coarse="A2S0"))
    stop_at = out.index(STOP) * TICK
    assert DUCK in out and 1.3 <= stop_at <= 1.5            # 1.0 s / 0.7 credit per read
    # With quiet mode, three reads heard while the body is quiet confirm at today's time.
    d2 = BargeDetector(BargeConfig())
    views = [EgoRead(q=0.3, quiet=False, coarse="A2S0")] * 8 + [QUIET_CTX] * 30
    out2, t = [], 0.0
    for v in views:
        out2.append(d2.feed(t, _near(), True, 1.0, None, ego=v))
        t += TICK
    assert out2.index(STOP) < out.index(STOP)
    assert out2.index(STOP) * TICK >= BargeConfig().stop_span_s


def test_motor_noise_bursts_alone_never_stop_the_robot():
    d = BargeDetector(BargeConfig())
    # 0.3 s beat-locked bursts of near reads during antenna motion, as many as 40 s of them
    readings = ([_near()] * 3 + [_quiet_read()] * 3) * 120
    out, _ = _ego_feed(d, 0.0, readings, EgoRead(q=0.6, quiet=False, coarse="A3S0"))
    assert STOP not in out and DUCK not in out


def test_after_five_quiet_modes_with_no_duck_a_context_needs_two_reads_of_three():
    c = BargeConfig()
    d = BargeDetector(c)
    t = 0.0
    for _ in range(5):
        assert d.feed(t, _near(), True, 1.0, None, ego=MOVING) == QUIET
        t += TICK
        for _ in range(int(c.quiet_s / TICK) + 3):
            d.feed(t, _quiet_read(), True, 1.0, None, ego=MOVING)
            t += TICK
    assert d.feed(t, _near(), True, 1.0, None, ego=MOVING) is None     # escalated
    assert d.feed(t + TICK, _near(), True, 1.0, None, ego=MOVING) == QUIET
    # 60 s later the context is trusted again
    d.feed(t + 30, None, False)
    for _ in range(int(c.quiet_max_s / TICK) + 3):
        t += TICK
        d.feed(t + 61, _quiet_read(), True, 1.0, None, ego=MOVING)
    assert d.feed(t + 200, _near(), True, 1.0, None, ego=MOVING) == QUIET


def test_a_context_that_hears_itself_counts_at_most_half_a_read(caplog):
    caplog.set_level(logging.WARNING)
    # The session-wide self-check out of the way (it would switch barge-in off first).
    d = BargeDetector(BargeConfig())
    d._selfcheck = lambda dt, near: None
    ctx = EgoRead(q=0.0, quiet=False, coarse="A1S0", key="A1H0V0S0")
    t = 0.0
    for k in range(250):                    # 50 % near over 13.7 s of robot speech
        d.feed(t, _near() if k % 2 else _quiet_read(), True, None, None, ego=ctx)
        t += TICK
    assert "A1S0" in d.ctx_capped and "A0S2" not in d.ctx_capped
    assert any(r.getMessage().startswith("[BARGE] context A1S0:") for r in caplog.records)
    d.feed(t, _near(), True, 1.0, None, ego=ctx)
    assert d.last_w == 0.5
    d.feed(t + TICK, _near(), True, 1.0, None, ego=QUIET_CTX)
    assert d.last_w == 1.0


def test_while_the_face_follower_turns_the_head_a_longer_gap_keeps_the_run():
    c = BargeConfig()
    slewing = EgoRead(slew=True)
    for view, expect in ((slewing, None), (EgoRead(), RELEASE)):
        d = BargeDetector(c)
        out, t = _ego_feed(d, 0.0, [_near()] * 4, view)
        assert DUCK in out
        action = None
        for _ in range(int(0.62 / TICK)):
            action = d.feed(t, _quiet_read(), True, 1.0, None, ego=view) or action
            t += TICK
        assert action == expect


def test_a_face_lost_while_the_camera_moved_keeps_with_the_motion_trackers_age():
    c = BargeConfig()
    lost = 4.0                                      # over face_window_s (3), under 6
    d = BargeDetector(c)
    out, _ = _ego_feed(d, 0.0, [_near()] * 3, EgoRead(face_motion_age=1.0), face=lost)
    assert DUCK in out
    d2 = BargeDetector(c)
    out2, _ = _ego_feed(d2, 0.0, [_near()] * 3, EgoRead(face_motion_age=None), face=lost)
    assert DUCK not in out2


def test_face_motion_recent_s_comes_from_the_env(monkeypatch):
    assert BargeConfig.from_env().face_motion_recent_s == 2.0
    monkeypatch.setenv("EMORI_BARGE_FACE_MOTION_RECENT_S", "3.5")
    monkeypatch.setenv("EMORI_BARGE_DUCK_CREDIT", "1.8")
    monkeypatch.setenv("EMORI_BARGE_QUIET_S", "99")
    c = BargeConfig.from_env()
    assert c.face_motion_recent_s == 3.5 and c.duck_credit == 1.8 and c.quiet_s == 0.6


# --- the watcher -------------------------------------------------------------------------

class _Motion(MotionContext):
    """A motion context that reports a fixed context."""

    def __init__(self, ctx: Context):
        super().__init__()
        self._fixed = ctx

    def context(self, t=None):
        return self._fixed


def _watcher(mode: str, ego, *, reading=None):
    state = SimpleNamespace(stops=0)
    chip = _SeqChip([reading or _near()])
    ducker = _Ducker()
    w = BargeWatcher(ON, session_live=lambda: True, robot_speaking=lambda: True,
                     send_stop=lambda: setattr(state, "stops", state.stops + 1),
                     face_age=lambda: 1.0, config=BargeConfig(), chip=chip, ducker=ducker,
                     ego=ego)
    w.on_page_stage("caps", {"barge": 1})
    return w, state, chip, ducker


def _ticks(w, n, start=0.0):
    out, t = [], start
    for _ in range(n):
        out.append(w.tick(t))
        t += TICK
    return out


def test_observe_logs_what_the_ego_layer_would_do_and_acts_as_today(caplog):
    caplog.set_level(logging.WARNING)
    beat = Context(a=3, s=0)
    ego = EgoLayer(ego_noise.EGO_OBSERVE, motion=_Motion(beat), model=MotorNoiseModel(),
                   room=RoomRate(enabled=False))
    w, state, _chip, ducker = _watcher(OBSERVE, ego)
    base, bstate, _c, bducker = _watcher(OBSERVE, None)
    assert _ticks(w, 30) == _ticks(base, 30)
    assert state.stops == bstate.stops and ducker.events == bducker.events
    msgs = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("[BARGE] would quiet 0.6 s (ctx A3H0V0S0") for m in msgs)
    episode = next(m for m in msgs if m.startswith("[BARGE] episode"))
    assert " shadow=" in episode
    reads = episode.split(" shadow=")[1].split(" ", 1)[1].split()
    assert all(len(r.split("/")) == 13 for r in reads if not r.endswith("/-"))
    status = w.status()["ego"]
    assert status["mode"] == "observe" and status["quiet"] >= 1


def test_on_asks_the_player_to_go_quiet_and_says_when_there_is_no_quiet_mode(caplog):
    caplog.set_level(logging.WARNING)
    motion = _Motion(Context(a=2, s=0))
    ego = EgoLayer(ego_noise.EGO_ON, motion=motion, model=MotorNoiseModel(),
                   room=RoomRate(enabled=False))
    w, state, _chip, _ducker = _watcher(ON, ego)
    out = _ticks(w, 3)
    assert out[0] == QUIET
    assert w.counters.quiet == 1 and w.counters.quiet_refused == 1
    assert any("(no quiet mode)" in r.getMessage() for r in caplog.records)
    asked = []
    motion2 = _Motion(Context(a=2, s=0))
    motion2.set_quiet_handler(lambda s: asked.append(round(s, 2)) or True)
    ego2 = EgoLayer(ego_noise.EGO_ON, motion=motion2, model=MotorNoiseModel(),
                    room=RoomRate(enabled=False))
    w2, state2, _c2, _d2 = _watcher(ON, ego2)
    out2 = _ticks(w2, 40)
    assert asked[0] == 0.6 and len(asked) > 1               # extended while the voice goes on
    assert w2.counters.quiet_refused == 0
    assert DUCK in out2 and STOP in out2 and state2.stops == 1   # credit 1 s: no blanking
    msgs = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("[BARGE] stop (direction") and " ctx A2H0V0S0 q " in m for m in msgs)
    assert any(m.startswith("[BARGE] today's rule would stop") for m in msgs)


def test_on_never_asks_for_quiet_when_the_page_cannot_stop_a_reply():
    asked = []
    motion = _Motion(Context(a=2, s=0))
    motion.set_quiet_handler(lambda s: asked.append(s) or True)
    ego = EgoLayer(ego_noise.EGO_ON, motion=motion, model=MotorNoiseModel(),
                   room=RoomRate(enabled=False))
    w = BargeWatcher(ON, session_live=lambda: True, robot_speaking=lambda: True,
                     send_stop=lambda: None, face_age=lambda: 1.0, chip=_SeqChip([_near()]),
                     ducker=_Ducker(), ego=ego)
    _ticks(w, 5)
    assert asked == [] and w.counters.quiet == 1


def test_the_watcher_feeds_the_room_only_from_quiet_listening_reads():
    room = RoomRate(tau_s=1.0)
    ego = EgoLayer(ego_noise.EGO_ON, motion=_Motion(Context()), model=MotorNoiseModel.zero(),
                   room=room)
    chip = _SeqChip([])
    w = BargeWatcher(ON, session_live=lambda: True, robot_speaking=lambda: True,
                     send_stop=lambda: None, face_age=lambda: 1.0, chip=chip, ducker=_Ducker(),
                     ego=ego)
    t = 0.0
    for k in range(200):
        chip._readings, chip.reads = [_near() if k % 5 == 0 else _quiet_read()], 0
        w.tick(t)
        t += TICK
    assert room.rate > 0.05


# --- the driver feeds it -------------------------------------------------------------------

def test_the_player_and_the_state_poll_feed_the_shared_context(monkeypatch):
    monkeypatch.setenv("EMORI_BARGE_EGO", "observe")
    from emori_adapter.hostapp.driver import LiveDriver, RobotPlayer
    motion = ego_noise.shared_motion()
    assert motion is not None
    applied = []
    player = RobotPlayer.__new__(RobotPlayer)
    player._client = SimpleNamespace(apply=applied.append)
    player._ego = ego_noise.shared_motion()
    import time as _time
    now = _time.monotonic()
    player._apply_traced(_antennas((0.0, 0.0), d=0.05), 0, 0)
    player._apply_traced(_antennas((1.0, 1.0), d=0.4), 0, 1)
    assert len(applied) == 2
    assert motion.context(_time.monotonic() + 0.2 + motion.delta_s - 0.05).a >= 1
    fake = SimpleNamespace(_head_prev=None, head_fast_at=None, node_face_seen_at=None,
                           _ego_motion=motion)
    LiveDriver.note_head_pose(fake, {"head_pose": {"roll": 0.0, "pitch": 0.0, "yaw": 0.0},
                                     "antennas_position": [0.1, 0.2], "body_yaw": 0.0})
    assert motion._poll and motion._poll[-1][1] == (0.2, 0.1)
    assert now > 0
