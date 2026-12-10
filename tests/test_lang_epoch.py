"""EMORI_LANG_EPOCH: a language reload reaches only a landing page in the old language.

The language switch queues ``reload`` in the single pending-cmd slot. Switched while the
kiosk is on /session (a summary playing), the verb waits there, and the NEXT landing page
-- rendered after the switch, already in the new language -- used to find it and reload for
nothing, throwing away a badge it had just read. With the flag on, the page says which
language it was rendered in (``lang_epoch``) and the server serves a language reload only
to a page whose language is not the kiosk's now. Every other reason to reload a landing page
(a start asked for from outside, the ROS ``reload`` command) is served as before.
"""

from __future__ import annotations

import threading

from fastapi.testclient import TestClient

from emori_adapter.hostapp import pages, server
from tests.test_runtime_language import _app


def _on(monkeypatch, tmp_path, *, lang: str = "ca", on: bool = True):
    if on:
        monkeypatch.setenv("EMORI_LANG_EPOCH", "1")
    else:
        monkeypatch.delenv("EMORI_LANG_EPOCH", raising=False)
    app = _app(monkeypatch, tmp_path, lang=lang, spoken=[])
    return app, TestClient(app)


def _switch(app, target: str) -> None:
    app.state.glue.set_language(target, reason="test")
    for thread in threading.enumerate():
        if thread.name == "lang-toggle-speak":
            thread.join(timeout=2.0)


def _poll(client, epoch: str | None) -> object:
    url = "/api/pending-cmd?verbs=reload&phase=scan&page=p1"
    if epoch is not None:
        url += f"&lang_epoch={epoch}"
    return client.get(url).json()["cmd"]


def test_a_page_rendered_after_the_switch_is_not_reloaded_by_it(monkeypatch, tmp_path):
    app, client = _on(monkeypatch, tmp_path, lang="ca")
    _switch(app, "en")                           # no landing page open: the verb waits
    assert 'const LANG="en"' in client.get("/").text
    assert _poll(client, "en") is None           # the page is already in English
    # ...and the stale verb is gone, not left for some later page to trip over.
    assert app.state.driver.pop_cmd() is None


def test_a_page_still_in_the_old_language_is_reloaded(monkeypatch, tmp_path):
    app, client = _on(monkeypatch, tmp_path, lang="ca")
    assert 'const LANG="ca"' in client.get("/").text
    _switch(app, "en")
    assert _poll(client, "ca") == server.PAGE_RELOAD_CMD


def test_there_and_back_leaves_a_page_that_is_already_right_alone(monkeypatch, tmp_path):
    app, client = _on(monkeypatch, tmp_path, lang="ca")
    _switch(app, "en")
    _switch(app, "ca")
    assert _poll(client, "ca") is None


def test_a_reload_that_is_not_a_language_switch_always_reaches_the_page(monkeypatch, tmp_path):
    """The ROS ``reload`` command and a start from outside queue the plain verb."""

    app, client = _on(monkeypatch, tmp_path, lang="ca")
    app.state.driver.enqueue_cmd(server.PAGE_RELOAD_CMD)
    assert _poll(client, "ca") == server.PAGE_RELOAD_CMD


def test_a_waiting_start_keeps_its_reload_whatever_the_language(monkeypatch, tmp_path):
    app, client = _on(monkeypatch, tmp_path, lang="ca")
    app.state.start_slot.put("/session?sid=test-start")
    _switch(app, "ca")                           # a switch that took the slot's verb
    assert _poll(client, "ca") == server.PAGE_RELOAD_CMD


def test_a_page_that_does_not_say_its_language_is_reloaded_as_before(monkeypatch, tmp_path):
    app, client = _on(monkeypatch, tmp_path, lang="ca")
    _switch(app, "en")
    assert _poll(client, None) == server.PAGE_RELOAD_CMD


def test_the_session_page_still_drains_a_language_reload(monkeypatch, tmp_path):
    app, client = _on(monkeypatch, tmp_path, lang="ca")
    _switch(app, "en")
    assert client.get("/api/pending-cmd").json()["cmd"] == server.PAGE_RELOAD_CMD


def test_off_by_default_the_verb_and_the_poll_are_what_they_were(monkeypatch, tmp_path):
    app, client = _on(monkeypatch, tmp_path, lang="ca", on=False)
    _switch(app, "en")
    with app.state.driver._lock:                 # noqa: SLF001 - what the switch queued
        queued = app.state.driver._pending_cmd   # noqa: SLF001
    assert type(queued) is str and queued == server.PAGE_RELOAD_CMD
    # Even a page that says it is already in English is reloaded, exactly as before.
    assert _poll(client, "en") == server.PAGE_RELOAD_CMD
    page = client.get("/").text
    assert "lang_epoch" not in page and "phase='reload'" not in page
    # Nor does the route grow a parameter: its OpenAPI schema is what it was.
    assert "lang_epoch" not in client.get("/openapi.json").text


def test_the_page_says_its_language_and_leaves_as_a_navigation(monkeypatch, tmp_path):
    _app_, client = _on(monkeypatch, tmp_path, lang="ca")
    page = client.get("/").text
    assert "'&page='+pageId+'&lang_epoch='+encodeURIComponent(LANG)" in page
    assert ("if(d.cmd==='reload'){ navigating=true; phase='reload'; stopSpeech(); "
            "stopListen(); stopCam(); location.reload(); }") in page
    # Still filtered to the one verb, so it never steals a session's begin/end/home.
    assert f"/api/pending-cmd?verbs={server.PAGE_RELOAD_CMD}&" in page


def test_the_language_reload_is_the_reload_verb_on_the_wire():
    assert server.LANG_RELOAD_CMD == server.PAGE_RELOAD_CMD
    assert server.LANG_RELOAD_CMD in frozenset({server.PAGE_RELOAD_CMD})
    assert pages.script_json(server.LANG_RELOAD_CMD) == '"reload"'
