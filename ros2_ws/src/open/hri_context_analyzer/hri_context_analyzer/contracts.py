"""The `emori_msgs/Context` fan-out contract, in plain Python, with no ROS and no core.

``context_analyzer_node.py`` cannot be imported anywhere ``rclpy`` and a built
``emori_msgs`` are absent - which is the dev boxes, the CM4 host and CI, i.e. every
machine a test actually runs on. So the node is split in two: this module decides
*what* this cycle earns a topic, the node knows *how* to put it there. Every rule below
is then checkable on a laptop (``tests/test_context_analyzer_pure.py``) instead of only
inside a container on a robot.

The second reason this file exists is an import the node must not have:
``from emori_adapter.translation import ...``. The analyzer is published as a
ROS 2 package and ships in the standalone image, which builds the four packages under
``ros2_ws/src/open`` and installs no EMORI core at all; that import is an ``ImportError`` at
node start there, with ``ros2 topic list`` still looking exactly right until somebody
subscribes. The constants here mirror the ones ``Context.msg`` now declares for itself,
and ``tests/test_ros_contracts.py::test_context_msg_constants_match_the_core_contract``
pins interface, mirror and core to the same numbers so the three cannot drift apart.

**The rule the fan-out exists to enforce.** A channel that said nothing this cycle is
not published *at all* - not as ``0.0``, not as the sentinel. Live, only the styles and
body channels arrive, so ``face/eye_contact`` and the two ``voice/`` topics simply do not
exist on a real session. An absent topic is something a subscriber can detect; an
unbroken line of confident zeroes is not, and a plotted zero and a measured zero are the
same pixel.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntFlag
from typing import Any, Literal, Sequence


class ReportFlags(IntFlag):
    """Which input channels reported anything at all this cycle.

    The pure mirror of ``Context.REPORT_*`` (and of the core's ``PersonReportFlags``,
    which the publisher on the other side of the wire still uses). ``0`` is the
    degraded cycle: nothing whatsoever was observed of this person.
    """

    BODY = 1
    FACE = 2
    TONE = 4
    VERBAL = 8
    STYLES = 16


def format_styles(names: Sequence[str], values: Sequence[float]) -> str:
    """``"mirroring:0.31,paced:0.18"`` - the top-N list as one human-readable line."""

    return ",".join(f"{name}:{float(value):.2f}"
                    for name, value in zip(names, values))


@dataclass(frozen=True)
class FanOutItem:
    """One topic this cycle earned: its name, its std_msgs wrapper, and the value.

    ``kind`` rather than the message class itself, so the planner stays importable with
    no ROS on the machine; the node maps the three kinds onto ``Float32`` / ``String`` /
    ``Bool`` and nothing else in the fan-out needs to know they exist.
    """

    topic: str
    kind: Literal["float", "string", "bool"]
    value: float | str | bool


# The topics computed on every cycle and therefore published on every cycle. Withholding
# them would make a healthy node indistinguishable from a dead one, and `degraded`
# belongs here above all: a health signal that goes quiet when things degrade is not a
# health signal. The node publishes exactly these, one visible statement each, so that
# `tests/test_ros_contracts.py::test_no_flag_gated_channel_is_published_unconditionally`
# can read the callback with `ast` and prove nothing else escapes its gate.
ALWAYS_TOPICS: tuple[str, ...] = (
    "attention",
    "engagement_trend",
    "dominant_style",
    "engagement_score",
    "degraded",
)


def plan_fan_out(ctx: Any, *, base: str, not_reported: float) -> list[FanOutItem]:
    """The complete list of topics this cycle earns, in publication order.

    ``ctx`` is anything carrying the ``Context`` field names - the generated message in
    the container, a plain object in a test. ``base`` is the person's context namespace
    (``/humans/persons/<id>/context``); ``not_reported`` is ``Context.NOT_REPORTED``,
    passed in rather than spelled here so the node can only ever withhold on the number
    the interface itself declares.

    Absence is expressed by the item simply not being in the list. Three different
    reasons produce it, and they are not interchangeable: a categorical channel says
    nothing with ``""``, a numeric channel says nothing with the sentinel, and a whole
    modality says nothing by leaving its bit clear in ``report_flags``. A float needs
    *both* of the last two to be satisfied - a body cycle can name a posture without
    scoring one.
    """

    flags = int(getattr(ctx, "report_flags", 0) or 0)
    items: list[FanOutItem] = []

    def add(suffix: str, kind: str, value) -> None:
        items.append(FanOutItem(f"{base}/{suffix}", kind, value))

    def add_text(suffix: str, text) -> None:
        """A categorical value only when there is one; "" is absence, not a value."""

        if text:
            add(suffix, "string", str(text))

    def add_reported(suffix: str, reported: bool, value) -> None:
        """A float only when it is a MEASUREMENT: the modality spoke AND scored."""

        if reported and float(value) != not_reported:
            add(suffix, "float", float(value))

    # v1: the interpreted signal, always computed and therefore always published.
    add("attention", "float", float(ctx.attention))
    add("engagement_trend", "float", float(ctx.engagement_trend))
    add("dominant_style", "string", str(ctx.dominant_style))

    # v2 derived scalars, on the same terms.
    add("engagement_score", "float", float(ctx.engagement_score))
    add("degraded", "bool", flags == 0)

    # Freshness is only a fact when the envelope carried a clock of its own; it belongs
    # to no modality, so the sentinel alone gates it.
    if float(ctx.age_s) != not_reported:
        add("age_s", "float", float(ctx.age_s))

    add_text("body/posture", ctx.posture)
    add_text("body/head_position", ctx.head_position)
    add_text("body/gesture_type", ctx.gesture_type)
    add_text("body/energy", ctx.overall_energy)

    body = bool(flags & ReportFlags.BODY)
    add_reported("body/engagement", body, ctx.body_engagement)
    add_reported("body/confidence", body, ctx.body_confidence)
    add_reported("face/eye_contact", bool(flags & ReportFlags.FACE), ctx.eye_contact)
    # warmth is the VERBAL channel and pitch_variety the TONE one, as the translator
    # fills them - not the other way round, however the topic names read.
    add_reported("voice/warmth", bool(flags & ReportFlags.VERBAL), ctx.voice_warmth)
    add_reported("voice/pitch_variety", bool(flags & ReportFlags.TONE), ctx.pitch_variety)

    if flags & ReportFlags.STYLES:
        add_text("top_styles", format_styles(ctx.style_names, ctx.style_values))

    return items
