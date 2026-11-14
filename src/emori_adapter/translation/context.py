"""Context tracking: the temporal / semantic signals that EMORI publishes on the
(REP-155-extension) ``/humans/persons/<id>/context`` topics.

This is the seed of the open-source ``hri_context_analyzer`` package. Here it
lives in pure Python so it can be unit-tested and reused; the ROS 2 package wraps
it.

Everything here is built from engagement and the communication styles Pokamind
reports. Nothing estimates an emotion, a mood or an intention of the learner.
"""

from __future__ import annotations

from collections import deque

from emori_adapter.models import AnalysisCycle, ContextSignal


class ContextTracker:
    """Maintain a short engagement history to derive its trend."""

    def __init__(self, window: int = 8) -> None:
        self._engagement: deque[float] = deque(maxlen=window)

    def update(
        self,
        *,
        engagement: float,
        dominant_style: str,
        cycle: AnalysisCycle,
    ) -> ContextSignal:
        self._engagement.append(engagement)

        trend = _slope(self._engagement)

        attention = engagement  # proxy; refined later by gaze/eye-contact in ROS layer

        note = ""
        if trend < -0.15:
            note = "attention-dropping"
        elif trend > 0.15:
            note = "re-engaging"

        return ContextSignal(
            engagement_trend=round(_clip(trend), 3),
            attention=round(attention, 3),
            dominant_style=dominant_style,
            topic=str(cycle.meta.get("topic", "")),
            note=note,
        )


def _slope(seq: deque[float]) -> float:
    """Cheap trend estimate: mean of recent half minus mean of older half."""
    n = len(seq)
    if n < 2:
        return 0.0
    half = n // 2
    older = list(seq)[:half] or list(seq)[:1]
    recent = list(seq)[half:]
    return (sum(recent) / len(recent)) - (sum(older) / len(older))


def _clip(x: float) -> float:
    return max(-1.0, min(1.0, x))
