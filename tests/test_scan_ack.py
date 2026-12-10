"""EMORI_SCAN_ACK: a claimed badge gets a chime and a small nod at once; a refused one never.

Off by default, and then neither route exists. On, ``/api/badge/claim`` arms one nod per
accepted claim and ``/api/gesture/ack`` spends it, so the nod follows a claim the server
itself accepted -- never a refused badge, never a request on its own, never twice.
"""

from __future__ import annotations

import io
import re
import sys
import wave
from pathlib import Path

import pytest

from emori_adapter.hostapp import pages
from emori_adapter.hostapp.extensions import HostExtension

ROOT = Path(__file__).resolve().parents[1]
CHIME = ROOT / "src" / "emori_adapter" / "hostapp" / "static" / "badge-ok.wav"


@pytest.fixture(autouse=True)
def _badges_on_the_sample_roster(sample_roster):
    """These tests scan ``EMORI:anna-001`` from the test-only sample roster."""


class _RecordingPlayer:
    busy = False

    def __init__(self) -> None:
        self.submitted: list[tuple[list, bool]] = []

    def submit(self, intents, *, drop_if_busy=False, guard=None) -> bool:
        if guard is not None and not guard():
            return False
        self.submitted.append((list(intents), drop_if_busy))
        return True

    def stop(self) -> None:
        pass

    def join(self, *, timeout_s: float) -> bool:
        del timeout_s
        return True


def _client(monkeypatch, player, *, on: bool):
    from starlette.testclient import TestClient

    from emori_adapter.hostapp import server
    from emori_adapter.robot.client import DryRunRobotClient

    monkeypatch.setattr(server, "DEMO", True)
    monkeypatch.delenv("EMORI_SCAN_GREETING", raising=False)
    if on:
        monkeypatch.setenv("EMORI_SCAN_ACK", "1")
    else:
        monkeypatch.delenv("EMORI_SCAN_ACK", raising=False)
    app = server._build_app(  # noqa: SLF001 - the app factory used by every route test
        overrides={
            "robot_client": DryRunRobotClient(),
            "player": player,
            "fiware_factory": None,
            "idle": False,
            "watchdog": False,
            "gesture": False,
            "extension": HostExtension(),
            "tts": None,
            "stt": None,
        }
    )
    return TestClient(app)


def _claim(client, payload: str) -> int:
    return client.post("/api/badge/claim", json={"payload": payload}).status_code


def _nods(player) -> list[tuple[list[str], bool]]:
    return [([intent.reason for intent in batch], drop) for batch, drop in player.submitted]


# --------------------------------------------------------------------------- the routes


def test_a_claimed_badge_gets_one_small_nod_that_never_queues(monkeypatch):
    player = _RecordingPlayer()
    with _client(monkeypatch, player, on=True) as client:
        assert _claim(client, "EMORI:anna-001") == 202
        first = client.post("/api/gesture/ack")
        again = client.post("/api/gesture/ack")
    assert first.status_code == 200 and first.json() == {"ok": True, "moved": True}
    assert again.status_code == 409          # one claim, one nod
    [(reasons, drop_if_busy)] = _nods(player)
    assert drop_if_busy is True
    assert reasons == ["badge scan ack", "badge scan ack (return)"]
    batch = player.submitted[0][0]
    assert all(abs(intent.head.pitch) <= 8.0 and intent.duration <= 0.3 for intent in batch)


def test_a_refused_badge_never_gets_the_nod(monkeypatch):
    player = _RecordingPlayer()
    with _client(monkeypatch, player, on=True) as client:
        refused = client.post("/api/badge/claim", json={"payload": "unregistered-test-badge"})
        assert refused.status_code == 409
        assert client.post("/api/gesture/ack").status_code == 409
        bad = client.post("/api/badge/claim", json={"payload": ""})
        assert bad.status_code == 400
        assert client.post("/api/gesture/ack").status_code == 409
    assert player.submitted == []


def test_the_nod_is_not_there_for_the_asking(monkeypatch):
    player = _RecordingPlayer()
    with _client(monkeypatch, player, on=True) as client:
        assert client.post("/api/gesture/ack").status_code == 409
    assert player.submitted == []


def test_no_nod_while_an_add_on_owns_the_robot(monkeypatch):
    player = _RecordingPlayer()
    with _client(monkeypatch, player, on=True) as client:
        client.app.state.driver.set_legacy_motion_enabled(False)
        client.post("/api/badge/claim", json={"payload": "EMORI:anna-001"})
        assert client.post("/api/gesture/ack").json() == {"ok": True, "moved": False}
    assert player.submitted == []


