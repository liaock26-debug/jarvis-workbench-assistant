#!/usr/bin/env python3
"""ROS side of the two-microphone voiceprint: forwards vp_core.py's results to Jarvis (system Python + rclpy)."""
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import rclpy
from rclpy.node import Node
from std_msgs.msg import String

HERE = Path(__file__).resolve().parent
PYTHON = os.getenv("PROJECT_A_ASR_PYTHON", str(Path.home() / "project_a_asr/bin/python"))
TOPICS = {name: "/project_a/speaker/" + name for name in ("recognition", "direction", "identity")}


class SpeakerIdentity(Node):
    def __init__(self):
        super().__init__("speaker_identity")  # the name the control room looks for
        self.pubs = {name: self.create_publisher(String, topic, 10) for name, topic in TOPICS.items()}
        self.stopping, self.proc, self.last = False, None, None
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        # The ROS setup files put system packages on PYTHONPATH; the worker must use only its own venv.
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
        while not self.stopping:
            self.proc = subprocess.Popen([PYTHON, "-u", str(HERE / "vp_core.py"), "worker"], stdout=subprocess.PIPE,
                                         text=True, env=env)
            for line in self.proc.stdout:
                try:
                    message = json.loads(line)
                    topic, data = message["topic"], message["data"]
                except (ValueError, KeyError, TypeError):
                    continue
                if topic == "ready":
                    self.get_logger().info("READY " + json.dumps(data))
                elif topic in self.pubs:
                    self.pubs[topic].publish(String(data=json.dumps(data, ensure_ascii=False)))
                    if topic == "identity" and (data["user_id"], data["location"]) != self.last:
                        self.last = (data["user_id"], data["location"])
                        self.get_logger().info(f"speaker={data['user_id']} side={data['location']}")
            code = self.proc.wait()
            if not self.stopping:
                self.get_logger().warning(f"recogniser stopped (exit {code}); starting it again in 3 s")
                time.sleep(3)

    def stop(self):
        self.stopping = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()  # its recorders end with it (closed pipe)
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def main():
    rclpy.init()
    node = SpeakerIdentity()
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, rclpy.executors.ExternalShutdownException):
        pass
    finally:
        node.stop()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
