"""Barge-in's ego-noise layer (hostapp/ego_noise.py and the confirm-in-quiet rule in
barge_in.py).

The rule that must hold first: with EMORI_BARGE_EGO unset, or with the ego layer on but the
robot still (no suspect read) and no table, every action and its time are today's, on every
recorded fixture. Then: the motion verdict (antennas, head mean speed, recorded moves, the
face follower), the optional table and room term, the decision (suspect reads never count,
they ask for quiet; quiet reads count as today's), the escalation's score, the natural voice
and the watcher. tests/test_ego_replay.py replays robot 1's own motor-noise bench."""

from __future__ import annotations

import gzip
import json
import logging
import math
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from emori_adapter.behavior import repertoire as rep
from emori_adapter.hostapp import ego_noise
from emori_adapter.hostapp.barge_in import (
    DUCK, OBSERVE, ON, QUIET, RELEASE, STOP, BargeConfig, BargeDetector, BargeWatcher,
    ChipReading, VoiceDucker)
from emori_adapter.hostapp.ego_noise import (
    ENERGY_BUCKETS, Context, EgoLayer, EgoRead, Motion, MotionContext, MotorNoiseModel,
    RoomRate)
from emori_adapter.hostapp.mic_gate import FRONT_RAD
from emori_adapter.models import HeadPose, MotionIntent

FIXTURES = Path(__file__).parent / "fixtures" / "barge_in"
FRONT = FRONT_RAD
TICK = 0.055


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("EMORI_BARGE_EGO", "EMORI_BARGE_QUIET", "EMORI_BARGE_EGO_MODEL",
                 "EMORI_BARGE_EGO_HEAD_DPS", "EMORI_BARGE_EGO_SETTLE_S",
                 "EMORI_BARGE_QUIET_HEAD_DPS", "EMORI_BARGE_NATURAL"):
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


def _still_layer(model=None, mode: str = ego_noise.EGO_ON, *, quiet: bool = True) -> EgoLayer:
    motion = MotionContext()
    if quiet:
        motion.set_quiet_handler(lambda s: True)
    return EgoLayer(mode, motion=motion, model=model, room=RoomRate(enabled=False))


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
                d.state, d._run, d._run_any = BargeDetector.LISTEN, 0, 0
    return out


def _views():
    """Ego views that must all give today's actions: the still view, the rule on a robot that
    does not move (no motion fed), and the same with a zero table."""

    def layer_view(layer):
        return lambda t, d, r: layer.read(t, d.front_energy(r))

    return {"still": lambda t, d, r: EgoRead(),
            "rule_still": layer_view(_still_layer()),
            "zero_table": layer_view(_still_layer(MotorNoiseModel.zero()))}


@pytest.mark.parametrize("run", ["speaker75_a", "speaker75_b", "speaker100"])
def test_p1_the_ego_layer_on_a_still_robot_is_todays_rule_on_the_speaker_runs(run):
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
def test_p1_the_ego_layer_on_a_still_robot_is_todays_rule_on_the_direction_bench(run, config):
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
        self.base = 1.0

    def set_base(self, v):
        self.base = v
        self.events.append(f"base {v}")

    def duck(self, v):
        self.events.append(f"duck {v}")
        self.ducked = True

    def ramp_to(self, v, s):
        self.events.append(f"ramp {v} {s}")
        self.ducked = v < self.base

    def restore(self):
        self.events.append("restore")
        self.ducked = False

    def close(self):
        self.events.append("close")


def _watch_run(run: str, mode: str, ego, config=None) -> tuple[list, list, int, int]:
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
                     send_stop=send_stop, face_age=lambda: 1.0, config=config or BargeConfig(),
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
def test_p1_the_watcher_acts_identically_with_the_ego_layer_off_observing_or_on_a_still_robot(
        run):
    base = _watch_run(run, ON, None)
    assert base[0]
    # on and acting (quiet mode wired), the robot still, the natural voice off: identical
    # actions, volume moves, stops and reads
    acting = _still_layer()
    assert acting.acting
    assert _watch_run(run, ON, acting, BargeConfig(natural=False)) == base
    # observe acts as today whatever the motion and the table say
    beats = MotionContext()
    beats.note_command(_antennas((0.0, 0.0), d=0.05), at=0.0)
    for k in range(400):
        beats.note_command(_antennas((0.8, -0.8) if k % 2 else (-0.8, 0.8)), at=0.34 * k)
    noisy = EgoLayer(ego_noise.EGO_OBSERVE, motion=beats,
                     model=MotorNoiseModel({"A0": (0.9,) * 6}), room=RoomRate())
    assert _watch_run(run, ON, noisy) == base