def test_no_nod_while_the_head_is_an_input_device(monkeypatch):
    """Push-turn selection owns the head: a nod would wipe the detector's baseline."""

    player = _RecordingPlayer()
    with _client(monkeypatch, player, on=True) as client:
        client.app.state.driver.set_head_reserved(lambda: True)
        assert _claim(client, "EMORI:anna-001") == 202
        assert client.post("/api/gesture/ack").json() == {"ok": True, "moved": False}
    assert player.submitted == []


def test_no_nod_during_a_live_session(monkeypatch):
    player = _RecordingPlayer()
    with _client(monkeypatch, player, on=True) as client:
        client.post("/api/badge/claim", json={"payload": "EMORI:anna-001"})
        client.get("/session")                       # a session is now live
        player.submitted.clear()                     # (its own greeting)
        assert client.post("/api/gesture/ack").json() == {"ok": True, "moved": False}
    assert player.submitted == []


def test_off_by_default_there_is_no_ack_and_no_chime(monkeypatch):
    player = _RecordingPlayer()
    with _client(monkeypatch, player, on=False) as client:
        assert _claim(client, "EMORI:anna-001") == 202
        assert client.post("/api/gesture/ack").status_code == 404
        assert client.get("/static/badge-ok.wav").status_code == 404
        page = client.get("/").text
    assert player.submitted == []
    assert "scanAck" not in page and "badge-ok.wav" not in page


def test_the_chime_is_served_as_audio_when_on(monkeypatch):
    with _client(monkeypatch, _RecordingPlayer(), on=True) as client:
        chime = client.get("/static/badge-ok.wav")
    assert chime.status_code == 200
    assert chime.headers["content-type"] == "audio/wav"
    assert chime.content == CHIME.read_bytes()


def test_an_armed_nod_runs_out():
    from emori_adapter.hostapp import server

    now = [100.0]
    ack = server._ScanAck(window_s=5.0, clock=lambda: now[0])  # noqa: SLF001
    assert ack.take() is False
    ack.arm()
    now[0] += 5.5
    assert ack.take() is False               # too late: the person has long moved on
    ack.arm()
    now[0] += 1.0
    assert ack.take() is True
    assert ack.take() is False


# --------------------------------------------------------------------------- the pages


@pytest.mark.parametrize("path", ["/", "/identify"])
def test_the_page_acknowledges_only_inside_the_202_branch(monkeypatch, path):
    with _client(monkeypatch, _RecordingPlayer(), on=True) as client:
        page = client.get(path).text
    calls = [m.start() for m in re.finditer(r"scanAck\(\)", page)]
    definition = page.index("function scanAck()")
    accepted = page.index("if(r.status===202){ scanAck(); return true; }")
    assert sorted(calls) == sorted([definition + len("function "),
                                    accepted + len("if(r.status===202){ ")])
    reject = page[page.index("function qrReject("):page.index("let qrAcc=null;")]
    assert "scanAck" not in reject.split("// A claimed badge")[0]
    assert "scanAckThen(()=>{ location.href=" in page


def test_navigation_waits_for_the_chime_at_most_the_hold():
    assert pages.SCAN_ACK_HOLD_MS <= 500
    page = pages.kiosk_landing_template(scan_ack=True)
    assert f"Math.max(0,{pages.SCAN_ACK_HOLD_MS}-(Date.now()-scanAckAt))" in page


# --------------------------------------------------------------------------- the chime


def _frames(data: bytes) -> tuple:
    with wave.open(io.BytesIO(data), "rb") as read:
        params = read.getparams()
        raw = read.readframes(read.getnframes())
    return params, [int.from_bytes(raw[i:i + 2], "little", signed=True)
                    for i in range(0, len(raw), 2)]


def test_the_chime_is_short_soft_mono_and_ends_in_silence():
    params, samples = _frames(CHIME.read_bytes())
    assert (params.nchannels, params.sampwidth) == (1, 2)
    assert params.nframes / params.framerate < 0.3
    assert max(abs(s) for s in samples) < 0.5 * 32767
    assert samples[0] == 0 and samples[-1] == 0


def test_the_committed_chime_is_what_the_script_writes():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import build_badge_chime
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    built_params, built = _frames(build_badge_chime.render())
    committed_params, committed = _frames(CHIME.read_bytes())
    assert built_params == committed_params
    # Exact on any one machine; one LSB of libm rounding is allowed between platforms.
    assert max(abs(a - b) for a, b in zip(built, committed)) <= 1
