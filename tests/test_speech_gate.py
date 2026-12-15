"""The speech gate (hostapp/speech_gate.py): Silero's verdicts over a sliding window, the
capture it reads, and failing safe. The model and the capture are doubles here."""

from __future__ import annotations

import io
import logging
import threading
import time
from pathlib import Path

import pytest

from emori_adapter.hostapp import speech_gate
from emori_adapter.hostapp.speech_gate import MicSpeech, capture_command

FRAME = b"\x00\x00" * 512


class _Model:
    """Answers the probabilities queued in ``probs`` (then 0.0), one per frame."""

    def __init__(self, path="", probs=None):
        self.path = path
        self.probs = list(probs or [])
        self.resets = 0

    def reset(self):
        self.resets += 1

    def prob(self, frame):
        assert len(frame) == 1024
        return self.probs.pop(0) if self.probs else 0.0


class _Clock:
    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t


def _gate(probs=(), clock=None, **kw):
    model = _Model(probs=probs)
    g = MicSpeech("model.onnx", clock=clock or _Clock(), model_factory=lambda _p: model, **kw)
    assert g._load_model()
    return g, model


def test_two_speech_frames_in_the_window_are_speech():
    clock = _Clock()
    g, _ = _gate([0.9, 0.2, 0.8], clock=clock)
    for i in range(3):
        g.feed_frame(FRAME, t=100.0 + 0.032 * i)
    clock.t = 100.1
    assert g.speech() is True


def test_one_speech_frame_is_not_enough():
    # A knock or a footstep can lift a single 32 ms frame over the threshold.
    clock = _Clock()
    g, _ = _gate([0.1, 0.7, 0.1], clock=clock)
    for i in range(3):
        g.feed_frame(FRAME, t=100.0 + 0.032 * i)
    clock.t = 100.1
    assert g.speech() is False


def test_old_speech_falls_out_of_the_window():
    clock = _Clock()
    g, _ = _gate([0.9, 0.9] + [0.0] * 12, clock=clock)
    for i in range(14):
        g.feed_frame(FRAME, t=100.0 + 0.032 * i)
    clock.t = 100.0 + 0.032 * 13
    assert g.speech() is False          # the two speech frames are 0.4 s old (window 0.3 s)


def test_no_frames_lately_is_unavailable_not_silence():
    clock = _Clock()
    g, _ = _gate([0.9, 0.9], clock=clock)
    assert g.speech() is None and not g.available
    g.feed_frame(FRAME, t=100.0)
    g.feed_frame(FRAME, t=100.03)
    clock.t = 100.05
    assert g.speech() is True and g.available
    clock.t = 100.7                      # the capture went quiet: no verdict at all
    assert g.speech() is None and not g.available


def test_threshold_and_frames_are_configurable():
    clock = _Clock()
    g, _ = _gate([0.6, 0.6, 0.6], clock=clock, threshold=0.7, min_frames=1)
    for i in range(3):
        g.feed_frame(FRAME, t=100.0 + 0.032 * i)
    clock.t = 100.1
    assert g.speech() is False
    g2, _ = _gate([0.8], clock=clock, threshold=0.7, min_frames=1)
    g2.feed_frame(FRAME, t=100.08)
    assert g2.speech() is True


def test_no_model_file_fails_safe(caplog, tmp_path):
    g = MicSpeech(str(tmp_path / "missing.onnx"), which=lambda n: "/usr/bin/" + n)
    assert g.start() is False
    assert g.speech() is None
    assert any("no model" in r.getMessage() for r in caplog.records)
    assert g.start() is False            # and it does not try (or warn) again
    assert sum("no model" in r.getMessage() for r in caplog.records) == 1


def test_a_model_that_will_not_load_fails_safe(caplog):
    def broken(_p):
        raise RuntimeError("bad file")

    g = MicSpeech("x.onnx", model_factory=broken, which=lambda n: "/usr/bin/" + n)
    assert g.start() is False and g.speech() is None
    assert any("bad file" in r.getMessage() for r in caplog.records)


def test_no_pw_record_fails_safe_without_loading_the_model():
    loaded = []
    g = MicSpeech("x.onnx", model_factory=lambda p: loaded.append(p) or _Model(),
                  which=lambda _n: None)
    assert g.start() is False and g.speech() is None
    assert loaded == []                          # onnxruntime never loaded for nothing


class _Proc:
    def __init__(self, data: bytes):
        self.stdout = io.BytesIO(data)
        self.terminated = False

    def terminate(self):
        self.terminated = True


def test_the_capture_thread_feeds_whole_frames_from_ragged_reads():
    spawned = []
    model = _Model(probs=[0.9] * 10)
    data = FRAME * 3 + b"\x00" * 100          # three frames and a ragged tail

    def spawn(cmd):
        spawned.append(cmd)
        return _Proc(data)

    g = MicSpeech("x.onnx", model_factory=lambda _p: model, spawn=spawn,
                  which=lambda n: "/usr/bin/" + n)
    assert g.start() is True
    deadline = time.monotonic() + 2.0
    while g.frames_total < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    g.stop()
    g.join()
    assert g.frames_total == 3 and g.speech_frames_total == 3
    assert spawned[0][:3] == ["stdbuf", "-o0", "pw-record"]
    assert model.resets >= 1                  # a fresh state for each capture


