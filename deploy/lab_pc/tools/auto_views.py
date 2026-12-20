#!/usr/bin/env python3
"""One-Enter empty-bench reference photos for every camera view used by the areas (same files as vision-reference)."""
import os
import sys
import time

from project_a_arm_node import tm5_image, tm5_perception as tp
from project_a_arm_node.arm_check import Guide, bad, fmt, ok, robot_node_running
from project_a_arm_node.arm_vision import Session, save_status
from project_a_arm_node.driver_base import ArmDriverError, ArmInterrupted
from project_a_arm_node.tm5_config import load_config

ORDER = ["view_R", "view_W", "view_A", "view_B", "view_L"]


def run(cfg, guide, sess=None, only=None):
    sess = sess or Session(cfg, guide)
    vis = sess.vision()
    names = [n for n in ORDER if n in cfg["perception"]["looks"] and (not only or n in only)]
    poses = {n: sess.look_pose(n) for n in names}
    try:
        end = time.monotonic() + 8
        while (sess.drv.link.feedback() is None or not sess.drv.link.services_ready()) and time.monotonic() < end:
            time.sleep(0.2)
        good, why, _m = sess.drv.feedback_status()
        if not good or not sess.drv.link.services_ready():
            bad(f"手臂還沒準備好：{why}（確認驅動視窗開著、專案有按 Play 停在 Listen）")
            return 1
        if not guide.confirm(f"空桌照：手臂會自己拍 {len(names)} 張，最後回 home（中途不用再按 Enter）",
                             ["桌上要搬的東西和硬幣都拿走，只留固定的白紙；人退開，手放在急停上",
                              *[f"{i + 1}. {n} {fmt(poses[n])}" for i, n in enumerate(names)]]):
            return 0
        for i, n in enumerate(names):
            sess.drv._transit(list(poses[n]), sess.ctx, n)
            sess.ctx.sleep(0.8)
            img = tp.ros_image_to_rgb(sess.drv._grab_frame(sess.ctx))
            actual = sess.drv.current_pose_mmdeg() or poses[n]
            out = vis.path(cfg["perception"]["looks"][n]["reference_image"])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(tm5_image.rgb_array_to_png(img))
            save_status(cfg, **{f"reference_{n}": {"file": str(out), "pose": [float(v) for v in actual]}})
            print(f"   {i + 1}/{len(names)} {n} 拍好了", flush=True)
        sess.drv._transit(list(cfg["home"]), sess.ctx, "待命點")
        ok("全部拍好，手臂已回 home")
        return 0
    except KeyboardInterrupt:
        stopped = sess.drv.stop_motion()
        bad("Ctrl+C：已送出停止" if stopped else "Ctrl+C：停止指令沒有送成功！請立刻按實體急停")
        return 130
    except (ArmDriverError, ArmInterrupted) as err:
        sess.drv.stop_motion()
        bad(f"{getattr(err, 'code', getattr(err, 'reason', ''))}: {err}")
        return 1
    finally:
        sess.close()


if __name__ == "__main__":
    config = load_config(os.environ.get("TM5_CONFIG", os.path.expanduser("~/project_a_arm/tm5_site.json")))
    if robot_node_running():
        bad("robot_node 正在執行，請先停掉")
        sys.exit(2)
    sys.exit(run(config, Guide(), only=sys.argv[1:] or None))
