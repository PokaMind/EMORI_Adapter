"""yield_v1's hub wiring (2026-12-15): the barge-in event channel (GET /api/barge/events,
speech_api.py), the page's yield and re-prompt reports reaching their callbacks, the body
hook, and the /session shell forwarding each event into the Pokamind frame (pages.py).
The state machine itself is in tests/test_barge_in.py."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from emori_adapter.hostapp import speech_api
from emori_adapter.hostapp.barge_in import BargeConfig, BargeEvents, BargeWatcher

LOCAL = ("127.0.0.1", 50123)


def _app(**kw):
    from fastapi import FastAPI

    app = FastAPI()
    speech_api.mount(app, tts=None, stt=None, **kw)
    return app


class _Ring:
    """Stands for the barge watcher: speech_api finds its events through on_page_stage."""

    def __init__(self):
        self.events = BargeEvents()
        self.seen: list[tuple[str, dict]] = []

    def on_page_stage(self, stage, body):
        self.seen.append((stage, body))


def _publish(ring: BargeEvents, kind="pause", episode=1):
    return ring.publish(kind, episode=episode, onset_ms=1797000000000, at_ms=1797000000300,
                        speech_ms=110)


# --- the route ---------------------------------------------------------------------------

def test_barge_events_answer_the_robot_itself_only():
    from starlette.testclient import TestClient

    ring = _Ring()
    app = _app(on_barge_stage=ring.on_page_stage)
    far = TestClient(app).get("/api/barge/events?after=0&wait=0")
    assert far.status_code == 403 and far.json() == {"error": "local_only"}
    near = TestClient(app, client=LOCAL).get("/api/barge/events?after=0&wait=0")
    assert near.status_code == 200 and near.json() == {"seq": 0, "events": []}
    v6 = TestClient(app, client=("::ffff:127.0.0.1", 50124)).get("/api/barge/events")
    assert v6.status_code == 200


def test_barge_events_after_and_seq():
    from starlette.testclient import TestClient

    ring = _Ring()
    client = TestClient(_app(on_barge_stage=ring.on_page_stage), client=LOCAL)
    for k in range(3):
        _publish(ring.events, episode=k + 1)
    got = client.get("/api/barge/events?after=0&wait=0").json()
    assert got["seq"] == 3 and [e["seq"] for e in got["events"]] == [1, 2, 3]
    assert set(got["events"][0]) == {"seq", "kind", "episode", "onset_ms", "at_ms", "speech_ms"}
    assert got["events"][0] == {"seq": 1, "kind": "pause", "episode": 1,
                                "onset_ms": 1797000000000, "at_ms": 1797000000300,
                                "speech_ms": 110}
    assert [e["seq"] for e in client.get("/api/barge/events?after=2").json()["events"]] == [3]
    t0 = time.monotonic()
    assert client.get("/api/barge/events?after=3&wait=0").json() == {"seq": 3, "events": []}
    assert time.monotonic() - t0 < 1.0
    # A cursor from before a hub restart (past the latest seq) re-syncs from 0.
    assert len(client.get("/api/barge/events?after=57&wait=0").json()["events"]) == 3
    # Junk parameters are a plain first look, never a 422.
    assert client.get("/api/barge/events?after=x&wait=nan").json()["seq"] == 3


def test_a_waiting_poll_wakes_on_an_event_and_never_holds_the_event_loop():
    from starlette.testclient import TestClient

    ring = _Ring()
    with TestClient(_app(on_barge_stage=ring.on_page_stage), client=LOCAL) as client:
        answer: dict = {}

        def poll():
            t0 = time.monotonic()
            answer["body"] = client.get("/api/barge/events?after=0&wait=8").json()
            answer["took"] = time.monotonic() - t0

        th = threading.Thread(target=poll)
        th.start()
        time.sleep(0.3)
        t0 = time.monotonic()
        assert client.get("/api/stt/health").status_code == 200     # the loop is free
        assert time.monotonic() - t0 < 1.0
        assert "body" not in answer                                  # still waiting
        _publish(ring.events, "commit", episode=4)
        th.join(timeout=5.0)
        assert answer["body"]["events"][0]["kind"] == "commit"
        assert answer["took"] < 3.0
        assert ring.events._waiters == []                            # cleaned up


def test_a_poll_with_nothing_to_say_returns_after_its_wait():
    from starlette.testclient import TestClient

    ring = _Ring()
    client = TestClient(_app(on_barge_stage=ring.on_page_stage), client=LOCAL)
    t0 = time.monotonic()
    assert client.get("/api/barge/events?after=0&wait=0.3").json() == {"seq": 0, "events": []}
    assert 0.25 <= time.monotonic() - t0 < 3.0


def test_barge_events_answer_with_barge_in_off():
    from starlette.testclient import TestClient

    client = TestClient(_app(), client=LOCAL)
    assert client.get("/api/barge/events?wait=0").json() == {"seq": 0, "events": []}


class _Ducker:
    def __init__(self):
        self.ducked = False

    def set_base(self, v):
        pass

    def duck(self, v):
        self.ducked = True

    def restore(self):
        self.ducked = False

    def close(self):
        pass


def test_a_session_end_clears_what_the_page_can_read():
    from starlette.testclient import TestClient

    state = SimpleNamespace(live=True)
    w = BargeWatcher("on", session_live=lambda: state.live, robot_speaking=lambda: True,
                     send_stop=lambda: None, config=BargeConfig(vad="off", style="yield"),
                     chip=SimpleNamespace(read_all=lambda: None), ducker=_Ducker())
    client = TestClient(_app(on_barge_stage=w.on_page_stage), client=LOCAL)
    w.tick(0.0)
    _publish(w.events)
    assert len(client.get("/api/barge/events?after=0").json()["events"]) == 1
    state.live = False
    w.tick(0.1)
    assert client.get("/api/barge/events?after=0&wait=0").json() == {"seq": 1, "events": []}


# --- the page's reports ------------------------------------------------------------------

def test_the_yield_and_reprompt_reports_reach_their_callbacks():
    from starlette.testclient import TestClient

    ring, reprompts = _Ring(), []
    client = TestClient(_app(on_barge_stage=ring.on_page_stage,
                             on_reprompt_stage=reprompts.append))
    reports = [
        {"stage": "yield-paused", "episode": 3, "gap": 0, "pos_ms": 2310},
        {"stage": "yield-resumed", "episode": 3, "from_ms": 2050, "rewind_ms": 260, "why": "hub"},
        {"stage": "yield-committed", "episode": 4, "heard_chars": 52, "onset_chars": 40,
         "preroll_ms": 812},
        {"stage": "yield-skipped", "episode": 5, "why": "intro"},
        {"stage": "reprompt-start"}, {"stage": "reprompt-end", "n": 1},
        {"stage": "reprompt-spoken", "lang": "ca"},       # a page from before reprompt-end
        {"stage": "yield-other"}, {"stage": "vad"},
    ]
    for body in reports:
        client.post("/api/emori-debug", json={"type": "pokamind_emori_dbg", **body})
    client.post("/api/emori-debug", json={"type": "other", "stage": "yield-paused"})
    assert [s for s, _b in ring.seen] == ["yield-paused", "yield-resumed", "yield-committed",
                                          "yield-skipped"]
    assert ring.seen[0][1]["pos_ms"] == 2310 and ring.seen[3][1]["why"] == "intro"
    assert reprompts == ["reprompt-start", "reprompt-end", "reprompt-spoken"]


def test_the_journal_keeps_the_yield_fields_and_never_prose():
    safe = speech_api.journal_safe_debug({
        "type": "pokamind_emori_dbg", "stage": "yield-resumed", "episode": 3, "from_ms": 2050,
        "rewind_ms": 260, "why": "timeout", "gap": 1, "pos_ms": 10, "heard_chars": 52,
        "onset_chars": 40, "preroll_ms": 812, "n": 2})
    assert safe["why"] == "timeout"
    for key in ("episode", "from_ms", "rewind_ms", "gap", "pos_ms", "heard_chars",
                "onset_chars", "preroll_ms", "n"):
        assert key in safe
    assert "why" not in speech_api.journal_safe_debug({"why": "because I said so"})


def test_the_journal_keeps_the_seed_outcome_word_and_never_prose():
    # yield_v2 (live 2026-12-15: preroll_ms was 0 with no reason): the page says why.
    safe = speech_api.journal_safe_debug({
        "type": "pokamind_emori_dbg", "stage": "yield-committed", "episode": 5,
        "heard_chars": 175, "onset_chars": 161, "preroll_ms": 0, "seed_why": "answer-timeout",
        "seed_wait_ms": 2501})
    assert safe["seed_why"] == "answer-timeout" and safe["seed_wait_ms"] == 2501
    late = speech_api.journal_safe_debug({"stage": "yield-seed-late", "seed_why": "ok",
                                          "preroll_ms": 1180})
    assert late == {"stage": "yield-seed-late", "seed_why": "ok", "preroll_ms": 1180}
    assert "seed_why" not in speech_api.journal_safe_debug({"seed_why": "the mic said hello"})


def test_mount_hands_the_driver_body_hook_to_the_barge_watcher():
    calls = []

    class _Watcher:
        events = BargeEvents()

        def on_page_stage(self, stage, body):
            pass

        def set_body(self, hook):
            calls.append(hook)

    driver = SimpleNamespace(on_barge_yield=lambda kind: None)

    class _Ticker:
        def __init__(self):
            self.driver = driver

        def on_reprompt_stage(self, stage):
            pass

    _app(on_barge_stage=_Watcher().on_page_stage, on_reprompt_stage=_Ticker().on_reprompt_stage)
    assert calls == [driver.on_barge_yield]
    calls.clear()
    _app(on_barge_stage=_Watcher().on_page_stage)          # no ticker: no driver, no hook
    assert calls == []


# --- the /session shell ------------------------------------------------------------------

node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

_SHELL_HARNESS = r"""
const fs=require('fs'), vm=require('vm');
const script=fs.readFileSync(process.argv[2],'utf8');
const spec=JSON.parse(fs.readFileSync(process.argv[3],'utf8'));
const out={fetches:[],posted:[],threw:[]};
const realTimeout=global.setTimeout;
global.setTimeout=(fn,ms)=>{ const t=realTimeout(fn,ms); if(t&&t.unref) t.unref(); return t; };
global.setInterval=()=>0;
const el=()=>({textContent:'',style:{},attrs:{},appendChild(){},addEventListener(){},
  setAttribute(k,v){this.attrs[k]=v;},removeAttribute(){},load(){},pause(){}});
