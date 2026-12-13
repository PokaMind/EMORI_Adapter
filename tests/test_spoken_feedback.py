"""feedback_v1: the robot speaks THIS session's own feedback at the end (EMORI_SPOKEN_FEEDBACK).

The Pokamind frame of a robot whose fleet record lists ``feedback_v1`` says on its end
progress that the feedback is coming (``fb: true``), voices the feedback in the robot's
coaching voice, and sends the clips with its completion (``feedback_audio``). The robot says
"one moment" where it used to say its pre-rendered summary, and its page plays the clips
after that line; the summary is said in their place if none come. A frame without the tuning
never sends ``fb``, so such a robot ends exactly as before.
"""

import pytest

from emori_adapter.hostapp import driver as drv
from emori_adapter.hostapp.speech_api import sentences
from tests import test_early_summary as es
from tests.test_early_summary import _roster  # noqa: F401  (fixture)

_RECEIVED_FB = {"type": "pokamind_session_end_progress", "step": "received", "fb": True}
_RESULTS = {"session_analysis": "STRENGTHS:\n- You listened.", "performance_scores": None,
            "spoken_feedback": ["You listened well.", "Next time, agree on a next step."]}
_CLIPS = [{"bytes": 4000, "type": "audio/wav", "tag": "fb1"},
          {"bytes": 4000, "type": "audio/wav", "tag": "fb2"}]
_COMPLETED_FB = {"type": "pokamind_session_completed", "status": "completed",
                 "results": _RESULTS, "feedback_audio": _CLIPS}


@pytest.fixture(autouse=True)
def _switch_unset(monkeypatch):
    monkeypatch.delenv("EMORI_SPOKEN_FEEDBACK", raising=False)


# --- the switch and the line -------------------------------------------------------------

@pytest.mark.parametrize("raw,on", [(None, True), ("1", True), ("", True), ("0", False),
                                    ("false", False), ("no", False), ("off", False)])
def test_the_switch_is_on_unless_it_is_turned_off(monkeypatch, raw, on):
    if raw is not None:
        monkeypatch.setenv("EMORI_SPOKEN_FEEDBACK", raw)
    assert drv.spoken_feedback_enabled() is on


@pytest.mark.parametrize("lang", ["en", "ca"])
def test_the_hold_line_is_one_pre_rendered_sentence(lang):
    hold = drv.FEEDBACK_HOLD[lang]
    assert sentences(hold) == [hold]
    lines = drv.ending_lines(lang)
    assert hold in lines
    for kind in ("gesture", "robot", "learner", "ai"):
        # ack + hold, the line the page asks for, is a join of cached sentences.
        assert set(sentences(drv.ending_ack(lang, kind) + " " + hold)) <= set(lines)


# --- the driver's answer to 'received' -----------------------------------------------------

def test_fb_says_one_moment_and_hands_the_summary_over_as_the_fallback():
    d, moves = es._driver(early=True)
    try:
        d.on_utterance(d.stamp({"type": "pokamind_ai_utterance", "seq": 1, "text": "Hi."}))
        summary = d.tracker.preview()["spoken_summary"]
        out = d.on_end_progress(dict(_RECEIVED_FB))
        assert out == {"ok": True, "ending": True, "ack": drv.ENDING_ACK["en"]["learner"],
                       "summary": drv.FEEDBACK_HOLD["en"], "lang": "en",
                       "feedback": True, "fallback": summary}
        assert d.counters["end_received_feedback"] == 1
        # The ending itself starts exactly as without feedback: once, with the farewell.
        assert d.ending_at is not None
        assert len(es._farewells(moves, "farewell (end received)")) == 1
        assert d.on_end_progress(dict(_RECEIVED_FB)) == {"ok": True, "ending": False}
    finally:
        es._stop(d)


def test_the_hold_line_follows_the_session_language():
    d, _ = es._driver(early=True, lang="ca")
    try:
        out = d.on_end_progress(dict(_RECEIVED_FB))
        assert out["summary"] == drv.FEEDBACK_HOLD["ca"] and out["lang"] == "ca"
    finally:
        es._stop(d)


@pytest.mark.parametrize("fb", ["true", 1, "1", None, False, [True]])
def test_only_a_real_true_is_fb(fb):
    d, _ = es._driver(early=True)
    try:
        msg = {"type": "pokamind_session_end_progress", "step": "received"}
        if fb is not None:
            msg["fb"] = fb
        out = d.on_end_progress(msg)
        assert "feedback" not in out and "fallback" not in out
        assert out["summary"] == d.tracker.preview()["spoken_summary"]
        assert "end_received_feedback" not in d.counters
    finally:
        es._stop(d)


