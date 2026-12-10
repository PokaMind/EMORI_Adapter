"""The push back still leaves an add-on's mode, through the hostapp as it is wired.

An add-on such as the concierge runs its modes (translation, a policy reading) outside a
training session, and a push of the head back is how a person leaves one: the hostapp
wires ``GestureTicker.on_back`` to the add-on's ``on_head_back``, which answers True only
if it ended something. That path must keep working with the default detector and with the
strict one behind ``EMORI_GESTURE_BACK_V2=1``. The add-on itself is not in this
repository, so a stand-in with the same contract plays its part.
"""

from __future__ import annotations

import time

import pytest

from emori_adapter.hostapp import server
from emori_adapter.hostapp.extensions import HostExtension
from emori_adapter.robot.client import DryRunRobotClient

DEEP = -0.17


class _LeaveMode(HostExtension):
    """A mode-running add-on: a push back leaves the mode, and says whether it did."""

    def __init__(self, mode=None) -> None:
        self.mode = mode
        self.asked = 0
        self.left: list[str] = []

    def on_head_back(self) -> bool:
        self.asked += 1
        mode = self.mode or ""
        if not mode.startswith(("translation", "policy")):
            return False
        self.left.append(mode)
        self.mode = None
        return True


def _app(monkeypatch, extension, *, v2: str):
    monkeypatch.setenv("EMORI_GESTURE_MODE", "push_turn")
    monkeypatch.setenv("EMORI_GESTURE_BACK_EXIT", "1")
    monkeypatch.setenv("EMORI_GESTURE_BACK_V2", v2)
    for name in ("EMORI_GESTURE_BEGIN", "EMORI_GESTURE_RESIDUAL", "EMORI_LANG_TOGGLE",
                 "EMORI_GESTURE_BACK_HOLD_TICKS", "EMORI_GESTURE_BACK_THRESHOLD_RAD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(server, "DEMO", True)
    app = server._build_app(overrides={
        "robot_client": DryRunRobotClient(),
        "fiware_factory": None,
        "idle": False,
        "watchdog": False,
        "gesture": True,
        "tts": None,
        "stt": None,
        "extension": extension,
    })
    driver = app.state.driver
    sent: list[str] = []
    submit = driver.submit_legacy_motion

    def _record(intents, **kw):
        sent.extend(i.reason for i in intents)
        return submit(intents, **kw)

    monkeypatch.setattr(driver, "submit_legacy_motion", _record)
    return app, sent


def _idle(driver, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while driver.player.busy and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not driver.player.busy


def _push(ticker, pitches) -> None:
    for pitch in pitches:
        ticker.process_pose(None, {
            "active": False, "head_moving": False,
            "residual": {"roll": 0.0, "pitch": pitch, "yaw": 0.0},
            "command": {"roll": 0.0, "pitch": 0.05, "yaw": 0.0},
        })


@pytest.fixture
def stop_player():
    drivers = []
    yield drivers.append
    for driver in drivers:
        driver.player.stop()
        driver.player.join()


@pytest.mark.parametrize("v2", ["0", "1"])
def test_a_push_back_leaves_the_running_mode(monkeypatch, stop_player, v2):
    extension = _LeaveMode(mode="translation")
    app, sent = _app(monkeypatch, extension, v2=v2)
    driver, ticker = app.state.driver, app.state.gesture_ticker
    stop_player(driver)
    assert ticker.on_back == extension.on_head_back
    assert driver.tracker.active is False
    _idle(driver)

    # A head at rest, then pushed and held: long enough for either detector.
    _push(ticker, [0.0] * 12 + [-0.13] + [DEEP] * 8)

    assert extension.left == ["translation"]
    assert driver.counters["gesture_exit"] == 1
    assert sent.count("head push heard") == len(sent) > 0
    assert driver.pop_cmd() is None                     # no session to end
    assert driver.tracker.active is False


@pytest.mark.parametrize("v2", ["0", "1"])
def test_a_push_back_with_no_mode_running_acknowledges_nothing(monkeypatch, stop_player, v2):
    extension = _LeaveMode(mode=None)
    app, sent = _app(monkeypatch, extension, v2=v2)
    driver, ticker = app.state.driver, app.state.gesture_ticker
    stop_player(driver)
    _idle(driver)

    _push(ticker, [0.0] * 12 + [-0.13] + [DEEP] * 8)

    assert extension.asked == 1
    assert extension.left == []
    assert driver.counters["gesture_exit"] == 0
    assert "head push heard" not in sent


def test_with_the_strict_detector_a_head_left_back_is_not_a_push(monkeypatch, stop_player):
    """The default detector reads a head resting behind its command as a push; v2 does not."""

    extension = _LeaveMode(mode="policy")
    app, _ = _app(monkeypatch, extension, v2="1")
    driver, ticker = app.state.driver, app.state.gesture_ticker
    stop_player(driver)
    _idle(driver)

    _push(ticker, [DEEP] * 40)

    assert extension.asked == 0
    assert extension.mode == "policy"
