"""Barge-in: the person talks over the robot, and the robot yields.

The page cannot hear this by itself. While the robot speaks, the mic chip (XMOS XVF3800)
removes everything that overlaps its own voice from the channel it sends to the kiosk, so
an interruption reaches the page as near silence. Measured on robot 1 on 2026-12-11 with
scripted interruptions over the robot's voice: a speech detector on that channel caught
0 of 10 at every double-talk setting and at speaker volume 75 and 100.

The chip itself still knows. From all four microphones, after its echo canceller, it
reports a near-end speech flag (``DOA_VALUE_RADIANS``) and the speech energy of each
beam (``AEC_SPENERGY_VALUES``). Both stay near zero while only the robot talks and rise
within a few hundred milliseconds of a person speaking. Replayed by
tests/test_barge_in.py from the recorded chip readings (10 interruptions and 6
backchannels such as "mm-hmm" per run, a voice in front of the robot):

* duck once two reads in a row hear speech: about 0.35 s after the person starts;
* stop once the speech has gone on for 0.9 s, with no gap over 0.5 s and at least 0.5 s
  of it heard as speech: about 1.25 s after the person starts; backchannels, a laugh or a
  short "vale" only duck the voice.
* while barge-in is on, the voice plays at 0.75 (EMORI_BARGE_VOICE_VOLUME): at full
  volume the chip's echo canceller strips most of the person's voice (bench: 2/10
  interruptions heard at 100 %, 19/20 at 75 %).

Only a person talking TO the robot may stop it. The array sits in the head and turns
with it, and the head follows the learner's face (driver.py: the session looks up to face
height first, so the face tracker can lock), so "ahead of the head" is the person the robot
is looking at. A read is "near speech" when one of the chip's two focused beams carries
speech energy while that beam itself points ahead (AEC_AZIMUTH_VALUES within beam_deg),
and a face was seen recently. Owner's direction bench on robot 1, 2026-12-13, the owner
talking over the robot from 16 places: every interruption made facing the robot stopped
it; back turned, sideways, at either side, behind, 3 m away, short words and phone music
did not (the previous gate, which trusted the chip's overall direction, stopped 13 times).

So the decision here is a duck-then-stop state machine over those readings:

* LISTEN: the robot speaks. Two "near speech" reads in a row -> DUCK.
* DUCKED: the robot's voice is turned down at once (the chip then hears the person even
  better). Speech still going ``stop_span_s`` after it began -> STOP: the page is told to
  stop the reply and listen. A gap longer than ``gap_s`` first -> RELEASE: a backchannel,
  the voice comes back up and the reply goes on.
* STOPPED: nothing more until the robot's voice has ended; then the volume is restored.

``EMORI_BARGE_IN``: ``on`` (default since 2026-12-13), ``observe`` (reads the chip and logs
what it would do, never ducks or stops), ``off`` (nothing here runs and nothing is read).
Even ``on`` only acts while the session page has said it can stop a reply: its ``caps``
report carries ``barge: 1`` only with the robot's Pokamind kiosk tuning ``barge_v1``.
Any other page (no tuning, an older build) leaves the watcher observing, so the voice
never dips for a stop nobody will make. A ``barge`` the page skips (the scenario intro,
the spoken re-prompt, an ending) brings the voice straight back up; one it never answers
does when the reply ends or after ``stop_grace_s``, whichever is first.

The robot's own motion (``EMORI_BARGE_EGO``, hostapp/ego_noise.py; off by default, and then
nothing below changes): "confirm in quiet". A near-speech read taken while the antennas moved
or the head moved fast is suspect: it never counts toward a duck or a stop, it asks the player
to go quiet (``QUIET``: antennas held, head beats slowed, gaze goes on), and keeps a run of
speech alive. Reads taken in quiet count with the rules above, so a person talking over a
moving robot is heard once the body is quiet, a fraction of a second later; nothing is ever
blanked. ``observe`` logs what it would do. With it on, the voice also moves naturally
(``EMORI_BARGE_NATURAL``): a gentler duck ramped in and out, and a stop that fades the voice
out instead of cutting it.

Everything here fails safe: no chip, no PipeWire node, a USB error -> no barge-in, the
robot simply talks as it always has, and the voice volume is always restored. A duck
that outlives its process (WirePlumber remembers stream volumes) is undone by the next
hub start, whatever the mode, through a marker file.
"""

from __future__ import annotations

import json
import logging
import math
import os
import struct
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from emori_adapter.hostapp import ego_noise
from emori_adapter.hostapp.mic_gate import FRONT_RAD, ChipDirection

log = logging.getLogger("emori.hostapp.barge_in")

OFF = "off"
OBSERVE = "observe"
ON = "on"

# The verb the /session shell relays into the Pokamind frame.
BARGE_CMD = "barge"

# The chip's readings, as USB vendor requests (service, command), each answering
# little-endian floats after a status byte: the direction and its speech flag (as the mic
# gate reads them), and the per-beam speech energy (beams 0 and 1 are the slow beams, 2
# the fast one, 3 the auto-selected output).
_DOA_RESID, _DOA_CMD = 20, 19
_ENERGY_RESID, _ENERGY_CMD = 33, 80
# Where each beam points (AEC_AZIMUTH_VALUES, radians, the direction's frame). The two
# focused beams each lock onto a talker and can swap (robot 1: beam 0 moved from ahead to the
# owner's side when they spoke from there), so each is judged at its own azimuth. Read only
# when a beam carries energy that could count (see read_all).
_AZIMUTH_RESID, _AZIMUTH_CMD = 33, 75
_STATUS_OK = 0
_STATUS_RETRY = 64
# The energy read is answered "ask again" for 6-18 ms before the value comes, measured on
# robot 1; the direction read is answered at once. The chip has ONE control endpoint for
# these reads AND for the USB audio set-up the host does whenever a stream opens (interface
# and sample-clock requests). Polled back to back (about 0.2 ms apart, three reads a tick at
# 18 Hz) it was busy most of every tick: on 2026-12-13 a live roleplay's page re-opened the
# mic at a turn and the chip's audio side died (usb_set_interface -71, "clock source not
# valid", silence in and out) until the robot was reset. So each retry waits first.
_USB_RETRIES = 40
_USB_RETRY_PAUSE_S = 0.001
_USB_DEADLINE_S = 0.04
_USB_TIMEOUT_MS = 100

_WPCTL = "wpctl"
_PW_DUMP = "pw-dump"
_CMD_TIMEOUT_S = 2.0
_FULL_VOLUME = 1.0
# The shortest pause between two steps of a volume glide (each step is one wpctl call).
_RAMP_STEP_S = 0.015
_EPISODE_PREROLL = 8      # reads kept before a duck (about 0.45 s)
_EPISODE_MAX = 80         # an episode longer than this (about 4.5 s) is written anyway
# The ego layer: a motor context that hears itself counts each read as at most this; quiet
# mode's precision is judged over this many episodes per context, and forgotten after this.
_CTX_CAPPED_W = 0.5
_QUIET_PRECISION_N = 5
_QUIET_PRECISION_DECAY_S = 60.0
# A quiet episode is a success when a stop comes during it or this soon after it ends.
_QUIET_SCORE_GRACE_S = 1.5

# The voice-delay loopback's playback stream: after the delay, so the room hears a duck
# at once, and carrying only the robot's voice (deploy/robot/voice-delay.sh).
DEFAULT_DUCK_NODE = "emori_voice.output"
# Written while the voice is ducked, removed when it is restored. The hub's cache folder
# survives a restart and is writable by the container's user.
DEFAULT_MARKER = "/home/pollen/.cache/emori/barge_ducked"

# Actions the detector returns.
DUCK = "duck"
RELEASE = "release"
STOP = "stop"
# The ego layer only (EMORI_BARGE_EGO): a near read the robot's motion could explain asks the
# body to go quiet for a moment, so the reads after it can be judged.
QUIET = "quiet"


_BARGE_OFF_VALUES = frozenset({OFF, "0", "false", "no"})


def barge_mode() -> str:
    """``EMORI_BARGE_IN``: on unless turned off (off, 0, false or no), or observe.

    On by default since 2026-12-13: the owner made robot 1's settings every robot's, barge-in
    included once it was proven there. Everything below still fails safe on a robot without
    the mic chip or the voice link.
    """

    raw = (os.environ.get("EMORI_BARGE_IN", "") or "").strip().lower()
    if raw in _BARGE_OFF_VALUES:
        return OFF
    return OBSERVE if raw == OBSERVE else ON