def test_on_with_the_natural_voice_acts_at_the_same_times_and_only_moves_the_volume_softly():
    base = _watch_run("speaker75_a", ON, None)
    natural = _watch_run("speaker75_a", ON, _still_layer())
    assert natural[0] == base[0] and natural[2] == base[2] and natural[3] == base[3]
    assert "duck 0.45" in base[1]
    soft = round(0.75 * 10 ** (-6 / 60), 2)
    assert f"ramp {soft} 0.1" in natural[1] and "ramp 0.0 0.15" in natural[1]
    assert not any(e.startswith("duck") for e in natural[1])


def test_nothing_is_created_or_fed_while_the_flag_is_unset():
    assert ego_noise.ego_mode() == "off"
    assert ego_noise.shared_motion() is None
    w = BargeWatcher(ON, session_live=lambda: True, robot_speaking=lambda: True,
                     send_stop=lambda: None, chip=_SeqChip([None]), ducker=_Ducker())
    assert w.ego is None and w.shadow is None and not w.natural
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


def test_on_acts_only_once_the_players_quiet_mode_is_wired(caplog):
    caplog.set_level(logging.WARNING)
    unwired = _still_layer(quiet=False)
    assert unwired.mode == ego_noise.EGO_ON and not unwired.acting
    w = BargeWatcher(ON, session_live=lambda: True, robot_speaking=lambda: True,
                     send_stop=lambda: None, chip=_SeqChip([None]), ducker=_Ducker(),
                     ego=unwired)
    assert not w.ego_acting and not w.natural
    assert w.status()["ego"]["acting"] is False
    msgs = [r.getMessage() for r in caplog.records]
    assert sum("the player has no quiet mode" in m for m in msgs) == 1
    wired = BargeWatcher(ON, session_live=lambda: True, robot_speaking=lambda: True,
                         send_stop=lambda: None, chip=_SeqChip([None]), ducker=_Ducker(),
                         ego=_still_layer())
    assert wired.ego_acting and wired.natural


def test_the_watcher_builds_the_layer_from_the_env(monkeypatch, tmp_path):
    monkeypatch.setenv("EMORI_BARGE_EGO", "observe")
    monkeypatch.setenv("EMORI_BARGE_EGO_MODEL", str(tmp_path / "none.json"))
    monkeypatch.setenv("EMORI_BARGE_EGO_HEAD_DPS", "25")
    monkeypatch.setenv("EMORI_BARGE_EGO_SETTLE_S", "0.3")
    w = BargeWatcher(ON, session_live=lambda: True, robot_speaking=lambda: True,
                     send_stop=lambda: None, chip=_SeqChip([None]), ducker=_Ducker())
    assert w.ego is not None and not w.ego.acting
    assert w.ego.motion is ego_noise.shared_motion()
    assert w.ego.motion.head_dps == 25.0 and w.ego.motion.settle_s == 0.3
    assert w.status()["ego"]["model"] == "rule"
    assert w.status()["ego"]["quiet_mode"] is False


# --- the motion verdict --------------------------------------------------------------------

def _antennas(target, d=0.34, interp="minjerk"):
    return MotionIntent(kind="antennas", antennas=target, duration=d, interpolation=interp)


def _head(yaw=0.0, pitch=0.0, roll=0.0, d=0.34, interp="ease_in_out"):
    return MotionIntent(kind="goto", head=HeadPose(yaw=yaw, pitch=pitch, roll=roll),
                        duration=d, interpolation=interp)


def test_a_still_robot_is_quiet():
    ctx, motion = MotionContext().assess(10.0)
    assert ctx == Context() and ctx.key == "A0H0V0S2" and ctx.coarse == "A0S2"
    assert motion == Motion() and not motion.suspect and motion.why == ""


def test_an_antenna_move_is_suspect_until_it_has_settled():
    m = MotionContext(delta_s=0.08, settle_s=0.25)
    m.note_command(_antennas((0.0, 0.0), d=0.1), at=0.0)
    m.note_command(_antennas((0.75, -0.75)), at=1.0)          # a talking beat, 0.34 s
    assert not m.motion(1.0).suspect                           # the chip lags the motion
    assert m.motion(1.0 + 0.17).why == "A"
    end = 1.34
    assert m.motion(end + 0.20).antennas                       # settling
    assert not m.motion(end + 0.30).suspect                    # settled
    assert m.context(1.0 + 0.17 + m.delta_s).a >= 2            # 4.4 rad/s mean
    # a move to where the antennas already are (held) is not a move
    m.note_command(_antennas((0.75, -0.75), d=0.34), at=3.0)
    assert not m.motion(3.2).suspect


def test_the_head_is_judged_on_a_moves_mean_speed_not_its_eased_peak():
    m = MotionContext(delta_s=0.0, head_dps=20.0)
    m.note_command(_head(d=0.05), at=0.0)
    m.note_command(_head(yaw=10.0, d=0.6), at=1.0)             # 16.7 deg/s mean, peak 26
    assert not m.motion(1.3).suspect
    m.note_command(_head(yaw=0.0, d=0.4), at=2.0)              # 25 deg/s mean
    assert m.motion(2.2).why == "H"