const frame=el();
frame.contentWindow={postMessage(msg,origin){ out.posted.push({msg:msg,origin:origin}); }};
global.status={textContent:''};
global.stage={appendChild(){}};
global.document={createElement:(tag)=>tag==='iframe'?frame:el(),getElementById:()=>el(),
  addEventListener(){},querySelectorAll:()=>[],body:el()};
global.location={search:'?sso=https://sso.test/auth/partner-callback/emori-robot',href:null};
const listeners={};
global.addEventListener=(t,fn)=>{ (listeners[t]=listeners[t]||[]).push(fn); };
global.window=global;
let polls=0;
global.fetch=(url)=>{ url=String(url); out.fetches.push(url);
  if(url.indexOf('/api/barge/events')===0){
    const step=spec.polls[polls++];
    if(step===undefined) return new Promise(()=>{});      // waits on; the harness exits
    if(step==='error') return Promise.resolve({ok:false,status:503,json:async()=>({})});
    const now=Date.now();
    const body=JSON.parse(JSON.stringify(step).replace(/"__NOW__"/g,String(now))
      .replace(/"__OLD__"/g,String(now-5000)));
    return Promise.resolve({ok:true,status:200,json:async()=>body}); }
  return Promise.resolve({ok:false,status:503,json:async()=>({}),blob:async()=>({})}); };