def _env_float(name: str, default: float, low: float, high: float) -> float:
    raw = (os.environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        log.warning("%s=%r is not a number; using %s", name, raw, default)
        return default
    if not (math.isfinite(value) and low <= value <= high):
        log.warning("%s=%s is outside %s..%s; using %s", name, raw, low, high, default)
        return default
    return value


def _env_switch(name: str) -> Optional[bool]:
    """An on/off flag that may be left unset (None: its default applies)."""

    raw = (os.environ.get(name, "") or "").strip().lower()
    if not raw:
        return None
    if raw in ("1", "on", "true", "yes"):
        return True
    if raw in ("0", "off", "false", "no"):
        return False
    log.warning("%s=%r is not on or off; leaving it unset", name, raw)
    return None


GATE_FRONT = "front"
GATE_WIDE = "wide"


def _env_gate(default: str) -> str:
    raw = (os.environ.get("EMORI_BARGE_GATE", "") or "").strip().lower()
    if not raw:
        return default
    if raw not in (GATE_FRONT, GATE_WIDE):
        log.warning("EMORI_BARGE_GATE=%r is not front or wide; using %s", raw, default)
        return default
    return raw


@dataclass(frozen=True)
class BargeConfig:
    """The measured defaults; each one can be tuned per robot through the env."""

    duck_reads: int = 2                 # near-speech reads in a row before ducking
    # Speech this long (from its first read) -> stop. 0.6 s let a short "vale", a laugh or a
    # cough stop a reply on robot 1 (2026-12-11); 0.9 s blocks those, and the duck still
    # answers within about 0.35 s, so the learner hears the robot yield at once.
    stop_span_s: float = 0.9
    # A silence longer than this ends the speech run. 0.33 s broke a sentence at its word
    # pauses (bench: one 1.8 s interruption missed in both runs); 0.5 s keeps it whole.
    gap_s: float = 0.5
    # Near reads (x tick_s) a run needs before it stops: a sentence holds far more than a
    # burst that merely spans stop_span_s ("vale ... si"). Bench at 75 %, with gap 0.5:
    # 20/20 interruptions stopped (median 1.25 s, max 1.53 s), 0/12 backchannels, 0 false.
    stop_min_speech_s: float = 0.5
    # Which voices count as talking to the robot (EMORI_BARGE_GATE):
    # * "front" (default): one of the chip's two focused beams points ahead of the head (its
    #   own azimuth within beam_deg of front) and carries speech energy over
    #   beam_flag_energy with the chip's speech flag on, or over beam_energy on its own.
    #   The array turns with the head, and the head follows the learner's face, so "ahead"
    #   is the person the robot is looking at. Thresholds from both benches together: the
    #   flag alone with energy missed 7/20 of the laptop's quieter interruptions, energy
    #   alone at 1e5 let 2 not-facing runs through.
    #   Owner's direction bench, robot 1, 2026-12-13 (the robot talking at 0.75, the owner
    #   talking over it from 16 places): every interruption made facing the robot from the
    #   front stopped it; back turned, sideways, at either side, behind, 3 m away, short
    #   words and phone music never did (0 false stops, against 13 for "wide").
    # * "wide": the 2026-12-11 gate -- the flag OR any beam's energy, with the overall
    #   direction within sector_deg. The chip's overall direction only reads about +-58 deg
    #   (a voice at 45 deg and one at 90 deg both read ~55 deg, one behind reads as front),
    #   so its +-60 deg sector let almost anything through.
    gate: str = "front"
    beam_energy: float = 3.0e5          # a front beam's speech energy that counts on its own
    beam_flag_energy: float = 1.0e4     # ...and with the chip's speech flag on
    beam_deg: float = 30.0              # that beam's azimuth within this of the head's front
    # ...AND the chip's overall direction (DOA_VALUE_RADIANS, the dominant voice) within this
    # of the head's front. The head centres the face it tracks, so the learner sits at ~0 deg:
    # live roleplay, robot 1, 2026-12-13, the owner read 88-90 deg (90 = ahead) and a phone
    # talking beside them 102-126 deg. The beams alone (within 30 deg) let that phone stop the
    # robot 4 times with the owner's face in view; beams within 12 deg refused the owner
    # (their beam wandered to 75-78 and 102 while the overall direction stayed on them).
    # Overall direction 12 deg + beams 30 deg: every real interruption in every recording, 3
    # of the 4 phone stops gone; 10 deg began to lose real ones (17/20).
    doa_deg: float = 12.0
    energy_threshold: float = 1.0e5     # "wide": beam 0/1 speech energy that counts as speech
    sector_deg: float = 60.0            # "wide": accept speech within this many degrees of front
    # Only a person the robot can SEE looking at it may stop it (owner, 2026-12-13): "if the
    # robot cannot see a face looking at it then barge-in should not be activated ... only the
    # person in front of it and it can see can activate barge-in when they speak". The face
    # detector finds faces turned to the camera, never the back of a head or a face turned
    # away; the head follows the face, so its speech is the beam ahead.
    # face_window_s: a face seen this recently (0 = no face check). face_required: no face
    # seen at all this session blocks too (else the beam alone decides, for a robot without
    # a camera). A face lost while the robot itself moved fast (the camera moved, not the
    # person) keeps for face_motion_window_s if the head moved within face_motion_recent_s.
    face_window_s: float = 3.0
    face_required: bool = True
    face_motion_window_s: float = 6.0
    face_motion_recent_s: float = 2.0
    # Self-motion guard: while the head moves fast (the hub measures it from the head pose,
    # driver.py head_fast_dps(), and passes how long ago), a read counts only with the chip's
    # speech flag on AND a front beam over motion_flag_energy. Live roleplay, robot 1,
    # 2026-12-13: three stops with nobody speaking (the learner stayed silent 18-41 s after
    # each), all on big head snaps (a recorded move starting from a face-tracked -28 deg
    # pitch); their reads carried energy with the flag on in only 1-3 of 10-16. Gentle
    # speaking beats stay under the speed and keep the normal rule.
    motion_hold_s: float = 0.5
    motion_flag_energy: float = 1.0e5
    duck_volume: float = 0.6            # ducked = voice_volume x this (wpctl, cubic): about -13 dB
    # The voice stream's level while barge-in is on. At full speaker volume the chip's echo
    # canceller strips most of a person's voice while the robot talks: the bench stopped 2/10
    # interruptions at 100 %, 5/10 at 85 % and 19/20 at 75 % with no false stop. 0.75 on the
    # voice stream is the same loudness as the bench's 75 % speaker. Owner's call, 2026-12-11.
    voice_volume: float = 0.75
    tick_s: float = 0.055               # read pace, as measured (about 18 reads/s)
    speaking_hold_s: float = 0.5        # a pause between sentences is still the same reply
    stop_grace_s: float = 3.0           # page did not stop the voice by then -> un-duck
    selfcheck_speech_s: float = 10.0    # robot speech read before the self-check judges
    selfcheck_max_rate: float = 0.30    # near-speech share of robot speech that disables
    # --- the ego layer (EMORI_BARGE_EGO; hostapp/ego_noise.py). Unused while it is off. ---
    # With a robot's measured table only (optional): a duck also needs the run's credit (sum
    # of 1 - q over its quiet near reads) to reach this, never more than duck_reads.
    duck_credit: float = 1.4
    # Quiet mode asked for this long on a suspect read, extended while near reads go on (a
    # person still talking keeps the body quiet), never past quiet_max_s from its start.
    quiet_s: float = 1.3
    quiet_max_s: float = 3.0
    # The gap a run may hold while the face follower turns the head (the voice is off the
    # head's front until the turn ends).
    slew_gap_s: float = 0.7
    # The room term's cap (ego_noise.RoomRate, with a table only).
    room_cap: float = 0.15
    # The natural voice (EMORI_BARGE_NATURAL; unset: on exactly when the ego layer acts):
    # the duck dips soft_duck_db below the voice (instead of duck_volume's ~13 dB), ramped
    # over duck_ramp_s both ways; a stop fades the voice to silence over stop_fade_s while
    # the page is told at once (the voice-delay loopback and the page's own reaction carry
    # the fade), and a faded voice the page never stopped comes back after stop_fade_grace_s.
    natural: Optional[bool] = None
    soft_duck_db: float = 6.0
    duck_ramp_s: float = 0.1
    stop_fade_s: float = 0.15
    stop_fade_grace_s: float = 1.5

    @classmethod
    def from_env(cls) -> "BargeConfig":
        d = cls()
        return cls(
            duck_reads=int(_env_float("EMORI_BARGE_DUCK_READS", d.duck_reads, 1, 10)),
            stop_span_s=_env_float("EMORI_BARGE_STOP_SPAN_S", d.stop_span_s, 0.2, 3.0),
            gap_s=_env_float("EMORI_BARGE_GAP_S", d.gap_s, 0.1, 1.5),
            stop_min_speech_s=_env_float("EMORI_BARGE_STOP_SPEECH_S", d.stop_min_speech_s, 0.0, 3.0),
            gate=_env_gate(d.gate),
            beam_energy=_env_float("EMORI_BARGE_BEAM_ENERGY", d.beam_energy, 1.0, 1.0e9),
            beam_flag_energy=_env_float("EMORI_BARGE_BEAM_FLAG_ENERGY", d.beam_flag_energy,
                                        0.0, 1.0e9),
            beam_deg=_env_float("EMORI_BARGE_BEAM_DEG", d.beam_deg, 5.0, 90.0),
            doa_deg=_env_float("EMORI_BARGE_DOA_DEG", d.doa_deg, 0.0, 90.0),
            energy_threshold=_env_float("EMORI_BARGE_ENERGY", d.energy_threshold, 1.0, 1.0e9),
            sector_deg=_env_float("EMORI_BARGE_SECTOR_DEG", d.sector_deg, 5.0, 90.0),
            face_window_s=_env_float("EMORI_BARGE_FACE_S", d.face_window_s, 0.0, 60.0),
            face_required=(os.environ.get("EMORI_BARGE_FACE_REQUIRED", "") or
                           ("1" if d.face_required else "0")).strip() != "0",
            face_motion_window_s=_env_float("EMORI_BARGE_FACE_MOTION_S", d.face_motion_window_s,
                                            0.0, 60.0),
            motion_hold_s=_env_float("EMORI_BARGE_MOTION_HOLD_S", d.motion_hold_s, 0.0, 5.0),
            motion_flag_energy=_env_float("EMORI_BARGE_MOTION_FLAG_ENERGY", d.motion_flag_energy,
                                          0.0, 1.0e9),
            duck_volume=_env_float("EMORI_BARGE_DUCK_VOLUME", d.duck_volume, 0.0, 1.0),
            voice_volume=_env_float("EMORI_BARGE_VOICE_VOLUME", d.voice_volume, 0.2, 1.0),
            stop_grace_s=_env_float("EMORI_BARGE_STOP_GRACE_S", d.stop_grace_s, 0.5, 15.0),
            face_motion_recent_s=_env_float("EMORI_BARGE_FACE_MOTION_RECENT_S",
                                            d.face_motion_recent_s, 0.0, 30.0),
            duck_credit=_env_float("EMORI_BARGE_DUCK_CREDIT", d.duck_credit, 0.5, 10.0),
            quiet_s=_env_float("EMORI_BARGE_QUIET_S", d.quiet_s, 0.1, 5.0),
            quiet_max_s=_env_float("EMORI_BARGE_QUIET_MAX_S", d.quiet_max_s, 0.2, 10.0),
            slew_gap_s=_env_float("EMORI_BARGE_SLEW_GAP_S", d.slew_gap_s, 0.1, 2.0),
            room_cap=_env_float("EMORI_BARGE_ROOM_CAP", d.room_cap, 0.0, 0.5),
            natural=_env_switch("EMORI_BARGE_NATURAL"),
            soft_duck_db=_env_float("EMORI_BARGE_SOFT_DUCK_DB", d.soft_duck_db, 1.0, 30.0),
            duck_ramp_s=_env_float("EMORI_BARGE_DUCK_RAMP_S", d.duck_ramp_s, 0.0, 0.5),
            stop_fade_s=_env_float("EMORI_BARGE_STOP_FADE_S", d.stop_fade_s, 0.0, 0.5),
            stop_fade_grace_s=_env_float("EMORI_BARGE_STOP_FADE_GRACE_S", d.stop_fade_grace_s,
                                         0.3, 15.0),
        )


@dataclass(frozen=True)
class ChipReading:
    """One look at the chip: direction (radians, in the chip's frame: 0 left, pi/2 front,
    pi right), its speech flag, beams 0 and 1's speech energies, and where those two beams
    point (``AEC_AZIMUTH_VALUES``, same frame). Each part is None when its read failed.

    The array sits in the head, so every angle here turns with the head: "front" is
    wherever the robot is looking."""

    angle: float
    speech: bool
    energies: Optional[tuple[float, float]] = None
    azimuths: Optional[tuple[float, float]] = None


class ChipSpeech(ChipDirection):
    """The mic gate's chip connection, read the way Pollen's own control tool reads it: a
    status byte of 64 means "ask again", and the answer follows within a millisecond."""

    def read_all(self, azimuth_floor: float = 0.0) -> Optional[ChipReading]:
        """One look at the chip. The beam azimuths are read only when a beam's energy is over
        ``azimuth_floor`` (no beam under it can count), which spares the chip's control
        endpoint a third polled read on almost every tick of the robot's speech."""

        try:
            doa = self._floats(_DOA_RESID, _DOA_CMD, 2)
        except Exception:  # noqa: BLE001 - a USB fault is "no evidence", never an error
            self._device = None
            self._failed_at = time.monotonic()
            log.debug("direction read failed", exc_info=True)
            return None
        if doa is None or not all(math.isfinite(v) for v in doa):
            return None
        try:
            energy = self._floats(_ENERGY_RESID, _ENERGY_CMD, 4)
        except Exception:  # noqa: BLE001
            log.debug("energy read failed", exc_info=True)
            energy = None
        energies = None
        if energy is not None and all(math.isfinite(v) for v in energy[:2]):
            energies = (energy[0], energy[1])
        azimuth = None
        if energies is not None and max(energies) > azimuth_floor:
            try:
                azimuth = self._floats(_AZIMUTH_RESID, _AZIMUTH_CMD, 4)
            except Exception:  # noqa: BLE001
                log.debug("azimuth read failed", exc_info=True)
        azimuths = None
        if azimuth is not None and all(math.isfinite(v) for v in azimuth[:2]):
            azimuths = (azimuth[0], azimuth[1])
        return ChipReading(angle=doa[0], speech=doa[1] > 0.0, energies=energies,
                           azimuths=azimuths)

    def _floats(self, resid: int, cmd: int, count: int) -> Optional[tuple[float, ...]]:
        device = self._open()
        if device is None:
            return None
        usb = self._usb
        request = usb.util.build_request_type(
            usb.util.CTRL_IN, usb.util.CTRL_TYPE_VENDOR, usb.util.CTRL_RECIPIENT_DEVICE)
        length = 4 * count + 1
        deadline = time.monotonic() + _USB_DEADLINE_S
        for _ in range(_USB_RETRIES):
            raw = bytes(device.ctrl_transfer(request, 0, 0x80 | cmd, resid, length,
                                             _USB_TIMEOUT_MS))
            if raw and raw[0] == _STATUS_RETRY:
                if time.monotonic() > deadline:
                    return None
                time.sleep(_USB_RETRY_PAUSE_S)
                continue
            if len(raw) < length or raw[0] != _STATUS_OK:
                return None
            return struct.unpack("<" + "f" * count, raw[1:length])
        return None


class BargeDetector:
    """The duck-then-stop decision, fed one chip reading at a time. Pure: no I/O, no clock.

    ``feed`` returns DUCK, RELEASE, STOP or None. It starts over whenever the robot's
    voice is not playing, so every reply starts clean.
    """

    LISTEN = "listen"
    DUCKED = "ducked"
    STOPPED = "stopped"

    def __init__(self, config: BargeConfig) -> None:
        self.config = config
        # The ego layer's quiet-mode precision, per cause of suspicion ("A", "H", "R"...),
        # across sessions: the last outcomes (when, whether a stop came of it). Five in a row
        # with no stop make that cause's trigger stricter (2 near reads of the last 3) until
        # 60 s pass.
        self._quiet_outcomes: dict[str, deque] = {}
        self.new_session()

    def new_session(self) -> None:
        self.disabled = False
        self.state = self.LISTEN
        self._run = 0
        self._run_start = 0.0
        self._run_near = 0          # near reads since the run began (its amount of speech)
        self._last_near = 0.0
        self._speech_s = 0.0
        self._near_s = 0.0
        self._last_t: Optional[float] = None
        self.near_rate = 0.0
        # Runs of speech ahead that would have ducked but for a stale face: an interruption
        # the face check refused, counted once per run so the hub can say so in its log.
        self.face_blocks = 0
        self._blocked_this_run = False
        # The last read was taken while the head moved fast (the self-motion guard applied).
        self.moving = False
        # --- the ego layer only (feed(..., ego=...)) ---
        self._run_credit = 0.0      # sum of the run's counted near reads' credit (1 - q)
        self._run_any = 0           # near reads of the run, suspect ones included
        # The first suspect near read of a stretch of near reads with no gap over gap_s:
        # when a person talking over the moving robot began, if the duck that follows in
        # quiet is theirs (the stop's span counts from it). None: no such stretch.
        self._suspect_onset: Optional[float] = None
        self._last_near_any: Optional[float] = None
        self.last_near = False      # the last read was near0 (today's rule)
        self.last_suspect = False   # ...and the motion could have made it
        self.last_w = 0.0           # ...and the credit it was given (0 when suspect)
        self.quiet_request: Optional[float] = None   # seconds of quiet mode this read asks for
        self.quiet_started = 0      # quiet episodes this session
        self._quiet_episode: Optional[list] = None   # [cause, start, until, stopped]
        self._quiet_scoring: deque = deque()         # ended episodes awaiting a stop's grace
        self._recent_near: deque = deque(maxlen=3)
        self._ctx_speech: dict[str, list] = {}       # coarse key -> [speech s, near s]
        self.ctx_capped: set = set()

    # -- the gates ---------------------------------------------------------------------
    def front_energy(self, reading: Optional[ChipReading]) -> Optional[float]:
        """The speech energy the gate judges: the strongest beam pointing ahead of the head
        ("front"; the strongest beam when none does), or the strongest beam ("wide")."""

        if reading is None or reading.energies is None:
            return None
        if self.config.gate == GATE_FRONT:
            azimuths = reading.azimuths if reading.azimuths is not None else (reading.angle,) * 2
            ahead = [e for e, az in zip(reading.energies, azimuths)
                     if abs(math.degrees(az - FRONT_RAD)) <= self.config.beam_deg]
            if ahead:
                return max(ahead)
        return max(reading.energies)

    def near_speech(self, reading: Optional[ChipReading], moving: bool = False) -> bool:
        """Does this reading hear a person speaking, in front of the robot? ``moving``: the
        head is moving fast, so only the chip's speech flag with real energy counts."""

        if reading is None:
            return False
        if moving and not reading.speech:
            return False
        if self.config.gate == GATE_FRONT:
            return self._front_beam(reading, moving)
        loud = False
        if reading.energies is not None:
            loud = max(reading.energies) > self.config.energy_threshold
        if not (reading.speech or loud):
            return False
        off_front = abs(math.degrees(reading.angle - FRONT_RAD))
        return off_front <= self.config.sector_deg

    def _front_beam(self, reading: ChipReading, moving: bool = False) -> bool:
        """Speech, carried by a focused beam that points ahead of the head.

        Each beam's energy is judged at that beam's own azimuth, never at the overall
        direction: on robot 1 a voice at the robot's side lands in a beam pointing at the
        side (the beam ahead reads near 0) while the overall direction still reads inside
        the old sector. With no azimuth read the overall direction stands in for both."""

        if reading.energies is None:
            return False
        if (self.config.doa_deg > 0
                and abs(math.degrees(reading.angle - FRONT_RAD)) > self.config.doa_deg):
            return False                     # the dominant voice is not where the face is
        azimuths = reading.azimuths if reading.azimuths is not None else (reading.angle,) * 2
        if moving:
            floor = self.config.motion_flag_energy
        else:
            floor = self.config.beam_flag_energy if reading.speech else self.config.beam_energy
        for energy, azimuth in zip(reading.energies, azimuths):
            if (energy > floor
                    and abs(math.degrees(azimuth - FRONT_RAD)) <= self.config.beam_deg):
                return True
        return False

    def _face_ok(self, face_age: Optional[float], motion_age: Optional[float] = None) -> bool:
        c = self.config
        if c.face_window_s <= 0:
            return True                      # no face check
        if face_age is None:
            # No face seen at all this session: blocks when a face is required.
            return not c.face_required
        if face_age <= c.face_window_s:
            return True
        # The face went out of view while the robot itself moved fast: the camera moved.
        return (motion_age is not None and motion_age <= c.face_motion_recent_s
                and face_age <= c.face_motion_window_s)

    # -- the state machine ---------------------------------------------------------------
    def feed(self, now: float, reading: Optional[ChipReading], robot_speaking: bool,
             face_age: Optional[float] = None,
             motion_age: Optional[float] = None, ego: Optional[Any] = None) -> Optional[str]:
        if ego is not None:
            return self._feed_ego(now, reading, robot_speaking, face_age, motion_age, ego)
        dt = 0.0 if self._last_t is None else max(0.0, min(0.5, now - self._last_t))
        self._last_t = now
        if not robot_speaking:
            was_ducked = self.state == self.DUCKED
            self.state = self.LISTEN
            self._run = 0
            self._blocked_this_run = False
            return RELEASE if was_ducked else None
        self.moving = motion_age is not None and motion_age <= self.config.motion_hold_s
        near = self.near_speech(reading, self.moving)
        if reading is not None:
            # Every look at the chip while the robot speaks, whatever the state: an echo
            # that leaks through holds the voice ducked, so counting only while listening
            # would never see it.
            self._selfcheck(dt, near)
        if self.disabled:
            if self.state == self.DUCKED:
                self.state = self.LISTEN
                return RELEASE
            return None
        if self.state == self.STOPPED:
            return None
        if self.state == self.LISTEN:
            if not near:
                self._run = 0
                self._blocked_this_run = False
                return None
            if self._run == 0:
                self._run_start = now
                self._run_near = 0
            self._run += 1
            self._run_near += 1
            self._last_near = now
            if self._run >= self.config.duck_reads:
                if self._face_ok(face_age, motion_age):
                    self.state = self.DUCKED
                    return DUCK
                if not self._blocked_this_run:
                    self._blocked_this_run = True
                    self.face_blocks += 1
            return None
        # DUCKED
        if near:
            self._last_near = now
            self._run_near += 1
            # A stop needs the run to have lasted stop_span_s AND to hold enough speech:
            # pauses between words (up to gap_s) keep a sentence's run going, and a short
            # burst ("vale", a laugh) never holds stop_min_speech_s of near reads.
            if (now - self._run_start >= self.config.stop_span_s
                    and self._run_near * self.config.tick_s >= self.config.stop_min_speech_s
                    and self._face_ok(face_age, motion_age)):
                self.state = self.STOPPED
                return STOP
            return None
        if now - self._last_near > self.config.gap_s:
            self.state = self.LISTEN
            self._run = 0
            return RELEASE
        return None

    # -- the ego layer -------------------------------------------------------------------
    def _feed_ego(self, now: float, reading: Optional[ChipReading], robot_speaking: bool,
                  face_age: Optional[float], motion_age: Optional[float], ego: Any) -> Optional[str]:
        """``feed`` with the ego layer's view of the read (an ego_noise.EgoRead): confirm in
        quiet. The gate (near0) is today's. A near read the motion could have made
        (``ego.suspect``) never counts toward a duck or a stop: it asks for quiet mode and
        keeps the run alive (its start, its gaps). Every other near read counts as today's
        (w = 1 - q, q from an optional robot table, else 0). With no suspect read and q = 0,
        every action and its time are today's."""

        c = self.config
        dt = 0.0 if self._last_t is None else max(0.0, min(0.5, now - self._last_t))
        self._last_t = now
        self.quiet_request = None
        self.last_near = False
        self.last_suspect = False
        self.last_w = 0.0
        self._close_quiet(now)
        if not robot_speaking:
            was_ducked = self.state == self.DUCKED
            self.state = self.LISTEN
            self._run = 0
            self._run_any = 0
            self._suspect_onset = None
            self._blocked_this_run = False
            return RELEASE if was_ducked else None
        self.moving = motion_age is not None and motion_age <= c.motion_hold_s
        near = self.near_speech(reading, self.moving)
        suspect = near and bool(ego.suspect)
        w = 0.0
        if near and not suspect:
            w = max(0.0, min(1.0, 1.0 - float(ego.q)))
            if ego.coarse in self.ctx_capped:
                w = min(w, _CTX_CAPPED_W)
        self.last_near, self.last_suspect, self.last_w = near, suspect, w
        if reading is not None:
            self._selfcheck(dt, near)
            self._ctx_selfcheck(ego.coarse, dt, near)
        if self.disabled:
            if self.state == self.DUCKED:
                self.state = self.LISTEN
                return RELEASE
            return None
        if self.state == self.STOPPED:
            return None
        # The camera's own motion keeps a lost face longer: the head turning at speed, a
        # recorded move, or a quiet-mode re-aim (ego_noise.MotionContext.face_motion_age).
        face_motion = motion_age
        if ego.face_motion_age is not None:
            face_motion = (ego.face_motion_age if face_motion is None
                           else min(face_motion, ego.face_motion_age))
        face_ok = self._face_ok(face_age, face_motion)
        if reading is not None:
            self._recent_near.append(near)
        if near and face_ok:
            self._quiet_step(now, ego, suspect)
        quiet_action = QUIET if self.quiet_request is not None and self._quiet_fresh(now) else None
        if near:
            if self._last_near_any is None or now - self._last_near_any > c.gap_s:
                self._suspect_onset = None          # a new stretch of near reads
            if suspect and self._suspect_onset is None:
                self._suspect_onset = now
            self._last_near_any = now
        if self.state == self.LISTEN:
            if not near:
                self._run = 0
                self._run_any = 0
                self._blocked_this_run = False
                return None
            if self._run_any == 0:
                self._run_start = now
                self._run_near = 0
                self._run_credit = 0.0
            self._run_any += 1
            self._last_near = now
            if suspect:
                return quiet_action
            self._run += 1
            self._run_near += 1
            self._run_credit += w
            if (self._run >= c.duck_reads
                    and self._run_credit >= min(c.duck_credit, float(c.duck_reads))):
                if face_ok:
                    self.state = self.DUCKED
                    if self._suspect_onset is not None:
                        # The speech began with the suspect reads before the body was quiet.
                        self._run_start = min(self._run_start, self._suspect_onset)
                    return DUCK
                if not self._blocked_this_run:
                    self._blocked_this_run = True
                    self.face_blocks += 1
            return quiet_action
        # DUCKED
        if near:
            self._last_near = now
            if not suspect:
                self._run_near += 1
                self._run_credit += w
            # Today's stop, on the reads taken in quiet: the run's span (its first near read,
            # suspect or not, is when the person began) and the speech heard in quiet.
            if (not suspect and now - self._run_start >= c.stop_span_s
                    and self._run_credit * c.tick_s >= c.stop_min_speech_s and face_ok):
                self.state = self.STOPPED
                self._quiet_stopped()
                return STOP
            return quiet_action
        gap = max(c.gap_s, c.slew_gap_s) if ego.slew else c.gap_s
        if now - self._last_near > gap:
            self.state = self.LISTEN
            self._run = 0
            self._run_any = 0
            return RELEASE
        return None

    def _quiet_fresh(self, now: float) -> bool:
        """This read started the quiet episode (QUIET is returned once per episode)."""

        ep = self._quiet_episode
        return ep is not None and ep[1] == now

    def _quiet_step(self, now: float, ego: Any, suspect: bool) -> None:
        """A near read with the face in view: extend an open quiet episode (a person still
        talking keeps the body quiet), or open one on a suspect read."""

        c = self.config
        ep = self._quiet_episode
        if ep is not None:
            until = min(now + c.quiet_s, ep[1] + c.quiet_max_s)
            if until > ep[2]:
                ep[2] = until
                self.quiet_request = until - now
            return
        if not suspect:
            return
        cause = ego.why or "?"
        if self._escalated(cause, now) and sum(self._recent_near) < 2:
            return
        self._quiet_episode = [cause, now, now + c.quiet_s, False]
        self.quiet_request = c.quiet_s
        self.quiet_started += 1

    def _quiet_stopped(self) -> None:
        """A stop: the open quiet episode, and those that ended within the grace before it,
        found a person."""

        if self._quiet_episode is not None:
            self._quiet_episode[3] = True
        for ep in self._quiet_scoring:
            ep[3] = True

    def _close_quiet(self, now: float) -> None:
        ep = self._quiet_episode
        if ep is not None and now > ep[2]:
            self._quiet_episode = None
            self._quiet_scoring.append(ep)
        while self._quiet_scoring and now > self._quiet_scoring[0][2] + _QUIET_SCORE_GRACE_S:
            ep = self._quiet_scoring.popleft()
            self._quiet_outcomes.setdefault(ep[0], deque(maxlen=_QUIET_PRECISION_N)).append(
                (now, bool(ep[3])))

    def _escalated(self, cause: str, now: float) -> bool:
        outcomes = self._quiet_outcomes.get(cause)
        if not outcomes or len(outcomes) < _QUIET_PRECISION_N:
            return False
        if now - outcomes[-1][0] > _QUIET_PRECISION_DECAY_S:
            outcomes.clear()
            return False
        return not any(stopped for _t, stopped in outcomes)

    def _ctx_selfcheck(self, key: str, dt: float, near: bool) -> None:
        """Per motor context: one where near reads pass 30% of 10 s of robot speech counts
        each of its reads as at most half a read for the rest of the session."""

        acc = self._ctx_speech.setdefault(key, [0.0, 0.0])
        acc[0] += dt
        if near:
            acc[1] += dt
        if (key not in self.ctx_capped and acc[0] >= self.config.selfcheck_speech_s
                and acc[1] / acc[0] > self.config.selfcheck_max_rate):
            self.ctx_capped.add(key)
            log.warning("[BARGE] context %s: near speech in %.0f%% of %.0f s of robot speech; "
                        "its reads count at most %.1f for this session", key,
                        100 * acc[1] / acc[0], acc[0], _CTX_CAPPED_W)

    def _selfcheck(self, dt: float, near: bool) -> None:
        """The robot's own voice must not read as a person. If too much of its speech does
        (a room or a volume where the echo leaks through), barge-in stays off for the rest
        of the session: a robot that cannot be interrupted is the old robot, one that
        interrupts itself is broken."""

        self._speech_s += dt
        if near:
            self._near_s += dt
        if self._speech_s > 0:
            self.near_rate = self._near_s / self._speech_s
        if (not self.disabled and self._speech_s >= self.config.selfcheck_speech_s
                and self.near_rate > self.config.selfcheck_max_rate):
            self.disabled = True
            log.warning("[BARGE] off for this session: near speech in %.0f%% of %.0f s of "
                        "robot speech", 100 * self.near_rate, self._speech_s)


class VoiceDucker:
    """Turns the robot's voice stream down and back up with wpctl, from its own thread so
    a 0.1 s wpctl call never holds up a chip read. Never raises.

    ``set_target`` is latest-wins, a step. ``ramp_to`` glides there over a time instead (the
    natural voice), in as many wpctl steps as fit, each set to where the glide is by then, so
    it ends on time however slow wpctl is. ``restore_now`` is synchronous, for shutdown and
    start.
    """

    def __init__(self, node_name: str = DEFAULT_DUCK_NODE, *, marker: Optional[str] = DEFAULT_MARKER,
                 run: Optional[Callable[..., Any]] = None) -> None:
        self.node_name = node_name
        self.marker = marker
        self._run = run if run is not None else subprocess.run
        self._node_id: Optional[int] = None
        # The voice's level when not ducked (``set_base``; barge-in on: voice_volume).
        self.base = _FULL_VOLUME
        self._target = _FULL_VOLUME
        self._applied: Optional[float] = None
        self._cv = threading.Condition()
        self._apply_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        # The glide under way (ramp_to): from, start time, length; every request bumps _gen,
        # which ends a glide it supersedes.
        self._ramp: Optional[tuple[float, float, float]] = None
        self._gen = 0

    @property
    def ducked(self) -> bool:
        with self._cv:
            return self._target < self.base or (
                self._applied is not None and self._applied < self.base)

    def set_base(self, volume: float) -> None:
        """The level ``restore`` returns to (and below which the voice counts as ducked)."""

        with self._cv:
            self.base = max(0.0, min(_FULL_VOLUME, float(volume)))

    # -- requests ------------------------------------------------------------------------
    def set_target(self, volume: float) -> None:
        self._request(volume, None)

    def ramp_to(self, volume: float, seconds: float) -> None:
        """Glide to ``volume`` over ``seconds`` (linear in wpctl's cubic volume, so a fade
        out falls slowly first, then fast, as a voice trailing off). 0 s: a step."""

        self._request(volume, seconds if seconds and seconds > 0 else None)

    def _request(self, volume: float, seconds: Optional[float]) -> None:
        with self._cv:
            if self._closed:
                return
            self._target = volume
            self._gen += 1
            self._ramp = None
            if seconds is not None:
                start = self._applied if self._applied is not None else self.base
                self._ramp = (start, time.monotonic(), float(seconds))
            if self._thread is None:
                self._thread = threading.Thread(target=self._worker, name="barge-duck",
                                                daemon=True)
                self._thread.start()
            self._cv.notify_all()

    def duck(self, volume: float) -> None:
        self.set_target(volume)

    def restore(self) -> None:
        self.set_target(self.base)

    def restore_now(self) -> bool:
        """Full volume, now, on this thread (start-up and shut-down): WirePlumber remembers a
        stream's volume, so a hub that stops leaves the voice as an untuned robot has it."""

        with self._cv:
            self._target = _FULL_VOLUME
            self._gen += 1
            self._ramp = None
        return self._apply(_FULL_VOLUME)

    def close(self) -> None:
        with self._cv:
            self._closed = True
            self._cv.notify_all()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=3.0)
        self.restore_now()

    # -- the worker ----------------------------------------------------------------------
    def _worker(self) -> None:
        while True:
            with self._cv:
                while not self._closed and self._target == self._applied:
                    self._cv.wait(1.0)
                if self._closed:
                    return
                target, ramp, gen = self._target, self._ramp, self._gen
            ok = self._glide(target, ramp, gen) if ramp is not None else self._apply(target)
            if not ok:
                # No node (yet) or wpctl failed: try again shortly rather than spin.
                with self._cv:
                    self._ramp = None
                    self._cv.wait(0.5)

    def _glide(self, target: float, ramp: tuple[float, float, float], gen: int) -> bool:
        start, began, length = ramp
        if abs(target - start) < 0.005:
            return self._apply(target)
        call_s = _RAMP_STEP_S           # how long a wpctl call takes, as last measured
        while True:
            # The level the glide is at when this step lands.
            u = (time.monotonic() + call_s - began) / length
            level = target if u >= 1.0 else start + (target - start) * max(0.0, u)
            sent = time.monotonic()
            if not self._apply(level):
                return False
            call_s = min(0.2, time.monotonic() - sent)
            if u >= 1.0:
                return True
            with self._cv:
                if self._gen != gen or self._closed:
                    return True             # superseded: the next request takes over
                self._cv.wait(_RAMP_STEP_S)
                if self._gen != gen or self._closed:
                    return True

    def _apply(self, volume: float) -> bool:
        with self._apply_lock:
            if volume < _FULL_VOLUME:
                self._write_marker()
            node = self._resolve()
            ok = node is not None and self._set(node, volume)
            if ok:
                with self._cv:
                    self._applied = volume
                if volume >= _FULL_VOLUME:
                    self._clear_marker()
            return ok

    def _resolve(self) -> Optional[int]:
        if self._node_id is not None:
            return self._node_id
        try:
            out = self._run([_PW_DUMP], capture_output=True, text=True, timeout=_CMD_TIMEOUT_S,
                            check=False)
            objects = json.loads(getattr(out, "stdout", "") or "[]")
        except Exception:  # noqa: BLE001
            log.debug("pw-dump failed", exc_info=True)
            return None
        for obj in objects if isinstance(objects, list) else []:
            if not isinstance(obj, dict):
                continue
            props = (obj.get("info") or {}).get("props") or {}
            if props.get("node.name") == self.node_name and isinstance(obj.get("id"), int):
                self._node_id = obj["id"]
                return self._node_id
        return None

    def _set(self, node: int, volume: float) -> bool:
        try:
            result = self._run([_WPCTL, "set-volume", str(node), f"{volume:.2f}"],
                               capture_output=True, text=True, timeout=_CMD_TIMEOUT_S, check=False)
        except Exception:  # noqa: BLE001
            self._node_id = None
            return False
        if getattr(result, "returncode", 1) != 0:
            self._node_id = None  # the node may have been recreated; look it up again
            return False
        return True

    def _write_marker(self) -> None:
        if not self.marker:
            return
        try:
            with open(self.marker, "w", encoding="utf-8") as fh:
                fh.write(self.node_name + "\n")
        except OSError:
            log.debug("could not write %s", self.marker, exc_info=True)

    def _clear_marker(self) -> None:
        if not self.marker:
            return
        try:
            os.remove(self.marker)
        except FileNotFoundError:
            pass
        except OSError:
            log.debug("could not remove %s", self.marker, exc_info=True)