def test_talking_beats_with_the_antennas_held_are_fast_head_and_quiet_once_slowed():
    # Defect 1 of the first review: talking beats always read as fast head motion, so quiet
    # mode could never produce a quiet read. With the head judged on the mean, the beats as
    # authored are suspect, and the same beats slowed under quiet mode's 15 deg/s are not.
    m = MotionContext(delta_s=0.08, head_dps=20.0)
    beats = rep.talking_flow(beats=6, variant=1)
    t, ref = 0.0, (0.0, 0.0, 0.0)
    m.note_command(_head(d=0.05), at=t)
    t = 0.5
    suspect_seen = False
    for it in beats:
        m.note_command(it.model_copy(update={"antennas": None, "body_yaw": None}), at=t)
        suspect_seen = suspect_seen or m.motion(t + it.duration / 2 + m.delta_s).head
        ref = (it.head.roll, it.head.pitch, it.head.yaw)
        t += it.duration
    assert suspect_seen
    quiet_t0 = t
    for it in beats:
        span = math.dist((it.head.roll, it.head.pitch, it.head.yaw), ref)
        f = min(1.0, 15.0 * it.duration / span) if span else 1.0
        head = HeadPose(roll=ref[0] + (it.head.roll - ref[0]) * f,
                        pitch=ref[1] + (it.head.pitch - ref[1]) * f,
                        yaw=ref[2] + (it.head.yaw - ref[2]) * f)
        m.note_command(MotionIntent(kind="goto", head=head, duration=it.duration,
                                    interpolation="ease_in_out"), at=t)
        ref = (head.roll, head.pitch, head.yaw)
        t += it.duration
    probes = [quiet_t0 + 0.3 + k * TICK for k in range(int((t - quiet_t0 - 0.3) / TICK))]
    assert probes and not any(m.motion(x).suspect for x in probes)


def test_a_measured_fast_head_counts_during_a_hub_move_but_the_followers_slew_does_not():
    hub = MotionContext(delta_s=0.0, head_dps=20.0)
    hub.note_command(_head(d=0.05), at=0.0)
    hub.note_command(_head(yaw=5.0, d=0.5), at=20.0)           # 10 deg/s commanded
    for k in range(6):                                          # 40 deg/s measured
        hub.note_pose(20.0 + 0.1 * k, (0.0, 0.0, math.radians(4.0 * k)))
    assert hub.motion(20.5).why == "H" and not hub.context(20.5).slew
    follower = MotionContext(delta_s=0.0)
    for k in range(6):
        follower.note_pose(20.0 + 0.1 * k, (0.0, 0.0, math.radians(4.0 * k)), antennas=[0, 0])
    ctx, motion = follower.assess(20.5)
    assert ctx.slew and not motion.suspect                     # the robot turning to someone
    assert ctx.h == 2


def test_lagging_poll_samples_after_a_commanded_move_are_not_a_slew():
    # Defect 5: the poll runs ~0.15 s behind; its samples of a move just ended must not read
    # as the face follower turning the head.
    m = MotionContext(delta_s=0.0)
    m.note_command(_head(d=0.05), at=0.0)
    m.note_command(_head(yaw=12.0, d=0.4), at=10.0)
    for k in range(8):                     # the move as polled, 0.15 s late
        yaw = 12.0 * min(1.0, max(0.0, (0.1 * k - 0.15) / 0.4))
        m.note_pose(10.0 + 0.1 * k, (0.0, 0.0, math.radians(yaw)))
    for t in (10.45, 10.5, 10.55, 10.6, 10.65, 10.7):
        assert not m.context(t).slew, t


def test_measured_antennas_and_body_yaw_and_a_recorded_move():
    m = MotionContext(delta_s=0.0)
    for k in range(6):
        m.note_pose(10.0 + 0.1 * k, (0.0, 0.0, 0.0), antennas=[0.25 * k, 0.0], body_yaw=0.0)
    assert m.context(10.5).a == 2 and m.motion(10.5).why == "A"
    body = MotionContext(delta_s=0.0)
    body.note_command(MotionIntent(kind="goto", body_yaw=0.0, duration=0.05), at=0.0)
    body.note_command(MotionIntent(kind="goto", body_yaw=math.radians(15), duration=0.5), at=30.0)
    assert body.motion(30.25).why == "H"                        # body yaw turns the array
    rec = MotionContext(delta_s=0.0)
    rec.note_recorded("cheerful1", at=5.0, duration=3.0)
    ctx, motion = rec.assess(6.23)
    assert ctx.key == "R:cheerful1@1.2" and ctx.coarse == "R:cheerful1" and motion.why == "R"
    rec.note_recorded_end(6.5)
    assert not rec.motion(6.6).suspect and rec.context(6.6).s == 0
    assert rec.context(7.5).s == 2