def test_stop_clears_the_verdicts():
    clock = _Clock()
    g, _ = _gate([0.9, 0.9], clock=clock)
    g.feed_frame(FRAME, t=100.0)
    g.feed_frame(FRAME, t=100.03)
    clock.t = 100.05
    assert g.speech() is True
    g.stop()
    assert g.speech() is None


def test_capture_command_is_mono_16k_raw_and_unbuffered():
    cmd = capture_command(which=lambda n: "/usr/bin/" + n)
    assert cmd[:2] == ["stdbuf", "-o0"]
    assert cmd[cmd.index("--rate") + 1] == "16000" and cmd[cmd.index("--channels") + 1] == "1"
    assert "--raw" in cmd and cmd[-1] == "-"
    assert "--target" not in cmd
    assert capture_command("mic", which=lambda _n: None)[-3:] == ["--target", "mic", "-"]


def test_status_is_numbers_only():
    clock = _Clock()
    g, _ = _gate([0.9], clock=clock)
    g.feed_frame(FRAME, t=100.0)
    st = g.status()
    assert st["available"] is True and st["frames"] == 1 and st["last_prob"] == 0.9
    assert set(st) == {"available", "running", "frames", "speech_frames", "last_prob",
                       "threshold", "window_s", "min_frames", "model_failed"}


def test_the_module_never_imports_onnxruntime_at_import_time():
    # The hub imports barge_in on every robot; onnxruntime loads only in SileroModel, when a
    # live session starts the gate.
    assert "onnxruntime" not in speech_gate.__dict__


# --- 2026-12-14 evening: each read is judged by the frames that line up with it -------------

def test_speech_count_counts_the_frames_between_two_times_and_says_how_far_it_has_heard():
    clock = _Clock()
    g, _ = _gate([0.1, 0.9, 0.9, 0.1, 0.9], clock=clock)
    for i in range(5):
        g.feed_frame(FRAME, t=100.0 + 0.032 * i)
    clock.t = 100.2
    hits, heard_to = g.speech_count(100.03, 100.07)
    assert hits == 2 and abs(heard_to - 100.128) < 1e-9
    assert g.speech_count(100.09, 100.2)[0] == 1
    clock.t = 101.0                             # nothing for 0.87 s: not running
    assert g.speech_count(100.0, 101.0) is None


class _ChunkProc:
    """A capture whose pipe hands over ``chunks`` (bytes), one per read, then ends."""

    def __init__(self, chunks, clock=None, step=0.0):
        self.chunks = list(chunks)
        self.clock, self.step = clock, step
        self.terminated = self.killed = False
        self.stdout = self

    def read(self, _n):
        if self.clock is not None:
            self.clock.t += self.step
        return self.chunks.pop(0) if self.chunks else b""

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True


def test_a_backlog_read_in_one_go_keeps_each_frame_at_its_own_time():
    # The thread fell behind and the pipe held 8 frames (0.256 s): stamped back from the time
    # they arrived, 32 ms apart -- old speech never looks current.
    clock = _Clock(50.0)
    model = _Model(probs=[0.9] * 8)
    proc = _ChunkProc([FRAME * 8 + b"\x00" * 64], clock=clock, step=1.0)
    g = MicSpeech("x.onnx", clock=clock, model_factory=lambda _p: model,
                  spawn=lambda _c: proc, which=lambda n: "/usr/bin/" + n)
    g._load_model()
    stop = threading.Event()
    stop_after = threading.Timer(0.5, stop.set)
    stop_after.start()
    g._stop = stop
    g._run(stop)
    stop_after.cancel()
    stamps = [t for t, _p in g._frames]
    assert len(stamps) == 8
    # read at 51.0; the last whole frame ended 64 bytes (2 ms) before the end of the read
    assert abs(stamps[-1] - (51.0 - 0.002)) < 1e-9
    assert all(abs((b - a) - 0.032) < 1e-9 for a, b in zip(stamps, stamps[1:]))


def test_a_model_that_fails_on_a_frame_stops_the_capture_for_good(caplog):
    class _Broken(_Model):
        def prob(self, frame):
            raise RuntimeError("bad input name")

    spawned = []

    def spawn(cmd):
        spawned.append(cmd)
        return _ChunkProc([FRAME * 4] * 50)

    g = MicSpeech("x.onnx", model_factory=lambda _p: _Broken(), spawn=spawn,
                  which=lambda n: "/usr/bin/" + n)
    with caplog.at_level(logging.WARNING, logger="emori.hostapp.speech_gate"):
        assert g.start() is True
        g.join(2.0)
    assert len(spawned) == 1                     # no respawn loop
    assert g.status()["model_failed"] is True and g.speech() is None
    assert sum("the model failed" in r.getMessage() for r in caplog.records) == 1
    assert g.start() is False                     # and the next session does not try again