def undo_leftover_duck(marker: str = DEFAULT_MARKER, *,
                       run: Optional[Callable[..., Any]] = None) -> bool:
    """At hub start, in every mode: a duck the previous process never undid is undone.

    WirePlumber restores a stream's last volume when the stream comes back, so a hub that
    died while the voice was ducked would otherwise leave the robot quiet for good, even
    with barge-in switched off. Costs one ``os.path.exists`` when nothing was left.
    """

    try:
        if not os.path.exists(marker):
            return False
        with open(marker, encoding="utf-8") as fh:
            node = (fh.read().strip() or DEFAULT_DUCK_NODE)
    except OSError:
        return False
    ok = VoiceDucker(node, marker=marker, run=run).restore_now()
    log.warning("[BARGE] the voice was left ducked by an earlier run: restored=%s", ok)
    return ok


@dataclass
class BargeCounters:
    ducks: int = 0
    releases: int = 0
    stops: int = 0
    disabled_sessions: int = 0
    face_blocked: int = 0
    sessions: int = 0
    cut_by_page: int = 0
    skipped_by_page: int = 0
    reads: int = 0
    failed_reads: int = 0
    last: dict = field(default_factory=dict)
    # The ego layer (EMORI_BARGE_EGO): quiet episodes, quiet mode refused or missing, and
    # what the rule that does not act would have done.
    quiet: int = 0
    quiet_refused: int = 0
    shadow: dict = field(default_factory=dict)


