"""The speech gate (hostapp/speech_gate.py): Silero's verdicts over a sliding window, the
capture it reads, and failing safe. The model and the capture are doubles here."""

from __future__ import annotations

import io
import time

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
    g = MicSpeech(str(tmp_path / "missing.onnx"))
    assert g.start() is False
    assert g.speech() is None
    assert any("no model" in r.getMessage() for r in caplog.records)
    assert g.start() is False            # and it does not try (or warn) again
    assert sum("no model" in r.getMessage() for r in caplog.records) == 1


def test_a_model_that_will_not_load_fails_safe(caplog):
    def broken(_p):
        raise RuntimeError("bad file")

    g = MicSpeech("x.onnx", model_factory=broken)
    assert g.start() is False and g.speech() is None
    assert any("bad file" in r.getMessage() for r in caplog.records)


def test_no_pw_record_fails_safe():
    g = MicSpeech("x.onnx", model_factory=_Model, which=lambda _n: None)
    assert g.start() is False and g.speech() is None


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
                       "threshold", "window_s", "min_frames"}


def test_the_module_never_imports_onnxruntime_at_import_time():
    # The hub imports barge_in on every robot; onnxruntime loads only in SileroModel, when a
    # live session starts the gate.
    assert "onnxruntime" not in speech_gate.__dict__
