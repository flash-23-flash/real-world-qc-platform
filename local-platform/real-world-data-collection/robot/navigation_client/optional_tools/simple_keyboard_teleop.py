#!/usr/bin/env python3
"""Optional direct keyboard teleop; the 8092 web keyboard is the default."""
import argparse
import select, sys, termios, time, tty

import rclpy
from geometry_msgs.msg import Twist

parser = argparse.ArgumentParser()
parser.add_argument("--linear-speed", type=float, default=0.50)
parser.add_argument("--angular-speed", type=float, default=0.50)
args = parser.parse_args()

rclpy.init()
node = rclpy.create_node("simple_keyboard_teleop")
pub = node.create_publisher(Twist, "/chassis/cmd_vel", 10)
old = termios.tcgetattr(sys.stdin)
tty.setcbreak(sys.stdin.fileno())
cmd, deadline = Twist(), 0.0

print(f"W/S前后 {args.linear_speed:.2f}m/s A/D转向 {args.angular_speed:.2f}rad/s 空格停止 Q退出")
try:
    while rclpy.ok():
        if select.select([sys.stdin], [], [], 0.02)[0]:
            key = sys.stdin.read(1).lower()
            cmd = Twist()
            if key == "w": cmd.linear.x = args.linear_speed
            elif key == "s": cmd.linear.x = -args.linear_speed
            elif key == "a": cmd.angular.z = args.angular_speed
            elif key == "d": cmd.angular.z = -args.angular_speed
            elif key == "q": break
            deadline = time.monotonic() + 0.12
            pub.publish(cmd)
        if time.monotonic() >= deadline:
            cmd = Twist()
        pub.publish(cmd)
        rclpy.spin_once(node, timeout_sec=0.0)
finally:
    stop = Twist()
    for _ in range(10):
        pub.publish(stop)
        time.sleep(0.02)
    termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old)
    node.destroy_node()
    rclpy.shutdown()
