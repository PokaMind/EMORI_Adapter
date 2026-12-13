"""EMORI_EARLY_SUMMARY: a session ending that is fast and always audible.

Four halves are pinned here, each with the flag OFF as well as ON:

* the spoken summary is a join of sentences from a finite, pre-rendered set (en and ca),
  says nothing camera-derived, and the STORED summary (email, FIWARE) is worded as before;
* the frame's end acknowledgement (``pokamind_session_end_progress`` step ``received``)
  starts the ending: one farewell, one ack, one summary, while Pokamind finalizes, and the
  speaker is released for it without changing what "a live session" means to add-ons;
* a robot-side end shows it at once (a small nod) and its grace is keyed on whether the
  frame acknowledged; the local fallback hands the summary to the page on ``home``;
* the session page variant, RUN under node against the server's own answers: exactly one
  ack and one summary, navigation 600 ms after the last word (and after the frame is
  retired), a 404 from the cache says the cached completion line, no browser voice ends at
  once.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import wave
from types import SimpleNamespace

import pytest

from emori_adapter.constants import COMM_STYLES
from emori_adapter.hostapp import driver as drv
from emori_adapter.hostapp.speech_api import sentences


_LANGS = ("en", "ca")
_AVGS = (None, 0.0, 0.3, 0.565, 0.6, 0.9, 1.0)
_STYLES = (*COMM_STYLES, None, "", "not-a-style", "still", "withdrawing")


@pytest.fixture(autouse=True)
def _flag_unset(monkeypatch):
    """Each test starts with the flag OFF (it is on by default since 2026-12-13); the ones
    that need it on say so."""

    monkeypatch.setenv("EMORI_EARLY_SUMMARY", "0")


# --- the flag ------------------------------------------------------------------------


@pytest.mark.parametrize("raw,on", [(None, True), ("", True), ("1", True), (" 1 ", True),
                                    ("true", True), ("0", False), ("false", False),
                                    ("no", False), ("OFF", False)])
def test_the_flag_is_on_unless_it_is_turned_off(monkeypatch, raw, on):
    if raw is None:
        monkeypatch.delenv("EMORI_EARLY_SUMMARY", raising=False)
    else:
        monkeypatch.setenv("EMORI_EARLY_SUMMARY", raw)
    assert drv.early_summary_enabled() is on


# --- what is said, and what is stored ----------------------------------------------


@pytest.mark.parametrize("lang", _LANGS)
def test_every_sentence_the_summary_can_speak_is_pre_rendered(lang):
    """The property the whole ending rests on: no spoken sentence needs a fresh synthesis."""

    rendered = set(drv.summary_lines(lang))
    for style in _STYLES:
        for avg in _AVGS:
            text = drv.summary_sentences(lang, style, avg)
            assert len(text.spoken) == 3
            assert set(text.spoken) <= rendered, (style, avg)
            # The page asks for the JOINED line; Piper's cache splits it back into exactly
            # these sentences, so every piece is a cache hit.
            assert sentences(text.spoken_text) == list(text.spoken)


@pytest.mark.parametrize("lang", _LANGS)
def test_every_ending_line_is_one_sentence_and_pre_rendered(lang):
    lines = drv.ending_lines(lang)
    assert len(lines) == len(set(lines))
    for line in lines:
        assert sentences(line) == [line], line
    assert set(drv.summary_lines(lang)) <= set(lines)
    assert drv.ENDING_CANCEL[lang] in lines
    for kind in ("gesture", "robot", "learner"):
        ack = drv.ending_ack(lang, kind)
        assert ack in lines
        summary = drv.summary_sentences(lang, "steady").spoken_text
        # ack + summary, the line the page asks for, is still a join of cached sentences.
        assert set(sentences(ack + " " + summary)) <= set(lines)


@pytest.mark.parametrize("lang", _LANGS)
def test_the_spoken_summary_never_depends_on_a_camera_figure(lang):
    words = {"en": ("engag", "attention", "percent", "camera", "eye contact"),
             "ca": ("implicació", "atenció", "per cent", "càmera")}[lang]
    for line in drv.ending_lines(lang):
        low = line.lower()
        assert not any(w in low for w in words), line
        assert not any(ch.isdigit() for ch in line), line
    generic = drv.summary_sentences(lang, None).spoken
    for style in _STYLES:
        spoken = {drv.summary_sentences(lang, style, avg).spoken for avg in _AVGS}
        assert len(spoken) == 1, style                    # the camera average is never heard
    for style in ("still", "withdrawing", "not-a-style", ""):
        assert drv.summary_sentences(lang, style).spoken == generic


def test_every_measured_style_has_its_own_phrase_in_both_languages():
    camera_only = {"still", "withdrawing"}
    for lang in _LANGS:
        phrases = [drv.summary_sentences(lang, s).spoken[1]
                   for s in COMM_STYLES if s not in camera_only]
        assert len(set(phrases)) == len(phrases)
        assert drv.summary_sentences(lang, None).spoken[1] not in phrases


def test_unknown_language_speaks_english():
    assert drv.summary_sentences("xx", "steady").spoken == \
        drv.summary_sentences("en", "steady").spoken
    assert drv.summary_lines("xx") == drv.summary_lines("en")


@pytest.mark.parametrize("lang,avg,style,expected", [
    ("en", 0.565, "neutral",
     "That's the end of our practice. Your engagement averaged 56 percent, and you were "
     "most often neutral. Attention dipped a few times - slowing down and reflecting back "
     "can help."),
    ("en", 0.8, "steady",
     "That's the end of our practice. Your engagement averaged 80 percent, and you were "
     "most often steady. Strong engagement throughout. Next time, try one more open "
     "question."),
    ("en", None, None,
     "That's the end of our practice. Thanks for taking the time. Short, regular "
     "conversations are what build the habit - come back soon."),
])
def test_the_stored_summary_is_worded_exactly_as_before(lang, avg, style, expected):
    assert drv.summary_sentences(lang, style, avg).stored == expected


def _legacy_stored(lang, avg, dominant):
    """SessionTracker.finish()'s summary as it was written before this flag existed."""

    lang = lang if lang in drv._SUMMARY_TEXT else "en"
    tips = drv._TIPS[lang]
    tip = (tips["unmeasured"] if avg is None else tips["high"] if avg >= 0.6
           else tips["low"])
    if avg is None:
        return drv._SUMMARY_NO_SIGNAL[lang].format(tip=tip)
    return drv._SUMMARY_TEXT[lang].format(avg=round(avg * 100), style=dominant, tip=tip)