def test_the_robot_side_switch_off_ignores_fb(monkeypatch):
    monkeypatch.setenv("EMORI_SPOKEN_FEEDBACK", "0")
    d, _ = es._driver(early=True)
    try:
        assert d.spoken_feedback is False
        out = d.on_end_progress(dict(_RECEIVED_FB))
        assert "feedback" not in out
        assert out["summary"] == d.tracker.preview()["spoken_summary"]
    finally:
        es._stop(d)


def test_fb_without_the_early_summary_changes_nothing():
    d, moves = es._driver(early=False)
    try:
        before = list(moves)
        assert d.on_end_progress(dict(_RECEIVED_FB)) == {"ok": True, "ending": False}
        assert moves == before
    finally:
        es._stop(d)


# --- the real server, recorded -------------------------------------------------------------

def _recorded_fb_chain(monkeypatch, tmp_path, *, off=False):
    """The REAL server through utterance -> received(fb) -> completion with feedback.

    Returns the served page and the server's two answers, which the page replay is fed.
    """

    if off:
        monkeypatch.setenv("EMORI_SPOKEN_FEEDBACK", "0")
    client = es._kiosk(monkeypatch, tmp_path, early=True, cached=drv.ending_lines("en"))
    with client:
        page = es._open(client)
        es._cycle(client, **es._UTTERANCE)
        received = es._cycle(client, **_RECEIVED_FB)
        # The page takes the audio off before it relays the completion.
        completed = es._cycle(client, **{k: v for k, v in _COMPLETED_FB.items()
                                         if k != "feedback_audio"})
    return page, received, completed


def test_the_server_answers_carry_the_hold_line_and_the_switch(monkeypatch, tmp_path, _roster):
    page, received, completed = _recorded_fb_chain(monkeypatch, tmp_path)
    assert received["summary"] == drv.FEEDBACK_HOLD["en"] and received["feedback"] is True
    assert received["fallback"] and received["fallback"] == completed["spoken_summary"]
    assert completed["completed"] is True and completed["feedback"] is True
    assert "takeFeedback" in page and "feedback_audio" in page


def test_the_server_says_when_the_robot_side_switch_is_off(monkeypatch, tmp_path, _roster):
    page, received, completed = _recorded_fb_chain(monkeypatch, tmp_path, off=True)
    assert "feedback" not in received
    assert completed["feedback"] is False


# --- the session page, RUN (tests/test_early_summary.py's replay) --------------------------

def _cycles(received, completed):
    return {"pokamind_session_end_progress:received": received,
            "pokamind_session_completed": completed}


def _at(report, text):
    return [p["at"] for p in report["plays"] if p["text"] == text]


@es.node
def test_replay_one_moment_then_the_sessions_own_feedback(monkeypatch, tmp_path, _roster):
    page, received, completed = _recorded_fb_chain(monkeypatch, tmp_path)
    hold = received["ack"] + " " + received["summary"]

    report = es._replay(tmp_path, page, [es._UTTERANCE, 1000, _RECEIVED_FB, 4000,
                                         _COMPLETED_FB, 12000],
                        cycle=_cycles(received, completed), audioMs=2000)

    assert es._spoken(report) == [hold, "fb1", "fb2"]
    assert _at(report, hold) == [1000]
    assert _at(report, "fb1") == [5000] and _at(report, "fb2") == [7000]
    # Only "one moment" went through /api/tts; the summary was never said.
    assert [t["text"] for t in report["tts"] if t["at"] >= 1000] == [hold]
    # The audio never reaches /api/cycle.
    assert len(report["completedBodies"]) == 1
    assert "feedback_audio" not in report["completedBodies"][0]
    assert report["completedBodies"][0]["results"]["spoken_feedback"] == _RESULTS["spoken_feedback"]
    # The frame retires 5 s after the completion; the page leaves 600 ms after that.
    assert report["frame"][-1] == {"src": "about:blank", "at": 10000}
    assert report["hrefAt"] == 10600


@es.node
def test_replay_the_feedback_waits_for_one_moment_to_finish(monkeypatch, tmp_path, _roster):
    page, received, completed = _recorded_fb_chain(monkeypatch, tmp_path)
    hold = received["ack"] + " " + received["summary"]

    # The completion lands while "one moment" (6 s) is still being said.
    report = es._replay(tmp_path, page, [es._UTTERANCE, 1000, _RECEIVED_FB, 2000,
                                         _COMPLETED_FB, 30000],
                        cycle=_cycles(received, completed), audioMs=6000)
    assert es._spoken(report) == [hold, "fb1", "fb2"]
    assert _at(report, "fb1") == [7000] and _at(report, "fb2") == [13000]
    assert report["hrefAt"] == 19000 + 600


