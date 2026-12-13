"""EMORI_START_ATTENTIVE_IDLE: while a session loads, the idle tick breathes at the person.

Between the covering line and Pokamind's first word there are 7-10 s in which the only
motion was the idle tick's 18-degree ``look_around`` -- a robot that seems to have lost
interest in the person it is about to talk to. With the flag on, a session that is open
but has had no AI sentence yet gets the held, on-axis attentive breath instead; once the
AI speaks (and with the flag off) the idle tick is exactly what it was.
"""

from __future__ import annotations

import os
import time
from collections import Counter
from types import SimpleNamespace

import pytest

from emori_adapter.hostapp.driver import IdleTicker
from emori_adapter.hostapp.watchdog import ConversationWatchdog


@pytest.fixture(autouse=True)
def _poses_at_the_neutral_height(monkeypatch):
    # EMORI_FACE_HEIGHT_IDLE is on by default (robot 1's setting) and lifts every idle
    # pose by the same offset; tests/test_idle_listening.py covers that lift.
    monkeypatch.setenv("EMORI_FACE_HEIGHT_IDLE", "0")


class _FakeDriver:
    def __init__(self, *, active: bool = True, utterances: int = 0) -> None:
        self.counters: Counter = Counter()
        self.player = SimpleNamespace(busy=False)
        self.tracker = SimpleNamespace(active=active, utterances=utterances)
        self.motions: list[tuple[list, bool]] = []
        self.last_activity = 0.0
        self.watchdog = ConversationWatchdog()

    def submit_legacy_motion(self, intents, *, drop_if_busy=False) -> bool:
        self.motions.append((list(intents), drop_if_busy))
        return True


def _reasons(driver) -> list[str]:
    return [batch[0].reason for batch, _ in driver.motions]


def test_a_loading_session_gets_the_attentive_breath_not_the_scan():
    driver = _FakeDriver(active=True, utterances=0)
    idle = IdleTicker(driver, idle_after_s=0.0, attentive_while_starting=True)
    idle._tick()  # noqa: SLF001
    idle._tick()  # noqa: SLF001
    assert _reasons(driver) == ["idle: session starting"] * 2
    for batch, drop_if_busy in driver.motions:
        intent = batch[0]
        assert drop_if_busy is True
        assert intent.head.yaw == 0.0 and abs(intent.head.pitch) <= 3.0   # on the person
    # Two breaths alternate, so the head is never frozen.
    assert driver.motions[0][0][0].head.pitch != driver.motions[1][0][0].head.pitch


def test_the_scan_is_back_once_the_ai_has_spoken():
    driver = _FakeDriver(active=True, utterances=0)
    idle = IdleTicker(driver, idle_after_s=0.0, attentive_while_starting=True)
    idle._tick()  # noqa: SLF001
    driver.tracker.utterances = 1
    idle._tick()  # noqa: SLF001
    assert _reasons(driver) == ["idle: session starting", "idle: stay alive"]


def test_between_sessions_the_scan_is_unchanged():
    driver = _FakeDriver(active=False)
    idle = IdleTicker(driver, idle_after_s=0.0, attentive_while_starting=True)
    idle._tick()  # noqa: SLF001
    assert _reasons(driver) == ["idle: stay alive"]


def test_off_by_default_a_loading_session_still_scans():
    driver = _FakeDriver(active=True, utterances=0)
    idle = IdleTicker(driver, idle_after_s=0.0)
    idle._tick()  # noqa: SLF001
    assert _reasons(driver) == ["idle: stay alive"]


def test_the_learner_turn_rules_still_come_first():
    """Listening stays listening (and still stays still), loading or not."""

    driver = _FakeDriver(active=True, utterances=0)
    idle = IdleTicker(driver, idle_after_s=0.0, attentive_while_starting=True)
    driver.watchdog.on_armed(now=time.monotonic())
    idle._tick()  # noqa: SLF001
    assert _reasons(driver) == ["idle: listening"]

    still = _FakeDriver(active=True, utterances=0)
    held = IdleTicker(still, idle_after_s=0.0, attentive_while_starting=True,
                      still_while_listening=True)
    still.watchdog.on_armed(now=time.monotonic())
    held._tick()  # noqa: SLF001
    assert still.motions == [] and still.counters["idle_held_listening"] == 1


def test_a_reserved_head_and_recent_activity_still_hold_the_tick():
    driver = _FakeDriver(active=True, utterances=0)
    reserved = IdleTicker(driver, idle_after_s=0.0, attentive_while_starting=True,
                          head_reserved=lambda: True)
    reserved._tick()  # noqa: SLF001
    driver.last_activity = time.monotonic()
    IdleTicker(driver, idle_after_s=60.0, attentive_while_starting=True)._tick()  # noqa: SLF001
    assert driver.motions == []


def test_a_count_that_cannot_be_read_is_not_called_loading():
    driver = _FakeDriver(active=True)
    driver.tracker = SimpleNamespace(active=True, utterances="many")
    idle = IdleTicker(driver, idle_after_s=0.0, attentive_while_starting=True)
    idle._tick()  # noqa: SLF001
    assert _reasons(driver) == ["idle: stay alive"]


def test_the_hostapp_wires_the_flag_into_its_idle_ticker(monkeypatch):
    from emori_adapter.hostapp import server
    from emori_adapter.robot.client import DryRunRobotClient

    monkeypatch.setattr(server, "DEMO", True)

    def build(flag):
        if flag is None:
            monkeypatch.delenv("EMORI_START_ATTENTIVE_IDLE", raising=False)
        else:
            monkeypatch.setenv("EMORI_START_ATTENTIVE_IDLE", flag)
        captured = {}
        real = server.IdleTicker

        class _Capture(real):
            def __init__(self, *args, **kwargs):
                captured.update(kwargs)
                super().__init__(*args, **kwargs)

            def start(self):
                pass

        monkeypatch.setattr(server, "IdleTicker", _Capture)
        server._build_app(overrides={  # noqa: SLF001
            "robot_client": DryRunRobotClient(), "fiware_factory": None,
            "watchdog": False, "gesture": False, "tts": None, "stt": None})
        monkeypatch.setattr(server, "IdleTicker", real)
        return captured

    # On by default since 2026-12-13 (robot 1's setting); 0 turns it off.
    assert build(None)["attentive_while_starting"] is True
    assert build("0")["attentive_while_starting"] is False
    assert build("1")["attentive_while_starting"] is True
    assert os.environ.get("EMORI_START_ATTENTIVE_IDLE") == "1"