def test_the_cameras_own_motion_age_uses_mean_speeds():
    m = MotionContext(delta_s=0.0)
    m.note_command(_head(d=0.05), at=0.0)
    m.note_command(_head(yaw=4.0, d=0.5), at=10.0)              # 8 deg/s mean, 12.6 peak
    assert m.face_motion_age(11.0) is None or m.face_motion_age(11.0) > 5
    m.note_command(_head(yaw=-4.0, d=0.5), at=12.0)             # 16 deg/s mean
    assert m.face_motion_age(13.0) == pytest.approx(0.5)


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


def test_the_rules_tuning_comes_from_the_env(monkeypatch):
    assert (ego_noise.head_dps(), ego_noise.settle_s(), ego_noise.quiet_head_dps()) == (
        20.0, 0.25, 15.0)
    monkeypatch.setenv("EMORI_BARGE_EGO_HEAD_DPS", "30")
    monkeypatch.setenv("EMORI_BARGE_EGO_SETTLE_S", "9")
    monkeypatch.setenv("EMORI_BARGE_QUIET_HEAD_DPS", "x")
    assert (ego_noise.head_dps(), ego_noise.settle_s(), ego_noise.quiet_head_dps()) == (
        30.0, 0.25, 15.0)


# --- the optional table and the room -------------------------------------------------------

def test_the_survival_at_a_reads_energy_is_its_bucket_or_the_one_below():
    row = (0.5, 0.4, 0.3, 0.2, 0.1, 0.05)
    assert MotorNoiseModel.at_energy(row, 5.0e3) == 0.5
    assert MotorNoiseModel.at_energy(row, 1.0e5) == 0.4
    assert MotorNoiseModel.at_energy(row, 2.9e5) == 0.4
    assert MotorNoiseModel.at_energy(row, 5.0e7) == 0.05
    assert MotorNoiseModel.at_energy(row, None) == 0.5


def test_a_robot_table_is_loaded_pooled_and_saved(tmp_path):
    path = tmp_path / "ego_noise.json"
    model = MotorNoiseModel({"A0S2": (0.3, 0.2, 0.1, 0.05, 0.0, 0.0),
                             "R:cheerful1@1.2": (0.6, 0.5, 0.4, 0.3, 0.2, 0.1)}, delta_s=0.06)
    model.save(str(path))
    assert b"\r" not in path.read_bytes()
    loaded = MotorNoiseModel.load(str(path))
    assert loaded.source == "robot table (2 cells)" and loaded.delta_s == 0.06
    assert loaded.survival(Context(a=0, h=1, v=2, s=2)) == (0.3, 0.2, 0.1, 0.05, 0.0, 0.0)
    assert loaded.survival(Context(move="cheerful1", offset=1.2))[0] == 0.6
    assert loaded.survival(Context(a=3, s=0)) == (0.0,) * 6       # a cell it lacks: 0


