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
* the voice plays at full volume (EMORI_BARGE_VOICE_VOLUME, owner 2026-12-14). The chip's
  echo canceller still strips a voice that overlaps the robot's loudest syllables, so at
  full volume an interruption is mostly heard in the robot's pauses (2026-12-11 the voice
  was 0.75 for that reason: 19/20 heard at 75 %, 2/10 at 100 %).

Only SPEECH may stop it (speech_gate.py, EMORI_BARGE_VAD, 2026-12-14): the chip's speech
flag also rises for chairs dragged or squeaking, steps, doors and paper, so a chip read
counts only when a speech detector (Silero VAD) on the microphone heard speech at the same
moment (the detector's frames that line up with the read, allowing for its ~0.2 s lag).
Robot 4, voice at 100 %, 18 room sounds played in front of it: the chip alone ducked for 16
and stopped for 11; with the speech gate none of the 16 non-speech sounds ducked or stopped
it, head still or moving (two clips of recorded chatter, speech played from the
interrupter's spot, still did). The detector hears the whole room, so speech from someone
off to the side would vouch for a chair scraped in front at the same moment: a read with
the chip's speech flag pointing well away from the face, while the detector hears speech,
is "talk elsewhere", and while someone else is talking nothing ahead counts.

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
  the voice comes back up and the reply goes on. A duck lasts at least ``duck_hold_s``, so
  the chip gets to hear the person at the lower level before that is decided.
* STOPPED: nothing more until the robot's voice has ended; then the volume is restored.

"The robot speaks" covers a whole reply, the pauses between its sentences included
(``speaking_hold_s``): with no echo to strip, a pause is when the chip hears the person
best, and a stop there drops the rest of the reply. A face seen just before the reply or
during it counts for the whole reply (``face_reply_s``): the robot's own reply moves turn
the camera off the learner, the learner has not gone anywhere.

Live, robot 1, 2026-12-14 22:14-22:20 (voice 1.0, the gate before these three): the owner
talked over the robot 5 times and it never stopped. 7 of their 10 runs of speech ahead were
refused for a face 6.9-13.2 s old (lost 0.0-1.5 s into the reply, at a recorded move), and
the 3 ducks released after 3-4 near reads: two began in a pause the watcher stopped reading
0.7 s into, and each duck came back up 0.3-0.7 s after it went down.

``EMORI_BARGE_IN``: ``off`` (default: nothing here runs and nothing is read),
``observe`` (reads the chip and logs what it would do, never ducks or stops), ``on``.
Even ``on`` only acts while the session page has said it can stop a reply: its ``caps``
report carries ``barge: 1`` only with the robot's Pokamind kiosk tuning ``barge_v1``.
Any other page (no tuning, an older build) leaves the watcher observing, so the voice
never dips for a stop nobody will make. A ``barge`` the page skips (the scenario intro,
the spoken re-prompt, an ending) brings the voice straight back up; one it never answers
does when the reply ends or after ``stop_grace_s``, whichever is first.

``EMORI_BARGE_STYLE`` (yield_v1, 2026-12-15): ``duck`` (the default) is everything above.
``yield`` pauses instead of ducking. On the same trigger, through the same gate (ahead, a
face, the speech detector), the hub publishes ``pause`` on an event channel that the session
shell long-polls (GET /api/barge/events, speech_api.py), and the page fades the reply to
silence and holds it. With the robot silent the chip hears the learner cleanly (bench:
~90 % of their frames, against ~10-20 % at full voice), so the hub decides within about a
second: ``commit`` (their speech went on: the reply is over and the learner has the turn) or
``resume`` (a backchannel, a cough: the page restarts the reply at the interrupted word).
This needs a page whose caps report says ``yield: 1``. yield_v2 (live test 2026-12-15): the
voice dips the moment the hub pauses, the learner's speech counts from the trigger (not only
after the page's "silent", which took 0.4-0.8 s on the robot), and time the head moved is not
silence. A page that does not report the pause within yield_ack_s (1.0 s) gets today's duck
for that episode. See the yield section of BargeWatcher.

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
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Optional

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
_EPISODE_PREROLL = 8      # reads kept before a duck (about 0.45 s)
_EPISODE_MAX = 80         # an episode longer than this (about 4.5 s) is written anyway
_EPISODE_POSTROLL = 27    # reads kept after a release (about 1.5 s): did the person go on?
# Angles are compared to a thousandth of a degree: the chip's float32 radians put a voice
# exactly 12 deg off at 11.9999 on one side and 12.0001 on the other (live 2026-12-14: 78
# deg counted, 102 deg did not).
_ANGLE_DECIMALS = 3


def _off_front_deg(angle: float) -> float:
    """How far ``angle`` (radians, the chip's frame) is from the head's front, in degrees."""

    return round(abs(math.degrees(angle - FRONT_RAD)), _ANGLE_DECIMALS)


def _int_or_none(value: Any) -> Optional[int]:
    """A page report's integer field (``episode``, ``gap``), or None for anything else."""

    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value == int(value):
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _slug(value: Any) -> str:
    """A page report's word (``why``), fit for a log line: identifier characters only."""

    if not isinstance(value, str):
        return ""
    return "".join(ch for ch in value[:32] if ch.isalnum() or ch in "-_")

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
# ...and the watcher's own in yield style (also the kinds of the events it publishes).
PAUSE = "pause"
RESUME = "resume"
COMMIT = "commit"
# Several in one tick (the speech gate): the strongest.
_RANK = {RELEASE: 1, RESUME: 1, DUCK: 2, PAUSE: 2, STOP: 3, COMMIT: 3}
_WAIT = object()                         # the speech gate has not heard a held read's moment yet
_BURST_S = 0.3                           # talk elsewhere: an unbroken run counts once per this

STYLE_DUCK = "duck"
STYLE_YIELD = "yield"
# The session page's yield_v1 reports (relayed debug stages, speech_api.py).
YIELD_STAGES = ("yield-paused", "yield-resumed", "yield-committed", "yield-skipped")
_EVENTS_KEEP = 32                        # events the channel keeps for the page
_YIELD_DECIDE_WAIT_S = 0.3               # max rule: how long past it a verdict may be awaited
# The latest the max rule may decide, from the pause, however long the head moved (a read made
# while the head moves hears nothing, so that time is added back): the decision and a late
# verdict (0.3 s) must reach the page before its own 3.0 s backstop resumes the reply.
YIELD_MAX_CAP_S = 2.4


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


def _env_style(default: str) -> str:
    raw = (os.environ.get("EMORI_BARGE_STYLE", "") or "").strip().lower()
    if not raw:
        return default
    if raw not in (STYLE_DUCK, STYLE_YIELD):
        log.warning("EMORI_BARGE_STYLE=%r is not duck or yield; using %s", raw, default)
        return default
    return raw


VAD_SILERO = "silero"
VAD_OFF = "off"


def _env_vad(default: str) -> str:
    raw = (os.environ.get("EMORI_BARGE_VAD", "") or "").strip().lower()
    if not raw:
        return default
    if raw in _BARGE_OFF_VALUES:
        return VAD_OFF
    if raw != VAD_SILERO:
        log.warning("EMORI_BARGE_VAD=%r is not silero or off; using %s", raw, default)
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
    # ...but a duck lasts at least this long from the read that earned it. The speech gate
    # puts the duck 0.28-0.34 s after that read and wpctl ~0.1 s more, so with gap_s alone the
    # voice came back up 0.3-0.7 s after it went down, before the chip had heard the person at
    # the lower level (live, robot 1, 2026-12-14: 3 ducks, each released after 3-4 near reads;
    # robot 4 bench replay: 24 -> 27-29 of 50 interruptions stopped, no backchannel or noise
    # stop added). The price: a dip for a backchannel lasts ~1 s instead of ~0.5 s.
    duck_hold_s: float = 1.0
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
    # A face seen at most face_reply_s before the current reply began, or during it, counts for
    # the rest of that reply. The robot's own reply moves (a recorded expression at a sentence
    # start) turn the camera off the learner, and the tracker does not find them again while
    # the moves play: live, robot 1, 2026-12-14, the face was last seen 0.0-1.5 s into replies
    # 2, 3 and 5 and not again for up to 13 s, and the 3 s rule refused 7 of the owner's 10
    # runs of speech ahead (face 6.9-13.2 s old). "Seen since 3 s before the reply" passes all
    # 10 with 2.4 s to spare; a voice in a reply no face was seen near is still refused, and
    # the beam and direction must still put the voice ahead. 0 = face_window_s alone. A face
    # older than face_reply_max_s never counts this way (a long reply, the learner gone).
    face_reply_s: float = 3.0
    face_reply_max_s: float = 30.0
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
    # The voice stream's level while barge-in is on: full. Owner, 2026-12-14: "keeping the audio
    # at 100% for the bargin active as well as outside 100% is barely enough for people to
    # hear". (2026-12-11 it was 0.75: at full volume the chip's echo canceller strips most of
    # a person's voice while the robot talks. It still does -- robot 4 at 1.0, 2026-12-14: the
    # chip heard a voice in front through the robot's loud syllables only now and then, and
    # fully in its pauses -- so at 1.0 an interruption is heard at the robot's next pause.)
    voice_volume: float = 1.0
    # Speech gate (EMORI_BARGE_VAD): "silero" (default) counts a chip read with sound ahead
    # only when the speech detector on the microphone (speech_gate.py) heard speech at the same
    # moment: at least vad_min_frames 32 ms frames at probability vad_threshold or more whose
    # audio arrived from vad_before_s before the read to vad_after_s after it. The detector's
    # first speech frame comes ~0.2 s after the chip's first read of a voice (robot 4,
    # 2026-12-14: the two agree best 4-5 reads apart), so the window sits after the read; it
    # ends 0.2 s past that lag, and a chair or step more than ~0.2 s away from a word gets no
    # credit from it. Measured on robot 4, voice 1.0: the detector called the robot's own
    # voice speech in 0 % of frames and none of 16 room sounds speech. No model or no capture
    # -> barge-in does not act (fail safe). "off": the chip alone decides, as before
    # 2026-12-14 (chairs and steps in front of the robot then dip and stop it).
    vad: str = "silero"
    vad_model: str = "/opt/emori/models/silero_vad.onnx"
    vad_threshold: float = 0.5
    vad_window_s: float = 0.3           # speech_gate.MicSpeech.speech(): status and benches only
    vad_min_frames: int = 2
    vad_before_s: float = 0.05
    vad_after_s: float = 0.4
    # A read waits at most this long for the detector to have heard its window (the capture
    # runs ~20-40 ms behind); a detector further behind than that counts as not running.
    vad_hold_s: float = 0.7
    # Talk elsewhere: reads with the chip's speech flag and the overall direction more than
    # vad_elsewhere_deg from front (head not moving fast), with speech in the detector's frames
    # that line up with them, are someone else talking. vad_elsewhere_bursts separate bursts of
    # them (a burst: such reads in a row) from vad_elsewhere_s before a read ahead to
    # vad_elsewhere_ahead_s after it refuse that read: the other person's speech must not vouch
    # for a chair or steps in front, whether they began before the noise or with it. Robot 1's
    # direction bench (2026-12-13, the owner talking from 16 places): talking from 45 deg, 90
    # deg or far off, 2 bursts within 2.25 s came 0.1-1.4 s after they began (3 s once); facing
    # the robot from the front, never (at most one burst: a stray read or two in a row). Robot
    # 4, a voice in front, head still or calm: 0 of 880 flagged reads more than 20 deg off. The
    # price: a learner talking to the robot while someone beside it talks -- or a door, a chair
    # or steps beside it win the chip's direction twice -- is not stopped for that moment.
    # 0 deg turns it off.
    vad_elsewhere_deg: float = 25.0
    vad_elsewhere_s: float = 2.0
    vad_elsewhere_ahead_s: float = 0.25
    vad_elsewhere_bursts: int = 2
    tick_s: float = 0.055               # read pace, as measured (about 18 reads/s)
    # Robot silence up to this long is still the same reply: the chip is read through the
    # pauses between sentences, where it hears a person best (no echo of the robot's voice to
    # strip), and a stop there drops the rest of the reply. 0.5 s stopped reading 0.7 s into
    # a pause, which reset the run and released the duck: live, robot 1, 2026-12-14, 14 pauses
    # inside replies went unread (4.6 s), 2 of the 3 ducks began with the owner talking in
    # one, and the longest pause inside a reply was 1.50 s (robot 4 bench replay: 1.3, 1.6 and
    # 2.0 s alike, no false stop added). A stop after the last sentence is harmless: the page
    # skips it (nothing is playing).
    speaking_hold_s: float = 1.6
    # Robot silence longer than this makes the next voice a new reply (for face_reply_s): the
    # learner's turn and the thinking time between two replies are longer than that.
    reply_gap_s: float = 3.0
    stop_grace_s: float = 3.0           # page did not stop the voice by then -> un-duck
    selfcheck_speech_s: float = 10.0    # robot speech read before the self-check judges
    # ...with the speech gate on: noise the gate refuses (people sitting down during the intro)
    # still counts, so the self-check waits longer and a burst of it cannot decide alone.
    selfcheck_gated_s: float = 20.0
    selfcheck_max_rate: float = 0.30    # near-speech share of robot speech that disables
    # EMORI_BARGE_STYLE: "duck" (default) as above; "yield" (yield_v1) pauses the reply on the
    # same trigger and then resumes it or gives the learner the turn, with a page that can
    # (caps yield: 1). Owner, 2026-12-15: "do whats recommended to make this feel as natural
    # as possible". The numbers are the research's (scratchpad reports/research.json): commit
    # when speech goes on 0.3-0.4 s after the fade, resume after 0.25-0.3 s of silence (0.5 s
    # here: the speech gate judges a read 0.25-0.4 s after it), a second interruption right
    # after a resume always gets the turn.
    style: str = "duck"
    # yield_v2 (live test 2026-12-15 17:39 UTC on robot 3: 3 of 7 interruptions resumed after
    # 0.44-0.49 s of the learner's speech, because the robot's page took 0.4-0.8 s to say the
    # voice was silent and only speech after that counted): the learner's speech counts from
    # the trigger, silence must be heard (a read made while the head moves hears nothing),
    # and the voice dips at once.
    yield_confirm_s: float = 0.35       # speech heard this long after the voice went silent: commit
    yield_commit_total_s: float = 0.4   # ...or this much speech in all, the trigger's run included
    yield_silence_s: float = 0.8        # no speech heard this long (and since silent): resume
    yield_max_s: float = 2.0            # decided by now (from the pause), before the page's 3.0 s
    yield_rearm_s: float = 4.0          # a new trigger this soon after a resume commits at once
    yield_ack_s: float = 1.0            # no "voice silent" from the page by now: today's duck
    yield_commit_ack_s: float = 1.5     # no answer to a commit by now: today's barge verb as well
    yield_tail_s: float = 0.4           # the max rule: speech in its last 0.4 s commits
    yield_duck_now: bool = True         # dip the voice the moment the pause is decided

    @classmethod
    def from_env(cls) -> "BargeConfig":
        d = cls()
        return cls(
            duck_reads=int(_env_float("EMORI_BARGE_DUCK_READS", d.duck_reads, 1, 10)),
            stop_span_s=_env_float("EMORI_BARGE_STOP_SPAN_S", d.stop_span_s, 0.2, 3.0),
            gap_s=_env_float("EMORI_BARGE_GAP_S", d.gap_s, 0.1, 1.5),
            duck_hold_s=_env_float("EMORI_BARGE_DUCK_HOLD_S", d.duck_hold_s, 0.0, 3.0),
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
            face_reply_s=_env_float("EMORI_BARGE_FACE_REPLY_S", d.face_reply_s, 0.0, 30.0),
            face_reply_max_s=_env_float("EMORI_BARGE_FACE_REPLY_MAX_S", d.face_reply_max_s,
                                        1.0, 120.0),
            speaking_hold_s=_env_float("EMORI_BARGE_SPEAKING_HOLD_S", d.speaking_hold_s,
                                       0.2, 3.0),
            reply_gap_s=_env_float("EMORI_BARGE_REPLY_GAP_S", d.reply_gap_s, 0.5, 30.0),
            motion_hold_s=_env_float("EMORI_BARGE_MOTION_HOLD_S", d.motion_hold_s, 0.0, 5.0),
            motion_flag_energy=_env_float("EMORI_BARGE_MOTION_FLAG_ENERGY", d.motion_flag_energy,
                                          0.0, 1.0e9),
            duck_volume=_env_float("EMORI_BARGE_DUCK_VOLUME", d.duck_volume, 0.0, 1.0),
            voice_volume=_env_float("EMORI_BARGE_VOICE_VOLUME", d.voice_volume, 0.2, 1.0),
            stop_grace_s=_env_float("EMORI_BARGE_STOP_GRACE_S", d.stop_grace_s, 0.5, 15.0),
            vad=_env_vad(d.vad),
            vad_model=(os.environ.get("EMORI_BARGE_VAD_MODEL", "") or "").strip() or d.vad_model,
            vad_threshold=_env_float("EMORI_BARGE_VAD_THRESHOLD", d.vad_threshold, 0.05, 0.99),
            vad_window_s=_env_float("EMORI_BARGE_VAD_WINDOW_S", d.vad_window_s, 0.05, 2.0),
            vad_min_frames=int(_env_float("EMORI_BARGE_VAD_FRAMES", d.vad_min_frames, 1, 30)),
            vad_before_s=_env_float("EMORI_BARGE_VAD_BEFORE_S", d.vad_before_s, 0.0, 1.0),
            vad_after_s=_env_float("EMORI_BARGE_VAD_AFTER_S", d.vad_after_s, 0.05, 1.5),
            vad_hold_s=_env_float("EMORI_BARGE_VAD_HOLD_S", d.vad_hold_s, 0.1, 3.0),
            vad_elsewhere_deg=_env_float("EMORI_BARGE_VAD_ELSEWHERE_DEG", d.vad_elsewhere_deg,
                                         0.0, 90.0),
            vad_elsewhere_s=_env_float("EMORI_BARGE_VAD_ELSEWHERE_S", d.vad_elsewhere_s, 0.0, 10.0),
            vad_elsewhere_ahead_s=_env_float("EMORI_BARGE_VAD_ELSEWHERE_AHEAD_S",
                                             d.vad_elsewhere_ahead_s, 0.0, 1.0),
            vad_elsewhere_bursts=int(_env_float("EMORI_BARGE_VAD_ELSEWHERE_BURSTS",
                                                d.vad_elsewhere_bursts, 1, 20)),
            selfcheck_gated_s=_env_float("EMORI_BARGE_SELFCHECK_GATED_S", d.selfcheck_gated_s,
                                         5.0, 120.0),
            style=_env_style(d.style),
            yield_confirm_s=_env_float("EMORI_BARGE_YIELD_CONFIRM_S", d.yield_confirm_s, 0.1, 1.5),
            yield_commit_total_s=_env_float("EMORI_BARGE_YIELD_COMMIT_TOTAL_S",
                                            d.yield_commit_total_s, 0.2, 3.0),
            yield_silence_s=_env_float("EMORI_BARGE_YIELD_SILENCE_S", d.yield_silence_s, 0.2, 1.5),
            # At most 2.4 s: the decision (plus the 0.3 s a late verdict may take) must reach
            # the page before its own backstop resumes the reply, 3.0 s after the pause.
            yield_max_s=_env_float("EMORI_BARGE_YIELD_MAX_S", d.yield_max_s, 0.6, YIELD_MAX_CAP_S),
            yield_rearm_s=_env_float("EMORI_BARGE_YIELD_REARM_S", d.yield_rearm_s, 0.0, 15.0),
            yield_ack_s=_env_float("EMORI_BARGE_YIELD_ACK_S", d.yield_ack_s, 0.3, 2.0),
            yield_duck_now=(os.environ.get("EMORI_BARGE_YIELD_DUCK", "") or
                            ("1" if d.yield_duck_now else "0")).strip() != "0",
        )._checked()

    def _checked(self) -> "BargeConfig":
        """Gate settings that cannot work together fall back to ones that do (logged)."""

        out = self
        if out.vad_hold_s < out.vad_after_s + 0.15:
            log.warning("EMORI_BARGE_VAD_HOLD_S=%.2f leaves no time for a verdict after "
                        "EMORI_BARGE_VAD_AFTER_S=%.2f; using %.2f", out.vad_hold_s,
                        out.vad_after_s, out.vad_after_s + 0.3)
            out = replace(out, vad_hold_s=round(out.vad_after_s + 0.3, 3))
        frames = int((out.vad_before_s + out.vad_after_s) / 0.032)
        if out.vad_min_frames > max(1, frames):
            log.warning("EMORI_BARGE_VAD_FRAMES=%d is more than the %d frames a read's window "
                        "holds; using %d", out.vad_min_frames, frames, max(1, frames))
            out = replace(out, vad_min_frames=max(1, frames))
        return out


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
        self.new_session()

    def new_session(self) -> None:
        self.disabled = False
        self.state = self.LISTEN
        # Set by the watcher when the speech gate is on (the self-check then judges later).
        self.gated = getattr(self, "gated", False)
        self._run = 0
        self._run_start = 0.0
        self._run_near = 0          # near reads since the run began (its amount of speech)
        self._last_near = 0.0
        self._duck_t = 0.0          # the read that earned the current duck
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

    # -- the gates ---------------------------------------------------------------------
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
        return _off_front_deg(reading.angle) <= self.config.sector_deg

    def _front_beam(self, reading: ChipReading, moving: bool = False) -> bool:
        """Speech, carried by a focused beam that points ahead of the head.

        Each beam's energy is judged at that beam's own azimuth, never at the overall
        direction: on robot 1 a voice at the robot's side lands in a beam pointing at the
        side (the beam ahead reads near 0) while the overall direction still reads inside
        the old sector. With no azimuth read the overall direction stands in for both."""

        if reading.energies is None:
            return False
        if self.config.doa_deg > 0 and _off_front_deg(reading.angle) > self.config.doa_deg:
            return False                     # the dominant voice is not where the face is
        azimuths = reading.azimuths if reading.azimuths is not None else (reading.angle,) * 2
        if moving:
            floor = self.config.motion_flag_energy
        else:
            floor = self.config.beam_flag_energy if reading.speech else self.config.beam_energy
        for energy, azimuth in zip(reading.energies, azimuths):
            if energy > floor and _off_front_deg(azimuth) <= self.config.beam_deg:
                return True
        return False

    def _face_ok(self, face_age: Optional[float], motion_age: Optional[float] = None,
                 reply_age: Optional[float] = None) -> bool:
        """``reply_age``: how long ago the robot's current reply began (None: not known)."""

        c = self.config
        if c.face_window_s <= 0:
            return True                      # no face check
        if face_age is None:
            # No face seen at all this session: blocks when a face is required.
            return not c.face_required
        if face_age <= c.face_window_s:
            return True
        # Seen just before this reply began or during it: the robot's own reply moves took
        # the camera off the face, the learner is still there.
        if (c.face_reply_s > 0 and reply_age is not None
                and face_age <= min(reply_age + c.face_reply_s, c.face_reply_max_s)):
            return True
        # The face went out of view while the robot itself moved fast: the camera moved.
        return (motion_age is not None and motion_age <= c.face_motion_recent_s
                and face_age <= c.face_motion_window_s)

    # -- the state machine ---------------------------------------------------------------
    def feed(self, now: float, reading: Optional[ChipReading], robot_speaking: bool,
             face_age: Optional[float] = None,
             motion_age: Optional[float] = None, *,
             check: Optional[ChipReading] = None,
             reply_age: Optional[float] = None,
             voice: Optional[bool] = None) -> Optional[str]:
        """``check``: the read the self-check judges when it differs from ``reading`` -- the
        chip's own read when the speech gate took the speech out of it, so a robot whose echo
        leaks into the chip still switches barge-in off. ``reply_age``: time since the current
        reply began (the face rule). ``voice``: the robot's voice is sounding at this read
        (False in a pause inside the reply: the self-check skips it, there is no echo to judge
        and the person talking in it is not the robot); None counts as sounding."""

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
        if reading is not None and voice is not False:
            # Every look at the chip while the robot's voice sounds, whatever the state: an
            # echo that leaks through holds the voice ducked, so counting only while listening
            # would never see it.
            self._selfcheck(dt, near if check is None else self.near_speech(check, self.moving))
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
                if self._face_ok(face_age, motion_age, reply_age):
                    self.state = self.DUCKED
                    self._duck_t = now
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
                    and self._face_ok(face_age, motion_age, reply_age)):
                self.state = self.STOPPED
                return STOP
            return None
        if (now - self._last_near > self.config.gap_s
                and now - self._duck_t >= self.config.duck_hold_s):
            self.state = self.LISTEN
            self._run = 0
            return RELEASE
        return None

    # -- yield style: the watcher decides the run itself ---------------------------------
    @property
    def run_start(self) -> float:
        """The current run's first near read (its time)."""

        return self._run_start

    @property
    def run_reads(self) -> int:
        """Near reads since the current run began."""

        return self._run_near

    def observe(self, now: float, reading: Optional[ChipReading],
                motion_age: Optional[float] = None, *,
                check: Optional[ChipReading] = None,
                voice: Optional[bool] = None) -> bool:
        """One read while the watcher holds the run (yield style, the reply paused): timed and
        self-checked exactly as :meth:`feed` would (``voice`` False skips the self-check: the
        page has silenced the robot, there is no echo to judge), the run's speech counted,
        and no state change. Returns whether the read hears near speech."""

        dt = 0.0 if self._last_t is None else max(0.0, min(0.5, now - self._last_t))
        self._last_t = now
        self.moving = motion_age is not None and motion_age <= self.config.motion_hold_s
        near = self.near_speech(reading, self.moving)
        if reading is not None and voice is not False:
            self._selfcheck(dt, near if check is None else self.near_speech(check, self.moving))
        if near and self.state == self.DUCKED:
            # So a fallback to today's duck (the page never paused) goes on with this run.
            self._last_near = now
            self._run_near += 1
        return near

    def end_run(self, *, stopped: bool = False) -> None:
        """The watcher decided the run (yield style): listen for the next one, or STOPPED (the
        reply is over) until the robot's voice ends."""

        self.state = self.STOPPED if stopped else self.LISTEN
        self._run = 0
        self._blocked_this_run = False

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
        span = self.config.selfcheck_gated_s if self.gated else self.config.selfcheck_speech_s
        if (not self.disabled and self._speech_s >= span
                and self.near_rate > self.config.selfcheck_max_rate):
            self.disabled = True
            log.warning("[BARGE] off for this session: near speech in %.0f%% of %.0f s of "
                        "robot speech", 100 * self.near_rate, self._speech_s)


class VoiceDucker:
    """Turns the robot's voice stream down and back up with wpctl, from its own thread so
    a 0.1 s wpctl call never holds up a chip read. Never raises.

    ``set_target`` is latest-wins. ``restore_now`` is synchronous, for shutdown and start.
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
        with self._cv:
            if self._closed:
                return
            self._target = volume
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
                target = self._target
            if not self._apply(target):
                # No node (yet) or wpctl failed: try again shortly rather than spin.
                with self._cv:
                    self._cv.wait(0.5)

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


class BargeEvents:
    """The barge-in events for the session page (yield style), from any thread.

    Each event is ``{"seq", "kind", "episode", "onset_ms", "at_ms", "speech_ms"}`` (kind
    pause, resume or commit; times in epoch ms). The last ``keep`` are kept for
    GET /api/barge/events (speech_api.py), which long-polls :meth:`since` / :meth:`wait`
    or registers a waiter (a callable run, outside the lock, after every publish: the
    route's thread-safe wake-up for the event loop). ``seq`` only grows for the life of the
    process; :meth:`clear` (a session ended) drops the events and keeps the count, so a
    page's cursor never sees an old number again. A cursor past the latest seq belongs to
    an earlier process (the hub restarted), and counts as 0.
    """

    def __init__(self, keep: int = _EVENTS_KEEP) -> None:
        self._events: deque = deque(maxlen=max(1, int(keep)))
        self._seq = 0
        self._cv = threading.Condition()
        self._waiters: list[Callable[[], Any]] = []

    @property
    def seq(self) -> int:
        with self._cv:
            return self._seq

    def publish(self, kind: str, *, episode: int, onset_ms: int, at_ms: int,
                speech_ms: int = 0) -> dict:
        with self._cv:
            self._seq += 1
            event = {"seq": self._seq, "kind": str(kind), "episode": int(episode),
                     "onset_ms": int(onset_ms), "at_ms": int(at_ms),
                     "speech_ms": int(speech_ms)}
            self._events.append(event)
            waiters = list(self._waiters)
            self._cv.notify_all()
        for wake in waiters:
            try:
                wake()
            except Exception:  # noqa: BLE001 - a closed loop or a gone request is no error
                log.debug("barge event waiter failed", exc_info=True)
        return dict(event)

    def _since(self, after: int) -> tuple[int, list[dict]]:
        if after > self._seq:
            after = 0
        return self._seq, [dict(e) for e in self._events if e["seq"] > after]

    def since(self, after: int) -> tuple[int, list[dict]]:
        """(the latest seq, the events after ``after``), at once."""

        with self._cv:
            return self._since(after)

    def wait(self, after: int, timeout_s: float) -> tuple[int, list[dict]]:
        """:meth:`since`, waiting up to ``timeout_s`` for an event after ``after``."""

        deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._cv:
            while True:
                seq, events = self._since(after)
                left = deadline - time.monotonic()
                if events or left <= 0:
                    return seq, events
                self._cv.wait(left)

    def add_waiter(self, wake: Callable[[], Any]) -> None:
        with self._cv:
            self._waiters.append(wake)

    def remove_waiter(self, wake: Callable[[], Any]) -> None:
        with self._cv:
            try:
                self._waiters.remove(wake)
            except ValueError:
                pass

    def clear(self) -> None:
        with self._cv:
            self._events.clear()


@dataclass
class _YieldEpisode:
    """One pause (yield style), from the hub's decision to its end. Times on the watcher's clock."""

    n: int
    paused_at: float                  # when the hub decided to pause (or to commit at once)
    first_near: float                 # the run's first gated near read
    onset: float                      # the learner's estimated onset (first_near moved back)
    trigger: float                    # the read that completed the trigger
    speech_reads: int                 # gated near reads in the episode, the trigger run's included
    last_ev: float                    # the latest gated near read
    state: str = "pausing"            # pausing -> paused | fallback (today's duck)
    quiet_at: Optional[float] = None  # the page said the voice is silent (yield-paused)
    gap: Optional[int] = None         # ...because it was between sentences (1) or faded (0)
    ducked: bool = False              # the voice is dipped for this episode (at once, or the fallback)
    fell_back: bool = False           # the page did not say "silent" in time: today's duck
    late_ack: bool = False            # the page paused after the fallback had ducked
    first_after_quiet: Optional[float] = None
    ev_times: list = field(default_factory=list)
    rows: list = field(default_factory=list)
    decision: str = ""
    reason: str = ""
    decided_at: Optional[float] = None
    # yield_v2: time the speech gate could not hear (reads made while the head moved), since
    # the later of the last speech and the voice going silent, and in all; the speech of the
    # attempt this one re-arms (a trigger soon after a resume), for the page's endpointer.
    deaf_s: float = 0.0
    deaf_total_s: float = 0.0
    carried_reads: int = 0


@dataclass
class BargeCounters:
    ducks: int = 0
    releases: int = 0
    stops: int = 0
    disabled_sessions: int = 0
    face_blocked: int = 0
    # Runs of sound ahead that the chip alone would have ducked for, refused because the
    # speech detector heard no speech (a chair, steps, a door), or was not running.
    not_speech: int = 0
    no_speech_gate: int = 0
    # ...refused because someone else (off to the side) was talking at the time; and the
    # reads that heard someone else talking (the chip's flag off to the side, with speech).
    elsewhere: int = 0
    elsewhere_reads: int = 0
    sessions: int = 0
    cut_by_page: int = 0
    skipped_by_page: int = 0
    reads: int = 0
    failed_reads: int = 0
    # yield style: pauses published; resumes and commits decided (re-armed commits among
    # them); pauses the page never confirmed (today's duck instead); pauses the page had
    # nothing to hold for; episodes the page's own 2.5 s backstop resumed; commits the page
    # never answered (today's barge verb sent after them).
    pauses: int = 0
    resumes: int = 0
    commits: int = 0
    rearm_commits: int = 0
    fallback_ducks: int = 0
    yield_skips: int = 0
    page_timeouts: int = 0
    commit_fallbacks: int = 0
    last: dict = field(default_factory=dict)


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
                 vad: Optional[Any] = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.mode = mode
        self.config = config or BargeConfig.from_env()
        # The speech gate (speech_gate.MicSpeech, or a double with set_active/speech/status):
        # None when EMORI_BARGE_VAD=off.
        if vad is None and self.config.vad == VAD_SILERO and mode != OFF:
            from emori_adapter.hostapp.speech_gate import MicSpeech  # noqa: PLC0415
            vad = MicSpeech(self.config.vad_model, threshold=self.config.vad_threshold,
                            window_s=self.config.vad_window_s,
                            min_frames=self.config.vad_min_frames,
                            source=os.environ.get("EMORI_BARGE_VAD_SOURCE", "") or "",
                            clock=clock)
        self.vad = vad if self.config.vad == VAD_SILERO else None
        self._gate_run = False          # this run of sound ahead was refused (and logged)
        self._refused_reads = 0         # reads ahead refused in a row (logged at duck_reads)
        # Reads waiting for the speech detector's verdict (t, reading, speaking, face_age,
        # motion_age, reply_age, voice), and when someone else was last heard talking.
        self._held: deque = deque()
        # Reads with the chip's flag well off front (t, burst start), as they are taken.
        self._off: deque = deque()
        self._seq = 0
        self._last_off_seq = -9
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
        self.detector = BargeDetector(self.config)
        self.detector.gated = self.vad is not None
        self.counters = BargeCounters()
        self._live = False
        # The page's latest ``caps`` said it stops a reply on ``barge`` (barge_v1).
        self._page_can_stop = False
        self._voice_seen_at: Optional[float] = None
        self._reply_start: Optional[float] = None   # the current reply's first voice
        self._stopped_at: Optional[float] = None
        # Episode log: the chip reads of each duck, with a short pre-roll (and after a release,
        # an after-roll), written as one line when it ends (numbers only), so any false stop or
        # miss can be explained afterwards. (t, reading, near, moving, speech, speaking,
        # reply_age) per read.
        self._recent: deque = deque(maxlen=_EPISODE_PREROLL)
        self._episode: Optional[list] = None
        self._episode_how = RELEASE
        self._released_at: Optional[int] = None     # the release's index in the episode
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # yield style (EMORI_BARGE_STYLE=yield; see the yield section below): the events the
        # session page long-polls, its caps (yield: 1), its reports waiting for the next tick
        # (they arrive on the event loop), the open episode, and the body hook (the driver's
        # on_barge_yield: freeze the reply's moves while paused).
        self.events = BargeEvents()
        self._page_can_yield = False
        self._reports: deque = deque(maxlen=32)
        self._yield: Optional[_YieldEpisode] = None
        self._episodes = 0
        self._resumed_at: Optional[float] = None    # the last resume (the re-arm rule)
        self._resumed_reads = 0                     # ...and the speech that episode heard
        self._last_commit: Optional[int] = None     # the episode of the last commit
        self._commit_wait: Optional[tuple] = None   # (episode, deadline): its answer is due
        self._commit_verb_for: Optional[int] = None  # the barge verb went after this commit
        self._skip_hold = False                     # a skip: wait for the voice to rise again
        self._skip_quiet = False
        self._body: Optional[Callable[[str], Any]] = None
        self._body_frozen = False
        self._now = 0.0                             # the tick being run (decision time)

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
        elsewhere = (f", talk elsewhere (> {c.vad_elsewhere_deg:.0f} deg, {c.vad_elsewhere_bursts} "
                     f"bursts from -{c.vad_elsewhere_s:.1f} to +{c.vad_elsewhere_ahead_s:.2f} s) "
                     f"refuses" if c.vad_elsewhere_deg > 0 else ", talk elsewhere not checked")
        gate = (f"silero >= {c.vad_threshold:.2f} in {c.vad_min_frames} frames from "
                f"-{c.vad_before_s:.2f} to +{c.vad_after_s:.2f} s of each read{elsewhere}"
                if self.vad is not None else "OFF (the chip alone decides)")
        reply = (f" or seen from {c.face_reply_s:.1f} s before the reply (at most "
                 f"{c.face_reply_max_s:.0f} s ago)" if c.face_reply_s > 0 else "")
        log.warning("[BARGE] watcher started: mode %s, voice %.2f, duck after %d reads to %.2f "
                    "for at least %.2f s, stop after %.2f s of speech (gaps <= %.2f s), reads "
                    "through pauses up to %.1f s, gate %s, face %.1f s%s%s "
                    "(%.1f s after a fast head move), moving head: flag + > %.0f for %.1f s, "
                    "speech gate %s",
                    self.mode, c.voice_volume if self.mode == ON else 1.0,
                    c.duck_reads, self._duck_level(), c.duck_hold_s, c.stop_span_s, c.gap_s,
                    c.speaking_hold_s, where,
                    c.face_window_s, reply, " required" if c.face_required else "",
                    c.face_motion_window_s, c.motion_flag_energy, c.motion_hold_s, gate)
        if c.style == STYLE_YIELD:
            log.warning("[BARGE] style yield (with a page that says yield: 1): pause on the "
                        "duck trigger%s, commit after %.2f s of speech once silent or %.2f s "
                        "in all, resume after %.2f s heard without, decided by %.2f s (more "
                        "while the head moved, %.1f s at most), a trigger within %.1f s of a "
                        "resume commits; no pause from the page in %.1f s: duck to %.2f as "
                        "before", " (the voice dips at once)" if c.yield_duck_now else "",
                        c.yield_confirm_s, c.yield_commit_total_s, c.yield_silence_s,
                        c.yield_max_s, max(c.yield_max_s, YIELD_MAX_CAP_S), c.yield_rearm_s,
                        c.yield_ack_s, self._duck_level())

    def set_body(self, hook: Optional[Callable[[str], Any]]) -> None:
        """The robot's body while a reply is paused (yield style): ``hook("pause")`` when the
        page holds the reply, ``hook("end")`` when it resumes, commits or skips. Wired by
        speech_api.mount to the driver's on_barge_yield."""

        self._body = hook

    def _duck_level(self) -> float:
        base = self.config.voice_volume if self.mode == ON else 1.0
        return round(base * self.config.duck_volume, 2)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        if self.vad is not None:
            try:
                self.vad.set_active(False)
            except Exception:  # noqa: BLE001
                log.debug("speech gate stop failed", exc_info=True)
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
        self._now = now
        live = bool(self.session_live())
        if live != self._live:
            self._live = live
            self._session_edge(live)
        if not live:
            return None
        if self._reports:
            self._take_reports()
        voice = bool(self.robot_speaking())
        # yield: a reply the page holds paused is still the robot's turn, silent on purpose:
        # read on (the chip hears the learner best now), as one reply.
        held = self._yield is not None and self._yield.state != "fallback"
        if voice or held:
            if self._voice_seen_at is None or now - self._voice_seen_at > self.config.reply_gap_s:
                self._reply_start = now
            self._voice_seen_at = now
        if self._skip_hold:
            # The page skipped a pause (intro, re-prompt, ending, nothing playing): the next
            # one waits for the robot's voice to rise again, so one burst of speech over a line
            # the page will not pause is not a pause, a skip, a pause, a skip...
            if not voice:
                self._skip_quiet = True
            elif self._skip_quiet:
                self._skip_hold = self._skip_quiet = False
        speaking = self._voice_seen_at is not None and (
            now - self._voice_seen_at) <= self.config.speaking_hold_s
        reply_age = (round(now - self._reply_start, 2)
                     if speaking and self._reply_start is not None else None)
        reading = None
        if speaking and not self.detector.disabled and self.detector.state != BargeDetector.STOPPED:
            reading = self._read_chip()
            self.counters.reads += 1
            if reading is None:
                self.counters.failed_reads += 1
        face_age, motion_age = self._face_age(), self._motion_age()
        # Reads while the reply is paused never count for the self-check: there is no voice to
        # leak, and the person heard is the learner.
        sounding = voice and not held
        if self.vad is None:
            fed = [self._feed(now, reading, reading, speaking, face_age, motion_age, None,
                              reply_age, sounding)]
        else:
            # The speech gate: each read waits (in order) until the speech detector has had
            # its say on it -- see _drain.
            self._seq += 1
            moving = motion_age is not None and motion_age <= self.config.motion_hold_s
            if self._elsewhere_read(reading, moving):
                self._off.append((now, self._last_off_seq != self._seq - 1))
                self._last_off_seq = self._seq
            self._held.append((now, reading, speaking, face_age, motion_age, reply_age, sounding))
            fed = self._drain(now)
        decided = (self._yield_tick(now)
                   if self._yield is not None or self._commit_wait is not None else None)
        # After a stop the voice stays ducked until the reply has ended; a page that did
        # not stop it (no barge_v1, an old build) gets the voice back after the grace.
        if self._stopped_at is not None and (
                not voice or now - self._stopped_at > self.config.stop_grace_s):
            self._stopped_at = None
            self._restore()
        result = decided
        for action, t, raw in fed:
            if action is None:
                continue
            if action not in (PAUSE, RESUME, COMMIT):    # yield's own: already acted on
                self._act(action, t, raw)
            if result is None or _RANK[action] > _RANK[result]:
                result = action
        return result

    def _feed(self, t: float, raw: Optional[ChipReading], seen: Optional[ChipReading],
              speaking: bool, face_age: Optional[float], motion_age: Optional[float],
              speech: Any, reply_age: Optional[float] = None,
              voice: Optional[bool] = None) -> tuple:
        ep = self._yield
        if ep is not None and ep.state != "fallback":
            return self._feed_paused(ep, t, raw, seen, speaking, face_age, motion_age, speech,
                                     reply_age, voice)
        was_disabled = self.detector.disabled
        blocks_before = self.detector.face_blocks
        action = self.detector.feed(t, seen, speaking, face_age, motion_age,
                                    check=None if seen is raw else raw,
                                    reply_age=reply_age, voice=voice)
        if ep is not None or self._yield_active():
            action = self._yield_action(action, t, raw, seen, speech, speaking, reply_age)
        else:
            self._note_read(t, raw, action, seen, speech, speaking, reply_age)
        if self.detector.face_blocks != blocks_before:
            self.counters.face_blocked += 1
            angle = round(math.degrees(raw.angle)) if raw is not None else None
            motion = "still" if motion_age is None else f"moved {motion_age:.1f} s ago"
            log.warning("[BARGE] speech ahead (direction %s deg) but no face for %s s (reply "
                        "%s s in, head %s): not ducking reads=%s", angle, face_age, reply_age,
                        motion, self._rows_text(list(self._recent)))
        if self.detector.disabled and not was_disabled:
            self.counters.disabled_sessions += 1
        return action, t, raw

    def _drain(self, now: float) -> list:
        """Feed the held reads that the speech detector has had its say on, oldest first.

        A read with sound ahead counts as read when the detector heard speech in the frames
        that line up with it (``_verdict``) and nobody else was talking just then
        (``_talk_elsewhere``); otherwise it is fed with its speech taken out (a chair, steps,
        a door, a word from someone at the side). A read with the chip's speech flag well
        away from the face is checked too: with speech in it, it is someone else talking.
        The detector sees every read in order, with its own time, so a confirmed interruption
        counts from its first read: it ducks at the verdict and stops 0.9 s after the speech
        began, as without the gate. Reads behind a held one wait their turn; nothing waits
        longer than ``vad_hold_s``."""

        c = self.config
        out = []
        while self._held:
            t, raw, speaking, face_age, motion_age, reply_age, voice = self._held[0]
            ctx = (reply_age, voice)
            moving = motion_age is not None and motion_age <= c.motion_hold_s
            ahead = raw is not None and self.detector.near_speech(raw, moving)
            other = not ahead and self._elsewhere_read(raw, moving)
            if not ahead and not other:
                self._held.popleft()
                self._end_refused_run()     # a quiet read, a failed one, or no robot speech
                out.append(self._feed(t, raw, raw, speaking, face_age, motion_age, None, *ctx))
                continue
            verdict = self._verdict(t, now)
            if verdict is _WAIT:
                break                       # the oldest read still waits for the verdict
            if (ahead and verdict is True and c.vad_elsewhere_deg > 0
                    and now < t + c.vad_elsewhere_ahead_s):
                break                       # ...and for the reads just after it (talk elsewhere)
            self._held.popleft()
            if other:
                if verdict is True:
                    self.counters.elsewhere_reads += 1
                self._end_refused_run()
                out.append(self._feed(t, raw, raw, speaking, face_age, motion_age,
                                      "x" if verdict is True else None, *ctx))
                continue
            if verdict is True and not self._talk_elsewhere(t, now):
                self._end_refused_run()
                out.append(self._feed(t, raw, raw, speaking, face_age, motion_age, True, *ctx))
                continue
            why = ("down" if verdict is None else "speech" if verdict is False else "elsewhere")
            self._refuse(raw, why)
            out.append(self._feed(t, raw, self._silent(raw), speaking, face_age, motion_age,
                                  {"down": None, "speech": False, "elsewhere": "x"}[why], *ctx))
        while self._off and self._off[0][0] < now - max(3.0, c.vad_elsewhere_s + c.vad_hold_s + 0.5):
            self._off.popleft()
        return out

    def _verdict(self, t: float, now: float) -> Any:
        """True: speech in the frames that line up with the read at ``t``; False: none, and
        the detector has heard past them; None: no detector (not running, or so far behind
        that it would come too late); _WAIT: not heard yet."""

        c = self.config
        t1 = t + c.vad_after_s
        got = self._speech_count(t - c.vad_before_s, t1, now)
        if got is None:
            # Not running -- or a capture that stalled for a moment, whose backlog will arrive
            # with its own times: wait for it until the deadline.
            return None if now - t >= c.vad_hold_s else _WAIT
        hits, heard_to = got
        if hits >= c.vad_min_frames:
            return True
        if heard_to >= t1:
            return False
        if now - t >= c.vad_hold_s:
            return None
        return _WAIT

    def _elsewhere_read(self, raw: Optional[ChipReading], moving: bool) -> bool:
        """The chip's speech flag with its overall direction well away from the face."""

        deg = self.config.vad_elsewhere_deg
        if raw is None or deg <= 0 or moving or not raw.speech:
            return False
        return _off_front_deg(raw.angle) > deg

    def _talk_elsewhere(self, t: float, now: float) -> bool:
        """Someone else talking around the read at ``t``: vad_elsewhere_bursts separate bursts
        of off-front flagged reads, each with speech in its frames, from vad_elsewhere_s before
        to vad_elsewhere_ahead_s after it. Each _BURST_S of an unbroken run counts as another
        burst (a stray read, or two in a row, from a learner in front is one)."""

        c = self.config
        if c.vad_elsewhere_deg <= 0:
            return False
        bursts, counted, unit_at = 0, False, -1e9
        for u, starts in self._off:
            if u < t - c.vad_elsewhere_s:
                continue
            if u > t + c.vad_elsewhere_ahead_s:
                break
            if starts or u - unit_at >= _BURST_S:
                counted, unit_at = False, u
            if counted:
                continue
            got = self._speech_count(u - c.vad_before_s, u + c.vad_after_s, now)
            if got is not None and got[0] >= c.vad_min_frames:
                bursts += 1
                counted = True
                if bursts >= c.vad_elsewhere_bursts:
                    return True
        return False

    def _session_edge(self, live: bool) -> None:
        if self._episode is not None:
            self._flush_episode()           # the session ended inside an episode's after-roll
        if self._yield is not None:
            ep = self._yield
            ep.decision, ep.reason, ep.decided_at = "end", "session", self._now
            if ep.ducked:
                self._restore()
            self._close_yield(ep)
        # Nothing of one session's barge-in reaches the next one's page.
        self.events.clear()
        self._reports.clear()
        self._resumed_at = None
        self._commit_wait = None
        self._skip_hold = self._skip_quiet = False
        self._body_call(RESUME)
        self.detector.new_session()
        self._voice_seen_at = None
        self._reply_start = None
        self._stopped_at = None
        self._gate_run = False
        self._refused_reads = 0
        self._held.clear()
        self._off.clear()
        self._last_off_seq = -9
        if self.vad is not None:
            try:
                self.vad.set_active(live)
            except Exception:  # noqa: BLE001 - no gate is "no speech", never a crash
                log.warning("[BARGE] speech gate could not %s", "start" if live else "stop",
                            exc_info=True)
        if live:
            self.counters.sessions += 1
        else:
            # A stop the page never collected belongs to the session that just ended.
            try:
                self.drop_stop()
            except Exception:  # noqa: BLE001
                log.debug("could not drop a stale barge", exc_info=True)
        if self.mode == ON:
            self.ducker.restore()

    def _act(self, action: str, now: float, reading: Optional[ChipReading]) -> None:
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
        log.warning("[BARGE] %s%s (direction %s deg, face %s s ago)%s",
                    "" if acting else "would ", action, angle, face,
                    " (the page cannot stop a reply)" if self.mode == ON and not acting else "")
        if not acting:
            return
        if action == DUCK:
            self.ducker.duck(self._duck_level())
        elif action == RELEASE:
            self._restore()
        elif action == STOP:
            self._stopped_at = now
            try:
                self.send_stop()
            except Exception:  # noqa: BLE001
                log.warning("[BARGE] the stop could not be queued", exc_info=True)
                self._stopped_at = None
                self._restore()

    def _note_read(self, now: float, reading: Optional[ChipReading], action: Optional[str],
                   gated: Optional[ChipReading] = None, speech: Optional[bool] = None,
                   speaking: bool = True, reply_age: Optional[float] = None) -> None:
        moving = bool(getattr(self.detector, "moving", False))
        seen = reading if gated is None else gated
        row = (now, reading, self.detector.near_speech(seen, moving), moving, speech, speaking,
               reply_age)
        if action == DUCK and self._episode is not None:
            # A new duck inside the last episode's after-roll: that one ends here, and this one
            # starts with the reads since its release.
            tail = self._episode[self._released_at or len(self._episode):]
            self._flush_episode()
            self._recent.extend(tail)
        if self._episode is None:
            self._recent.append(row)
            if action == DUCK:
                self._episode = list(self._recent)
                self._recent.clear()
                self._episode_how = RELEASE
                self._released_at = None
            return
        self._episode.append(row)
        if action == STOP:
            self._episode_how = STOP
            self._flush_episode()
        elif action == RELEASE:
            # why: the run ended (gap), the robot's voice ended, or the self-check switched off
            why = ("off" if self.detector.disabled else "gap" if speaking else "voice-ended")
            self._episode_how = f"{RELEASE}({why})"
            self._released_at = len(self._episode)
        elif self._released_at is not None:
            if len(self._episode) - self._released_at >= _EPISODE_POSTROLL:
                self._flush_episode()
        elif len(self._episode) >= _EPISODE_MAX:
            self._episode_how = "cut"
            self._flush_episode()

    def _flush_episode(self) -> None:
        rows, self._episode = self._episode, None
        released, self._released_at = self._released_at, None
        if rows:
            self._log_episode(self._episode_how, rows, released)

    def _log_episode(self, how: str, rows: list, released_at: Optional[int] = None) -> None:
        """One line per duck: each read as +t/angle/flag/beam0/beam1/az0/az1/near/moving/speech,
        energies in thousands, angles in degrees (90 = ahead of the head), moving 1 when the
        self-motion guard applied, speech the speech gate's verdict (1 speech, 0 not speech,
        x someone else talking, - not judged: nothing ahead, or no gate); ``+t/q`` a tick the
        robot was past speaking_hold_s (not read), ``+t/-`` a read that failed or was skipped;
        t from the duck's first near read. ``|`` marks a release: the reads after it show
        whether the person went on. Then the face age, how far into the reply the first near
        read came (s) and its wall-clock time (UTC). Numbers only, never audio."""

        first = next((row for row in rows if row[2]), rows[0])
        parts = self._row_tokens(rows, first[0])
        if released_at is not None:
            parts.insert(min(released_at, len(parts)), "|")
        log.warning("[BARGE] episode %s near_rate=%.3f reads=%d face=%s reply=%s at=%s %s", how,
                    self.detector.near_rate, len(rows), self._face_age(), first[6],
                    self._wall(first[0]), " ".join(parts))

    @staticmethod
    def _row_tokens(rows: list, start: float) -> list:
        parts = []
        for t, r, near, moving, speech, speaking, _reply in rows:
            if r is None:
                parts.append(f"{t - start:+.2f}/{'-' if speaking else 'q'}")
                continue
            e0, e1 = r.energies if r.energies is not None else (-1000.0, -1000.0)
            az = ("/".join(str(round(math.degrees(a))) for a in r.azimuths)
                  if r.azimuths is not None else "-/-")
            sp = "-" if speech is None else speech if isinstance(speech, str) else int(speech)
            parts.append(f"{t - start:+.2f}/{round(math.degrees(r.angle))}/{int(bool(r.speech))}/"
                         f"{round(e0 / 1000)}/{round(e1 / 1000)}/{az}/{int(near)}/{int(moving)}/{sp}")
        return parts

    def _rows_text(self, rows: list) -> str:
        """Reads in the episode format, timed from the first near one: the pre-roll of a run
        that was refused, so a refusal can be explained afterwards as a duck can."""

        if not rows:
            return "-"
        start = next((row[0] for row in rows if row[2]), rows[0][0])
        return " ".join(self._row_tokens(rows, start))

    def _wall(self, t: float) -> str:
        """Watcher-clock time ``t`` as UTC wall-clock time (to the millisecond), to line the
        log up with the page's stages; the journal's own stamps are whole seconds."""

        try:
            w = time.time() - (self.clock() - t)
        except Exception:  # noqa: BLE001
            return "-"
        return time.strftime("%H:%M:%S", time.gmtime(w)) + f".{int((w % 1) * 1000):03d}"

    def on_page_stage(self, stage: str, body: dict) -> None:
        """The session page's barge-in reports (relayed debug stages, any thread).

        ``caps``: what this page can do, once per page; ``barge: 1`` only with barge_v1, and
        ``yield: 1`` only with yield_v1 too. ``barge-skipped``: it did not stop the reply
        (intro, re-prompt, ending, nothing playing), so the voice comes straight back up.
        ``barge-cut``: it stopped it. The yield reports (YIELD_STAGES) wait for the watcher's
        next tick, stamped with their arrival: they arrive on the event loop.
        """

        if stage == "caps":
            can = body.get("barge") == 1
            if can != self._page_can_stop:
                log.warning("[BARGE] the session page %s stop a reply", "can" if can else "cannot")
            self._page_can_stop = can
            can_yield = body.get("yield") == 1
            if can_yield != self._page_can_yield and self.config.style == STYLE_YIELD:
                log.warning("[BARGE] the session page %s pause a reply (yield)",
                            "can" if can_yield else "cannot")
            self._page_can_yield = can_yield
        elif stage in YIELD_STAGES:
            self._reports.append((stage, dict(body) if isinstance(body, dict) else {},
                                  self.clock()))
        elif stage == "barge-skipped":
            self.counters.skipped_by_page += 1
            self._stopped_at = None
            self._restore()
        elif stage == "barge-cut":
            self.counters.cut_by_page += 1

    # -- yield style (EMORI_BARGE_STYLE=yield, yield_v1) -------------------------------------
    #
    # Only with mode on, style yield and a page whose latest caps says yield: 1 (and barge: 1);
    # anything else is the duck above, unchanged. The detector's duck trigger (same gate) opens
    # an EPISODE instead of a duck:
    #
    # * pausing: ``pause`` is published (or ``commit`` at once, within yield_rearm_s of the last
    #   resume: a second interruption right after one always gets the turn), the voice dips
    #   (yield_duck_now) and the body is frozen. The page fades the reply out and reports
    #   ``yield-paused`` (the dip comes back up then); with no report in yield_ack_s the
    #   episode falls back to today's duck (fallback below). COMMIT already when the gated near
    #   reads in all (the trigger's run included) reach yield_commit_total_s.
    # * paused (t_quiet = the report's arrival): the chip and the speech gate are read on as
    #   in a reply, each read out of the self-check. COMMIT when the gated near reads after
    #   t_quiet span yield_confirm_s, or in all reach yield_commit_total_s; RESUME when none
    #   came for yield_silence_s of HEARD time (since the last one, and since t_quiet; reads
    #   while the head moved are deaf, not silent) and none is still waiting for its verdict;
    #   at yield_max_s after the pause (plus the deaf time, up to YIELD_MAX_CAP_S), COMMIT if
    #   any came in its last yield_tail_s, else RESUME (a verdict still due for that moment is
    #   awaited _YIELD_DECIDE_WAIT_S at most).
    # * fallback: the voice dips to the duck level and the detector's own rules decide, as in
    #   duck style: its stop is a commit (with today's barge verb too), its release a resume.
    #
    # A commit is today's stop: the reply is over, the detector waits for the voice to end, and
    # a fallback duck comes back up when it does (or after stop_grace_s). A resume puts the
    # detector back to listening at once. ``yield-skipped`` (nothing the page could hold) ends
    # the episode, and the next one waits for the robot's voice to rise again. Every decision
    # is stamped with the tick that made it, not with the read it was made on.

    def _yield_active(self) -> bool:
        return (self.mode == ON and self.config.style == STYLE_YIELD
                and self._page_can_yield and self._page_can_stop)

    def _note_yield_read(self, t: float, raw: Optional[ChipReading], seen: Optional[ChipReading],
                         speech: Any, speaking: bool, reply_age: Optional[float]) -> None:
        moving = bool(getattr(self.detector, "moving", False))
        row = (t, raw, self.detector.near_speech(seen, moving), moving, speech, speaking,
               reply_age)
        ep = self._yield
        if ep is None:
            self._recent.append(row)
        elif len(ep.rows) < 2 * _EPISODE_MAX:
            ep.rows.append(row)

    def _yield_action(self, action: Optional[str], t: float, raw: Optional[ChipReading],
                      seen: Optional[ChipReading], speech: Any, speaking: bool,
                      reply_age: Optional[float]) -> Optional[str]:
        """A read the detector judged while no episode holds the run (or in a fallback)."""

        self._note_yield_read(t, raw, seen, speech, speaking, reply_age)
        ep = self._yield
        if ep is None:
            if action != DUCK:
                return action        # a release or stop from before yield applied: as today
            if self._skip_hold:
                self.detector.end_run()
                return None
            return self._yield_open(t)
        if action == STOP:
            return self._yield_commit(ep, "duck-stop")
        if action == RELEASE:
            why = "off" if self.detector.disabled else "gap" if speaking else "voice-ended"
            return self._yield_resume(ep, why)
        return None

    def _feed_paused(self, ep: _YieldEpisode, t: float, raw: Optional[ChipReading],
                     seen: Optional[ChipReading], speaking: bool, face_age: Optional[float],
                     motion_age: Optional[float], speech: Any, reply_age: Optional[float],
                     voice: Optional[bool]) -> tuple:
        was_disabled = self.detector.disabled
        near = self.detector.observe(t, seen, motion_age, check=None if seen is raw else raw,
                                     voice=voice)
        self._note_yield_read(t, raw, seen, speech, speaking, reply_age)
        if self.detector.disabled and not was_disabled:
            self.counters.disabled_sessions += 1
        if not near:
            if self.detector.moving:
                # The head moved: this read could not have heard the learner -- it is not
                # silence (live 2026-12-15: a reply resumed over 0.4 s of a deaf head).
                tick = self.config.tick_s
                if t >= ep.paused_at:
                    ep.deaf_total_s += tick
                if t >= (ep.last_ev if ep.quiet_at is None else max(ep.quiet_at, ep.last_ev)):
                    ep.deaf_s += tick
            return None, t, raw
        ep.deaf_s = 0.0
        ep.speech_reads += 1
        if len(ep.ev_times) < 2 * _EPISODE_MAX:
            ep.ev_times.append(t)
        ep.last_ev = max(ep.last_ev, t)
        if ep.quiet_at is not None and t >= ep.quiet_at and ep.first_after_quiet is None:
            ep.first_after_quiet = t
        return self._yield_confirm(ep, face_age, motion_age, reply_age), t, raw

    def _yield_open(self, t: float) -> str:
        """The duck trigger fired on the read at ``t``: pause (or commit, re-armed)."""

        c = self.config
        now = self._now
        self._episodes += 1
        first = self.detector.run_start
        lead = self._speech_lead(first)
        ep = _YieldEpisode(n=self._episodes, paused_at=now, first_near=first,
                           onset=first - lead, trigger=t,
                           speech_reads=max(1, self.detector.run_reads), last_ev=t)
        ep.ev_times.append(t)
        ep.rows = list(self._recent)
        self._recent.clear()
        self._yield = ep
        if self._resumed_at is not None and now - self._resumed_at <= c.yield_rearm_s:
            self.counters.rearm_commits += 1
            # Their first try counts too, for the page's endpointer (it must not throw the
            # turn away as too short).
            ep.carried_reads = self._resumed_reads
            return self._yield_commit(ep, "rearm")
        self.counters.pauses += 1
        self._publish(PAUSE, ep)
        if c.yield_duck_now:
            # The voice dips at once: the learner hears the robot give way while the page,
            # slow on the robot (0.4-0.8 s live), fades it out; and the gate hears them better.
            self.ducker.duck(self._duck_level())
            ep.ducked = True
        self._body_call(PAUSE)
        return PAUSE

    def _speech_lead(self, t: float) -> float:
        """How far before its first near read the speech detector heard this run begin."""

        lead = getattr(self.vad, "speech_lead", None) if self.vad is not None else None
        if not callable(lead):
            return 0.0
        c = self.config
        try:
            got = lead(t, before_s=c.vad_before_s, after_s=c.vad_after_s, now=self._now)
        except Exception:  # noqa: BLE001 - no estimate is the first near read itself
            log.debug("speech lead failed", exc_info=True)
            return 0.0
        if not isinstance(got, (int, float)) or not math.isfinite(got) or got <= 0:
            return 0.0
        return min(float(got), 1.5)

    def _yield_confirm(self, ep: _YieldEpisode, face_age: Optional[float],
                       motion_age: Optional[float], reply_age: Optional[float]) -> Optional[str]:
        """COMMIT once the learner's speech after the voice went silent spans yield_confirm_s,
        or once their speech in all -- the trigger's run included, before the page has said
        the voice is silent too -- reaches yield_commit_total_s."""

        c = self.config
        if ep.state not in ("pausing", "paused"):
            return None
        after_quiet = (ep.state == "paused" and ep.first_after_quiet is not None
                       and ep.last_ev - ep.first_after_quiet >= c.yield_confirm_s - 1e-9)
        total = ep.speech_reads * c.tick_s >= c.yield_commit_total_s - 1e-9
        if (after_quiet or total) and self.detector._face_ok(face_age, motion_age, reply_age):
            return self._yield_commit(ep, "speech" if after_quiet else "total")
        return None

    def _yield_tick(self, now: float) -> Optional[str]:
        """The decisions that time makes: no pause from the page, silence, the max rule."""

        c = self.config
        wait = self._commit_wait
        if wait is not None and now >= wait[1]:
            self._commit_wait = None
            self._commit_fallback(wait[0], "the page did not answer the commit in "
                                           f"{c.yield_commit_ack_s:.1f} s")
        ep = self._yield
        if ep is None:
            return None
        if ep.state != "fallback" and (self.detector.disabled or not self._yield_active()):
            return self._yield_resume(ep, "off")
        if ep.state == "pausing":
            if now - ep.paused_at >= c.yield_ack_s:
                self._yield_fallback(ep)
            return None
        if ep.state != "paused":
            return None              # fallback: the detector decides, read by read (_feed)
        face_age, motion_age = self._face_age(), self._motion_age()
        reply_age = round(now - self._reply_start, 2) if self._reply_start is not None else None
        decided = self._yield_confirm(ep, face_age, motion_age, reply_age)
        if decided is not None:
            return decided
        pending = self._held[0][0] if self._held else None    # a read still awaiting its verdict
        # Time the head moved is time nobody could hear: the max rule waits that much longer,
        # up to YIELD_MAX_CAP_S (the page's backstop), and the silence must be HEARD silence.
        end = ep.paused_at + max(c.yield_max_s,
                                 min(c.yield_max_s + ep.deaf_total_s, YIELD_MAX_CAP_S))
        if now >= end:
            if (any(u >= end - c.yield_tail_s for u in ep.ev_times)
                    and self.detector._face_ok(face_age, motion_age, reply_age)):
                return self._yield_commit(ep, "max")
            if pending is not None and pending <= end and now < end + _YIELD_DECIDE_WAIT_S:
                return None
            return self._yield_resume(ep, "max")
        if (pending is None and ep.quiet_at is not None
                and now - max(ep.quiet_at, ep.last_ev) - ep.deaf_s >= c.yield_silence_s):
            return self._yield_resume(ep, "silence")
        return None

    def _yield_fallback(self, ep: _YieldEpisode) -> None:
        """No yield-paused in time: today's duck for this episode (never worse than before)."""

        ep.state = "fallback"
        ep.fell_back = True
        self.counters.fallback_ducks += 1
        if not ep.ducked:
            self.ducker.duck(self._duck_level())
        ep.ducked = True
        self._body_call(RESUME)
        log.warning("[BARGE] yield episode %d: the page did not say the voice is silent within "
                    "%.1f s: ducking to %.2f as before", ep.n, self.config.yield_ack_s,
                    self._duck_level())

    def _yield_commit(self, ep: _YieldEpisode, reason: str) -> str:
        now = self._now
        ep.decision, ep.reason, ep.decided_at = COMMIT, reason, now
        self.counters.commits += 1
        self._publish(COMMIT, ep)
        if self.config.yield_duck_now and ep.state == "pausing" and not ep.ducked:
            # Still sounding (a re-armed commit, or one before the page's "silent"): dip now;
            # it comes back up when the voice has ended (_stopped_at below).
            self.ducker.duck(self._duck_level())
            ep.ducked = True
        # Today's stop: the reply is over, and the detector waits for the voice to end (a
        # fallback duck comes back up then, or after stop_grace_s).
        self.detector.end_run(stopped=True)
        self._stopped_at = now
        self._resumed_at = None
        self._last_commit = ep.n
        if ep.state == "fallback" and not ep.late_ack:
            # The page never said it paused: today's verb as well, in case the events are not
            # reaching it.
            self._commit_verb_for = ep.n
            self._send_stop()
        else:
            self._commit_wait = (ep.n, now + self.config.yield_commit_ack_s)
        self._close_yield(ep)
        return COMMIT

    def _yield_resume(self, ep: _YieldEpisode, reason: str) -> str:
        now = self._now
        ep.decision, ep.reason, ep.decided_at = RESUME, reason, now
        self.counters.resumes += 1
        self._publish(RESUME, ep)
        self.detector.end_run()
        if ep.ducked:
            self._restore()
        self._resumed_at = now
        self._resumed_reads = ep.speech_reads + ep.carried_reads
        self._close_yield(ep)
        return RESUME

    def _commit_fallback(self, n: int, why: str) -> None:
        if self._commit_verb_for == n:
            return
        self._commit_verb_for = n
        self.counters.commit_fallbacks += 1
        log.warning("[BARGE] yield episode %d: %s; sending the barge verb as before", n, why)
        self._send_stop()

    def _send_stop(self) -> None:
        try:
            self.send_stop()
        except Exception:  # noqa: BLE001
            log.warning("[BARGE] the stop could not be queued", exc_info=True)

    def _close_yield(self, ep: _YieldEpisode) -> None:
        if self._yield is ep:
            self._yield = None
        self._body_call(RESUME)
        self._log_yield(ep)

    def _publish(self, kind: str, ep: _YieldEpisode) -> None:
        speech_ms = round((ep.speech_reads + ep.carried_reads) * self.config.tick_s * 1000.0)
        self.counters.last = {"action": kind, "episode": ep.n, "speech_ms": speech_ms,
                              "near_rate": round(self.detector.near_rate, 3)}
        try:
            self.events.publish(kind, episode=ep.n, onset_ms=self._wall_ms(ep.onset),
                                at_ms=self._wall_ms(self._now), speech_ms=speech_ms)
        except Exception:  # noqa: BLE001 - the page's backstop resumes a pause on its own
            log.warning("[BARGE] yield episode %d: the %s event could not be published", ep.n,
                        kind, exc_info=True)

    def _body_call(self, kind: str) -> None:
        """Freeze (PAUSE) or free (anything else) the reply's moves, once per change."""

        frozen = kind == PAUSE
        if frozen == self._body_frozen:
            return
        self._body_frozen = frozen
        hook = self._body
        if hook is None:
            return
        try:
            hook("pause" if frozen else "end")
        except Exception:  # noqa: BLE001 - the body is never worth a barge-in decision
            log.debug("barge body hook failed", exc_info=True)

    def _take_reports(self) -> None:
        while self._reports:
            try:
                stage, body, at = self._reports.popleft()
            except IndexError:
                return
            try:
                self._yield_report(stage, body, at)
            except Exception:  # noqa: BLE001 - a report is advice, never a crash
                log.warning("[BARGE] the page's %s report could not be applied", stage,
                            exc_info=True)

    def _yield_report(self, stage: str, body: dict, at: float) -> None:
        """A page report (YIELD_STAGES), at the tick after it arrived (``at``)."""

        n = _int_or_none(body.get("episode"))
        ep = self._yield
        mine = ep is not None and (n is None or n == ep.n)
        why = _slug(body.get("why"))
        if stage == "yield-paused":
            if not mine or ep.state == "paused":
                return
            late = ep.state == "fallback"
            ep.state, ep.quiet_at = "paused", at
            if at >= ep.last_ev:
                ep.deaf_s = 0.0             # the silence is timed from here now
            ep.gap = _int_or_none(body.get("gap"))
            ep.first_after_quiet = min((u for u in ep.ev_times if u >= at), default=None)
            if ep.ducked:
                # The voice is silent: back at full for when it resumes (the dip -- at once,
                # or the fallback's -- has done its work).
                ep.ducked = False
                self._restore()
            if late:
                # The page holds the reply after all: decide as paused.
                ep.late_ack = True
                log.warning("[BARGE] yield episode %d: the page paused late (%.2f s after the "
                            "pause): deciding as paused", ep.n, at - ep.paused_at)
            self._body_call(PAUSE)
        elif stage == "yield-skipped":
            if mine:
                ep.decision, ep.reason, ep.decided_at = "skip", why or "-", self._now
                self.counters.yield_skips += 1
                self.detector.end_run()
                if ep.ducked:
                    self._restore()
                self._skip_hold, self._skip_quiet = True, False
                self._close_yield(ep)
            if self._commit_wait is not None and (n is None or n == self._commit_wait[0]):
                self._commit_wait = None        # a commit with nothing left to cut
        elif stage == "yield-resumed":
            if why == "hub":
                return                          # the page answering our resume
            if mine:
                # The page resumed on its own (its 2.5 s backstop): the episode is over.
                self.counters.page_timeouts += 1
                ep.decision, ep.reason, ep.decided_at = RESUME, "page-" + (why or "-"), self._now
                self.detector.end_run()
                if ep.ducked:
                    self._restore()
                self._resumed_at = at
                self._resumed_reads = ep.speech_reads + ep.carried_reads
                self._close_yield(ep)
            elif n is not None and n == self._last_commit:
                # The page never heard our commit and went on talking: today's verb.
                self.counters.page_timeouts += 1
                self._commit_wait = None
                self._commit_fallback(n, "the page resumed on its own after the commit")
        elif stage == "yield-committed":
            if self._commit_wait is not None and (n is None or n == self._commit_wait[0]):
                self._commit_wait = None
            self.counters.cut_by_page += 1

    def _log_yield(self, ep: _YieldEpisode) -> None:
        """One line per episode: its decision (reason), the pause's UTC time, then each moment
        in seconds from the pause decision -- the learner's estimated onset, the run's first
        near read, the page's "voice silent" report, the decision -- the gated speech heard,
        whether the fallback ducked, and the epoch ms the page was sent (onset_ms, at_ms of
        the pause, decided_ms), then the reads as in the episode lines above (t from the run's
        first near read). Numbers only, never audio."""

        p = ep.paused_at

        def rel(x: Optional[float]) -> str:
            return "-" if x is None else f"{x - p:+.2f}"

        reply = next((row[6] for row in ep.rows if row[2]), None)
        parts = self._row_tokens(ep.rows, ep.first_near) if ep.rows else []
        decided = ep.decided_at if ep.decided_at is not None else self._now
        log.warning("[BARGE] yield episode %d %s(%s) at=%s onset=%s first=%s quiet=%s gap=%s "
                    "decided=%s speech=%.2f duck=%d face=%s reply=%s near_rate=%.3f "
                    "deaf=%.2f carried=%.2f onset_ms=%d at_ms=%d decided_ms=%d reads=%s",
                    ep.n, ep.decision or "-", ep.reason or "-", self._wall(p), rel(ep.onset),
                    rel(ep.first_near), rel(ep.quiet_at), "-" if ep.gap is None else ep.gap,
                    rel(decided), ep.speech_reads * self.config.tick_s, int(ep.fell_back),
                    self._face_age(), reply, self.detector.near_rate, ep.deaf_total_s,
                    ep.carried_reads * self.config.tick_s, self._wall_ms(ep.onset),
                    self._wall_ms(p), self._wall_ms(decided), " ".join(parts) or "-")

    def _wall_ms(self, t: float) -> int:
        """Watcher-clock time ``t`` as epoch ms, the page's Date.now() clock (same as _wall)."""

        try:
            return int(round((time.time() - (self.clock() - t)) * 1000.0))
        except Exception:  # noqa: BLE001
            return int(time.time() * 1000.0)

    def _speech_count(self, t0: float, t1: float, now: float) -> Optional[tuple]:
        if self.vad is None:
            return None
        try:
            return self.vad.speech_count(t0, t1, now)
        except Exception:  # noqa: BLE001
            log.debug("speech gate read failed", exc_info=True)
            return None

    @staticmethod
    def _silent(reading: ChipReading) -> ChipReading:
        """The same direction with no speech in it: flag off, both beams silent."""

        return ChipReading(angle=reading.angle, speech=False, energies=(0.0, 0.0),
                           azimuths=reading.azimuths)

    def _refuse(self, reading: ChipReading, why: str) -> None:
        """A read ahead the speech gate refused. A run of them that the chip alone would
        have ducked for (duck_reads in a row, while listening) is counted and logged once."""

        if self.detector.state != BargeDetector.LISTEN:
            return
        self._refused_reads += 1
        if self._gate_run or self._refused_reads < self.config.duck_reads:
            return
        self._gate_run = True
        angle = round(math.degrees(reading.angle))
        reads = self._rows_text(list(self._recent))
        if why == "down":
            self.counters.no_speech_gate += 1
            log.warning("[BARGE] sound ahead (direction %s deg) but the speech gate is not "
                        "running: not ducking reads=%s", angle, reads)
        elif why == "elsewhere":
            self.counters.elsewhere += 1
            log.warning("[BARGE] sound ahead (direction %s deg) while someone else is talking: "
                        "not ducking reads=%s", angle, reads)
        else:
            self.counters.not_speech += 1
            log.warning("[BARGE] sound ahead (direction %s deg) is not speech: not ducking "
                        "reads=%s", angle, reads)

    def _end_refused_run(self) -> None:
        self._refused_reads = 0
        self._gate_run = False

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

    def _restore(self) -> None:
        if self.mode == ON and self.ducker.ducked:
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
                "not_speech": c.not_speech, "no_speech_gate": c.no_speech_gate,
                "elsewhere": c.elsewhere, "elsewhere_reads": c.elsewhere_reads,
                "speech_gate": self._vad_status(),
                "cut_by_page": c.cut_by_page, "skipped_by_page": c.skipped_by_page,
                "reads": c.reads, "failed_reads": c.failed_reads, "last": c.last,
                "style": self.config.style, "page_can_yield": self._page_can_yield,
                "yield": {"active": self._yield_active(),
                          "episode": None if self._yield is None else self._yield.n,
                          "state": None if self._yield is None else self._yield.state,
                          "events_seq": self.events.seq,
                          "pauses": c.pauses, "resumes": c.resumes, "commits": c.commits,
                          "rearm_commits": c.rearm_commits, "fallback_ducks": c.fallback_ducks,
                          "skips": c.yield_skips, "page_timeouts": c.page_timeouts,
                          "commit_fallbacks": c.commit_fallbacks}}

    def _vad_status(self) -> Any:
        if self.vad is None:
            return "off"
        try:
            return self.vad.status()
        except Exception:  # noqa: BLE001
            return "error"
