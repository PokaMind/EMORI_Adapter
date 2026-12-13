"""The badge-page flags: EMORI_QR_FAST and the page halves of EMORI_SCAN_ACK / EMORI_LANG_EPOCH.

Each flag ships OFF, and with every flag off the badge pages are the templates exactly as
written: the golden landing pages and the tests that read the templates (or run the scanner
JS under node) cannot tell the flags exist. On, a flag edits the template through anchored
``(old, new)`` pairs, and these tests pin that every combination applies, that the edits do
what they say, and that the server decodes QR-only from greyscale and says how long it took.
"""

from __future__ import annotations

import io
import itertools
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from emori_adapter.hostapp import pages

FLAGS = ("EMORI_QR_FAST", "EMORI_SCAN_ACK", "EMORI_LANG_EPOCH", "EMORI_START_ATTENTIVE_IDLE")
QR_MATRIX = Path(__file__).parent / "fixtures" / "badge-anna-001.qr.txt"
node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _client(monkeypatch, **flags: str):
    from starlette.testclient import TestClient

    from emori_adapter.hostapp import server
    from emori_adapter.robot.client import DryRunRobotClient

    # Each is on by default since 2026-12-13; here every one starts OFF and a test turns on
    # the ones it is about.
    for name in FLAGS:
        monkeypatch.setenv(name, "0")
    for name, value in flags.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(server, "DEMO", True)
    app = server._build_app(  # noqa: SLF001 - the app factory used by every route test
        overrides={
            "robot_client": DryRunRobotClient(),
            "fiware_factory": None,
            "idle": False,
            "watchdog": False,
            "gesture": False,
            "tts": None,
            "stt": None,
        }
    )
    return TestClient(app)


def _jpeg(mode: str = "RGB", size=(64, 48)) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new(mode, size, 200).save(buffer, format="JPEG")
    return buffer.getvalue()


class _FakeZxing:
    """A stand-in zxingcpp that records what it was handed."""

    def __init__(self, text: str = "") -> None:
        self.calls: list[tuple[str, dict]] = []
        self._text = text
        self.BarcodeFormat = SimpleNamespace(QRCode="qr-only")

    def read_barcodes(self, image, **kwargs):
        self.calls.append((image.mode, dict(kwargs)))
        return [SimpleNamespace(text=self._text)] if self._text else []


# --------------------------------------------------------------------------- off


def test_with_every_flag_off_the_templates_are_served_as_written():
    assert pages.kiosk_landing_template() is pages.VOICE_HTML
    assert pages.identify_template() is pages.IDENTIFY_HTML


def test_with_every_flag_off_nothing_new_reaches_a_page_or_a_reply(monkeypatch):
    with _client(monkeypatch) as client:
        landing, identify = client.get("/").text, client.get("/identify").text
        frame = client.post("/api/qr-frame", content=_jpeg()).json()
        assert client.post("/api/gesture/ack").status_code == 404
        assert client.get("/static/badge-ok.wav").status_code == 404
    for page in (landing, identify):
        for new in ("willReadFrequently", "qrShotBusy", "qrScene", "scanAck", "lang_epoch",
                    "dontInvert", "phase='reload'"):
            assert new not in page, new
    assert "if(now-qrShotAt<1200) return;" in landing
    assert set(frame) == {"ok", "bytes"}


# --------------------------------------------------------------------------- edits


def test_an_edit_whose_anchor_moved_is_refused_not_half_applied():
    with pytest.raises(ValueError):
        pages.with_edits("abc", [("x", "y")])
    with pytest.raises(ValueError):
        pages.with_edits("aa", [("a", "b")])
    assert pages.with_edits("abc", [("b", "B"), ("c", "C")]) == "aBC"


@pytest.mark.parametrize("qr_fast,scan_ack,lang_epoch",
                         list(itertools.product((False, True), repeat=3)))
def test_every_combination_of_flags_applies_to_the_kiosk_page(qr_fast, scan_ack, lang_epoch):
    page = pages.kiosk_landing_template(qr_fast=qr_fast, scan_ack=scan_ack,
                                        lang_epoch=lang_epoch)
    assert ("qrShotBusy" in page) is qr_fast
    assert ("function scanAck()" in page) is scan_ack
    assert ("&lang_epoch=" in page) is lang_epoch