def test_no_table_or_an_unusable_one_leaves_the_rule_alone(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    assert MotorNoiseModel.load(str(tmp_path / "missing.json")) is None
    bad = tmp_path / "bad.json"
    bad.write_text('{"version": 99}', encoding="utf-8")
    assert MotorNoiseModel.load(str(bad)) is None
    assert any("another version" in r.getMessage() for r in caplog.records)
    junk = tmp_path / "junk.json"
    junk.write_text("not json", encoding="utf-8")
    assert MotorNoiseModel.load(str(junk)) is None
    rows = tmp_path / "rows.json"
    rows.write_text(json.dumps({"version": 1, "buckets": list(ENERGY_BUCKETS), "cells": {
        "A1": [0.1, 0.3, 0.05, 2.0, 0.0, 0.0], "A2": [0.1, 0.1], "A3": [0.1, "x", 0, 0, 0, 0]}}),
        encoding="utf-8")
    assert MotorNoiseModel.load(str(rows)).cells == {"A1": (0.1, 0.1, 0.05, 0.05, 0.0, 0.0)}


def test_q_is_the_tables_and_the_rooms_and_never_makes_a_read_suspect():
    layer = EgoLayer("on", motion=MotionContext(), model=MotorNoiseModel({"A0": (0.2,) * 6}),
                     room=RoomRate(enabled=False))
    assert layer.read(1.0, 5.0e5).q == pytest.approx(0.2)
    layer.room = SimpleNamespace(rate=0.1)
    view = layer.read(1.0, 5.0e5)
    assert view.q == pytest.approx(1 - 0.8 * 0.9) and view.quiet and not view.suspect
    plain = EgoLayer("on", motion=MotionContext())
    assert plain.read(1.0, 5.0e5).q == 0.0 and not plain.room.enabled


def test_the_room_learns_from_isolated_reads_only(caplog):
    caplog.set_level(logging.WARNING)
    room = RoomRate(tau_s=5.0, cap=0.15)
    t = 0.0
    for k in range(400):
        room.observe(t, k % 10 < 3, True)
        t += TICK
    assert room.rate == pytest.approx(0.0, abs=1e-9)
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


# --- the decision: confirm in quiet ----------------------------------------------------------

def _ego_feed(d, start, readings, view, *, face=1.0, step=TICK):
    out, t = [], start
    for r in readings:
        out.append(d.feed(t, r, True, face, None, ego=view))
        t += step
    return out, t


SUSPECT = EgoRead(key="A2H0V1S0", coarse="A2S0", suspect=True, why="A")
QUIET_CTX = EgoRead(key="A0H0V1S2", coarse="A0S2")


def test_suspect_reads_never_duck_or_stop_and_the_first_asks_for_quiet():
    d = BargeDetector(BargeConfig())
    out, _ = _ego_feed(d, 0.0, [_near()] * 60, SUSPECT)
    assert out[0] == QUIET and DUCK not in out and STOP not in out
    assert d.last_suspect and d.last_w == 0.0
    still = BargeDetector(BargeConfig())
    assert _ego_feed(still, 0.0, [_near(), _near()], QUIET_CTX)[0] == [None, DUCK]


def test_motor_noise_bursts_alone_never_duck_or_stop_the_robot():
    d = BargeDetector(BargeConfig())
    # 0.3 s beat-locked bursts of strong flagged reads during antenna motion, for 40 s
    readings = ([_near(energy=3.0e6)] * 3 + [_quiet_read()] * 3) * 120
    out, _ = _ego_feed(d, 0.0, readings, SUSPECT)
    assert STOP not in out and DUCK not in out and QUIET in out


def test_quiet_mode_is_asked_once_and_extended_while_the_voice_goes_on_up_to_its_cap():
    c = BargeConfig()
    assert c.quiet_s == 1.3 and c.quiet_max_s == 3.0
    d = BargeDetector(c)
    d.feed(0.0, _near(), True, 1.0, None, ego=SUSPECT)
    assert d.quiet_request == pytest.approx(c.quiet_s)
    requests, t = [], TICK
    for _ in range(50):                             # 2.75 s, inside the 3 s cap
        action = d.feed(t, _near(), True, 1.0, None, ego=SUSPECT)
        assert action != QUIET
        if d.quiet_request is not None:
            requests.append(t + d.quiet_request)
        t += TICK
    assert requests and max(requests) == pytest.approx(c.quiet_max_s)
    # no face, no quiet mode: a voice the robot cannot see does not move its body
    blind = BargeDetector(c)
    blind.feed(0.0, _near(), True, None, None, ego=SUSPECT)
    assert blind.quiet_request is None
    # a read in quiet never opens an episode
    calm = BargeDetector(c)
    calm.feed(0.0, _near(), True, 1.0, None, ego=QUIET_CTX)
    assert calm.quiet_request is None


def test_a_person_talking_over_moving_motors_is_heard_once_the_body_is_quiet():
    c = BargeConfig()
    # 6 suspect reads (0.33 s, the body going quiet), then the same voice heard in quiet.
    views = [SUSPECT] * 6 + [QUIET_CTX] * 30
    d = BargeDetector(c)
    out, t = [], 0.0
    for v in views:
        out.append(d.feed(t, _near(), True, 1.0, None, ego=v))
        t += TICK
    assert out[0] == QUIET
    assert out.index(DUCK) == 7                     # the second read in quiet
    stop = out.index(STOP)
    # The stop's span counts from the first suspect read (when the person began), its speech
    # from the reads in quiet (0.5 s of them, read 15): here the span decides, so the stop
    # comes on the very read today's rule stops on.
    today = BargeDetector(c)
    today_out, _ = _ego_feed(today, 0.0, [_near()] * 36, QUIET_CTX)
    assert stop == today_out.index(STOP) == 17


def test_a_gap_over_gap_s_ends_the_stretch_a_suspect_onset_belongs_to():
    c = BargeConfig()
    d = BargeDetector(c)
    _out, t = _ego_feed(d, 0.0, [_near()] * 3, SUSPECT)
    _out, t = _ego_feed(d, t, [_quiet_read()] * 11, SUSPECT)     # 0.6 s: over gap_s
    out, t = _ego_feed(d, t, [_near()] * 2, QUIET_CTX)
    assert out == [None, DUCK]
    duck_at = t - TICK
    out, _ = _ego_feed(d, t, [_near()] * 30, QUIET_CTX)
    assert d._run_start == pytest.approx(duck_at - TICK)        # not the old suspect onset


def test_escalation_scores_a_stop_not_a_duck():
    # Defect 4: an episode that ends in a stop (even after its duck) found a person; one whose
    # duck was released did not.
    c = BargeConfig()
    d = BargeDetector(c)
    t = 0.0
    for _ in range(4):
        out, t = _ego_feed(d, t, [_near()] + [_near()] * 3, SUSPECT)
        out, t = _ego_feed(d, t, [_near()] * 3, QUIET_CTX)
        assert DUCK in out
        out, t = _ego_feed(d, t, [_quiet_read()] * int((c.quiet_max_s + 2.0) / TICK),
                           QUIET_CTX)
        assert RELEASE in out
    outcomes = d._quiet_outcomes["A"]
    assert len(outcomes) == 4 and not any(s for _t, s in outcomes)
    # an interruption heard through quiet mode and stopped: a success
    out, t = _ego_feed(d, t, [_near()] * 4 + [_near()] * 30, SUSPECT)
    d2 = BargeDetector(c)
    out, t2 = _ego_feed(d2, 0.0, [_near()] * 4, SUSPECT)
    out, t2 = _ego_feed(d2, t2, [_near()] * 30, QUIET_CTX)
    assert STOP in out
    for _ in range(int((c.quiet_max_s + 2.0) / TICK)):
        t2 += TICK
        d2.feed(t2, None, False, ego=QUIET_CTX)
    assert [s for _t, s in d2._quiet_outcomes["A"]] == [True]


def test_after_five_quiet_modes_with_no_stop_a_cause_needs_two_reads_of_three():
    c = BargeConfig()
    d = BargeDetector(c)
    t = 0.0
    for _ in range(5):
        assert d.feed(t, _near(), True, 1.0, None, ego=SUSPECT) == QUIET
        t += TICK
        for _ in range(int((c.quiet_s + 1.6) / TICK) + 3):
            d.feed(t, _quiet_read(), True, 1.0, None, ego=SUSPECT)
            t += TICK
    assert d.feed(t, _near(), True, 1.0, None, ego=SUSPECT) is None     # escalated
    assert d.feed(t + TICK, _near(), True, 1.0, None, ego=SUSPECT) == QUIET
    # another cause is not escalated
    head = EgoRead(suspect=True, why="H")
    d2 = BargeDetector(c)
    d2._quiet_outcomes = d._quiet_outcomes
    assert d2.feed(0.0, _near(), True, 1.0, None, ego=head) == QUIET
    # 60 s later the cause is trusted again
    t += 70.0
    d.feed(t, None, False)
    for _ in range(int((c.quiet_max_s + 2.0) / TICK)):
        t += TICK
        d.feed(t, _quiet_read(), True, 1.0, None, ego=SUSPECT)
    assert d.feed(t + 100, _near(), True, 1.0, None, ego=SUSPECT) == QUIET


def test_with_a_table_a_quiet_read_counts_as_one_minus_q():
    c = BargeConfig()
    d = BargeDetector(c)
    low = EgoRead(q=0.4)
    out, _ = _ego_feed(d, 0.0, [_near()] * 3, low)
    assert out == [None, None, DUCK]                # 0.6 + 0.6 < 1.4 <= 1.8


def test_a_context_that_hears_itself_counts_at_most_half_a_read(caplog):
    caplog.set_level(logging.WARNING)
    d = BargeDetector(BargeConfig())
    d._selfcheck = lambda dt, near: None
    ctx = EgoRead(coarse="A1S0", key="A1H0V0S0")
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


def test_the_ego_and_natural_voice_tuning_comes_from_the_env(monkeypatch):
    c = BargeConfig.from_env()
    assert c.face_motion_recent_s == 2.0 and c.natural is None
    assert (c.soft_duck_db, c.duck_ramp_s, c.stop_fade_s, c.stop_fade_grace_s) == (
        6.0, 0.1, 0.15, 1.5)
    monkeypatch.setenv("EMORI_BARGE_FACE_MOTION_RECENT_S", "3.5")
    monkeypatch.setenv("EMORI_BARGE_DUCK_CREDIT", "1.8")
    monkeypatch.setenv("EMORI_BARGE_QUIET_S", "99")
    monkeypatch.setenv("EMORI_BARGE_NATURAL", "0")
    monkeypatch.setenv("EMORI_BARGE_SOFT_DUCK_DB", "9")
    monkeypatch.setenv("EMORI_BARGE_STOP_FADE_S", "2")
    c = BargeConfig.from_env()
    assert c.face_motion_recent_s == 3.5 and c.duck_credit == 1.8 and c.quiet_s == 1.3
    assert c.natural is False and c.soft_duck_db == 9.0 and c.stop_fade_s == 0.15
    monkeypatch.setenv("EMORI_BARGE_NATURAL", "on")
    assert BargeConfig.from_env().natural is True


# --- the natural voice -------------------------------------------------------------------

class _SlowRun:
    """wpctl that takes ``delay`` per call; records each volume and when it was set."""

    def __init__(self, delay: float = 0.02):
        self.delay = delay
        self.sets: list[tuple[float, float]] = []
        self.lock = threading.Lock()

    def __call__(self, argv, **_kwargs):
        if argv[0] == "pw-dump":
            return SimpleNamespace(stdout=json.dumps([{"id": 40, "info": {"props": {
                "node.name": "emori_voice.output"}}}]), returncode=0)
        time.sleep(self.delay)
        with self.lock:
            self.sets.append((time.monotonic(), float(argv[3])))
        return SimpleNamespace(stdout="", returncode=0)

    def volumes(self):
        with self.lock:
            return [v for _t, v in self.sets]


def _settled(run, value, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        vols = run.volumes()
        if vols and vols[-1] == value:
            return True
        time.sleep(0.01)
    return False


def test_a_ramp_glides_in_steps_and_ends_on_time_however_slow_wpctl_is(tmp_path):
    run = _SlowRun(delay=0.02)
    ducker = VoiceDucker(marker=str(tmp_path / "m"), run=run)
    ducker.set_base(0.75)
    ducker.restore()
    assert _settled(run, 0.75)
    began = time.monotonic()
    ducker.ramp_to(0.0, 0.15)
    assert _settled(run, 0.0)
    fade = [(t, v) for t, v in run.sets if t >= began]
    vols = [v for _t, v in fade]
    assert len(vols) >= 3 and vols == sorted(vols, reverse=True)       # a glide, not a step
    assert 0.0 < vols[0] < 0.75
    assert fade[-1][0] - began <= 0.15 + 0.1
    assert ducker.ducked
    ducker.ramp_to(0.75, 0.1)
    assert _settled(run, 0.75) and not ducker.ducked
    ducker.close()


def test_a_newer_request_takes_over_a_glide_at_once(tmp_path):
    run = _SlowRun(delay=0.01)
    ducker = VoiceDucker(marker=str(tmp_path / "m"), run=run)
    ducker.set_base(0.75)
    ducker.restore_now()
    ducker.ramp_to(0.0, 1.0)
    time.sleep(0.1)
    ducker.restore()                                  # a step back up mid-glide
    assert _settled(run, 0.75)
    time.sleep(0.15)
    assert run.volumes()[-1] == 0.75                  # the glide did not resume
    ducker.close()


# --- the watcher -------------------------------------------------------------------------

class _Motion(MotionContext):
    """A motion context that reports a fixed verdict."""

    def __init__(self, motion: Motion, ctx: Context = Context()):
        super().__init__()
        self._fixed = (ctx, motion)

    def assess(self, t=None):
        return self._fixed


def _watcher(mode: str, ego, *, reading=None, speaking=None, config=None):
    state = SimpleNamespace(stops=0, speaking=True)
    chip = _SeqChip([reading or _near()])
    ducker = _Ducker()
    w = BargeWatcher(mode, session_live=lambda: True,
                     robot_speaking=speaking or (lambda: state.speaking),
                     send_stop=lambda: setattr(state, "stops", state.stops + 1),
                     face_age=lambda: 1.0, config=config or BargeConfig(), chip=chip,
                     ducker=ducker, ego=ego)
    w.on_page_stage("caps", {"barge": 1})
    return w, state, chip, ducker


def _ticks(w, n, start=0.0):
    out, t = [], start
    for _ in range(n):
        out.append(w.tick(t))
        t += TICK
    return out


ANTENNAS = Motion(antennas=True)


def test_observe_logs_what_the_ego_layer_would_do_and_acts_as_today(caplog):
    caplog.set_level(logging.WARNING)
    ego = EgoLayer(ego_noise.EGO_OBSERVE, motion=_Motion(ANTENNAS, Context(a=3, s=0)))
    w, state, _chip, ducker = _watcher(OBSERVE, ego)
    base, bstate, _c, bducker = _watcher(OBSERVE, None)
    assert _ticks(w, 30) == _ticks(base, 30)
    assert state.stops == bstate.stops and ducker.events == bducker.events
    msgs = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("[BARGE] would quiet 1.3 s (ctx A3H0V0S0, suspect A)") for m in msgs)
    episode = next(m for m in msgs if m.startswith("[BARGE] episode"))
    assert " shadow=" in episode
    reads = episode.split(" shadow=")[1].split(" ", 1)[1].split()
    assert all(len(r.split("/")) == 13 for r in reads if not r.endswith("/-"))
    status = w.status()["ego"]
    assert status["mode"] == "observe" and status["quiet"] >= 1 and status["acting"] is False


def test_on_asks_the_player_to_go_quiet_and_never_ducks_on_the_motion(caplog):
    caplog.set_level(logging.WARNING)
    asked = []
    motion = _Motion(ANTENNAS)
    motion.set_quiet_handler(lambda s: asked.append(round(s, 2)) or True)
    ego = EgoLayer(ego_noise.EGO_ON, motion=motion)
    w, state, _chip, ducker = _watcher(ON, ego)
    out = _ticks(w, 40)
    assert out[0] == QUIET and DUCK not in out and STOP not in out and state.stops == 0
    assert asked[0] == 1.3 and len(asked) > 1                # extended while the voice goes on
    assert w.counters.quiet == 1 and w.counters.quiet_refused == 0
    assert not any(e.startswith(("duck", "ramp 0.")) for e in ducker.events[2:])
    msgs = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("[BARGE] quiet 1.3 s (ctx") for m in msgs)
    assert any(m.startswith("[BARGE] today's rule would duck") for m in msgs)


