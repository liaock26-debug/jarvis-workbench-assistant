#!/usr/bin/env python3
"""One-Enter tour of the taught points: above each one, down to 3 mm over its grasp height, pause, then the grasp
height itself, pause, up.  Fingers open, nothing is grasped.  The operator watches the gap to the table."""
import json
import os
import sys
import time

from project_a_arm_node.arm_check import Guide, bad, ok, robot_node_running
from project_a_arm_node.arm_vision import Session
from project_a_arm_node.driver_base import ArmDriverError, ArmInterrupted
from project_a_arm_node.tm5_config import load_config

ORDER = ["A1", "A2", "A3", "A4", "Place_R", "Workbrench", "B4", "B2", "B3", "B1", "Place_L"]


def run(cfg, guide, names, sess=None, log_path=None):
    sess = sess or Session(cfg, guide)
    drv, ctx = sess.drv, sess.ctx
    points = [(n if len(cfg["locations"][n]["poses"]) == 1 else f"{n}#{i + 1}", n, list(p))
              for n in names for i, p in enumerate(cfg["locations"][n]["poses"])]
    where, record = "", []

    def loads(stage):
        entry = drv._fb()
        msg = entry[1] if entry else None
        record.append({"point": where, "stage": stage, "pose": drv.current_pose_mmdeg(),
                       "tcp_force": [float(v) for v in getattr(msg, "tcp_force", [])],
                       "joint_tor": [float(v) for v in getattr(msg, "joint_tor", [])]})
    try:
        end = time.monotonic() + 8
        while (drv.link.feedback() is None or not drv.link.services_ready()) and time.monotonic() < end:
            time.sleep(0.2)
        good, why, _m = drv.feedback_status()
        if not good or not drv.link.services_ready():
            bad(f"手臂還沒準備好：{why}（確認驅動視窗開著、專案有按 Play 停在 Listen）")
            return 1
        if not guide.confirm(f"巡點：依序到 {len(points)} 個點的夾取高度（中途不用再按 Enter）",
                             ["桌上所有東西先拿走；夾爪會張開，不會夾任何東西", "順序：" + "、".join(p[0] for p in points),
                              "每個點：到上方 → 停在夾取高度上方 3 mm → 降到夾取高度停 2 秒 → 升起",
                              "看指尖有沒有碰到桌面、位置有沒有在格子裡；一碰到桌面就按急停"]):
            return 0
        drv._gripper(False, ctx)
        for i, (label, name, pose) in enumerate(points):
            where = label
            print(f"   {i + 1}/{len(points)} {label}：z = {pose[2]:.0f}")
            hover = drv._hover(pose, name)
            drv._transit(hover, ctx, f"{label}上方")
            drv._vertical([pose[0], pose[1], pose[2] + 3.0, *pose[3:]], ctx, f"{label}高 3 mm")
            ctx.sleep(1.0)
            loads("+3")
            drv._vertical(pose, ctx, f"{label}夾取高度")
            ctx.sleep(2.0)
            loads("grasp")
            drv._vertical(hover, ctx, f"{label}上方")
        drv._transit(list(cfg["home"]), ctx, "待命點")
        ok(f"{len(points)} 個點都走完了，手臂已回 home")
        return 0
    except KeyboardInterrupt:
        stopped = drv.stop_motion()
        bad(f"Ctrl+C（在 {where}）：已送出停止" if stopped else "Ctrl+C：停止指令沒有送成功！請立刻按實體急停")
        return 130
    except (ArmDriverError, ArmInterrupted) as err:
        drv.stop_motion()
        bad(f"停在 {where}：{getattr(err, 'code', getattr(err, 'reason', ''))}: {err}")
        return 1
    finally:
        if log_path and record:
            json.dump(record, open(log_path, "w"), indent=1)
        sess.close()


if __name__ == "__main__":
    home = os.path.expanduser("~/project_a_arm")
    config = load_config(os.environ.get("TM5_CONFIG", home + "/tm5_site.json"))
    chosen = sys.argv[1:] or ORDER
    unknown = [n for n in chosen if n not in config["locations"]]
    if unknown:
        bad(f"沒有這些點：{unknown}")
        sys.exit(2)
    if robot_node_running():
        bad("robot_node 正在執行，請先停掉")
        sys.exit(2)
    sys.exit(run(config, Guide(), chosen, log_path=home + "/logs/heights.json"))
