"""Context Analysis Module node.

Subscribes the structured ``emori_msgs/Context`` and fans it out to standardised,
single-purpose REP-155-extension topics under ``/humans/persons/<id>/context/``::

    .../context/attention         std_msgs/Float32   (0..1)
    .../context/engagement_trend  std_msgs/Float32   (-1..1)
    .../context/dominant_style    std_msgs/String

    # v2 -- the derived scalars a generic consumer had to parse the custom message for
    .../context/engagement_score  std_msgs/Float32   (0..1)
    .../context/age_s             std_msgs/Float32   (freshness; withheld when unknown)
    .../context/degraded          std_msgs/Bool      (report_flags == 0)

    # v2 -- the raw person report, one topic per channel, EACH FLAG-GATED
    .../context/body/posture        std_msgs/String
    .../context/body/head_position  std_msgs/String
    .../context/body/gesture_type   std_msgs/String
    .../context/body/energy         std_msgs/String
    .../context/body/engagement     std_msgs/Float32
    .../context/body/confidence     std_msgs/Float32
    .../context/face/eye_contact    std_msgs/Float32   (live: never published)
    .../context/voice/warmth        std_msgs/Float32   (live: never published)
    .../context/voice/pitch_variety std_msgs/Float32   (live: never published)
    .../context/top_styles          std_msgs/String    ("name:0.31,name:0.18,...")

These scalar topics are what generic downstream consumers (the FIWARE bridge, a
trainer dashboard, rqt_plot) subscribe to - they don't need to know the EMORI
custom message.

**This package imports nothing from EMORI's core.** Taking the sentinel and the label
table from ``emori_adapter.translation`` would make a standalone ROS 2 package depend
on the adapter core: the standalone image builds the
four packages under ``ros2_ws/src/open`` and installs no core at all, so that import is an
``ImportError`` at node start - with the topic list still looking exactly right until
somebody subscribes. The wire contract now lives where a contract belongs, in
``Context.msg`` (``Context.NOT_REPORTED``, ``Context.REPORT_*``), and the decisions live
next door in :mod:`hri_context_analyzer.contracts`, which is pure stdlib and therefore
testable on a machine with no ROS.

**The rule that governs the per-channel topics.** A flag-gated topic is not published
*at all* when its channel said nothing this cycle. It is never published as ``0.0``.
Live, the facial / tone / verbal channels never arrive, so ``face/eye_contact`` and the
two ``voice/`` topics simply do not exist on a real session - and that is the honest
answer. A subscriber then sees an absent (or stale) topic, which it can detect, rather
than a stream of confident zeroes, which it cannot: a plotted zero and a measured zero
are the same pixel, and the difference between them is a learner nobody looked at
versus a learner who scored nothing.
"""

from __future__ import annotations

import rclpy
from rclpy.node import Node

from std_msgs.msg import Bool, Float32, String
from emori_msgs.msg import Context

from .contracts import (
    ALWAYS_TOPICS,
    FanOutItem,
    ReportFlags,
    plan_fan_out,
)


# The generated message declares the channel bits; `contracts.ReportFlags` mirrors them
# so the planner stays importable with no ROS. Two spellings of one contract, so they
# are compared out loud at node start against the INSTALLED emori_msgs: a rebuilt
# interface that renumbered a bit would otherwise gate the wrong channel forever, and
# the only symptom would be a topic that never publishes.
_WIRE_FLAGS: tuple[tuple[str, int, ReportFlags], ...] = (
    ("REPORT_BODY", Context.REPORT_BODY, ReportFlags.BODY),
    ("REPORT_FACE", Context.REPORT_FACE, ReportFlags.FACE),
    ("REPORT_TONE", Context.REPORT_TONE, ReportFlags.TONE),
    ("REPORT_VERBAL", Context.REPORT_VERBAL, ReportFlags.VERBAL),
    ("REPORT_STYLES", Context.REPORT_STYLES, ReportFlags.STYLES),
)