def test_on_ducks_softly_and_fades_a_stop_out_while_telling_the_page_at_once(caplog):
    caplog.set_level(logging.WARNING)
    motion = _Motion(Motion())
    motion.set_quiet_handler(lambda s: True)
    w, state, _chip, ducker = _watcher(ON, EgoLayer(ego_noise.EGO_ON, motion=motion))
    w.start = None                                   # never threaded here
    out = _ticks(w, 30)
    assert out.index(DUCK) == 1 and STOP in out and state.stops == 1
    soft = round(0.75 * 10 ** (-6 / 60), 2)          # 6 dB under the voice at 0.75
    assert soft == 0.6
    assert ducker.events[1:3] == [f"ramp {soft} 0.1", "ramp 0.0 0.15"]
    msgs = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("[BARGE] stop (direction") and " ctx A0H0V0S2 q " in m for m in msgs)
    # the page stopped the reply: the voice is back at once (nothing is playing)
    state.speaking = False
    w.tick(30 * TICK)
    assert ducker.events[-1] == "restore"


def test_a_faded_stop_the_page_never_acts_on_glides_back_after_the_short_grace():
    motion = _Motion(Motion())
    motion.set_quiet_handler(lambda s: True)
    w, state, _chip, ducker = _watcher(ON, EgoLayer(ego_noise.EGO_ON, motion=motion))
    out = _ticks(w, 18)
    stop_at = out.index(STOP) * TICK
    events = len(ducker.events)
    assert ducker.events[-1] == "ramp 0.0 0.15"
    _ticks(w, int(1.4 / TICK), start=18 * TICK)
    assert len(ducker.events) == events                       # still within the grace
    _ticks(w, 6, start=stop_at + 1.55)
    assert ducker.events[-1] == "ramp 1.0 0.1"
    # a skipped barge glides back up at once
    w2, _s2, _c2, d2 = _watcher(ON, EgoLayer(ego_noise.EGO_ON, motion=motion))
    _ticks(w2, 30)
    w2.on_page_stage("barge-skipped", {})
    assert d2.events[-1] == "ramp 1.0 0.1"


