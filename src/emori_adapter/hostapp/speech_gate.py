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

So barge-in counts a chip read only when this detector heard speech just before it
(``speech``). The model is Silero VAD v6 (MIT licence, ``silero_vad.onnx``, 2.2 MB), run
with onnxruntime on one thread: 1.9 ms per 32 ms frame on a CM4, about 6 % of one core,
and only while a session is live.

Everything here fails safe: no model, no onnxruntime, no pw-record, a capture that dies ->
``speech`` answers None, barge-in does not act, and the robot talks as it always has.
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
from typing import Any, Callable, Optional

log = logging.getLogger("emori.hostapp.speech_gate")

DEFAULT_MODEL = "/opt/emori/models/silero_vad.onnx"
_RATE = 16000
_FRAME = 512                       # samples per Silero frame at 16 kHz (32 ms)
_FRAME_BYTES = _FRAME * 2          # s16 mono
_CONTEXT = 64                      # samples of the previous frame Silero v5/v6 expects first
_HISTORY = 96                      # frames kept (about 3 s)
_STALE_S = 0.5                     # no frame for this long -> the detector is unavailable
_RETRY_BACKOFF_S = 1.0
_MAX_RETRIES = 5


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
    ``set_active(False)`` ends it. ``speech(now)``: True when at least ``min_frames`` frames
    in the last ``window_s`` were speech (probability >= ``threshold``), False when the
    detector is running and heard none, None when it is not running. ``now`` is on
    ``clock`` (time.monotonic by default, the watcher's clock).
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
        self._frames: deque = deque(maxlen=_HISTORY)      # (t, prob)
        self._last_frame_at: Optional[float] = None
        self._want = False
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

        self._want = True
        if self._thread is not None and self._thread.is_alive():
            return True
        if self._model is None and not self._load_model():
            return False
        if self._spawn is None and not self._which("pw-record"):
            self._warn_once("nopw", "speech gate unavailable: pw-record not installed")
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
        self._want = False
        self._stop.set()
        proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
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

    def speech(self, now: Optional[float] = None) -> Optional[bool]:
        now = self._clock() if now is None else now
        with self._lock:
            if not self._fresh(now):
                return None
            since = now - self.window_s
            hits = sum(1 for t, p in self._frames if t >= since and p >= self.threshold)
        return hits >= self.min_frames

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
                "min_frames": self.min_frames}

    # -- feeding (the capture thread; tests call it directly) ----------------------------
    def feed_frame(self, frame: bytes, t: Optional[float] = None) -> float:
        prob = self._model.prob(frame)
        t = self._clock() if t is None else t
        with self._lock:
            self._frames.append((t, prob))
            self._last_frame_at = t
        self.frames_total += 1
        if prob >= self.threshold:
            self.speech_frames_total += 1
        return prob

    # -- internals -----------------------------------------------------------------------
    def _load_model(self) -> bool:
        if self._model_failed:
            return False
        if not os.path.exists(self.model_path) and self._model_factory is SileroModel:
            self._model_failed = True
            self._warn_once("nomodel", f"speech gate unavailable: no model at {self.model_path}")
            return False
        try:
            self._model = self._model_factory(self.model_path)
        except Exception as e:  # noqa: BLE001 - no onnxruntime, a bad file: no gate
            self._model_failed = True
            self._warn_once("load", f"speech gate unavailable: {type(e).__name__}: {e}")
            return False
        log.warning("[BARGE] speech gate: Silero VAD %s loaded (threshold %.2f, %d frames in %.2f s)",
                    _short_sha(self.model_path), self.threshold, self.min_frames, self.window_s)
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
            got_any = False
            pending = bytearray()
            try:
                self._model.reset()
            except Exception:  # noqa: BLE001
                pass
            try:
                out = proc.stdout
                while not stop.is_set():
                    chunk = out.read(_FRAME_BYTES) if out is not None else b""
                    if not chunk:
                        break
                    got_any = True
                    pending += chunk
                    while len(pending) >= _FRAME_BYTES and not stop.is_set():
                        self.feed_frame(bytes(pending[:_FRAME_BYTES]))
                        del pending[:_FRAME_BYTES]
            except Exception:  # noqa: BLE001 - a read or model error is a restart, never a crash
                log.debug("speech gate capture failed", exc_info=True)
            finally:
                try:
                    proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
                self._proc = None
            if stop.is_set():
                return
            retries = 0 if got_any else retries + 1
            if retries > _MAX_RETRIES:
                self._warn_once("dies", "speech gate: the microphone capture keeps dying; giving up")
                return
            if stop.wait(_RETRY_BACKOFF_S):
                return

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