class ContextAnalyzerNode(Node):
    def __init__(self) -> None:
        super().__init__("hri_context_analyzer")
        self.declare_parameter("person_id", "learner_01")
        self.person_id = self.get_parameter("person_id").value
        base = f"/humans/persons/{self.person_id}/context"

        self.sub = self.create_subscription(Context, base, self._on_context, 10)
        self.pub_att = self.create_publisher(Float32, f"{base}/attention", 10)
        self.pub_trend = self.create_publisher(Float32, f"{base}/engagement_trend", 10)
        self.pub_style = self.create_publisher(String, f"{base}/dominant_style", 10)

        # v2 derived scalars: always computed, therefore always published.
        self.pub_eng = self.create_publisher(Float32, f"{base}/engagement_score", 10)
        self.pub_age = self.create_publisher(Float32, f"{base}/age_s", 10)
        self.pub_degraded = self.create_publisher(Bool, f"{base}/degraded", 10)

        # v2 person report: one topic per observed channel, published only when the
        # channel actually reported (see the module docstring).
        self.pub_posture = self.create_publisher(String, f"{base}/body/posture", 10)
        self.pub_head = self.create_publisher(String, f"{base}/body/head_position", 10)
        self.pub_gesture = self.create_publisher(String, f"{base}/body/gesture_type", 10)
        self.pub_energy = self.create_publisher(String, f"{base}/body/energy", 10)
        self.pub_body_eng = self.create_publisher(Float32, f"{base}/body/engagement", 10)
        self.pub_body_conf = self.create_publisher(Float32, f"{base}/body/confidence", 10)
        self.pub_eye_contact = self.create_publisher(Float32, f"{base}/face/eye_contact", 10)
        self.pub_warmth = self.create_publisher(Float32, f"{base}/voice/warmth", 10)
        self.pub_pitch = self.create_publisher(Float32, f"{base}/voice/pitch_variety", 10)
        self.pub_top_styles = self.create_publisher(String, f"{base}/top_styles", 10)

        # The planner names topics, not attributes, so one lookup table turns a decision
        # into a publisher. Built from the publishers above rather than from a list of
        # strings: a topic the planner can name but nobody advertised would otherwise be
        # a cycle that silently goes nowhere.
        self._base = base
        self._pubs = {
            f"{base}/attention": self.pub_att,
            f"{base}/engagement_trend": self.pub_trend,
            f"{base}/dominant_style": self.pub_style,
            f"{base}/engagement_score": self.pub_eng,
            f"{base}/age_s": self.pub_age,
            f"{base}/degraded": self.pub_degraded,
            f"{base}/body/posture": self.pub_posture,
            f"{base}/body/head_position": self.pub_head,
            f"{base}/body/gesture_type": self.pub_gesture,
            f"{base}/body/energy": self.pub_energy,
            f"{base}/body/engagement": self.pub_body_eng,
            f"{base}/body/confidence": self.pub_body_conf,
            f"{base}/face/eye_contact": self.pub_eye_contact,
            f"{base}/voice/warmth": self.pub_warmth,
            f"{base}/voice/pitch_variety": self.pub_pitch,
            f"{base}/top_styles": self.pub_top_styles,
        }
        self._always = frozenset(f"{base}/{suffix}" for suffix in ALWAYS_TOPICS)
        self._missing_topics: set = set()

        # The sentinel comes off the generated class, so this node and the interface
        # cannot disagree about what "not reported" means - and the number itself is
        # spelled in exactly one place in the repository, `Context.msg`.
        self._not_reported = float(Context.NOT_REPORTED)
        drift = [name for name, wire, mirror in _WIRE_FLAGS if int(wire) != int(mirror)]
        if drift:
            self.get_logger().error(
                f"emori_msgs/Context and hri_context_analyzer.contracts disagree about "
                f"{', '.join(drift)}: this container's emori_msgs was built from a "
                "different Context.msg, and flag-gated channels will gate on the wrong "
                "bit - rebuild the workspace")

        self.get_logger().info(f"context analyzer fanning out {base} -> /context/<key>")

    # --- publishing ---------------------------------------------------------
    def _publish_item(self, item: FanOutItem) -> None:
        """Put one planned item on its topic, in the std_msgs wrapper its kind names."""

        publisher = self._pubs.get(item.topic)
        if publisher is None:
            # Unreachable while the table above is built from the publishers themselves;
            # said out loud anyway, because the alternative failure is a channel that
            # decided to publish and simply did not.
            if item.topic not in self._missing_topics:
                self._missing_topics.add(item.topic)
                self.get_logger().error(
                    f"the fan-out planned {item.topic}, which this node never "
                    "advertised: nothing will ever arrive on it")
            return
        if item.kind == "float":
            publisher.publish(Float32(data=float(item.value)))
        elif item.kind == "bool":
            publisher.publish(Bool(data=bool(item.value)))
        else:
            publisher.publish(String(data=str(item.value)))

    def _on_context(self, msg: Context) -> None:
        flags = int(msg.report_flags)

        # The five topics that are computed every cycle and are therefore published
        # every cycle, one visible statement each. Spelled out rather than looped
        # because `tests/test_ros_contracts.py` reads THIS function with `ast` to prove
        # that nothing else reaches a publisher unconditionally: a `for` loop hides
        # every publish from that check, and the guarantee that a cleared flag means
        # silence would then rest on nobody looking. `contracts.ALWAYS_TOPICS` names the
        # same five, and the loop below skips them so each still goes out exactly once.
        self.pub_att.publish(Float32(data=float(msg.attention)))
        self.pub_trend.publish(Float32(data=float(msg.engagement_trend)))
        self.pub_style.publish(String(data=str(msg.dominant_style)))
        self.pub_eng.publish(Float32(data=float(msg.engagement_score)))
        # `degraded` is the one topic that is MORE useful the emptier the cycle is, so
        # it is published unconditionally: silence here would be indistinguishable from
        # the node being dead, which is the opposite of what a health signal is for.
        self.pub_degraded.publish(Bool(data=flags == 0))

        # Everything else is a judgement about whether this cycle measured anything, and
        # that judgement is made in the pure half where it can be tested without ROS.
        for item in plan_fan_out(msg, base=self._base, not_reported=self._not_reported):
            if item.topic not in self._always:
                self._publish_item(item)



def main() -> None:
    rclpy.init()
    node = ContextAnalyzerNode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == "__main__":
    main()
