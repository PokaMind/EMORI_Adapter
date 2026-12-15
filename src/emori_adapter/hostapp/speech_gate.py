"""Is it a person SPEAKING? A speech detector on the robot's microphone, for barge-in.

The chip (barge_in.py) says where a sound is and how loud it is, and it raises a speech
flag -- but that flag also rises for a chair dragged on the floor, a squeaking chair, steps,
paper or a door. Measured on robot 4 on 2026-12-14, the robot talking at full volume and a
laptop in front of it playing 18 room sounds (chair scrapes and squeaks, footsteps, a door,
claps, knocks, keys, paper, a zip): the chip-only gate ducked the voice for 16 of them and
stopped the robot for 11. Silero VAD on the microphone's own channel (the chip's processed
output, the same audio the kiosk hears) called none of those sounds speech (0-7 % of its
32 ms frames), called the robot's own voice speech in 0 % of
frames (the chip's echo canceller removes it), and called the scripted interruptions speech
whenever they reached the microphone. With the robot moving its head and antennas: 0 % on
every sound. Live, with the watcher and this gate on robot 4: none of the 16 non-speech sounds
ducked or stopped the robot, head still or moving (only two clips of recorded chatter did --
speech, played from the interrupter's own spot), and a persistent interrupter in front was
stopped as often as without the gate (6/10 head still at full voice).

So barge-in counts a chip read only when this detector heard speech AT THE SAME TIME as it:
each 32 ms frame carries the time its audio arrived (``speech_count(t0, t1)``), and the
watcher asks about the frames that line up with each read (barge_in.py, ``_verdict``). The
model is Silero VAD v6 (MIT licence, ``silero_vad.onnx``, 2.2 MB), run with onnxruntime on
one thread: 1.9 ms per 32 ms frame on a CM4, about 6 % of one core, and only while a session
is live.

The detector has no direction: it hears the whole room. The watcher supplies the direction
(the chip's, read by read), so speech from someone off to the side is told apart from a
person in front (barge_in.py, "talk elsewhere").

Everything here fails safe: no model, no onnxruntime, no pw-record, a capture that dies, a
model that fails -> ``speech`` answers None, barge-in does not act, and the robot talks as it
always has.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("emori.hostapp.speech_gate")

DEFAULT_MODEL = "/opt/emori/models/silero_vad.onnx"
_RATE = 16000
_FRAME = 512                       # samples per Silero frame at 16 kHz (32 ms)
_FRAME_BYTES = _FRAME * 2          # s16 mono
_FRAME_S = _FRAME / _RATE
_CONTEXT = 64                      # samples of the previous frame Silero v5/v6 expects first
_HISTORY = 160                     # frames kept (about 5 s)
# One read takes whatever the pipe holds: more than a Linux pipe's 64 KB, so a backlog always
# comes out whole and its frames are stamped back from when it arrived.
_READ_BYTES = 128 * 1024
_STALE_S = 0.5                     # no frame for this long -> the detector is unavailable
_RETRY_BACKOFF_S = 1.0
_MAX_RETRIES = 5
_CLOSE_WAIT_S = 1.0                # pw-record gets this long to exit before it is killed


def bundled_model() -> str:
    """The model shipped in the EMORI tree (deploy/robot/models), which every deploy -- the
    quick, code-only one included -- puts on the robot: /opt/emori/deploy/robot/models/."""

    return str(Path(__file__).resolve().parents[3] / "deploy" / "robot" / "models" /
               "silero_vad.onnx")


def capture_command(source: str = "", *, which: Callable[[str], Optional[str]] = shutil.which
                    ) -> list[str]:
    """The microphone, 16 kHz mono s16 to stdout, with stdio's 4 KB buffer taken out
    (``stdbuf -o0``, as voice_link.py does for the speaker tap). PipeWire mixes the chip's
    two channels down to one; another capture of the same source (the kiosk's) is untouched.
    """

    cmd = ["pw-record", "--rate", str(_RATE), "--channels", "1", "--format", "s16",
           "--latency", "20ms", "--raw"]
    if source:
        cmd += ["--target", source]
    cmd.append("-")
    if which("stdbuf"):
        return ["stdbuf", "-o0", *cmd]
    return cmd


class SileroModel:
    """Silero VAD v5/v6 ONNX, one frame at a time, with its recurrent state."""

    def __init__(self, path: str) -> None:
        import numpy as np  # noqa: PLC0415 - only a robot with barge-in on needs these
        import onnxruntime as ort  # noqa: PLC0415

        self._np = np
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        opts.log_severity_level = 3          # no GPU-discovery warnings on a Pi
        self._session = ort.InferenceSession(path, opts, providers=["CPUExecutionProvider"])
        self._sr = np.array(_RATE, dtype=np.int64)
        self.reset()

    def reset(self) -> None:
        np = self._np
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros(_CONTEXT, dtype=np.float32)

    def prob(self, frame: bytes) -> float:
        np = self._np
        x = np.frombuffer(frame, dtype="<i2").astype(np.float32) / 32768.0
        inp = np.concatenate([self._context, x])[None, :]
        out, self._state = self._session.run(
            None, {"input": inp, "state": self._state, "sr": self._sr})
        self._context = x[-_CONTEXT:]
        return float(out[0][0])


class MicSpeech:
    """The speech detector's verdicts over the last few seconds, from its own thread.

    ``set_active(True)`` starts the capture (barge-in: when a session goes live) and
    ``set_active(False)`` ends it. Each 32 ms frame is kept with the time its audio arrived
    (on ``clock``, the watcher's clock; time.monotonic by default) and its probability.

    ``speech_count(t0, t1)``: how many frames from t0 to t1 were speech (probability >=
    ``threshold``) and how far the detector has heard (the last frame's time), or None when
    it is not running. ``speech(now)``: True when at least ``min_frames`` frames in the last
    ``window_s`` were speech, False when none were, None when it is not running.
    """

    def __init__(self, model_path: str = DEFAULT_MODEL, *, threshold: float = 0.5,
                 window_s: float = 0.3, min_frames: int = 2, source: str = "",
                 clock: Callable[[], float] = time.monotonic,
                 model_factory: Optional[Callable[[str], Any]] = None,
                 spawn: Optional[Callable[[list[str]], Any]] = None,
                 which: Callable[[str], Optional[str]] = shutil.which) -> None:
        self.model_path = model_path
        self.threshold = threshold
        self.window_s = window_s
        self.min_frames = max(1, int(min_frames))
        self.source = source
        self._clock = clock
        self._model_factory = model_factory or SileroModel
        self._spawn = spawn
        self._which = which
        self._model: Any = None
        self._model_failed = False
        self._lock = threading.Lock()
        self._ctl = threading.Lock()                       # start() and stop() one at a time
        self._frames: deque = deque(maxlen=_HISTORY)      # (t, prob)
        self._last_frame_at: Optional[float] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._proc: Any = None
        self._warned: set[str] = set()
        self.frames_total = 0
        self.speech_frames_total = 0

    # -- control -----------------------------------------------------------------------
    def set_active(self, active: bool) -> None:
        if active:
            self.start()
        else:
            self.stop()

    def start(self) -> bool:
        """Start the capture thread (no-op when running). False when it cannot run here."""

        with self._ctl:
            return self._start()

    def _start(self) -> bool:
        thread = self._thread
        if thread is not None and thread.is_alive():
            if not self._stop.is_set():
                return True                  # already capturing
            # The last session's capture is still closing (stop() asked it to): wait for it,
            # so two captures never share the model's state.
            thread.join(timeout=_CLOSE_WAIT_S)
            if thread.is_alive():
                self._kill(self._proc)
                thread.join(timeout=_CLOSE_WAIT_S)
            if thread.is_alive():
                log.warning("[BARGE] speech gate: the last capture has not closed; no speech "
                            "gate this session (barge-in will not act)")
                return False
        # No microphone capture here (no PipeWire): say so before loading onnxruntime and the
        # model for nothing.
        if self._spawn is None and not self._which("pw-record"):
            self._warn_once("nopw", "speech gate unavailable: pw-record not installed")
            return False
        if self._model_failed or (self._model is None and not self._load_model()):
            return False
        self._stop = threading.Event()
        with self._lock:
            self._frames.clear()
            self._last_frame_at = None
        self._thread = threading.Thread(target=self._run, args=(self._stop,), name="speech-gate",
                                        daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        with self._ctl:
            self._stop_now()

    def _stop_now(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None:
            try:
                proc.terminate()             # our own pw-record child only, never another's
            except Exception:  # noqa: BLE001
                pass
        with self._lock:
            self._frames.clear()
            self._last_frame_at = None

    def join(self, timeout_s: float = 2.0) -> None:
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout_s)

    # -- the verdict ---------------------------------------------------------------------
    @property
    def available(self) -> bool:
        with self._lock:
            return self._fresh(self._clock())

    def speech_count(self, t0: float, t1: float,
                     now: Optional[float] = None) -> Optional[tuple[int, float]]:
        """(speech frames whose audio arrived from t0 to t1, the last frame's time), or None
        when the detector is not running (no frame for ``_STALE_S``)."""

        now = self._clock() if now is None else now
        with self._lock:
            if not self._fresh(now):
                return None
            hits = sum(1 for t, p in self._frames if t0 <= t <= t1 and p >= self.threshold)
            return hits, float(self._last_frame_at)

    def speech(self, now: Optional[float] = None) -> Optional[bool]:
        now = self._clock() if now is None else now
        got = self.speech_count(now - self.window_s, now, now)
        if got is None:
            return None
        return got[0] >= self.min_frames

    def speech_lead(self, t: float, *, before_s: float = 0.05, after_s: float = 0.4,
                    max_back_s: float = 1.5, max_gap_s: float = 0.25,
                    floor: Optional[float] = None,
                    now: Optional[float] = None) -> Optional[float]:
        """How long before the frames that confirmed a read at ``t`` this speech began.

        The anchor is the first speech frame (``threshold`` or more) whose audio arrived from
        ``t - before_s`` to ``t + after_s`` -- the window barge-in's verdict reads for that
        read. From it the run is followed back through frames at ``floor`` or more (half the
        threshold by default: the model's probability climbs over the first syllable, and a
        voice the robot's own was masking reaches it only in part), across gaps of up to
        ``max_gap_s``, never further than ``max_back_s`` before ``t``. Returns the seconds
        between the run's first frame and the anchor (0.0 when nothing came before it), or
        None when no frame in the window was speech or the detector is not running.

        Barge-in's onset estimate (yield style): the chip's first near read of a person comes
        about 0.03 s after they start when the robot is silent, but late when its voice masks
        their first syllables; the detector's frames lag the chip by a steady ~0.2 s, so the
        lead measured on its own clock moves that first read back by the same amount.
        """

        now = self._clock() if now is None else now
        floor = self.threshold / 2.0 if floor is None else floor
        with self._lock:
            if not self._fresh(now):
                return None
            frames = list(self._frames)
        anchor = next((i for i, (u, p) in enumerate(frames)
                       if t - before_s <= u <= t + after_s and p >= self.threshold), None)
        if anchor is None:
            return None
        first = anchor
        for j in range(anchor - 1, -1, -1):
            u, p = frames[j]
            if u < t - max_back_s:
                break
            if p >= floor:
                first = j
            elif frames[first][0] - u > max_gap_s:
                break
        return round(max(0.0, frames[anchor][0] - frames[first][0]), 3)

    def _fresh(self, now: float) -> bool:
        return self._last_frame_at is not None and now - self._last_frame_at <= _STALE_S

    def status(self) -> dict:
        with self._lock:
            last = self._frames[-1][1] if self._frames else None
            fresh = self._fresh(self._clock())
        return {"available": fresh, "running": self._thread is not None and self._thread.is_alive(),
                "frames": self.frames_total, "speech_frames": self.speech_frames_total,
                "last_prob": None if last is None else round(last, 3),
                "threshold": self.threshold, "window_s": self.window_s,
                "min_frames": self.min_frames, "model_failed": self._model_failed}

    # -- feeding (the capture thread; tests call it directly) ----------------------------
    def feed_frame(self, frame: bytes, t: Optional[float] = None) -> float:
        prob = self._model.prob(frame)
        t = self._clock() if t is None else t
        with self._lock:
            self._frames.append((t, prob))
            if self._last_frame_at is None or t > self._last_frame_at:
                self._last_frame_at = t
        self.frames_total += 1
        if prob >= self.threshold:
            self.speech_frames_total += 1
        return prob

    # -- internals -----------------------------------------------------------------------
    def _load_model(self) -> bool:
        if self._model_failed:
            return False
        path = self.model_path
        if self._model_factory is SileroModel and not os.path.exists(path):
            # Not installed by install.sh (a quick or offline deploy): the copy in the EMORI
            # tree, unless another model was asked for (EMORI_BARGE_VAD_MODEL).
            if path == DEFAULT_MODEL and os.path.exists(bundled_model()):
                path = bundled_model()
            else:
                self._model_failed = True
                self._warn_once("nomodel", f"speech gate unavailable: no model at {self.model_path}")
                return False
        try:
            self._model = self._model_factory(path)
        except Exception as e:  # noqa: BLE001 - no onnxruntime, a bad file: no gate
            self._model_failed = True
            self._warn_once("load", f"speech gate unavailable: {type(e).__name__}: {e}")
            return False
        self.model_path = path
        log.warning("[BARGE] speech gate: Silero VAD %s loaded from %s (threshold %.2f)",
                    _short_sha(path), path, self.threshold)
        return True

    def _run(self, stop: threading.Event) -> None:
        retries = 0
        cmd = capture_command(self.source, which=self._which)
        while not stop.is_set():
            try:
                proc = (self._spawn(cmd) if self._spawn is not None else subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0))
            except Exception as e:  # noqa: BLE001
                self._warn_once("spawn", f"speech gate unavailable: {type(e).__name__}")
                return
            self._proc = proc
            fed_any = False
            broken = False
            pending = bytearray()
            try:
                self._model.reset()
            except Exception:  # noqa: BLE001
                pass
            try:
                out = proc.stdout
                while not stop.is_set() and not broken:
                    try:
                        chunk = out.read(_READ_BYTES) if out is not None else b""
                    except Exception:  # noqa: BLE001 - a read error is a restart, never a crash
                        log.debug("speech gate capture read failed", exc_info=True)
                        break
                    if not chunk:
                        break
                    arrived = self._clock()
                    pending += chunk
                    whole = len(pending) // _FRAME_BYTES
                    tail = len(pending) - whole * _FRAME_BYTES
                    for i in range(whole):
                        if stop.is_set():
                            break
                        # Each frame carries the time its audio arrived: a backlog read in one go
                        # (the thread fell behind) is spread back over the time it covers, so
                        # old speech never looks current.
                        t = arrived - (tail + (whole - 1 - i) * _FRAME_BYTES) / (2 * _RATE)
                        try:
                            self.feed_frame(bytes(pending[i * _FRAME_BYTES:(i + 1) * _FRAME_BYTES]), t)
                        except Exception as e:  # noqa: BLE001 - a model that fails stays failed
                            broken = True
                            self._model_failed = True
                            self._warn_once("model", "speech gate unavailable: the model failed: "
                                            f"{type(e).__name__}: {e}")
                            break
                        fed_any = True
                    del pending[:whole * _FRAME_BYTES]
            finally:
                self._close(proc)
                if self._proc is proc:
                    self._proc = None
            if stop.is_set() or broken:
                return
            retries = 0 if fed_any else retries + 1
            if retries > _MAX_RETRIES:
                self._warn_once("dies", "speech gate: the microphone capture keeps dying; giving up")
                return
            if stop.wait(_RETRY_BACKOFF_S):
                return

    @staticmethod
    def _close(proc: Any) -> None:
        """End our own pw-record child and reap it: terminate, then kill if it lingers."""

        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        wait = getattr(proc, "wait", None)
        if wait is None:
            return
        try:
            wait(timeout=_CLOSE_WAIT_S)
        except Exception:  # noqa: BLE001 - still running: kill it
            MicSpeech._kill(proc)

    @staticmethod
    def _kill(proc: Any) -> None:
        if proc is None:
            return
        try:
            proc.kill()
            wait = getattr(proc, "wait", None)
            if wait is not None:
                wait(timeout=_CLOSE_WAIT_S)
        except Exception:  # noqa: BLE001
            pass

    def _warn_once(self, key: str, message: str) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        log.warning("[BARGE] %s (barge-in will not act)", message)


def _short_sha(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()[:12]
    except OSError:
        return "?"