@pytest.mark.parametrize("lang", (*_LANGS, "xx"))
def test_the_stored_summary_matches_the_old_formula_everywhere(lang):
    for style in _STYLES:
        for avg in _AVGS:
            dominant = style if isinstance(style, str) and style else "neutral"
            assert drv.summary_sentences(lang, style, avg).stored == \
                _legacy_stored(lang, avg, dominant)


def _signals(engagement, style):
    return SimpleNamespace(engagement_score=engagement, top_styles=[(style, 1.0)])


def test_tracker_finish_returns_the_same_dict_it_always_did():
    tracker = drv.SessionTracker()
    tracker.start(drv.SessionInfo(session_id="s", person_id="p", lang="en"))
    tracker.add(_signals(0.5, "steady"))
    tracker.add(_signals(0.7, "steady"))
    preview = tracker.preview()
    out = tracker.finish()

    assert list(out) == ["session", "avg_engagement", "dominant_style", "cycles",
                         "utterances", "summary", "lang"]
    assert out["summary"] == _legacy_stored("en", 0.6, "steady")
    assert preview["summary"] == out["summary"]
    assert preview["spoken_summary"] == drv.summary_sentences("en", "steady").spoken_text
    assert tracker.info is None


def test_tracker_finish_keeps_the_old_dominant_style_for_any_key():
    """The old expression, not ``measured or "neutral"``: a falsy key is stored as it was."""

    tracker = drv.SessionTracker()
    tracker.start(drv.SessionInfo(session_id="s", person_id="p", lang="en"))
    tracker.add(_signals(0.5, ""))
    preview = tracker.preview()
    out = tracker.finish()
    assert out["dominant_style"] == ""
    assert out["summary"] == _legacy_stored("en", 0.5, "")
    assert preview["spoken_summary"] == drv.summary_sentences("en", None).spoken_text


def test_an_unmeasured_session_speaks_the_generic_phrase_not_neutral():
    tracker = drv.SessionTracker()
    tracker.start(drv.SessionInfo(session_id="s", person_id="p", lang="ca"))
    preview = tracker.preview()
    assert preview["dominant_style"] == "neutral"                   # stored as before
    assert preview["spoken_summary"] == drv.summary_sentences("ca", None).spoken_text


# --- the boot warm-up ---------------------------------------------------------------


def test_the_warm_up_renders_the_ending_only_with_the_flag(monkeypatch):
    from emori_adapter.hostapp import pages, server, speech_api
    from emori_adapter.hostapp.voice_topics import VoiceMenu

    monkeypatch.setattr(server, "_load_menu", lambda lang: VoiceMenu.default_menu())
    monkeypatch.setenv("EMORI_EARLY_SUMMARY", "0")
    off = {lang: speech_api.menu_lines(lang) for lang in _LANGS}
    monkeypatch.setenv("EMORI_EARLY_SUMMARY", "1")
    on = {lang: speech_api.menu_lines(lang) for lang in _LANGS}

    for lang in _LANGS:
        assert not set(drv.ending_lines(lang)) & set(off[lang]) - {
            pages.UI_STRINGS[lang].get("session_over")}
        assert on[lang][:len(off[lang])] == off[lang]                # appended, nothing moved
        assert set(drv.ending_lines(lang)) <= set(on[lang])
        assert pages.UI_STRINGS[lang]["session_start_failed"] in on[lang]


# --- the cache-only read -------------------------------------------------------------


