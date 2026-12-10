"""EMORI_MENU_DIRECT_MODULE: a badge starts one topic without the spoken question.

A site that runs one practice does not make every learner answer "say one, two, ...".
The setting names the module; the kiosk starts it as if its number had been tapped, and
any menu that does not hold it (the other kiosk language, a narrower scope) asks as before.
"""

from __future__ import annotations

import json
import re

from emori_adapter.hostapp import pages, server
from emori_adapter.hostapp.voice_topics import VoiceMenu

TWO = {"prompt": "Say one for Rules, or two for Talking.", "default": "1",
       "options": {"1": {"module_id": "RULESxxxxxxxxxxxxxxx", "name": "Rules",
                         "keywords": ["rules"]},
                   "2": {"module_id": "TALKxxxxxxxxxxxxxxxx", "name": "Talking",
                         "keywords": ["talking"]}}}


def _menu() -> VoiceMenu:
    return VoiceMenu.model_validate(TWO)


def _menu_file(tmp_path) -> str:
    path = tmp_path / "menu.yaml"
    path.write_text(json.dumps(TWO), encoding="utf-8")
    return str(path)


def test_the_named_module_is_the_topic_started_without_asking(monkeypatch):
    monkeypatch.setenv("EMORI_MENU_DIRECT_MODULE", "TALKxxxxxxxxxxxxxxxx")
    assert server.direct_topic_key(_menu()) == "2"


def test_the_first_module_the_menu_holds_wins(monkeypatch):
    monkeypatch.setenv("EMORI_MENU_DIRECT_MODULE", " NOTHEREx , RULESxxxxxxxxxxxxxxx,TALKxxxxxxxxxxxxxxxx")
    assert server.direct_topic_key(_menu()) == "1"


def test_unset_or_not_on_the_menu_asks_as_before(monkeypatch):
    monkeypatch.delenv("EMORI_MENU_DIRECT_MODULE", raising=False)
    assert server.direct_topic_key(_menu()) is None
    monkeypatch.setenv("EMORI_MENU_DIRECT_MODULE", "OTHERMODULExxxxxxxxx")
    assert server.direct_topic_key(_menu()) is None


def test_the_landing_page_carries_the_direct_topic(monkeypatch, tmp_path):
    from tests.test_admin_api_site import build

    rig = build(monkeypatch, tmp_path, env={"EMORI_VOICE_TOPICS_EN": _menu_file(tmp_path),
                                            "EMORI_MENU_DIRECT_MODULE": "TALKxxxxxxxxxxxxxxxx"})

    page = rig.client.get("/").text

    match = re.search(r"demo=(?:true|false), DIRECT=(.*?);", page)
    assert match is not None and json.loads(match.group(1)) == "2"


def test_without_the_setting_the_page_asks(monkeypatch, tmp_path):
    from tests.test_admin_api_site import build

    rig = build(monkeypatch, tmp_path, env={"EMORI_VOICE_TOPICS_EN": _menu_file(tmp_path)})

    page = rig.client.get("/").text

    match = re.search(r"demo=(?:true|false), DIRECT=(.*?);", page)
    assert match is not None and json.loads(match.group(1)) is None


def test_a_direct_badge_starts_the_session_instead_of_speaking_the_prompt():
    voice = pages.VOICE_HTML
    branch = voice.index("if(DIRECT){")
    # The direct branch comes before the spoken question and returns without it.
    assert branch < voice.index("say(greet+PROMPT, listen)")
    assert "beginSession(null,DIRECT); return; }" in voice