global.speechSynthesis={cancel(){},getVoices(){return [];},speak(u){ if(u&&u.onend) u.onend(); }};
global.SpeechSynthesisUtterance=function(t){ this.text=t; };
global.Audio=function(){ const a=el(); a.play=()=>Promise.resolve(); return a; };
global.URL={createObjectURL:()=>'blob:x',revokeObjectURL(){}};
vm.runInThisContext(script);
(async()=>{
  for(const m of spec.messages){ for(const fn of (listeners['message']||[])){
    try{ fn({data:m,origin:'https://app.pokamind.test'}); }
    catch(e){ out.threw.push(String((e&&e.message)||e)); } } }
  await new Promise(r=>realTimeout(r,spec.settle||1500));
  console.log(JSON.stringify(out));
})().catch(e=>{ console.error((e&&e.stack)||String(e)); process.exit(3); });
"""


def _ev(seq, kind, episode, at="__NOW__", speech=110):
    return {"seq": seq, "kind": kind, "episode": episode, "onset_ms": at, "at_ms": at,
            "speech_ms": speech}


@pytest.fixture()
def session_page(monkeypatch, sample_roster):
    from starlette.testclient import TestClient

    from emori_adapter.hostapp import server
    from emori_adapter.hostapp.extensions import HostExtension
    from emori_adapter.robot.client import DryRunRobotClient

    class _Mic:
        def set_profile(self, profile):
            return True

    monkeypatch.setenv("EMORI_TT_TARGET_ORIGINS", "https://app.pokamind.test")
    monkeypatch.setattr(server, "DEMO", True)
    app = server._build_app(overrides={
        "robot_client": DryRunRobotClient(), "fiware_factory": None, "idle": False,
        "watchdog": False, "gesture": False, "on_session_end": None, "tts": None, "stt": None,
        "extension": HostExtension(), "mic_profile": _Mic(),
    })
    with TestClient(app) as client:
        minted = client.post("/api/identify", json={"payload": "EMORI:anna-001"})
        assert minted.status_code == 200
        assert client.get(minted.json()["session_url"]).status_code == 200
        return client.get("/session").text


def _run_shell(tmp_path, page: str, messages: list, polls: list) -> dict:
    body = page[page.index("<script>") + len("<script>"):page.rindex("</script>")]
    (tmp_path / "session.js").write_text(body, encoding="utf-8")
    (tmp_path / "spec.json").write_text(json.dumps({"messages": messages, "polls": polls}),
                                        encoding="utf-8")
    (tmp_path / "harness.js").write_text(_SHELL_HARNESS, encoding="utf-8")
    run = subprocess.run([shutil.which("node"), (tmp_path / "harness.js").as_posix(),
                          (tmp_path / "session.js").as_posix(),
                          (tmp_path / "spec.json").as_posix()],
                         capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def _origins(page: str) -> list[str]:
    return json.loads(re.search(r"const TT_ORIGINS=(\[[^\]]*\]);", page).group(1))


CAPS_YIELD = {"type": "pokamind_emori_dbg", "stage": "caps", "endAck": 1, "barge": 1, "yield": 1}


@node
def test_the_shell_forwards_each_event_to_the_frames_origins_only(tmp_path, session_page):
    polls = [
        {"seq": 5, "events": [_ev(5, "pause", 3)]},                 # the first look only syncs
        {"seq": 7, "events": [_ev(6, "pause", 4), _ev(7, "commit", 4, speech=660)]},
        "error",                                                     # backs off, asks again
        {"seq": 1, "events": [_ev(1, "resume", 1)]},                 # the hub restarted
        {"seq": 3, "events": [_ev(2, "pause", 2, at="__OLD__"), _ev(3, "bogus", 2)]},
        {"seq": 3, "events": []},
    ]
    out = _run_shell(tmp_path, session_page, [CAPS_YIELD, CAPS_YIELD], polls)
    assert out["threw"] == []
    asked = [u for u in out["fetches"] if u.startswith("/api/barge/events")]
    assert asked[:7] == ["/api/barge/events?after=0&wait=0",
                         "/api/barge/events?after=5&wait=10",
                         "/api/barge/events?after=7&wait=10",
                         "/api/barge/events?after=7&wait=10",
                         "/api/barge/events?after=1&wait=10",
                         "/api/barge/events?after=3&wait=10",
                         "/api/barge/events?after=3&wait=10"]
    origins = _origins(session_page)
    assert "https://app.pokamind.test" in origins and "*" not in origins
    posted = out["posted"]
    assert {p["origin"] for p in posted} == set(origins)
    sent = [(p["msg"]["cmd"], p["msg"]["seq"]) for p in posted
            if p["origin"] == "https://app.pokamind.test"]
    assert sent == [("yield_pause", 6), ("yield_commit", 7), ("yield_resume", 1)]
    msg = next(p["msg"] for p in posted if p["msg"]["seq"] == 7)
    assert set(msg) == {"type", "cmd", "seq", "episode", "onsetMs", "atMs", "speechMs"}
    assert msg["type"] == "emori_cmd" and msg["episode"] == 4 and msg["speechMs"] == 660
    assert isinstance(msg["atMs"], int) and msg["onsetMs"] == msg["atMs"]


@node
def test_the_shell_never_polls_for_a_frame_that_cannot_pause(tmp_path, session_page):
    caps = {"type": "pokamind_emori_dbg", "stage": "caps", "endAck": 1, "barge": 1}
    out = _run_shell(tmp_path, session_page, [caps, {"type": "pokamind_emori_dbg",
                                                     "stage": "yield-paused", "yield": 1}], [])
    assert not any(u.startswith("/api/barge/events") for u in out["fetches"])
    assert out["posted"] == [] and out["threw"] == []