@es.node
def test_replay_no_clips_says_the_summary_after_one_moment(monkeypatch, tmp_path, _roster):
    page, received, completed = _recorded_fb_chain(monkeypatch, tmp_path)
    hold = received["ack"] + " " + received["summary"]
    bare = {k: v for k, v in _COMPLETED_FB.items() if k != "feedback_audio"}

    report = es._replay(tmp_path, page, [es._UTTERANCE, 1000, _RECEIVED_FB, 4000, bare, 12000],
                        cycle=_cycles(received, completed), audioMs=2000)
    assert es._spoken(report) == [hold, completed["spoken_summary"]]
    assert [(t["text"], t["cacheOnly"]) for t in report["tts"] if t["at"] >= 5000] == \
        [(completed["spoken_summary"], True)]


@es.node
def test_replay_junk_clips_are_not_played(monkeypatch, tmp_path, _roster):
    page, received, completed = _recorded_fb_chain(monkeypatch, tmp_path)
    junk = dict(_COMPLETED_FB, feedback_audio=[
        {"bytes": 10, "type": "audio/wav", "tag": "tiny"},
        {"bytes": 4000, "type": "text/html", "tag": "html"},
        "not a clip", None])

    report = es._replay(tmp_path, page, [es._UTTERANCE, 1000, _RECEIVED_FB, 4000, junk, 12000],
                        cycle=_cycles(received, completed), audioMs=2000)
    assert es._spoken(report)[-1] == completed["spoken_summary"]
    assert not {"tiny", "html"} & set(es._spoken(report))


@es.node
def test_replay_no_completion_in_time_says_the_summary_once(monkeypatch, tmp_path, _roster):
    page, received, completed = _recorded_fb_chain(monkeypatch, tmp_path)
    hold = received["ack"] + " " + received["summary"]

    report = es._replay(tmp_path, page, [es._UTTERANCE, 1000, _RECEIVED_FB, 50000,
                                         _COMPLETED_FB, 12000],
                        cycle=_cycles(received, completed), audioMs=2000)
    # 45 s after the end: the summary in place of the feedback; a late one is not played.
    assert es._spoken(report) == [hold, received["fallback"]]
    assert _at(report, received["fallback"]) == [1000 + 45000]
    assert report["hrefAt"] == 51000 + 5000 + 600


@es.node
def test_replay_robot_switch_off_plays_no_clips(monkeypatch, tmp_path, _roster):
    page, received, completed = _recorded_fb_chain(monkeypatch, tmp_path, off=True)
    line = received["ack"] + " " + received["summary"]

    report = es._replay(tmp_path, page, [es._UTTERANCE, 1000, _RECEIVED_FB, 4000,
                                         _COMPLETED_FB, 12000],
                        cycle=_cycles(received, completed), audioMs=2000)
    assert received["summary"] == completed["spoken_summary"]      # today's summary
    assert es._spoken(report) == [line]


@es.node
def test_replay_a_lost_received_answer_plays_the_clips_at_the_completion(
        monkeypatch, tmp_path, _roster):
    page, received, completed = _recorded_fb_chain(monkeypatch, tmp_path)

    report = es._replay(tmp_path, page, [es._UTTERANCE, 1000, _RECEIVED_FB, 4000,
                                         _COMPLETED_FB, 12000],
                        cycle={"pokamind_session_completed": completed}, audioMs=2000)
    assert es._spoken(report) == ["fb1", "fb2"]
    assert _at(report, "fb1") == [5000]


@es.node
def test_replay_home_after_one_moment_says_the_summary(monkeypatch, tmp_path, _roster):
    page, received, completed = _recorded_fb_chain(monkeypatch, tmp_path)
    hold = received["ack"] + " " + received["summary"]
    home = {"cmd": "home", "tt_rev": 0, "summary": received["fallback"],
            "ack": received["ack"], "lang": "en", "spoken": True}

    report = es._replay(tmp_path, page, [es._UTTERANCE, 1000, _RECEIVED_FB, 30000],
                        cycle=_cycles(received, completed), audioMs=2000,
                        pending=[{"at": 20000, "answer": home}])
    assert es._spoken(report) == [hold, received["fallback"]]
    assert report["href"] == "/"