def test_start_waits_for_the_last_capture_to_close_before_a_new_one():
    release = threading.Event()

    class _SlowProc(_ChunkProc):
        def read(self, _n):
            release.wait(2.0)                     # pw-record slow to close its pipe
            return b""

    procs = []

    def spawn(_cmd):
        procs.append(_SlowProc([]))
        return procs[-1]

    g = MicSpeech("x.onnx", model_factory=lambda _p: _Model(), spawn=spawn,
                  which=lambda n: "/usr/bin/" + n)
    assert g.start() is True
    time.sleep(0.05)
    g.stop()
    threading.Timer(0.2, release.set).start()     # it closes 0.2 s later
    assert g.start() is True                      # waited for it, then a fresh capture
    time.sleep(0.05)
    assert len(procs) == 2 and g.status()["running"] is True
    g.stop()
    release.set()
    g.join()


def test_without_the_installed_model_the_one_in_the_emori_tree_is_used(monkeypatch, tmp_path):
    loaded = []

    class _Fake(_Model):
        def __init__(self, path):
            super().__init__(path)
            loaded.append(path)

    bundled = tmp_path / "silero_vad.onnx"
    bundled.write_bytes(b"x")
    monkeypatch.setattr(speech_gate, "SileroModel", _Fake)
    monkeypatch.setattr(speech_gate, "DEFAULT_MODEL", str(tmp_path / "missing" / "silero_vad.onnx"))
    monkeypatch.setattr(speech_gate, "bundled_model", lambda: str(bundled))
    g = MicSpeech(speech_gate.DEFAULT_MODEL)
    assert g._load_model() is True and loaded == [str(bundled)]
    # a model asked for by name (EMORI_BARGE_VAD_MODEL) is never swapped for another
    g2 = MicSpeech(str(tmp_path / "mine.onnx"))
    assert g2._load_model() is False and loaded == [str(bundled)]


def test_the_bundled_model_path_is_the_emori_trees():
    path = Path(speech_gate.bundled_model())
    assert path.parts[-4:] == ("deploy", "robot", "models", "silero_vad.onnx")
    assert path.exists()


def test_the_shipped_model_runs_and_calls_silence_not_speech():
    pytest.importorskip("numpy")
    pytest.importorskip("onnxruntime")
    model = speech_gate.SileroModel(speech_gate.bundled_model())
    probs = [model.prob(FRAME) for _ in range(20)]
    assert max(probs) < 0.5
    assert model._state.shape == (2, 1, 128)


# --- yield_v1 (2026-12-15): where did the speech begin? -------------------------------------

def _frames_gate(probs, start=100.0, clock=None):
    """A gate holding one frame per prob, 32 ms apart from ``start``; the clock just after."""

    clock = clock or _Clock()
    g, _ = _gate(list(probs), clock=clock)
    for i in range(len(probs)):
        g.feed_frame(FRAME, t=start + 0.032 * i)
    clock.t = start + 0.032 * len(probs)
    return g


def test_speech_lead_follows_the_rising_frames_back_from_the_reads_own():
    # A read at 100.2: its verdict window holds the first frame over the threshold (100.224);
    # the probability climbed for three frames before it (>= half the threshold).
    probs = [0.0] * 4 + [0.3, 0.35, 0.45] + [0.9, 0.9, 0.9]
    g = _frames_gate(probs)
    assert g.speech_lead(100.2) == pytest.approx(3 * 0.032)


def test_speech_lead_crosses_short_gaps_but_not_long_ones():
    # 0.7 s before the anchor: speech the robot's voice was masking (frames at 0.3), one
    # 0.1 s hole in it -- followed back to its start; a 0.3 s hole would end the walk.
    probs = [0.0] * 3 + [0.3, 0.3, 0.3, 0.0, 0.0, 0.0, 0.3, 0.3] + [0.9, 0.9]
    g = _frames_gate(probs)
    anchor_t = 100.0 + 0.032 * 11
    assert g.speech_lead(anchor_t - 0.01) == pytest.approx(8 * 0.032)
    long_gap = [0.0] * 3 + [0.3, 0.3] + [0.0] * 9 + [0.3] + [0.9, 0.9]
    g2 = _frames_gate(long_gap)
    assert g2.speech_lead(100.0 + 0.032 * 15 - 0.01) == pytest.approx(0.032)


def test_speech_lead_is_bounded_and_fails_safe():
    g = _frames_gate([0.3] * 60 + [0.9, 0.9])          # 1.9 s of climbing frames
    t = 100.0 + 0.032 * 60 - 0.01
    assert g.speech_lead(t) <= 1.5 + 0.05             # never further back than max_back_s
    assert g.speech_lead(t, max_back_s=0.5) == pytest.approx(0.5, abs=0.04)
    quiet = _frames_gate([0.0, 0.1, 0.2, 0.3])
    assert quiet.speech_lead(100.05) is None          # nothing in the window was speech
    late = _frames_gate([0.9, 0.9])
    assert late.speech_lead(100.0) == 0.0             # the read's own frame: nothing before it
    late._clock.t += 2.0                              # the capture stopped: no answer
    assert late.speech_lead(100.0) is None
