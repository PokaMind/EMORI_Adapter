"""Behaviour engine: signals -> robot motion intents (deterministic)."""

from __future__ import annotations

from emori_adapter.behavior import BehaviorConfig, BehaviorEngine
from emori_adapter.models import ContextSignal, DerivedSignals, EngagementLevel


def _signals(level: EngagementLevel, *, note="", seq=0) -> DerivedSignals:
    return DerivedSignals(
        timestamp="t", session_id="s", person_id="learner_01", seq=seq,
        engagement_score=0.5, engagement_level=level,
        context=ContextSignal(note=note),
    )


def _reasons(intents) -> str:
    return " | ".join(i.reason for i in intents)


def test_disengaging_triggers_recovery_with_nod():
    eng = BehaviorEngine()
    intents = eng.step(_signals(EngagementLevel.DISENGAGING, note="attention-dropping"))
    r = _reasons(intents)
    assert "recovery" in r
    assert any("nod" in i.reason for i in intents)
    assert any(i.kind == "antennas" for i in intents)  # re-capture wiggle


def test_engaged_maintains_gaze():
    eng = BehaviorEngine()
    intents = eng.step(_signals(EngagementLevel.ENGAGED, seq=1))
    assert any("maintain attentive gaze" in i.reason for i in intents)


def test_engaged_nods_on_cadence():
    eng = BehaviorEngine(BehaviorConfig(nod_when_engaged_every=1))
    intents = eng.step(_signals(EngagementLevel.ENGAGED))
    assert any("nod" in i.reason for i in intents)


def test_engaged_steady_state_reads_engagement_only():
    # Nothing about the learner but engagement steers the robot: the same level gives the
    # same motion whatever styles were observed.
    lively = _signals(EngagementLevel.ENGAGED, seq=1)
    lively.context.dominant_style = "lively"
    muted = _signals(EngagementLevel.ENGAGED, seq=1)
    muted.context.dominant_style = "muted"
    a = BehaviorEngine().step(lively)
    b = BehaviorEngine().step(muted)
    assert _reasons(a) == _reasons(b)
    assert any(i.kind == "goto" for i in a)