def test_on_never_asks_for_quiet_when_the_page_cannot_stop_a_reply():
    asked = []
    motion = _Motion(ANTENNAS)
    motion.set_quiet_handler(lambda s: asked.append(s) or True)
    ego = EgoLayer(ego_noise.EGO_ON, motion=motion)
    w = BargeWatcher(ON, session_live=lambda: True, robot_speaking=lambda: True,
                     send_stop=lambda: None, face_age=lambda: 1.0, chip=_SeqChip([_near()]),
                     ducker=_Ducker(), ego=ego)
    _ticks(w, 5)
    assert asked == [] and w.counters.quiet == 1


def test_the_watcher_feeds_the_room_only_with_a_table():
    for model, learns in ((MotorNoiseModel.zero(), True), (None, False)):
        ego = EgoLayer(ego_noise.EGO_ON, motion=_Motion(Motion()), model=model,
                       room=RoomRate(tau_s=1.0, enabled=model is not None))
        chip = _SeqChip([])
        w = BargeWatcher(ON, session_live=lambda: True, robot_speaking=lambda: True,
                         send_stop=lambda: None, face_age=lambda: 1.0, chip=chip,
                         ducker=_Ducker(), ego=ego)
        t = 0.0
        for k in range(200):
            chip._readings, chip.reads = [_near() if k % 5 == 0 else _quiet_read()], 0
            w.tick(t)
            t += TICK
        assert (ego.room.rate > 0.05) is learns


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
    now = time.monotonic()
    player._apply_traced(_antennas((0.0, 0.0), d=0.05), 0, 0)
    player._apply_traced(_antennas((1.0, 1.0), d=0.4), 0, 1)
    assert len(applied) == 2
    assert motion.motion(time.monotonic() + 0.1).why == "A"
    fake = SimpleNamespace(_head_prev=None, head_fast_at=None, node_face_seen_at=None,
                           _ego_motion=motion)
    LiveDriver.note_head_pose(fake, {"head_pose": {"roll": 0.0, "pitch": 0.0, "yaw": 0.0},
                                     "antennas_position": [0.1, 0.2], "body_yaw": 0.0})
    assert motion._poll and motion._poll[-1][1] == (0.2, 0.1)
    assert now > 0
