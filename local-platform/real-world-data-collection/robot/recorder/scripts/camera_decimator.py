#!/usr/bin/env python3
"""Fixed-window camera decimator: publish the freshest frame per 1/rate window.

``ros2 bag record`` cannot drop frames, and ``topic_tools throttle messages``
only gates on a minimum inter-message interval -- it cannot resample, so it
systematically undershoots the target (and collapses to ~2/3 of the target via
aliasing when the source rate is already near the target).  This node instead
buffers the latest message and emits it on a steady timer, giving a clean
``rate`` Hz from a faster source and pass-through (no spurious drops) from a
source at or below ``rate``.  Empty windows are skipped, so a stalled source is
never re-published as duplicate frames.

The node is message-type agnostic: it discovers the source type and QoS from the
live publisher endpoint (so BEST_EFFORT camera streams connect) and mirrors that
QoS onto the derived topic, matching the QoS behaviour the previous
throttle-based chain relied on for the downstream depth republisher.
"""
from __future__ import annotations

import argparse
import re
import sys

import rclpy
from rclpy.node import Node
from rclpy.qos import QoSHistoryPolicy, QoSProfile
from rosidl_runtime_py.utilities import get_message


class CameraDecimator(Node):
    def __init__(self, in_topic: str, out_topic: str, rate_hz: float) -> None:
        safe = re.sub(r"[^0-9a-zA-Z_]", "_", out_topic.strip("/")) or "topic"
        super().__init__(f"camera_decimator_{safe}")
        self.in_topic = in_topic
        self.out_topic = out_topic
        self.period = 1.0 / rate_hz
        self._latest = None
        self._pub = None
        # Source publisher may not exist yet at service startup; poll until it
        # appears so we can mirror its real message type and QoS.
        self._setup_timer = self.create_timer(0.5, self._try_setup)
        self.get_logger().info(
            f"waiting for publisher on {in_topic} to decimate -> {out_topic} at {rate_hz} Hz")

    def _try_setup(self) -> None:
        infos = self.get_publishers_info_by_topic(self.in_topic)
        if not infos:
            return
        endpoint = infos[0]
        try:
            msg_type = get_message(endpoint.topic_type)
        except Exception as exc:  # unknown/unresolvable type: keep waiting
            self.get_logger().warning(f"cannot resolve type {endpoint.topic_type!r}: {exc}")
            return
        src = endpoint.qos_profile
        # Mirror the source reliability/durability so a BEST_EFFORT camera
        # connects and the derived topic stays compatible with the same
        # downstream consumers the throttle-based chain served.
        qos = QoSProfile(
            history=QoSHistoryPolicy.KEEP_LAST,
            depth=src.depth if src.depth else 10,
            reliability=src.reliability,
            durability=src.durability,
        )
        self._pub = self.create_publisher(msg_type, self.out_topic, qos)
        self.create_subscription(msg_type, self.in_topic, self._on_msg, qos)
        self.create_timer(self.period, self._on_tick)
        self._setup_timer.cancel()
        self.get_logger().info(
            f"decimating {self.in_topic} ({endpoint.topic_type}) -> {self.out_topic}")

    def _on_msg(self, msg) -> None:
        self._latest = msg

    def _on_tick(self) -> None:
        if self._latest is None or self._pub is None:
            return
        # Publish the freshest frame of this window, then clear so an idle
        # source is never re-emitted as a duplicate.
        self._pub.publish(self._latest)
        self._latest = None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Publish the freshest source frame per 1/rate window.")
    parser.add_argument("--in", dest="in_topic", required=True, help="source topic to decimate")
    parser.add_argument("--out", dest="out_topic", required=True, help="derived topic to publish")
    parser.add_argument("--rate", type=float, required=True, help="target rate in Hz (must be > 0)")
    args = parser.parse_args(argv)
    if args.rate <= 0:
        parser.error("--rate must be > 0")
    rclpy.init()
    node = CameraDecimator(args.in_topic, args.out_topic, args.rate)
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