@pytest.mark.parametrize("qr_fast,scan_ack", list(itertools.product((False, True), repeat=2)))
def test_every_combination_of_flags_applies_to_the_identify_page(qr_fast, scan_ack):
    page = pages.identify_template(qr_fast=qr_fast, scan_ack=scan_ack)
    assert ("willReadFrequently" in page) is qr_fast
    assert ("function scanAck()" in page) is scan_ack


@node
@pytest.mark.parametrize("path", ["/", "/identify"])
def test_the_pages_with_every_flag_on_still_parse(monkeypatch, tmp_path, path):
    import re

    monkeypatch.setitem(sys.modules, "zxingcpp", _FakeZxing())   # every edit applies
    on = {name: "1" for name in FLAGS}
    with _client(monkeypatch, **on) as client:
        html = client.get(path).text
    script = tmp_path / "page.js"
    script.write_text("\n".join(re.findall(r"<script>(.*?)</script>", html, re.S)),
                      encoding="utf-8")
    run = subprocess.run([shutil.which("node"), "--check", script.as_posix()],
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr


# --------------------------------------------------------------------------- QR fast, page


def test_qr_fast_reads_back_a_canvas_it_resizes_only_when_the_camera_does(monkeypatch):
    with _client(monkeypatch, EMORI_QR_FAST="1") as client:
        pages_ = {path: client.get(path).text for path in ("/", "/identify")}
    for path, page in pages_.items():
        assert "c.getContext('2d',{willReadFrequently:true})" in page, path
        assert "if(c.width!==v.videoWidth||c.height!==v.videoHeight)" in page, path
        assert "    c.width=v.videoWidth; c.height=v.videoHeight; ctx.drawImage" not in page, path
        # The G-QR6 pause after a pass is untouched.
        assert "pause=qrPause(r.ms);" in page, path


def test_qr_fast_kiosk_pipelines_its_uploads_and_leaves_inverted_codes_to_zxing(monkeypatch):
    monkeypatch.setitem(sys.modules, "zxingcpp", _FakeZxing())
    with _client(monkeypatch, EMORI_QR_FAST="1") as client:
        landing, identify = client.get("/").text, client.get("/identify").text
    assert "if(now-qrShotAt<1200) return;" not in landing
    assert "qrShotBusy=true" in landing
    assert "zxms:num('qrzxms',300," in landing
    assert "zxidle:num('qrzxidle',1000," in landing
    assert "zxquiet:num('qrzxquiet',10000," in landing
    assert "qrScene(fd);" in landing
    # Inverted codes go to zxing-cpp only while the uploads still run.
    assert "inversionAttempts:qrShotOff?'attemptBoth':'dontInvert'" in landing
    assert "ms:(d&&d.ms)||0" in landing
    # /identify uploads nothing to zxing, so jsQR there keeps trying inverted codes.
    assert "inversionAttempts:'attemptBoth'" in identify
    assert "qrShotBusy" not in identify


def test_qr_fast_on_a_hub_without_zxing_keeps_jsqr_reading_inverted_codes(monkeypatch):
    """No zxing-cpp, no second reader: the landing page must not read fewer badges."""

    monkeypatch.setitem(sys.modules, "zxingcpp", None)   # `import zxingcpp` now fails
    with _client(monkeypatch, EMORI_QR_FAST="1") as client:
        landing = client.get("/").text
    assert "qrShotBusy=true" in landing                  # the rest of the flag still applies
    assert "const opt={inversionAttempts:'attemptBoth'};" in landing
    assert "dontInvert" not in landing


_INVERT_HARNESS = """
const location={search:''};
const performance={now:()=>0};
const seen=[];
function jsQR(d,w,h,opt){ seen.push(opt.inversionAttempts); return null; }
__QR_JS__
const d=new Uint8ClampedArray(64*48*4).fill(128);
qrLadder(d,64,48,0);
qrShotOff=true;
qrLadder(d,64,48,0);
console.log(JSON.stringify(seen));
"""


@node
def test_jsqr_tries_inverted_codes_again_once_the_uploads_have_stopped(tmp_path):
    qr_js = pages.with_edits(pages._QR_SCAN_JS,  # noqa: SLF001 - the scanner's own JS
                             pages._QR_FAST_DONT_INVERT_EDITS)  # noqa: SLF001
    harness = tmp_path / "invert.js"
    harness.write_text(_INVERT_HARNESS.replace("__QR_JS__", qr_js), encoding="utf-8")
    run = subprocess.run([shutil.which("node"), harness.as_posix()],
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == ["dontInvert", "attemptBoth"]


_SHOT_HARNESS = """
const location={search:''};
let T=10000; const performance={now:()=>T};
const beacons=[];
Object.defineProperty(globalThis,'navigator',{configurable:true,writable:true,
  value:{sendBeacon:(u,b)=>{ beacons.push(b); return true; }}});
globalThis.Blob=function(parts){ this.text=parts.join(''); };
const v={videoWidth:1280,videoHeight:720};
let phase='scan', navigating=false; const badges=[];
function onBadge(x){ badges.push(x); }
const uploads=[]; const pending=[];
function fetch(url,opts){ uploads.push(T); return new Promise(res=>{ pending.push(res); }); }
__QR_JS__
const cv={toBlob:(cb)=>cb({size:1})};
const frame=(level)=>{ const d=new Uint8ClampedArray(160*90*4); d.fill(level); return d; };
const flush=()=>new Promise(r=>setImmediate(r));
async function tick(level){ qrScene(frame(level)); qrShot(cv,{mean:level,range:9}); await flush(); }
async function reply(body){ const r=pending.shift(); r({status:200,json:()=>Promise.resolve(body)});
  await flush(); await flush(); }
(async()=>{
  const out={};
  await tick(100);                              // first frame: uploads at once
  T+=100; await tick(100);                      // one in flight: nothing more
  out.inflight=uploads.length;
  await reply({ok:true});
  T+=100; await tick(100);                      // answered, but zxms (300) not over
  out.gap=uploads.length;
  T+=100; await tick(100);                      // 300 ms after the last upload
  out.next=uploads.length;
  await reply({ok:true});
  // The scene holds still: uploads stay every 300 ms until 10 s without a change...
  while(T<20000){ T+=100; await tick(100); if(pending.length) await reply({ok:true}); }
  const fastUntil=uploads.length;
  // ...then fall back to one a second.
  const before=uploads.length;
  for(let i=0;i<30;i++){ T+=100; await tick(100); if(pending.length) await reply({ok:true}); }
  out.quiet=uploads.slice(before).map((t,i,a)=>i?t-a[i-1]:null).filter(x=>x!==null);
  // A change in the scene brings the fast cadence straight back.
  T+=100; await tick(160); if(pending.length) await reply({ok:true});
  const changed=uploads.length;
  for(let i=0;i<6;i++){ T+=100; await tick(160); if(pending.length) await reply({ok:true}); }
  out.afterChange=uploads.length-changed;
  out.fastUntil=fastUntil;
  // A reply that never comes frees the slot after 5 s, not never.
  T+=2000; await tick(160); const stuck=uploads.length;
  T+=4000; await tick(160); out.stuckWaited=uploads.length-stuck;
  T+=1100; await tick(160); out.stuckFreed=uploads.length-stuck;
  // ...and its answer arriving late frees nothing: the newer upload still holds the slot.
  await reply({ok:true});
  T+=400; await tick(160); out.lateReplyFreed=uploads.length-stuck-1;
  // A decode: telemetry carries the server's own decode ms, and the badge goes on.
  await reply({ok:true,decoded:'EMORI:anna-001',ms:42});
  out.badges=badges;
  out.zxing=beacons.map(b=>JSON.parse(b.text)).filter(b=>b.pass==='zxing');
  console.log(JSON.stringify(out));
})();
"""


@node
def test_the_upload_pipeline_is_one_in_flight_fast_while_the_scene_moves_and_slow_when_not(
        tmp_path):
    qr_js = pages.with_edits(pages._QR_SCAN_JS, [  # noqa: SLF001 - the scanner's own JS
        (old, new) for old, new in pages._QR_FAST_KIOSK_EDITS  # noqa: SLF001
        if old in pages._QR_SCAN_JS])  # noqa: SLF001
    harness = tmp_path / "shot.js"
    harness.write_text(_SHOT_HARNESS.replace("__QR_JS__", qr_js), encoding="utf-8")
    run = subprocess.run([shutil.which("node"), harness.as_posix()],
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout)
    assert out["inflight"] == 1          # never two uploads at once
    assert out["gap"] == 1               # the answer alone does not send the next...
    assert out["next"] == 2              # ...QRCFG.zxms after the last one does
    assert out["fastUntil"] >= 30        # ~every 300 ms for the 10 s the scene moved
    assert out["quiet"] and all(gap >= 1000 for gap in out["quiet"])
    assert out["afterChange"] >= 2       # a moved scene is fast again at once
    assert out["stuckWaited"] == 0
    assert out["stuckFreed"] == 1
    assert out["lateReplyFreed"] == 0
    assert out["badges"] == ["EMORI:anna-001"]
    assert out["zxing"] and out["zxing"][-1]["ms"] == 42


# --------------------------------------------------------------------------- QR fast, server


def test_qr_fast_decodes_qr_only_from_greyscale_and_says_how_long_it_took(monkeypatch):
    fake = _FakeZxing("EMORI:anna-001")
    monkeypatch.setitem(sys.modules, "zxingcpp", fake)
    with _client(monkeypatch, EMORI_QR_FAST="1") as client:
        reply = client.post("/api/qr-frame", content=_jpeg()).json()
    assert reply["decoded"] == "EMORI:anna-001"
    assert isinstance(reply["ms"], int) and reply["ms"] >= 0
    assert fake.calls == [("L", {"formats": "qr-only"})]


def test_qr_fast_reports_the_decode_time_when_nothing_was_read(monkeypatch):
    monkeypatch.setitem(sys.modules, "zxingcpp", _FakeZxing(""))
    with _client(monkeypatch, EMORI_QR_FAST="1") as client:
        reply = client.post("/api/qr-frame", content=_jpeg()).json()
    assert "decoded" not in reply and isinstance(reply["ms"], int)


def test_without_qr_fast_the_server_decoder_is_the_one_it_always_was(monkeypatch):
    fake = _FakeZxing("EMORI:anna-001")
    monkeypatch.setitem(sys.modules, "zxingcpp", fake)
    with _client(monkeypatch) as client:
        reply = client.post("/api/qr-frame", content=_jpeg()).json()
    assert reply == {"ok": True, "bytes": reply["bytes"], "decoded": "EMORI:anna-001"}
    assert fake.calls == [("RGB", {})]


def test_qr_fast_still_reads_with_a_zxing_that_has_no_qr_only_format(monkeypatch):
    """A renamed format must not turn every upload into a silent failure."""

    fake = _FakeZxing("EMORI:anna-001")
    fake.BarcodeFormat = SimpleNamespace()
    monkeypatch.setitem(sys.modules, "zxingcpp", fake)
    with _client(monkeypatch, EMORI_QR_FAST="1") as client:
        reply = client.post("/api/qr-frame", content=_jpeg()).json()
    assert reply["decoded"] == "EMORI:anna-001"
    assert fake.calls == [("L", {})]


def test_qr_fast_survives_a_frame_that_is_not_an_image(monkeypatch):
    monkeypatch.setitem(sys.modules, "zxingcpp", _FakeZxing("never"))
    with _client(monkeypatch, EMORI_QR_FAST="1") as client:
        response = client.post("/api/qr-frame", content=b"\xff\xd8not a jpeg\xff\xd9")
    assert response.status_code == 200
    assert "decoded" not in response.json() and "ms" in response.json()


def _badge_jpeg(module_px: int = 8, quiet: int = 4) -> bytes:
    from PIL import Image

    rows = QR_MATRIX.read_text(encoding="utf-8").split()
    side = (len(rows) + 2 * quiet) * module_px
    image = Image.new("L", (side, side), 255)
    for y, row in enumerate(rows):
        for x, cell in enumerate(row):
            if cell == "#":
                x0, y0 = (x + quiet) * module_px, (y + quiet) * module_px
                image.paste(0, (x0, y0, x0 + module_px, y0 + module_px))
    frame = Image.new("RGB", (1280, 720), (128, 128, 128))
    frame.paste(image.convert("RGB"), ((1280 - side) // 2, (720 - side) // 2))
    buffer = io.BytesIO()
    frame.save(buffer, format="JPEG", quality=70)
    return buffer.getvalue()


def test_the_real_decoder_reads_a_badge_qr_only_from_greyscale():
    pytest.importorskip("zxingcpp")
    from emori_adapter.hostapp import server

    text, ms = server._decode_qr_grey(_badge_jpeg())  # noqa: SLF001
    assert text == "EMORI:anna-001"
    assert ms >= 0