# The ego layer's view of a read it has no motion for (no chip read, robot quiet).
_NO_EGO_READ = ego_noise.EgoRead()
# BargeWatcher(ego=...) default: from EMORI_BARGE_EGO.
_EGO_FROM_ENV = object()


class BargeWatcher:
    """One thread: while a roleplay is live and the robot speaks, read the chip and act."""

    def __init__(self, mode: str, *,
                 session_live: Callable[[], bool],
                 robot_speaking: Callable[[], bool],
                 send_stop: Callable[[], Any],
                 drop_stop: Callable[[], Any] = lambda: None,
                 face_age: Callable[[], Optional[float]] = lambda: None,
                 self_motion: Callable[[], Optional[float]] = lambda: None,
                 config: Optional[BargeConfig] = None,
                 chip: Optional[ChipSpeech] = None,
                 ducker: Optional[VoiceDucker] = None,
                 clock: Callable[[], float] = time.monotonic,
                 ego: Any = _EGO_FROM_ENV) -> None:
        self.mode = mode
        self.config = config or BargeConfig.from_env()
        self.chip = chip if chip is not None else ChipSpeech()
        self.session_live = session_live
        self.robot_speaking = robot_speaking
        self.send_stop = send_stop
        self.drop_stop = drop_stop
        self.face_age = face_age
        self.self_motion = self_motion
        self.ducker = ducker if ducker is not None else VoiceDucker(
            os.environ.get("EMORI_BARGE_DUCK_NODE", DEFAULT_DUCK_NODE))
        self.clock = clock
        # The ego layer (hostapp/ego_noise.py), or None (EMORI_BARGE_EGO off: exactly the
        # rule above, nothing else is created or read). With it, both rules see every read:
        # the one that acts is ``detector``, the other only logs what it would do. ``on``
        # acts only with the player's quiet mode wired (the player registers it before the
        # hub builds this watcher); without it the ego rule only observes.
        if ego is _EGO_FROM_ENV:
            ego = (ego_noise.EgoLayer.from_env(room_cap=self.config.room_cap)
                   if mode != OFF else None)
        self.ego = ego
        if ego is not None and ego.mode == ego_noise.EGO_ON and not ego.acting:
            log.warning("[BARGE] EMORI_BARGE_EGO=on but the player has no quiet mode: the ego "
                        "layer only observes")
        # The natural voice: a soft, ramped duck and a stop that fades out. Unset: on exactly
        # when the ego layer acts, so with the flags unset every volume move is today's.
        self.natural = (self.config.natural if self.config.natural is not None
                        else ego is not None and ego.acting)
        # The voice was faded out for a stop (natural): the page gets a shorter grace.
        self._faded = False
        self.detector = BargeDetector(self.config)
        self.shadow: Optional[BargeDetector] = None
        self._ego_det: Optional[BargeDetector] = None
        if ego is not None:
            # shadow: the rule that does not act (today's under ``on``, the ego's under
            # ``observe``).
            self.shadow = BargeDetector(self.config)
            self._ego_det = self.detector if ego.acting else self.shadow
        self._shadow_seen: deque = deque(maxlen=16)
        self.counters = BargeCounters()
        self._live = False
        # The page's latest ``caps`` said it stops a reply on ``barge`` (barge_v1).
        self._page_can_stop = False
        self._voice_seen_at: Optional[float] = None
        self._stopped_at: Optional[float] = None
        # Episode log: the chip reads of each duck, with a short pre-roll, written as one line
        # when it ends in a stop or a release (numbers only), so any false stop or miss can be
        # explained afterwards. (t, reading, near) per read.
        self._recent: deque = deque(maxlen=_EPISODE_PREROLL)
        self._episode: Optional[list] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def ego_acting(self) -> bool:
        """The ego rule decides (fixed when the watcher is built)."""

        return self._ego_det is not None and self._ego_det is self.detector

    # -- lifecycle -------------------------------------------------------------------------
    def start(self) -> None:
        if self.mode == OFF or self._thread is not None:
            return
        if self.mode == ON:
            # The quieter voice barge-in needs (voice_volume), from the start: every reply plays
            # at it, a duck dips below it and a release comes back to it.
            self.ducker.set_base(self.config.voice_volume)
            self.ducker.restore()
        self._thread = threading.Thread(target=self._loop, name="barge-in", daemon=True)
        self._thread.start()
        c = self.config
        where = (f"front beam (> {c.beam_energy:.0f}, {c.beam_flag_energy:.0f} with the flag, "
                 f"within +-{c.beam_deg:.0f} deg, voice within +-{c.doa_deg:.0f} deg)"
                 if c.gate == GATE_FRONT
                 else f"wide (flag or > {c.energy_threshold:.0f}, sector +-{c.sector_deg:.0f} deg)")
        log.warning("[BARGE] watcher started: mode %s, voice %.2f, duck after %d reads to %.2f, "
                    "stop after %.2f s of speech (gaps <= %.2f s), gate %s, face %.1f s%s "
                    "(%.1f s after a fast head move), moving head: flag + > %.0f for %.1f s",
                    self.mode, c.voice_volume if self.mode == ON else 1.0,
                    c.duck_reads, self._duck_level(), c.stop_span_s, c.gap_s, where,
                    c.face_window_s, " required" if c.face_required else "",
                    c.face_motion_window_s, c.motion_flag_energy, c.motion_hold_s)

    def _duck_level(self) -> float:
        base = self.config.voice_volume if self.mode == ON else 1.0
        if self.natural:
            # wpctl's volume is cubic: an amplitude ratio r is a volume ratio r ** (1/3).
            return round(base * 10.0 ** (-self.config.soft_duck_db / 60.0), 2)
        return round(base * self.config.duck_volume, 2)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        if self.mode == ON:
            self.ducker.close()

    # -- the loop ------------------------------------------------------------------------
    def _loop(self) -> None:
        while not self._stop.is_set():
            started = self.clock()
            try:
                self.tick(started)
            except Exception:  # noqa: BLE001 - the watcher must never take the hub down
                log.warning("[BARGE] tick failed", exc_info=True)
            pace = self.config.tick_s if self._live else 0.25
            spare = pace - (self.clock() - started)
            if spare > 0:
                self._stop.wait(spare)

    def tick(self, now: float) -> Optional[str]:
        live = bool(self.session_live())
        if live != self._live:
            self._live = live
            self._session_edge(live)
        if not live:
            return None
        voice = bool(self.robot_speaking())
        if voice:
            self._voice_seen_at = now
        speaking = self._voice_seen_at is not None and (
            now - self._voice_seen_at) <= self.config.speaking_hold_s
        reading = None
        if speaking and not self.detector.disabled and self.detector.state != BargeDetector.STOPPED:
            reading = self._read_chip()
            self.counters.reads += 1
            if reading is None:
                self.counters.failed_reads += 1
        was_disabled = self.detector.disabled
        blocks_before = self.detector.face_blocks
        ego_read = None
        if self.ego is None:
            action = self.detector.feed(now, reading, speaking, self._face_age(),
                                        self._motion_age())
        else:
            action, ego_read = self._feed_ego(now, reading, speaking, self._face_age(),
                                              self._motion_age())
        self._note_read(now, reading, action, ego_read)
        if self.detector.face_blocks != blocks_before:
            self.counters.face_blocked += 1
            angle = round(math.degrees(reading.angle)) if reading is not None else None
            log.warning("[BARGE] speech ahead (direction %s deg) but no face for %s s: not "
                        "ducking", angle, self._face_age())
        if self.detector.disabled and not was_disabled:
            self.counters.disabled_sessions += 1
        # After a stop the voice stays ducked until the reply has ended; a page that did
        # not stop it (no barge_v1, an old build) gets the voice back after the grace.
        grace = self.config.stop_fade_grace_s if self._faded else self.config.stop_grace_s
        if self._stopped_at is not None and (
                not voice or now - self._stopped_at > grace):
            self._stopped_at = None
            self._faded = False
            self._restore(ramp=voice)
        if action is not None and action != QUIET:
            self._act(action, now, reading, ego_read)
        return action

    def _feed_ego(self, now: float, reading: Optional[ChipReading], speaking: bool,
                  face: Optional[float], motion: Optional[float]):
        """Both rules on this read: returns the acting rule's action and the ego view."""

        ego, ego_det, shadow = self.ego, self._ego_det, self.shadow
        listening = ego_det.state == BargeDetector.LISTEN and not ego_det.disabled
        ego_read = None
        if reading is not None and speaking:
            try:
                ego_read = ego.read(now, ego_det.front_energy(reading))
            except Exception:  # noqa: BLE001 - no motion view: full credit, today's rule
                log.debug("ego read failed", exc_info=True)
        view = ego_read if ego_read is not None else _NO_EGO_READ
        if self.ego_acting:
            action = ego_det.feed(now, reading, speaking, face, motion, ego=view)
            other = shadow.feed(now, reading, speaking, face, motion)
            name = "today's rule"
        else:
            action = self.detector.feed(now, reading, speaking, face, motion)
            other = ego_det.feed(now, reading, speaking, face, motion, ego=view)
            name = "ego"
        if reading is not None and speaking:
            ego.room.observe(now, ego_det.last_near, view.quiet and listening)
        if STOP in (action, other):
            ego.room.stopped(now)
        if ego_det.quiet_request is not None:
            self._quiet(now, ego_det.quiet_request, ego_det._quiet_fresh(now), view)
        if other in (DUCK, RELEASE, STOP):
            self.counters.shadow[other] = self.counters.shadow.get(other, 0) + 1
            self._shadow_seen.append((now, other))
            log.warning("[BARGE] %s would %s (ctx %s, %s, q %.2f, credit %.2f)", name, other,
                        view.key, "suspect " + view.why if view.suspect else "quiet", view.q,
                        ego_det._run_credit)
        return action, ego_read

    def _quiet(self, now: float, seconds: float, fresh: bool, view) -> None:
        """Ask the body to go quiet (``on``, the page able to stop a reply) or say it would."""

        acting = self.ego_acting and self.mode == ON and self._page_can_stop
        ok = acting and self.ego.motion.quiet_motion(seconds)
        if not fresh:
            return
        self.counters.quiet += 1
        if acting and not ok:
            self.counters.quiet_refused += 1
        log.warning("[BARGE] %squiet %.1f s (ctx %s, suspect %s)%s", "" if acting else "would ",
                    seconds, view.key, view.why or "-",
                    " (no quiet mode)" if acting and not ok else "")

    def _session_edge(self, live: bool) -> None:
        self.detector.new_session()
        if self.shadow is not None:
            self.shadow.new_session()
        self._voice_seen_at = None
        self._stopped_at = None
        if live:
            self.counters.sessions += 1
        else:
            # A stop the page never collected belongs to the session that just ended.
            try:
                self.drop_stop()
            except Exception:  # noqa: BLE001
                log.debug("could not drop a stale barge", exc_info=True)
        self._faded = False
        if self.mode == ON:
            self.ducker.restore()

    def _act(self, action: str, now: float, reading: Optional[ChipReading],
             ego_read=None) -> None:
        angle = round(math.degrees(reading.angle)) if reading is not None else None
        face = self._face_age()
        self.counters.last = {"action": action, "angle_deg": angle, "face_age_s": face,
                              "near_rate": round(self.detector.near_rate, 3)}
        if action == DUCK:
            self.counters.ducks += 1
        elif action == RELEASE:
            self.counters.releases += 1
        elif action == STOP:
            self.counters.stops += 1
        acting = self.mode == ON and self._page_can_stop
        ego_note = ""
        if self.ego_acting:
            view = ego_read if ego_read is not None else _NO_EGO_READ
            ego_note = (f" ctx {view.key} q {view.q:.2f} credit "
                        f"{self.detector._run_credit:.2f}")
        log.warning("[BARGE] %s%s (direction %s deg, face %s s ago)%s%s",
                    "" if acting else "would ", action, angle, face,
                    " (the page cannot stop a reply)" if self.mode == ON and not acting else "",
                    ego_note)
        if not acting:
            return
        if action == DUCK:
            if self.natural:
                self.ducker.ramp_to(self._duck_level(), self.config.duck_ramp_s)
            else:
                self.ducker.duck(self._duck_level())
        elif action == RELEASE:
            self._restore(ramp=True)
        elif action == STOP:
            self._stopped_at = now
            if self.natural:
                # The learner hears the robot trail off, not a cut: the voice fades on the
                # loopback after its delay while the page, told at once, stops the reply.
                self._faded = True
                self.ducker.ramp_to(0.0, self.config.stop_fade_s)
            try:
                self.send_stop()
            except Exception:  # noqa: BLE001
                log.warning("[BARGE] the stop could not be queued", exc_info=True)
                self._stopped_at = None
                self._faded = False
                self._restore(ramp=True)

    def _note_read(self, now: float, reading: Optional[ChipReading], action: Optional[str],
                   ego_read=None) -> None:
        if reading is None and self._episode is None:
            return
        moving = bool(getattr(self.detector, "moving", False))
        row = (now, reading, self.detector.near_speech(reading, moving), moving)
        if self.ego is not None:
            view = ego_read if ego_read is not None else _NO_EGO_READ
            row = row + ((view.key, view.q, self._ego_det.last_w, view.quiet),)
        if self._episode is None:
            self._recent.append(row)
            if action == DUCK:
                self._episode = list(self._recent)
                self._recent.clear()
            return
        self._episode.append(row)
        if action in (STOP, RELEASE) or len(self._episode) >= _EPISODE_MAX:
            self._log_episode(action or "cut", self._episode)
            self._episode = None

    def _log_episode(self, how: str, rows: list) -> None:
        """One line per duck: each read as +t/angle/flag/beam0/beam1/az0/az1/near/moving,
        energies in thousands, angles in degrees (90 = ahead of the head), moving 1 when the
        self-motion guard applied, t from the duck's first near read, then the face age.
        With the ego layer, each read adds /context/q/credit/quiet, and the line says what
        the rule that does not act did meanwhile (``shadow=``). Numbers only, never audio."""

        start = next((row[0] for row in rows if row[2]), rows[0][0])
        parts = []
        for row in rows:
            t, r, near, moving = row[:4]
            if r is None:
                parts.append(f"{t - start:+.2f}/-")
                continue
            e0, e1 = r.energies if r.energies is not None else (-1000.0, -1000.0)
            az = ("/".join(str(round(math.degrees(a))) for a in r.azimuths)
                  if r.azimuths is not None else "-/-")
            part = (f"{t - start:+.2f}/{round(math.degrees(r.angle))}/{int(bool(r.speech))}/"
                    f"{round(e0 / 1000)}/{round(e1 / 1000)}/{az}/{int(near)}/{int(moving)}")
            if len(row) > 4:
                key, q, w, quiet = row[4]
                part += f"/{key}/{q:.2f}/{w:.2f}/{int(bool(quiet))}"
            parts.append(part)
        shadow = ""
        if self.ego is not None:
            seen = [a for t, a in self._shadow_seen if rows[0][0] <= t <= rows[-1][0]]
            shadow = f" shadow={','.join(seen) or 'none'}"
        log.warning("[BARGE] episode %s near_rate=%.3f reads=%d face=%s%s %s", how,
                    self.detector.near_rate, len(rows), self._face_age(), shadow,
                    " ".join(parts))

    def on_page_stage(self, stage: str, body: dict) -> None:
        """The session page's barge-in reports (relayed debug stages, any thread).

        ``caps``: what this page can do, once per page; ``barge: 1`` only with barge_v1.
        ``barge-skipped``: it did not stop the reply (intro, re-prompt, ending, nothing
        playing), so the voice comes straight back up. ``barge-cut``: it stopped it.
        """

        if stage == "caps":
            can = body.get("barge") == 1
            if can != self._page_can_stop:
                log.warning("[BARGE] the session page %s stop a reply", "can" if can else "cannot")
            self._page_can_stop = can
        elif stage == "barge-skipped":
            self.counters.skipped_by_page += 1
            self._stopped_at = None
            self._faded = False
            self._restore(ramp=True)
        elif stage == "barge-cut":
            self.counters.cut_by_page += 1

    def _read_chip(self) -> Optional[ChipReading]:
        c = self.config
        floor = (min(c.beam_flag_energy, c.beam_energy, c.motion_flag_energy)
                 if c.gate == GATE_FRONT else float("inf"))
        try:
            return self.chip.read_all(azimuth_floor=floor)
        except TypeError:       # a chip double without the parameter
            return self.chip.read_all()

    def _motion_age(self) -> Optional[float]:
        try:
            age = self.self_motion()
        except Exception:  # noqa: BLE001
            return None
        return None if age is None else float(age)

    def _face_age(self) -> Optional[float]:
        try:
            age = self.face_age()
        except Exception:  # noqa: BLE001
            return None
        return None if age is None else round(float(age), 2)

    def _restore(self, ramp: bool = False) -> None:
        """The voice back to its level. ``ramp``: it may still be playing, so the natural
        voice glides back up; otherwise a step, as always."""

        if self.mode == ON and self.ducker.ducked:
            if ramp and self.natural and self.config.duck_ramp_s > 0:
                self.ducker.ramp_to(self.ducker.base, self.config.duck_ramp_s)
            else:
                self.ducker.restore()

    def status(self) -> dict:
        c = self.counters
        return {"mode": self.mode, "live": self._live, "page_can_stop": self._page_can_stop,
                "disabled": self.detector.disabled,
                "state": self.detector.state,
                "ducked": self.ducker.ducked if self.mode == ON else False,
                "ducks": c.ducks, "releases": c.releases, "stops": c.stops,
                "sessions": c.sessions, "disabled_sessions": c.disabled_sessions,
                "face_blocked": c.face_blocked,
                "cut_by_page": c.cut_by_page, "skipped_by_page": c.skipped_by_page,
                "reads": c.reads, "failed_reads": c.failed_reads, "last": c.last,
                **({} if self.ego is None else {"ego": self._ego_status()})}

    def _ego_status(self) -> dict:
        c = self.counters
        return {"mode": self.ego.mode, "acting": self.ego_acting, "model": self.ego.source,
                "natural_voice": self.natural,
                "quiet_mode": self.ego.motion.quiet_available,
                "room_rate": round(self.ego.room.rate, 4),
                "quiet": c.quiet, "quiet_refused": c.quiet_refused,
                "contexts_capped": sorted(self._ego_det.ctx_capped),
                "shadow": dict(c.shadow)}