class _CountingPiper:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.calls: list[tuple[str, str]] = []

    def synthesize(self, text, lang="en"):
        """PiperTts's call: one 16 kHz mono frame per character, logged."""

        self.calls.append((text, lang))
        out = self.tmp_path / f"piper_{len(self.calls)}.wav"
        with wave.open(str(out), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x01\x00" * len(text))
        return str(out)

    # Mounted on its own it is an engine with no cache to ask (no has_cached).
    synth_path = synthesize


def _engine(tmp_path):
    from emori_adapter.hostapp.speech_api import PiperEngine

    eng = object.__new__(PiperEngine)
    eng.cache_dir = str(tmp_path / "cache")
    (tmp_path / "cache").mkdir()
    eng._tts = _CountingPiper(tmp_path)
    return eng


def test_cached_path_joins_cached_sentences_and_never_synthesizes(tmp_path):
    eng = _engine(tmp_path)
    eng.prerender("One. Two.", "en")
    eng._tts.calls.clear()

    assert eng.has_cached("One. Two.", "en") is True
    assert eng.has_cached("One. Three.", "en") is False
    assert eng.has_cached("One.", "ca") is False                      # per language
    assert eng.cached_path("One. Three.", "en") is None
    joined = eng.cached_path("One. Two.", "en")
    assert joined and eng.has_cached("One. Two.", "en")
    with wave.open(joined, "rb") as w:
        assert w.getnframes() == len("One.") + len("Two.") + int(16000 * 0.12)
    assert eng._tts.calls == []


def _tts_app(tmp_path, *, live=False):
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    from emori_adapter.hostapp import speech_api

    eng = _engine(tmp_path)
    eng.warm = None              # no boot warm-up thread rendering the menu behind the test
    state = {"live": live}
    app = FastAPI()
    speech_api.mount(app, tts=eng, stt=None, session_active=lambda: state["live"],
                     cache_only_reads=True)
    return TestClient(app), eng, state


def test_cache_only_is_a_fast_404_on_a_miss_and_audio_on_a_hit(tmp_path):
    client, eng, state = _tts_app(tmp_path)
    eng.prerender("Hello there.", "en")
    eng._tts.calls.clear()

    miss = client.get("/api/tts", params={"text": "Not rendered.", "lang": "en",
                                          "cache_only": "1"})
    assert miss.status_code == 404
    hit = client.get("/api/tts", params={"text": "Hello there.", "lang": "en",
                                         "cache_only": "1"})
    assert hit.status_code == 200 and hit.headers["content-type"] == "audio/wav"
    assert eng._tts.calls == []                                       # nothing synthesized
    state["live"] = True                                              # the interlock first
    assert client.get("/api/tts", params={"text": "Hello there.", "lang": "en",
                                          "cache_only": "1"}).status_code == 409


def test_cache_only_with_an_engine_that_cannot_tell_is_a_miss(tmp_path):
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    from emori_adapter.hostapp import speech_api

    eng = _CountingPiper(tmp_path)
    app = FastAPI()
    speech_api.mount(app, tts=eng, stt=None, cache_only_reads=True)
    client = TestClient(app)
    assert client.get("/api/tts", params={"text": "Hi.", "cache_only": "1"}).status_code == 404
    assert eng.calls == []
    assert client.get("/api/tts", params={"text": "Hi."}).status_code == 200   # unchanged


def test_without_the_flag_cache_only_is_ignored(tmp_path):
    """The flag off, /api/tts is the route it has always been, whatever a caller sends."""
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    from emori_adapter.hostapp import speech_api

    eng = _CountingPiper(tmp_path)
    app = FastAPI()
    speech_api.mount(app, tts=eng, stt=None)
    client = TestClient(app)
    assert client.get("/api/tts", params={"text": "Hi.", "cache_only": "1"}).status_code == 200
    assert eng.calls == [("Hi.", "en")]


@pytest.mark.parametrize("reads", [False, True])
def test_the_tts_route_schema_is_the_old_one_whatever_the_flag(tmp_path, reads):
    """/openapi.json lists /api/tts with text and lang only: cache_only is read from the
    query string, and only with the flag on, so the flag off serves the old schema."""
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    from emori_adapter.hostapp import speech_api

    app = FastAPI()
    speech_api.mount(app, tts=_CountingPiper(tmp_path), stt=None, cache_only_reads=reads)
    schema = TestClient(app).get("/openapi.json").json()
    params = schema["paths"]["/api/tts"]["get"]["parameters"]
    assert [p["name"] for p in params] == ["text", "lang"]


# --- the driver: end received --------------------------------------------------------


def _driver(*, early: bool, lang: str = "en"):
    from emori_adapter.robot.client import DryRunRobotClient

    d = drv.LiveDriver(DryRunRobotClient(), fiware_factory=None)
    d.early_summary = early
    moves: list[str] = []
    real = d.submit_legacy_motion

    def record(intents, **kw):
        moves.extend(str(getattr(i, "reason", "")) for i in intents)
        return real(intents, **kw)

    d.submit_legacy_motion = record
    d.start_session(drv.SessionInfo(session_id="s1", person_id="p1", lang=lang))
    return d, moves


def _stop(d):
    d.player.stop()
    d.player.join()


def _farewells(moves, which="farewell"):
    """One entry per farewell played: its first intent (authored bow or Pollen recording)."""

    return [m for m in moves if m.startswith(which)
            and not m.endswith(("(rest)", "(settle)"))]


def test_end_received_with_the_flag_off_changes_nothing():
    d, moves = _driver(early=False)
    try:
        d.on_utterance(d.stamp({"type": "pokamind_ai_utterance", "seq": 1, "text": "Hi."}))
        before = list(moves)
        out = d.on_end_progress({"type": "pokamind_session_end_progress", "step": "received"})
        assert out == {"ok": True, "ending": False}
        assert d.ending_at is None and d.end_acked_at is None and d.end_requested_at is None
        assert moves == before
        assert "end_received" not in d.counters
    finally:
        _stop(d)


def test_end_received_starts_the_ending_once():
    d, moves = _driver(early=True)
    try:
        d.on_utterance(d.stamp({"type": "pokamind_ai_utterance", "seq": 1, "text": "Hi."}))
        out = d.on_end_progress({"type": "pokamind_session_end_progress", "step": "received"})
        assert out["ok"] is True and out["ending"] is True
        assert out["ack"] == drv.ENDING_ACK["en"]["learner"]          # the frame's own end
        assert out["summary"] == drv.summary_sentences("en", None).spoken_text
        assert out["lang"] == "en"
        assert d.end_acked_at is not None and d.end_requested_at is not None
        assert d.tracker.active is True                               # still finalizing
        assert len(_farewells(moves)) == 1

        # A repeat, a later step, a junk step: nothing more is said or played.
        for step in ("received", "flushed", "overview", "failed", None):
            again = d.on_end_progress({"type": "pokamind_session_end_progress", "step": step})
            assert again == {"ok": True, "ending": False}
        assert d.counters["end_received"] == 1
        assert len(_farewells(moves)) == 1

        # The completion finalizes as before, without a second farewell.
        d.on_completed(d.stamp({"type": "pokamind_session_completed"}))
        assert d.tracker.active is False
        assert len(_farewells(moves)) == 1
        stats = d._last_finalized[3]
        assert stats["ending_spoken"] is True
        assert stats["spoken_summary"] == out["summary"]
        assert d.ending_at is None and d.end_acked_at is None
    finally:
        _stop(d)


@pytest.mark.parametrize("early", [False, True])
def test_after_end_received_a_late_sentence_does_not_move_over_the_farewell(early):
    """The frame's player may still be finishing a reply when it posts 'received'."""

    d, moves = _driver(early=early)
    try:
        d.on_utterance(d.stamp({"type": "pokamind_ai_utterance", "seq": 1,
                                "text": "Thanks for coming in today."}))
        d.on_end_progress({"type": "pokamind_session_end_progress", "step": "received"})
        after = len(moves)
        d.on_utterance(d.stamp({"type": "pokamind_ai_utterance", "seq": 2,
                                "text": "There is one more thing I wanted to say."}))
        d.on_tts_ended(d.stamp({"type": "pokamind_tts_ended"}))
        assert d.tracker.utterances == 2                     # still counted
        if early:
            assert moves[after:] == []                       # the farewell keeps the head
        else:
            assert moves[after:] != []                       # the flag off: as it always was
    finally:
        _stop(d)


def test_end_received_without_a_session_is_ignored():
    d, moves = _driver(early=True)
    try:
        d.on_completed(d.stamp({"type": "pokamind_session_completed"}))
        moves.clear()
        out = d.on_end_progress({"type": "pokamind_session_end_progress", "step": "received"})
        assert out == {"ok": True, "ending": False}
        assert moves == []
    finally:
        _stop(d)


def test_a_robot_side_end_is_acknowledged_as_the_robots():
    d, _ = _driver(early=True, lang="ca")
    ticker = drv.WatchdogTicker(d, tick_s=10.0, end_grace_s=12.0, end_grace_talked_s=150.0)
    try:
        d.on_utterance(d.stamp({"type": "pokamind_ai_utterance", "seq": 1, "text": "Hola."}))
        ticker._request_pokamind_end("watchdog_force_ends")
        out = d.on_end_progress({"type": "pokamind_session_end_progress", "step": "received"})
        assert out["ack"] == drv.ENDING_ACK["ca"]["robot"]
        assert out["lang"] == "ca"
    finally:
        _stop(d)


def test_the_finalize_without_the_flag_adds_nothing_to_its_stats():
    d, moves = _driver(early=False)
    try:
        d.on_completed(d.stamp({"type": "pokamind_session_completed"}))
        stats = d._last_finalized[3]
        assert not {"spoken_summary", "ending_spoken", "ending_ack"} & set(stats)
        assert len(_farewells(moves)) == 1
    finally:
        _stop(d)


# --- the watchdog: winding down, and the grace ---------------------------------------


@pytest.mark.parametrize("early", [False, True])
def test_a_robot_side_end_winds_down_only_with_the_flag(early):
    d, moves = _driver(early=early)
    ticker = drv.WatchdogTicker(d, tick_s=10.0, end_grace_s=12.0, end_grace_talked_s=150.0)
    try:
        ticker._request_pokamind_end("walkaway_ends")
        wound = [m for m in moves if m.startswith("winding down")]
        assert bool(wound) is early
        assert d.pop_cmd() == "end"
    finally:
        _stop(d)


def _grace_ticker(*, exchanged, acked=None, seen=None):
    fake = SimpleNamespace(tracker=SimpleNamespace(exchanged=exchanged),
                           end_acked_at=acked, frame_seen_at=seen, early_summary=True)
    return drv.WatchdogTicker(fake, tick_s=10.0, end_grace_s=12.0, end_grace_talked_s=150.0)


def test_the_grace_is_keyed_on_whether_the_frame_acknowledged():
    t0 = 1000.0
    # Acknowledged: Pokamind is finalizing, and keeps the long grace.
    acked = _grace_ticker(exchanged=True, acked=t0 + 1)
    assert not acked._end_overdue(t0 + 149, t0)
    assert acked._end_overdue(t0 + 150, t0)
    # Not acknowledged, frame silent since the request: 12 s, even after a conversation.
    dead = _grace_ticker(exchanged=True, seen=t0 - 5)
    assert not dead._end_overdue(t0 + 11.9, t0)
    assert dead._end_overdue(t0 + 12, t0)
    # Not acknowledged but still talking: 12 s from its LAST message...
    chatty = _grace_ticker(exchanged=True, seen=t0 + 100)
    assert not chatty._end_overdue(t0 + 111, t0)
    assert chatty._end_overdue(t0 + 112, t0)
    # ...and never later than without the flag.
    chatty.driver.frame_seen_at = t0 + 149.5
    assert chatty._end_overdue(t0 + 150, t0)
    quiet_session = _grace_ticker(exchanged=False, seen=t0 + 5)
    assert quiet_session._end_overdue(t0 + 12, t0)


class _AckOnEnter:
    """driver._lock, with an end acknowledgement landing just before the ticker gets it."""

    def __init__(self, inner, driver):
        self.inner, self.driver, self.armed = inner, driver, True

    def __enter__(self):
        self.inner.acquire()
        if self.armed:
            self.armed = False
            self.driver.end_acked_at = drv.time.monotonic()
        return self

    def __exit__(self, *exc):
        self.inner.release()
        return False


def _one_tick(ticker):
    waits = iter([False, True])
    ticker._stop = SimpleNamespace(wait=lambda _s: next(waits))
    ticker._run()


@pytest.mark.parametrize("ack_lands", [False, True])
def test_the_local_fallback_is_decided_again_under_the_lock(ack_lands):
    d, _ = _driver(early=True)
    ticker = drv.WatchdogTicker(d, tick_s=10.0, end_grace_s=12.0, end_grace_talked_s=150.0)
    try:
        d.on_utterance(d.stamp({"type": "pokamind_ai_utterance", "seq": 1, "text": "Hi."}))
        requested = drv.time.monotonic() - 20.0      # unacknowledged and 20 s quiet: overdue
        d.end_requested_at = requested
        if ack_lands:
            d._lock = _AckOnEnter(d._lock, d)
        _one_tick(ticker)
        if ack_lands:
            # The frame said 'received' first: it is finalizing, on the long grace now.
            assert d.tracker.active is True
            assert d.end_requested_at == requested
            assert d.counters["end_local_fallback"] == 0
        else:
            assert d.tracker.active is False
            assert d.counters["end_local_fallback"] == 1
    finally:
        _stop(d)


def test_the_frame_clock_only_runs_with_the_flag():
    d, _ = _driver(early=False)
    try:
        d.note_frame_message()
        assert d.frame_seen_at is None
        d.early_summary = True
        d.note_frame_message()
        assert d.frame_seen_at is not None
    finally:
        _stop(d)


# --- the server ------------------------------------------------------------------------


_BADGE = "EMORI:learner-01"


@pytest.fixture()
def _roster(tmp_path, monkeypatch):
    path = tmp_path / "roster.yaml"
    path.write_text(
        "course_id: emori-demo\n"
        "staff:\n"
        f'  "{_BADGE}":\n'
        "    student_id: learner-01\n"
        "    email: learner-01@example.org\n"
        '    name: "Test Learner"\n', encoding="utf-8")
    monkeypatch.setenv("EMORI_ROSTER", str(path))
    return path


class _CachedTts:
    """A Piper stand-in whose cache holds exactly ``cached``; never synthesizes for it."""

    available = True

    def __init__(self, tmp_path, cached=()):
        self.tmp_path = tmp_path
        self.cached = set(cached)
        self.synthesized: list[str] = []

    def _wav(self, name):
        out = self.tmp_path / f"{name}.wav"
        with wave.open(str(out), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x00\x00" * 160)
        return str(out)

    def has_cached(self, text, lang="en"):
        return all(p in self.cached for p in sentences(text))

    def cached_path(self, text, lang="en"):
        return self._wav("cached") if self.has_cached(text, lang) else None

    def synth_path(self, text, lang="en"):
        self.synthesized.append(text)
        return self._wav(f"synth_{len(self.synthesized)}")


def _kiosk(monkeypatch, tmp_path, *, early, cached=()):
    from starlette.testclient import TestClient

    from emori_adapter.hostapp import server
    from emori_adapter.robot.client import DryRunRobotClient
    from tests.test_session_start_deadline import _LeaseExtension, _RecordingMic

    monkeypatch.setattr(server, "DEMO", True)
    tts = _CachedTts(tmp_path, cached)
    ov = {"robot_client": DryRunRobotClient(), "fiware_factory": None,
          "idle": False, "watchdog": False, "gesture": False,
          "extension": _LeaseExtension(), "mic_profile": _RecordingMic(),
          "on_session_end": None, "tts": tts, "stt": None}
    if early is not None:
        ov["early_summary"] = early
    app = server._build_app(overrides=ov)
    client = TestClient(app)
    client.tts = tts
    return client


def _open(client) -> str:
    minted = client.post("/api/identify", json={"payload": _BADGE})
    assert minted.status_code == 200
    page = client.get(minted.json()["session_url"])
    assert page.status_code == 200
    return page.text


def _cycle(client, **payload):
    r = client.post("/api/cycle", json=payload)
    assert r.status_code == 200
    return r.json()


def _say(client, text, *, cache_only=True, lang="en"):
    params = {"text": text, "lang": lang}
    if cache_only:
        params["cache_only"] = "1"
    return client.get("/api/tts", params=params).status_code


def test_flag_off_the_server_relays_the_end_chain_and_keeps_the_interlock(
        monkeypatch, tmp_path, _roster):
    from emori_adapter.hostapp import pages

    client = _kiosk(monkeypatch, tmp_path, early=None, cached=drv.ending_lines("en"))
    with client:
        page = _open(client)
        assert "cache_only" not in page and "function finish(d){ if(over)" in page
        assert pages.SESSION_HTML_EARLY_SUMMARY != pages.SESSION_HTML
        _cycle(client, type="pokamind_ai_utterance", seq=1, text="Hello.")
        assert _cycle(client, type="pokamind_session_end_progress", step="received") == \
            {"ok": True, "relayed": "pokamind_session_end_progress"}
        assert _say(client, drv.ENDING_ACK["en"]["learner"]) == 409
        done = _cycle(client, type="pokamind_session_completed")
        assert set(done) == {"ok", "completed", "summary", "summary_tts_url", "next_url",
                             "avg_engagement", "dominant_style"}


def test_flag_on_end_received_releases_the_speaker_but_not_the_session(
        monkeypatch, tmp_path, _roster):
    from emori_adapter.hostapp import pages

    client = _kiosk(monkeypatch, tmp_path, early=True, cached=drv.ending_lines("en"))
    with client:
        page = _open(client)
        assert "cache_only=1" in page and "function finish(d,p){" in page
        glue = client.app.state.glue
        _cycle(client, type="pokamind_ai_utterance", seq=1, text="Hello.")
        assert glue.live_session() is True
        assert _say(client, drv.ENDING_ACK["en"]["learner"]) == 409   # roleplay still live

        ending = _cycle(client, type="pokamind_session_end_progress", step="received")
        assert ending["ending"] is True
        line = ending["ack"] + " " + ending["summary"]
        assert glue.live_session() is True                            # add-ons see no change
        assert _say(client, line) == 200
        assert _say(client, "Something never rendered.") == 404
        assert client.tts.synthesized == []

        again = _cycle(client, type="pokamind_session_end_progress", step="received")
        assert again == {"ok": True, "ending": False}
        assert glue.live_session() is True

        done = _cycle(client, type="pokamind_session_completed")
        assert done["completed"] is True
        assert done["spoken_summary"] == ending["summary"]
        assert done["lang"] == "en"
        assert glue.live_session() is False
        assert pages.SESSION_HTML_EARLY_SUMMARY.count("cache_only") >= 1


def test_flag_on_home_after_a_local_finalize_carries_the_summary(
        monkeypatch, tmp_path, _roster):
    client = _kiosk(monkeypatch, tmp_path, early=True)
    with client:
        _open(client)
        driver = client.app.state.driver
        _cycle(client, type="pokamind_ai_utterance", seq=1, text="Hello.")
        ticker = drv.WatchdogTicker(driver, tick_s=10.0, end_grace_s=12.0,
                                    end_grace_talked_s=150.0)
        ticker._request_pokamind_end("walkaway_ends")
        assert client.get("/api/pending-cmd").json()["cmd"] == "end"
        with driver._lock:                                # the frame never answered
            driver._finalize_locked(results=None, end_reason="end_local_fallback")
        home = client.get("/api/pending-cmd").json()
        assert home["cmd"] == "home"
        assert home["ack"] == drv.ENDING_ACK["en"]["robot"]
        assert home["summary"] == drv.summary_sentences("en", None).spoken_text
        assert home["lang"] == "en" and home["spoken"] is False


def test_flag_off_home_is_the_bare_verb(monkeypatch, tmp_path, _roster):
    client = _kiosk(monkeypatch, tmp_path, early=None)
    with client:
        _open(client)
        driver = client.app.state.driver
        _cycle(client, type="pokamind_ai_utterance", seq=1, text="Hello.")
        with driver._lock:
            driver._finalize_locked(results=None, end_reason="end_local_fallback")
        home = client.get("/api/pending-cmd").json()
        assert set(home) == {"cmd", "tt_rev"} and home["cmd"] == "home"


# --- the session page, RUN: a replay of the server's own answers ---------------------

node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

# A virtual clock: every page timer runs when the replay ADVANCES time, so a 5 s retire and
# a 30 s cap are asserted to the millisecond without waiting for them. Fetches are answered
# from the spec (the server's recorded answers); every /api/tts request, every audio play,
# the frame's src and the navigation are recorded with the virtual time they happened at.
_REPLAY = r"""
const fs=require('fs'), vm=require('vm');
const script=fs.readFileSync(process.argv[2],'utf8');
const spec=JSON.parse(fs.readFileSync(process.argv[3],'utf8'));
const out={tts:[],plays:[],ends:[],frame:[],href:null,hrefAt:null,threw:[],cycles:[],
  completedBodies:[]};
let now=0, seq=0; const timers=[];
global.setTimeout=(fn,ms)=>{ const t={id:++seq,at:now+Math.max(0,+ms||0),fn,every:0};
  timers.push(t); return t.id; };
global.setInterval=(fn,ms)=>{ const t={id:++seq,at:now+Math.max(1,+ms||1),fn,
  every:Math.max(1,+ms||1)}; timers.push(t); return t.id; };
global.clearTimeout=global.clearInterval=(id)=>{
  const i=timers.findIndex(t=>t.id===id); if(i>=0) timers.splice(i,1); };
const base=Date.now(); Date.now=()=>base+now;
const flush=async()=>{ for(let i=0;i<25;i++) await new Promise(r=>setImmediate(r)); };
async function advance(ms){ const end=now+ms;
  for(;;){ let next=null; for(const t of timers) if(t.at<=end&&(!next||t.at<next.at)) next=t;
    if(!next) break; now=next.at;
    if(next.every) next.at=now+next.every; else timers.splice(timers.indexOf(next),1);
    try{ await next.fn(); }catch(e){ out.threw.push(String((e&&e.message)||e)); }
    await flush(); }
  now=end; }
const el=(tag)=>{ const o={textContent:'',style:{},attrs:{},appendChild(){},
  addEventListener(){},setAttribute(k,v){this.attrs[k]=v;},removeAttribute(){},load(){},
  pause(){},getContext(){ return {}; }};
  if(tag==='iframe'){ let src=''; Object.defineProperty(o,'src',{get(){return src;},
    set(v){ src=String(v); out.frame.push({src:src,at:now}); }}); }
  return o; };
global.status={_t:'',get textContent(){return this._t;},set textContent(v){this._t=String(v);}};
global.stage={appendChild(){}};
global.document={createElement:(t)=>el(t),getElementById:()=>el(),addEventListener(){},
  querySelectorAll:()=>[],body:el()};
global.location={search:'?sso=https://sso.test/auth/partner-callback/emori-robot',
  get href(){return out.href;},
  set href(v){ if(out.href===null){ out.href=String(v); out.hrefAt=now; } }};
const listeners={};
global.addEventListener=(t,fn)=>{ (listeners[t]=listeners[t]||[]).push(fn); };
global.window=global;
const pending=(spec.pending||[]).slice();
const resp=(st,json,blob)=>Promise.resolve({ok:st===200,status:st,json:async()=>json,
  blob:async()=>blob});
global.fetch=(url,opts)=>{ url=String(url); let body=null;
  try{ body=(opts&&opts.body)?JSON.parse(opts.body):null; }catch(e){}
  const path=url.split('?')[0];
  if(path==='/api/cycle'){ out.cycles.push({type:body&&body.type,at:now});
    if(body&&body.type==='pokamind_session_completed') out.completedBodies.push(body);
    const key=(body&&body.type)+(body&&body.step?':'+body.step:'');
    const ans=(spec.cycle||{})[key]||{ok:true,relayed:body&&body.type};
    return resp(200,ans,{}); }
  if(path==='/api/pending-cmd'){
    const ans=pending.length&&pending[0].at<=now?pending.shift().answer:
      (spec.sticky&&spec.sticky.at<=now?spec.sticky.answer:{cmd:null,tt_rev:0});
    return resp(200,ans,{}); }
  if(path==='/api/tts'){ const q=new URLSearchParams(url.split('?')[1]||'');
    const r={text:q.get('text'),lang:q.get('lang'),cacheOnly:q.get('cache_only')==='1',at:now};
    out.tts.push(r);
    const st=r.cacheOnly?(spec.cacheStatus||200):(spec.ttsStatus||200);
    return resp(st,{},{text:r.text}); }
  return resp(200,{},{}); };
global.speechSynthesis={cancel(){},getVoices(){ return spec.voices?[{}]:[]; },
  speak(u){ out.plays.push({text:u.text,at:now,browser:true});
    setTimeout(()=>{ if(u.onend) u.onend(); },spec.audioMs||2000); }};
global.SpeechSynthesisUtterance=function(t){ this.text=t; };
global.URL={createObjectURL:(b)=>'blob:'+((b&&b.text)||''),revokeObjectURL(){}};
// feedback_v1: a voiced clip is an ArrayBuffer carrying its tag into its Blob and blob: URL,
// so its play is recorded by tag, as a /api/tts line is by its text. A step lists a clip as
// {bytes, type, tag}; it is made an ArrayBuffer here, as the frame's postMessage delivers it.
global.Blob=function(parts,opts){ this.type=(opts&&opts.type)||'';
  this.text=(parts&&parts[0]&&parts[0].__tag)||''; };
const withClips=(m)=>{ if(!m||!Array.isArray(m.feedback_audio)) return m;
  return Object.assign({},m,{feedback_audio:m.feedback_audio.map(c=>{
    if(!c||typeof c.bytes!=='number') return c;
    const ab=new ArrayBuffer(c.bytes); ab.__tag=c.tag||''; return {audio:ab,type:c.type}; })}); };
global.Audio=function(src){ const a=el(); a.src=String(src||''); a.paused=false;
  a.play=()=>{ out.plays.push({text:a.src.slice(5),at:now});
    setTimeout(()=>{ if(!a.paused&&a.onended){ out.ends.push({text:a.src.slice(5),at:now});
      a.onended(); } },spec.audioMs||2000);
    return Promise.resolve(); };
  a.pause=()=>{ a.paused=true; };
  return a; };
vm.runInThisContext(script);
(async()=>{
  await flush();
  for(const step of spec.steps){
    if(typeof step==='number'){ await advance(step); continue; }
    for(const fn of (listeners['message']||[])){
      try{ fn({data:withClips(step),origin:'https://app.pokamind.test'}); }
      catch(e){ out.threw.push(String((e&&e.message)||e)); } }
    await flush(); }
  console.log(JSON.stringify(out));
})().catch(e=>{ console.error((e&&e.stack)||String(e)); process.exit(3); });
"""


def _replay(tmp_path, page: str, steps: list, **spec) -> dict:
    body = page[page.index("<script>") + len("<script>"):page.rindex("</script>")]
    script = tmp_path / "session.js"
    script.write_text(body, encoding="utf-8")
    spec_file = tmp_path / "replay.json"
    spec_file.write_text(json.dumps({"steps": steps, **spec}), encoding="utf-8")
    harness = tmp_path / "replay.js"
    harness.write_text(_REPLAY, encoding="utf-8")
    run = subprocess.run(
        [shutil.which("node"), harness.as_posix(), script.as_posix(), spec_file.as_posix()],
        capture_output=True, text=True, encoding="utf-8", timeout=300)
    assert run.returncode == 0, run.stderr
    report = json.loads(run.stdout)
    assert report["threw"] == []
    return report


_UTTERANCE = {"type": "pokamind_ai_utterance", "seq": 1, "text": "Hello."}
_RECEIVED = {"type": "pokamind_session_end_progress", "step": "received"}
_COMPLETED = {"type": "pokamind_session_completed"}
_FAILED = {"type": "pokamind_session_completed", "status": "failed"}


def _recorded_end_chain(monkeypatch, tmp_path, *, failed=False):
    """Drive the REAL server through watchdog end -> end received -> completion.

    Returns the served page and the server's answers, which the page replay is then fed.
    """

    client = _kiosk(monkeypatch, tmp_path, early=True, cached=drv.ending_lines("en"))
    with client:
        page = _open(client)
        driver = client.app.state.driver
        live = client.app.state.glue.live_session
        moves: list[str] = []
        real = driver.submit_legacy_motion
        driver.submit_legacy_motion = lambda intents, **kw: (
            moves.extend(str(getattr(i, "reason", "")) for i in intents), real(intents, **kw))[1]
        _cycle(client, **_UTTERANCE)
        ticker = drv.WatchdogTicker(driver, tick_s=10.0, end_grace_s=12.0,
                                    end_grace_talked_s=150.0)
        ticker._request_pokamind_end("watchdog_force_ends")
        end_cmd = client.get("/api/pending-cmd").json()
        assert end_cmd["cmd"] == "end"
        states = [live()]
        received = _cycle(client, **_RECEIVED)
        states.append(live())
        completed = _cycle(client, **(_FAILED if failed else _COMPLETED))
        states.append(live())
    assert states == [True, True, False]           # glue.live_session through the chain
    assert sum(1 for m in moves if m.startswith("winding down")) == 2   # nod + its return
    assert len(_farewells(moves, "farewell (end received)")) == 1
    assert _farewells(moves, "farewell (session end)") == []
    return page, end_cmd, received, completed


def _spoken(report):
    return [p["text"] for p in report["plays"]]


@node
def test_replay_watchdog_end_then_received_then_completion_says_it_once(
        monkeypatch, tmp_path, _roster):
    page, end_cmd, received, completed = _recorded_end_chain(monkeypatch, tmp_path)
    assert received["ack"] == drv.ENDING_ACK["en"]["robot"]
    line = received["ack"] + " " + received["summary"]

    report = _replay(tmp_path, page, [
        _UTTERANCE, 1000,
        _RECEIVED, 4000,          # the 2 s line is over long before the results arrive
        _COMPLETED, 7000,
    ], cycle={"pokamind_session_end_progress:received": received,
              "pokamind_session_completed": completed},
       pending=[{"at": 500, "answer": end_cmd}], audioMs=2000)

    ending = [t for t in report["tts"] if t["at"] >= 1000]
    assert ending == [{"text": line, "lang": "en", "cacheOnly": True, "at": 1000}]
    assert _spoken(report).count(line) == 1
    assert sum(received["ack"] in t for t in _spoken(report)) == 1
    assert sum(received["summary"] in t for t in _spoken(report)) == 1
    assert [t for t in report["tts"] if t["at"] >= 5000] == []    # the completion is quiet
    # The frame keeps 5 s after a successful completion; the page leaves 600 ms later.
    assert report["frame"][-1] == {"src": "about:blank", "at": 5000 + 5000}
    assert report["href"] == "/" and report["hrefAt"] == 5000 + 5000 + 600


@node
def test_replay_a_long_line_is_finished_before_the_page_leaves(monkeypatch, tmp_path, _roster):
    page, end_cmd, received, completed = _recorded_end_chain(monkeypatch, tmp_path)

    report = _replay(tmp_path, page, [_UTTERANCE, 1000, _RECEIVED, 4000, _COMPLETED, 12000],
                     cycle={"pokamind_session_end_progress:received": received,
                            "pokamind_session_completed": completed},
                     audioMs=9000)
    assert report["ends"] == [{"text": received["ack"] + " " + received["summary"],
                               "at": 1000 + 9000}]
    assert report["hrefAt"] == 10000 + 600


@node
def test_replay_a_failed_completion_retires_the_frame_at_once(monkeypatch, tmp_path, _roster):
    page, end_cmd, received, completed = _recorded_end_chain(monkeypatch, tmp_path,
                                                             failed=True)

    report = _replay(tmp_path, page, [_UTTERANCE, 1000, _RECEIVED, 4000, _FAILED, 3000],
                     cycle={"pokamind_session_end_progress:received": received,
                            "pokamind_session_completed": completed},
                     audioMs=2000)
    assert len([t for t in report["tts"] if t["at"] >= 1000]) == 1          # not twice
    assert report["frame"][-1] == {"src": "about:blank", "at": 5000}
    assert report["hrefAt"] == 5000 + 600


@node
def test_replay_a_done_step_retires_the_frame_without_the_wait(monkeypatch, tmp_path,
                                                               _roster):
    page, end_cmd, received, completed = _recorded_end_chain(monkeypatch, tmp_path)
    done = {"type": "pokamind_session_end_progress", "step": "done"}

    report = _replay(tmp_path, page, [_UTTERANCE, 1000, _RECEIVED, 4000, _COMPLETED, 1000,
                                      done, 3000],
                     cycle={"pokamind_session_end_progress:received": received,
                            "pokamind_session_completed": completed},
                     audioMs=2000)
    assert report["frame"][-1] == {"src": "about:blank", "at": 6000}
    assert report["hrefAt"] == 6600


@node
def test_replay_a_cache_miss_says_the_cached_completion_line(monkeypatch, tmp_path, _roster):
    from emori_adapter.hostapp import pages

    page, end_cmd, received, completed = _recorded_end_chain(monkeypatch, tmp_path)
    report = _replay(tmp_path, page, [_UTTERANCE, 1000, _RECEIVED, 4000, _COMPLETED, 7000],
                     cycle={"pokamind_session_end_progress:received": received,
                            "pokamind_session_completed": completed},
                     cacheStatus=404, audioMs=2000)
    ending = [(t["text"], t["cacheOnly"]) for t in report["tts"] if t["at"] >= 1000]
    over = pages.UI_STRINGS["en"]["session_over"]
    assert ending == [(received["ack"] + " " + received["summary"], True), (over, False)]
    assert _spoken(report)[-1] == over


@node
def test_replay_a_robot_finalize_speaks_the_summary_on_the_way_home(monkeypatch, tmp_path,
                                                                    _roster):
    client = _kiosk(monkeypatch, tmp_path, early=True)
    with client:
        page = _open(client)
        driver = client.app.state.driver
        _cycle(client, **_UTTERANCE)
        drv.WatchdogTicker(driver, tick_s=10.0)._request_pokamind_end("walkaway_ends")
        end_cmd = client.get("/api/pending-cmd").json()
        with driver._lock:
            driver._finalize_locked(results=None, end_reason="end_local_fallback")
        home = client.get("/api/pending-cmd").json()

    report = _replay(tmp_path, page, [_UTTERANCE, 20000],
                     pending=[{"at": 300, "answer": end_cmd}],
                     sticky={"at": 12000, "answer": home}, audioMs=3000)
    ending = [t for t in report["tts"] if t["at"] >= 12000]
    assert [t["text"] for t in ending] == [home["ack"] + " " + home["summary"]]
    assert ending[0]["cacheOnly"] is True
    assert report["frame"][-1]["src"] == "about:blank"
    first = ending[0]["at"]
    assert report["hrefAt"] == first + 3000 + 600


@node
def test_replay_home_speaks_an_ending_the_page_never_received(monkeypatch, tmp_path,
                                                              _roster):
    """The server handed the ending out ('spoken'), but that answer never reached this page:
    it is said on the way home rather than not at all, and only once."""

    client = _kiosk(monkeypatch, tmp_path, early=True)
    with client:
        page = _open(client)
        driver = client.app.state.driver
        _cycle(client, **_UTTERANCE)
        assert _cycle(client, **_RECEIVED)["ending"] is True       # answer lost on the way
        with driver._lock:
            driver._finalize_locked(results=None, end_reason="end_local_fallback")
        home = client.get("/api/pending-cmd").json()
    assert home["spoken"] is True and home["summary"]

    report = _replay(tmp_path, page, [_UTTERANCE, 20000],
                     sticky={"at": 12000, "answer": home}, audioMs=3000)
    ending = [t for t in report["tts"] if t["at"] >= 12000]
    assert [(t["text"], t["cacheOnly"]) for t in ending] == \
        [(home["ack"] + " " + home["summary"], True)]
    assert report["hrefAt"] == ending[0]["at"] + 3000 + 600


@node
def test_replay_no_browser_voice_ends_the_line_at_once(monkeypatch, tmp_path, _roster):
    client = _kiosk(monkeypatch, tmp_path, early=True)
    with client:
        page = _open(client)
        driver = client.app.state.driver
        _cycle(client, **_UTTERANCE)
        with driver._lock:
            driver._finalize_locked(results=None, end_reason="end_local_fallback")
        home = client.get("/api/pending-cmd").json()

    report = _replay(tmp_path, page, [_UTTERANCE, 3000], sticky={"at": 1000, "answer": home},
                     cacheStatus=503, ttsStatus=503, voices=0)
    assert report["plays"] == []
    served = min(t["at"] for t in report["tts"] if t["cacheOnly"])
    assert report["hrefAt"] == served + 600


@node
def test_the_flag_off_page_is_untouched_by_the_end_chain(tmp_path, monkeypatch, _roster):
    """The same replay against the page the kiosk has always served: nothing said early."""

    client = _kiosk(monkeypatch, tmp_path, early=None)
    with client:
        page = _open(client)
        _cycle(client, **_UTTERANCE)
        relayed = _cycle(client, **_RECEIVED)
        completed = _cycle(client, **_COMPLETED)

    report = _replay(tmp_path, page, [_UTTERANCE, 1000, _RECEIVED, 4000, _COMPLETED, 40000],
                     cycle={"pokamind_session_end_progress:received": relayed,
                            "pokamind_session_completed": completed}, audioMs=2000)
    ending = [t for t in report["tts"] if t["at"] >= 1000]
    assert [(t["text"], t["cacheOnly"], t["at"]) for t in ending] == \
        [(completed["summary"], False, 5000)]
    assert all(f["src"] != "about:blank" for f in report["frame"])
    assert report["hrefAt"] == 5000 + 2000 + 800


def test_the_page_variant_is_derived_and_flag_off_is_untouched():
    from emori_adapter.hostapp import pages

    on, off = pages.SESSION_HTML_EARLY_SUMMARY, pages.SESSION_HTML
    for old, new in pages._EARLY_SUMMARY_EDITS:
        assert off.count(old) == 1 and on.count(new) >= 1
    assert "cache_only" not in off and "retireFrame" not in off
    assert pages._early_summary_page(off) == on
    with pytest.raises(RuntimeError):
        pages._early_summary_page(off.replace("let over=false;", "let over = false;"))


def test_note_frame_message_needs_a_live_session():
    d, _ = _driver(early=True)
    try:
        d.on_completed(d.stamp({"type": "pokamind_session_completed"}))
        d.frame_seen_at = None
        d.note_frame_message()
        assert d.frame_seen_at is None
    finally:
        _stop(d)


def test_the_ending_state_resets_for_the_next_learner():
    d, _ = _driver(early=True)
    try:
        d.on_end_progress({"type": "pokamind_session_end_progress", "step": "received"})
        assert d.ending_at is not None
        d.start_session(drv.SessionInfo(session_id="s2", person_id="p2", lang="en"))
        assert (d.ending_at, d.end_acked_at, d.frame_seen_at) == (None, None, None)
        assert d._farewell_done is False
        assert d.on_end_progress({"type": "pokamind_session_end_progress",
                                  "step": "received"})["ending"] is True
    finally:
        _stop(d)
