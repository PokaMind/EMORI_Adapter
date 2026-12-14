"""Quiet mode in the robot player (barge-in's ego layer, EMORI_BARGE_QUIET).

Barge-in heard a voice the motors could explain and asks the body to go quiet for a moment,
so the next chip reads can be judged with the antennas still. The player then keeps every
move's head part, slowed under EMORI_BARGE_QUIET_HEAD_DPS (the move keeps its time, its
amplitude shrinks: the head goes on moving gently, never frozen), holds the antennas and body
yaw, softens cartoon accents, skips antenna-only moves -- and never ends the batch or sends a
settle of its own: the plan keeps its timing and carries on from where its clock is when
quiet mode lapses. A recorded move is
cut, and the head turns back (slowly, head only) to where it last saw the face.

With the flags unset none of this exists: no handler, nothing quieted, the client gets the
very intent objects it got before.

The player runs its real thread against a recording client (a fake robot)."""

from __future__ import annotations

import math
import time

import pytest

from emori_adapter.behavior import repertoire as R
from emori_adapter.hostapp import ego_noise
from emori_adapter.hostapp.barge_in import ON, QUIET, BargeConfig, BargeWatcher, ChipReading
from emori_adapter.hostapp.driver import LiveDriver, RobotPlayer
from emori_adapter.hostapp.ego_noise import EgoLayer, MotorNoiseModel, RoomRate
from emori_adapter.hostapp.mic_gate import FRONT_RAD
from emori_adapter.models import HeadPose, MotionIntent
from emori_adapter.robot.client import DryRunRobotClient
from test_robot_player_voice import ScriptedVoice


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("EMORI_BARGE_EGO", "EMORI_BARGE_QUIET", "EMORI_BARGE_EGO_MODEL",
                 "EMORI_BARGE_QUIET_HEAD_DPS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(RobotPlayer, "_WAKE_SETTLE_S", 0.01)
    ego_noise.reset_shared_motion()
    yield
    ego_noise.reset_shared_motion()


@pytest.fixture
def quiet_on(monkeypatch):
    monkeypatch.setenv("EMORI_BARGE_EGO", "on")
    monkeypatch.setenv("EMORI_BARGE_QUIET", "1")


class FakeRobot(DryRunRobotClient):
    def __init__(self) -> None:
        super().__init__()
        self.applied: list[tuple[float, MotionIntent]] = []
        self.played: list[tuple[float, str]] = []
        self.stopped: list[tuple[float, str]] = []

    def wake_up(self) -> None:
        return None

    def apply(self, intent: MotionIntent) -> None:
        self.applied.append((time.monotonic(), intent))

    def play_recorded_move(self, name: str, *, supersede: bool = False) -> str | None:
        self.played.append((time.monotonic(), name))
        return "uuid-" + name

    def stop_recorded_move(self, uuid: str) -> None:
        self.stopped.append((time.monotonic(), uuid))


def _player(voice=None) -> tuple[RobotPlayer, FakeRobot]:
    client = FakeRobot()
    player = RobotPlayer(client, voice=voice)
    time.sleep(0.15)          # the boot wake
    return player, client


def _wait(pred, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _beat(pitch: float, *, d: float = 0.2, antennas=(0.8, -0.8), body=0.05,
          interp: str = "cartoon", reason: str = "") -> MotionIntent:
    return MotionIntent(kind="goto", head=HeadPose(pitch=pitch), antennas=antennas,
                        body_yaw=body, duration=d, interpolation=interp,
                        reason=reason or "beat %s" % pitch)


def _plan() -> list[MotionIntent]:
    return [_beat(1.0), MotionIntent(kind="antennas", antennas=(0.5, -0.5), duration=0.2,
                                     reason="antennas"),
            _beat(2.0), _beat(0.0, antennas=(0.0, 0.0), body=0.0, interp="minjerk",
                              reason="settle")]


def _reasons(client: FakeRobot) -> list[str]:
    return [i.reason for _, i in client.applied]


# --- the flags unset: nothing exists, nothing changes -----------------------------------------

def test_with_the_flags_unset_there_is_no_quiet_mode_and_the_client_gets_the_same_intents():
    assert ego_noise.shared_motion() is None
    player, client = _player()
    try:
        assert player.motion_context() is None and player._quiet_style is None
        intents = _plan()
        player.submit(intents)
        assert _wait(lambda: len(client.applied) == 4)
        # The very objects submitted: no copy, no quieting, no extra move.
        assert [i for _, i in client.applied] == intents
        assert all(a is b for (_, a), b in zip(client.applied, intents))
        assert player._quiet_until == 0.0 and player._quiet_owed is None
    finally:
        player.stop()


def test_quiet_without_the_ego_layer_registers_nothing(monkeypatch):
    monkeypatch.setenv("EMORI_BARGE_QUIET", "1")
    player, _client = _player()
    try:
        assert player.motion_context() is None and player._quiet_style is None
        assert ego_noise.shared_motion() is None
    finally:
        player.stop()


def test_with_quiet_mode_on_but_never_asked_the_plan_is_played_as_today(quiet_on):
    player, client = _player()
    try:
        intents = _plan()
        player.submit(intents)
        assert _wait(lambda: len(client.applied) == 4)
        assert all(a is b for (_, a), b in zip(client.applied, intents))
    finally:
        player.stop()


# --- the handler -------------------------------------------------------------------------------

def test_the_player_registers_its_quiet_mode_on_the_shared_motion_context(quiet_on):
    player, _client = _player()
    try:
        motion = ego_noise.shared_motion()
        assert player.motion_context() is motion and motion.quiet_available
        assert motion.quiet_motion(0.6) is True and player.quiet
        # Barge-in's layer, built from the env, uses the same context.
        layer = EgoLayer.from_env()
        assert layer.motion is motion and layer.acting
    finally:
        player.stop()


def test_quiet_mode_extends_never_shortens_is_capped_and_ends_with_the_player(quiet_on):
    player, _client = _player()
    try:
        assert player.quiet_motion(2.0) is True
        until = player._quiet_until
        assert player.quiet_motion(0.2) is True and player._quiet_until == until
        assert player.quiet_motion(0.0) is False and player.quiet_motion("x") is False
        player.quiet_motion(999.0)
        assert player._quiet_until - time.monotonic() <= RobotPlayer._QUIET_CAP_S + 0.01
    finally:
        player.stop()
    assert player.quiet_motion(1.0) is False


# --- quiet moves -------------------------------------------------------------------------------

def test_quiet_keeps_the_head_holds_antennas_and_body_and_keeps_the_plans_time(quiet_on):
    player, client = _player()
    try:
        player.quiet_motion(5.0)
        t0 = time.monotonic()
        player.submit(_plan())
        assert _wait(lambda: len(client.applied) == 3)
        time.sleep(0.3)
        sent = [i for _, i in client.applied]
        # Three heads, no antenna-only move, no extra settle: the batch is not ended early.
        assert _reasons(client) == ["beat 1.0", "beat 2.0", "settle"]
        assert all(i.antennas is None and i.body_yaw is None for i in sent)
        assert [i.head.pitch for i in sent] == [1.0, 2.0, 0.0]
        assert [i.interpolation for i in sent] == ["ease_in_out", "ease_in_out", "minjerk"]
        # The skipped antenna move still took its 0.2 s: the second beat is 0.4 s after the first.
        times = [t for t, _ in client.applied]
        assert times[1] - times[0] >= 0.37
        assert times[0] - t0 < 0.15
    finally:
        player.stop()


def _swing(yaw: float, reason: str, d: float = 0.2) -> MotionIntent:
    return MotionIntent(kind="goto", head=HeadPose(yaw=yaw, pitch=2.0), antennas=(0.8, -0.8),
                        duration=d, interpolation="cartoon", reason=reason)


def _span(a: HeadPose, b: HeadPose) -> float:
    return math.dist((a.roll, a.pitch, a.yaw), (b.roll, b.pitch, b.yaw))


def test_quiet_slows_every_head_move_under_the_cap_and_keeps_it_moving(quiet_on):
    player, client = _player()
    try:
        # Talking-beat yaw swings: 24 deg in 0.2 s (120 deg/s) as authored.
        player.submit([_swing(0.0, "start", d=0.1)])
        assert _wait(lambda: len(client.applied) == 1)
        player.quiet_motion(5.0)
        t0 = time.monotonic()
        plan = [_swing(12.0, "a"), _swing(-12.0, "b"), _swing(12.0, "c"), _swing(-12.0, "d")]
        player.submit(plan)
        assert _wait(lambda: len(client.applied) == 5)
        sent = [i for _, i in client.applied]
        heads = [i.head for i in sent]
        for prev, cur, it in zip(heads, heads[1:], sent[1:]):
            assert _span(prev, cur) <= 15.0 * it.duration + 1e-6       # <= 15 deg/s mean
            assert _span(prev, cur) > 1.0                               # moving, not frozen
            assert it.interpolation == "ease_in_out" and it.duration == 0.2
            assert it.antennas is None and it.body_yaw is None
        # the head swings the way the plan does, smaller
        assert heads[1].yaw > heads[2].yaw < heads[3].yaw > heads[4].yaw
        # the plan's time is the plan's
        times = [t for t, _ in client.applied[1:]]
        assert times[-1] - t0 == pytest.approx(0.6, abs=0.3)      # not held for quiet mode (5 s)
    finally:
        player.stop()


def test_the_cap_starts_from_where_the_poll_saw_the_head_and_respects_the_lift(quiet_on,
                                                                              monkeypatch):
    monkeypatch.setenv("EMORI_BARGE_QUIET_HEAD_DPS", "10")
    player, client = _player()
    motion = ego_noise.shared_motion()
    try:
        player.pitch_lift = lambda: 5.0
        # Nothing sent yet: the head as polled, lifted 5 deg by the face-height lift.
        motion.note_pose(time.monotonic(), (0.0, math.radians(5.0), 0.0))
        player.quiet_motion(5.0)
        player.submit([MotionIntent(kind="goto", head=HeadPose(pitch=10.0), duration=0.3,
                                    reason="nod")])
        assert _wait(lambda: len(client.applied) == 1)
        sent = client.applied[0][1]
        assert sent.head.pitch == pytest.approx(3.0 + 5.0)     # 10 deg/s x 0.3 s, then lifted
    finally:
        player.stop()


def test_out_of_quiet_mode_the_head_moves_as_authored(quiet_on):
    player, client = _player()
    try:
        plan = [_swing(0.0, "start", d=0.1), _swing(12.0, "a"), _swing(-12.0, "b")]
        player.submit(plan)
        assert _wait(lambda: len(client.applied) == 3)
        assert all(a is b for (_, a), b in zip(client.applied, plan))
    finally:
        player.stop()


def test_a_held_settles_antennas_stay_parked_when_no_voice_goes_on(quiet_on):
    # No voice is still speaking when quiet mode lapses: the learner may have the mic, so
    # the held antennas and body yaw are not sent (the next sentence's beats move them).
    player, client = _player()
    try:
        player.quiet_motion(0.5)
        player.submit([_beat(1.0, d=0.05), _beat(0.0, d=0.05, antennas=(0.1, -0.1), body=0.0,
                                                  reason="settle")])
        assert _wait(lambda: len(client.applied) == 2)
        assert _wait(lambda: not player.quiet)
        time.sleep(0.4)
        assert "quiet restore" not in _reasons(client)
        assert all(i.antennas is None and i.body_yaw is None for _, i in client.applied)
        assert player._quiet_owed is None
    finally:
        player.stop()


def test_a_held_settle_is_restored_when_quiet_lapses_while_the_voice_still_goes_on(
        quiet_on, monkeypatch):
    # The plan's estimate ran out (sustain capped) while the robot is still speaking: the
    # settle was held, and quiet mode lapses during its hold with the voice going on.
    monkeypatch.setattr(RobotPlayer, "_SUSTAIN_MAX_S", 0.2)
    voice = ScriptedVoice()
    player, client = _player(voice)
    try:
        plan = [MotionIntent(kind="goto", head=HeadPose(pitch=1.0), antennas=(0.6, -0.6),
                             duration=0.1, speech=True, reason="beat"),
                MotionIntent(kind="goto", head=HeadPose(), antennas=(0.1, -0.1), body_yaw=0.0,
                             duration=2.0, speech=True, reason="cue settle")]
        player.quiet_motion(0.8)
        player.submit(plan)
        voice.speak()
        assert _wait(lambda: "quiet restore" in _reasons(client))
        restore_at, restore = next((t, i) for t, i in client.applied
                                   if i.reason == "quiet restore")
        settle = next(i for _, i in client.applied if i.reason == "cue settle")
        assert settle.antennas is None and settle.body_yaw is None
        assert restore.antennas == (0.1, -0.1) and restore.body_yaw == 0.0
        assert restore.head is None
        assert restore.duration == RobotPlayer._QUIET_RESTORE_S
        assert restore.interpolation == "ease_in_out"
        assert restore_at >= player._quiet_until - 0.01
        time.sleep(0.3)
        assert _reasons(client).count("quiet restore") == 1
        voice.hush()
    finally:
        player.stop()


@pytest.mark.parametrize("style", ["1", "hold"])
def test_no_restore_lands_on_the_learners_open_mic_after_the_quiet_your_turn(monkeypatch,
                                                                           style):
    # Review defect 1: quiet mode held the sentence's settle; the voice ended, the mic opened
    # and the fleet's quiet "your turn" (slow, head only) went out. Nothing may then move the
    # antennas or the body; a held "your turn" (hold) is replayed head only, as authored.
    monkeypatch.setenv("EMORI_BARGE_EGO", "on")
    monkeypatch.setenv("EMORI_BARGE_QUIET", style)
    player, client = _player()
    try:
        assert player.quiet_motion(1.5)
        player.submit([_beat(5.0, d=0.2), _beat(2.0, antennas=(0.7, -0.7), body=0.0, d=0.3,
                                                interp="minjerk", reason="cue settle")])
        time.sleep(0.6)
        n0 = len(client.applied)
        player.submit(R.listening_lean(reason="your turn (mic armed, quiet)"))
        time.sleep(2.0)
        after = [i for _, i in client.applied[n0:]]
        assert all(i.antennas is None and i.body_yaw is None for i in after)
        assert all(i.antennas is None and i.body_yaw is None for _, i in client.applied)
        if style == "1":
            assert [i.reason for i in after] == ["your turn (mic armed, quiet)"]
            assert "quiet restore" not in _reasons(client)
        else:
            assert [i.reason for i in after] == ["quiet restore"]
            lean = after[0]
            assert lean.head.pitch == pytest.approx(-4.0)
            assert lean.duration == pytest.approx(0.9) and lean.interpolation == "minjerk"
        assert player._quiet_owed is None
    finally:
        player.stop()


def test_nothing_held_is_sent_once_its_batch_has_lost_the_robot(monkeypatch):
    # Review defect 2: the batch's guard (legacy motion generation, the ROS owner fallback,
    # shutdown) went false after the batch played: what it held is dropped, never sent.
    monkeypatch.setenv("EMORI_BARGE_EGO", "on")
    monkeypatch.setenv("EMORI_BARGE_QUIET", "hold")
    player, client = _player()
    owns = {"v": True}
    try:
        assert player.quiet_motion(0.8)
        player.submit([_beat(5.0), _beat(0.0, antennas=(0.7, -0.7), body=0.0, reason="settle")],
                      guard=lambda: owns["v"])
        time.sleep(0.6)
        owns["v"] = False
        n0 = len(client.applied)
        assert _wait(lambda: not player.quiet)
        time.sleep(0.5)
        assert client.applied[n0:] == []
        assert player._quiet_owed is None
    finally:
        player.stop()


def test_a_batch_revoked_while_quiet_drops_what_it_held(monkeypatch):
    monkeypatch.setenv("EMORI_BARGE_EGO", "on")
    monkeypatch.setenv("EMORI_BARGE_QUIET", "hold")
    player, client = _player()
    owns = {"v": True}
    try:
        assert player.quiet_motion(3.0)
        player.submit([_beat(5.0, d=0.1), _beat(0.0, d=2.0, reason="settle")],
                      guard=lambda: owns["v"])
        assert _wait(lambda: player._quiet_owed is not None
                     and player._quiet_owed.head is not None
                     and player._quiet_owed.head.reason == "settle")
        owns["v"] = False
        player.wake()
        assert _wait(lambda: player._quiet_owed is None, 1.0)
        assert client.applied == []
    finally:
        player.stop()


def test_a_held_head_is_not_sent_while_push_turn_owns_the_head(monkeypatch):
    monkeypatch.setenv("EMORI_BARGE_EGO", "on")
    monkeypatch.setenv("EMORI_BARGE_QUIET", "hold")
    player, client = _player()
    try:
        player.head_reserved = lambda: True
        assert player.quiet_motion(0.5)
        player.submit([_beat(5.0, d=0.1), _beat(0.0, d=0.1, reason="settle")])
        assert _wait(lambda: not player.quiet)
        time.sleep(0.4)
        assert client.applied == [] and player._quiet_owed is None
    finally:
        player.stop()


def test_a_newer_batch_takes_over_what_an_earlier_one_held(monkeypatch):
    monkeypatch.setenv("EMORI_BARGE_EGO", "on")
    monkeypatch.setenv("EMORI_BARGE_QUIET", "hold")
    player, client = _player()
    try:
        assert player.quiet_motion(0.4)
        player.submit([_beat(5.0, d=0.1), _beat(0.0, d=0.1, reason="settle")])
        player.submit([MotionIntent(kind="goto", head=HeadPose(pitch=-4.0), duration=0.05,
                                    reason="next")])
        assert _wait(lambda: not player.quiet)
        time.sleep(0.4)
        # The second batch was held too and is what is replayed; the first one's settle is not.
        assert _reasons(client) == ["quiet restore"]
        assert client.applied[0][1].head.pitch == pytest.approx(-4.0)
        assert client.applied[0][1].antennas is None and client.applied[0][1].body_yaw is None
    finally:
        player.stop()


def test_the_driver_gives_the_player_head_reserved_only_with_quiet_mode(monkeypatch):
    player = LiveDriver(DryRunRobotClient(), fiware_factory=None).player
    try:
        assert player.head_reserved is None
    finally:
        player.stop()
    ego_noise.reset_shared_motion()
    monkeypatch.setenv("EMORI_BARGE_EGO", "on")
    monkeypatch.setenv("EMORI_BARGE_QUIET", "1")
    driver = LiveDriver(DryRunRobotClient(), fiware_factory=None)
    try:
        assert driver.player.head_reserved is not None
        assert driver.player.head_reserved() is False
        driver.set_head_reserved(lambda: True)
        assert driver.player.head_reserved() is True
    finally:
        driver.player.stop()


def test_a_beat_after_quiet_mode_moves_the_antennas_itself_and_nothing_is_owed(quiet_on):
    player, client = _player()
    try:
        player.quiet_motion(0.15)
        player.submit([_beat(1.0, d=0.3), _beat(0.0, d=0.1, antennas=(0.0, 0.0), reason="settle")])
        assert _wait(lambda: len(client.applied) == 2)
        time.sleep(0.4)
        first, settle = (i for _, i in client.applied)
        assert first.antennas is None and settle.antennas == (0.0, 0.0)
        assert "quiet restore" not in _reasons(client)
    finally:
        player.stop()


def test_hold_also_holds_the_head_beats_but_not_a_gaze_move(monkeypatch):
    monkeypatch.setenv("EMORI_BARGE_EGO", "on")
    monkeypatch.setenv("EMORI_BARGE_QUIET", "hold")
    player, client = _player()
    try:
        player.quiet_motion(0.6)
        look = MotionIntent(kind="look_at", head=HeadPose(yaw=5.0), duration=0.1, reason="look")
        player.submit([_beat(1.0, d=0.1), look, _beat(0.0, d=0.1, antennas=(0.0, 0.0),
                                                       reason="settle")])
        assert _wait(lambda: "quiet restore" in _reasons(client))
        assert _reasons(client) == ["look", "quiet restore"]
        # No voice goes on: the held settle comes back head only, at its own pace.
        restore = client.applied[-1][1]
        assert restore.head.pitch == 0.0 and restore.antennas is None and restore.body_yaw is None
        assert restore.duration == pytest.approx(0.1) and restore.interpolation == "ease_in_out"
    finally:
        player.stop()


def test_sustain_beats_are_played_quiet_too(quiet_on):
    voice = ScriptedVoice()
    player, client = _player(voice)
    try:
        plan = [MotionIntent(kind="goto", head=HeadPose(pitch=1.0), antennas=(0.6, -0.6),
                             duration=0.1, speech=True, reason="beat"),
                MotionIntent(kind="goto", head=HeadPose(), antennas=(0.0, 0.0), duration=0.2,
                             speech=True, reason="cue settle")]
        player.submit(plan)
        voice.speak()
        # The plan runs out while the voice goes on: sustain beats, antennas swinging.
        assert _wait(lambda: sum("sustain" in r for r in _reasons(client)) >= 1)
        player.quiet_motion(5.0)
        n = len(client.applied)
        assert _wait(lambda: len(client.applied) >= n + 2)
        quiet = [i for _, i in client.applied[n + 1:]]
        assert quiet and all(i.antennas is None and i.body_yaw is None for i in quiet)
        assert all(i.interpolation != "cartoon" for i in quiet)
        voice.hush()
    finally:
        player.stop()


# --- recorded moves ----------------------------------------------------------------------------

def _recorded_plan(d: float = 0.6) -> list[MotionIntent]:
    return [MotionIntent(kind="play_recorded", move="curious1", duration=d, reason="recorded"),
            MotionIntent(kind="goto", head=HeadPose(), duration=0.05, reason="settle")]


def test_quiet_cuts_a_recorded_move_turns_the_head_back_to_the_face_and_keeps_its_time(quiet_on):
    player, client = _player()
    motion = ego_noise.shared_motion()
    try:
        now = time.monotonic()
        motion.note_face(now - 5.0, (0.0, math.radians(-4.0), math.radians(2.0)))
        player.submit(_recorded_plan())
        assert _wait(lambda: client.played)
        play_at = client.played[0][0]
        motion.note_pose(time.monotonic(), (0.0, math.radians(-4.0), math.radians(42.0)))
        player.quiet_motion(3.0)
        assert _wait(lambda: client.stopped)
        assert client.stopped[0][1] == "uuid-curious1"
        assert _wait(lambda: "settle" in _reasons(client))
        reaim = next(i for _, i in client.applied if i.reason == "quiet reaim")
        assert reaim.head.yaw == pytest.approx(2.0) and reaim.head.pitch == pytest.approx(-4.0)
        assert reaim.antennas is None and reaim.body_yaw is None and reaim.supersede
        assert reaim.interpolation == "ease_in_out"
        # 40 deg at <= 0.5 rad/s at the ease's peak.
        assert reaim.duration == pytest.approx(math.radians(40.0) * math.pi / 2 / 0.5)
        settle_at = next(t for t, i in client.applied if i.reason == "settle")
        assert settle_at - play_at >= 0.55                  # the move's time passed
        assert len(client.stopped) == 1
        assert motion.face_motion_age() is not None and motion.face_motion_age() < 1.0
    finally:
        player.stop()


def test_no_reaim_when_the_head_is_near_the_face_or_the_node_still_sees_it(quiet_on):
    for face_seen_ago, head_yaw in ((5.0, 10.0), (0.1, 60.0)):
        ego_noise.reset_shared_motion()
        player, client = _player()
        motion = ego_noise.shared_motion()
        try:
            now = time.monotonic()
            motion.note_face(now - 5.0, (0.0, 0.0, 0.0))
            motion.note_face(now - face_seen_ago)
            player.submit(_recorded_plan(0.4))
            assert _wait(lambda: client.played)
            motion.note_pose(time.monotonic(), (0.0, 0.0, math.radians(head_yaw)))
            player.quiet_motion(2.0)
            assert _wait(lambda: "settle" in _reasons(client))
            assert client.stopped and "quiet reaim" not in _reasons(client)
        finally:
            player.stop()


def test_a_recorded_move_is_not_started_while_quiet_but_its_time_passes(quiet_on):
    player, client = _player()
    try:
        player.quiet_motion(3.0)
        t0 = time.monotonic()
        player.submit(_recorded_plan(0.5))
        assert _wait(lambda: "settle" in _reasons(client))
        assert client.played == [] and client.stopped == []
        assert client.applied[-1][0] - t0 >= 0.45
    finally:
        player.stop()


def test_a_recorded_move_with_the_flags_unset_plays_to_its_end():
    player, client = _player()
    try:
        player.submit(_recorded_plan(0.4))
        assert _wait(lambda: "settle" in _reasons(client))
        assert len(client.played) == 1 and client.stopped == []
        assert player.quiet_motion(1.0) is True       # callable, but nobody asks for it
    finally:
        player.stop()


# --- the poll feeds the face direction -----------------------------------------------------------

def test_the_state_poll_records_where_the_face_was():
    motion = ego_noise.MotionContext()

    class _Fake:
        _head_prev = None
        head_fast_at = None
        node_face_seen_at = None
        _ego_motion = motion

    fake = _Fake()
    pose = {"roll": 0.0, "pitch": math.radians(-5.0), "yaw": math.radians(12.0)}
    LiveDriver.note_head_pose(fake, {"head_pose": pose, "motion": {"face_seen_s": 0.1}})
    face = motion.face_direction()
    assert face is not None and face[2] == pytest.approx(12.0) and face[1] == pytest.approx(-5.0)
    assert motion.face_seen_age() == pytest.approx(0.1, abs=0.05)
    assert motion.head_now()[2] == pytest.approx(12.0)
    # A poll that saw the face a while ago moves the age, not the direction.
    LiveDriver.note_head_pose(fake, {"head_pose": {"roll": 0.0, "pitch": 0.0, "yaw": 0.7},
                                     "motion": {"face_seen_s": 2.0}})
    assert motion.face_direction()[2] == pytest.approx(12.0)
    assert motion.face_seen_age() == pytest.approx(0.1, abs=0.05)
    assert motion.face_direction(time.monotonic() + 60.0) is None
    assert motion.head_now(time.monotonic() + 5.0) is None


# --- end to end: barge-in asks, the player goes quiet -------------------------------------------

class _SeqChip:
    def __init__(self, reading):
        self._reading = reading

    def read_all(self, azimuth_floor=0.0):
        return self._reading


class _Ducker:
    ducked = False

    def set_base(self, v):
        pass

    def duck(self, v):
        self.ducked = True

    def restore(self):
        self.ducked = False

    def close(self):
        pass


def test_a_voice_over_swinging_antennas_makes_the_player_go_quiet(quiet_on):
    player, client = _player()
    motion = ego_noise.shared_motion()
    try:
        # The antennas swing hard for the next few seconds (as a talking beat would).
        start = time.monotonic() - 0.3
        motion.note_command(MotionIntent(kind="antennas", antennas=(0.0, 0.0), duration=0.01),
                            start - 0.1)
        motion.note_command(MotionIntent(kind="antennas", antennas=(2.5, -2.5), duration=1.5),
                            start)
        near = ChipReading(angle=FRONT_RAD, speech=True, energies=(5.0e5, 0.0),
                           azimuths=(FRONT_RAD, FRONT_RAD - math.radians(58)))
        layer = EgoLayer(ego_noise.EGO_ON, motion=motion, model=MotorNoiseModel(),
                         room=RoomRate(enabled=False))
        w = BargeWatcher(ON, session_live=lambda: True, robot_speaking=lambda: True,
                         send_stop=lambda: None, face_age=lambda: 1.0, config=BargeConfig(),
                         chip=_SeqChip(near), ducker=_Ducker(), ego=layer)
        w.on_page_stage("caps", {"barge": 1})
        t = time.monotonic()
        actions = [w.tick(t + k * 0.055) for k in range(3)]
        assert actions[0] == QUIET
        assert player.quiet and w.counters.quiet_refused == 0
        player.submit([_beat(1.0, d=0.05)])
        assert _wait(lambda: client.applied)
        assert client.applied[0][1].antennas is None
    finally:
        player.stop()
