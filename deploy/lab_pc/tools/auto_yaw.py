#!/usr/bin/env python3
"""One-Enter gripper-angle calibration: the gripper itself squares a pen at A1, then the camera measures it.

Same pick motion as `guided` (hover, straight down to the taught A1 pose, close, open, up), then one photo from
A1's view.  After being squeezed the pen lies exactly along the fingers, so (taught Rz - seen closing direction) is
the yaw offset the `areas` level needs.  Also reports how far the pen's axis is from the gripper centre."""
import math
import os
import sys
import time

import numpy as np

from project_a_arm_node import tm5_image, tm5_perception as tp
from project_a_arm_node.arm_check import Guide, bad, fmt, ok, robot_node_running, warn
from project_a_arm_node.arm_vision import Session, save_status, set_perception_key
from project_a_arm_node.driver_base import ArmDriverError, ArmInterrupted
from project_a_arm_node.tm5_config import load_config


def pens(look, ref):
    return [d for d in look.detections if math.dist(d["center_mm"], ref[:2]) < 80 and d.get("yaw_deg") is not None]


def run(cfg, guide, config_path, sess=None, area="A1"):
    sess = sess or Session(cfg, guide)
    vis = sess.vision()
    drv, ctx = sess.drv, sess.ctx
    ref = list(cfg["locations"][area]["poses"][0])
    hover = drv._hover(ref, area)
    try:
        end = time.monotonic() + 8
        while (drv.link.feedback() is None or not drv.link.services_ready()) and time.monotonic() < end:
            time.sleep(0.2)
        good, why, _m = drv.feedback_status()
        if not good or not drv.link.services_ready():
            bad(f"手臂還沒準備好：{why}（確認驅動視窗開著、專案有按 Play 停在 Listen）")
            return 1
        if not guide.confirm(f"轉角校正：手臂用夾爪把 {area} 的筆夾正，再拍照量角度（中途不用再按 Enter）",
                             [f"把一支深色的筆放在 {area}，方向和 guided 那次差不多，但故意擺歪約 10 到 15 度；其他格子清空",
                              f"1. 張開夾爪，先拍一張，再到 {fmt(hover)}", f"2. 垂直下降到 {fmt(ref)}，夾緊再張開", "3. 上升、拍照、回 home",
                              "人退開，手放在急停上"]):
            return 0
        drv._gripper(False, ctx)
        before = pens(sess.look(area), ref)
        if len(before) != 1:
            drv._transit(list(cfg["home"]), ctx, "待命點")
            bad(f"夾之前在 {area} 附近看到 {len(before)} 個細長物品（要剛好 1 個），沒有下去夾")
            return 1
        drv._transit(hover, ctx, f"{area}上方")
        drv._vertical(ref, ctx, f"{area}夾取點")
        drv._gripper(True, ctx)
        ctx.sleep(0.5)
        drv._gripper(False, ctx)
        ctx.sleep(0.5)
        drv._vertical(hover, ctx, f"{area}上方")
        look = sess.look(area)
        open(os.path.join(os.path.dirname(config_path), "vision", "shots", "autoyaw.png"), "wb").write(
            tm5_image.rgb_array_to_png(np.ascontiguousarray(look.image)))
        dets = pens(look, ref)
        drv._transit(list(cfg["home"]), ctx, "待命點")
        if len(dets) != 1:
            bad(f"在 {area} 附近看到 {len(dets)} 個細長物品（要剛好 1 個），沒有存")
            return 1
        d = dets[0]
        turned = abs(tp.norm_yaw(d["yaw_deg"] - before[0]["yaw_deg"]))
        moved = math.dist(d["center_mm"], before[0]["center_mm"])
        print(f"   夾過之後筆轉了 {turned:.1f}°、移動 {moved:.1f} mm")
        if turned < 2.0:
            bad("筆幾乎沒有轉，無法確定兩指有夾到它，沒有存（把筆擺歪約 10 到 15 度再跑一次）")
            return 1
        offset = round(tp.norm_yaw(ref[5] - d["yaw_deg"]), 1)
        a = math.radians(d["yaw_deg"])
        across = float((np.array(d["center_mm"]) - np.array(ref[:2])) @ np.array([math.cos(a), math.sin(a)]))
        print(f"   筆：{d['length_mm']:.0f}×{d['width_mm']:.0f} mm，中心 {d['center_mm']}，夾的方向 {d['yaw_deg']:.1f}°")
        print(f"   轉角差 yaw_offset = {offset}°；筆軸離夾爪中心 {across:+.1f} mm（沿著夾的方向，越接近 0 越好）")
        if d["length_mm"] < 2.5 * d["width_mm"]:
            bad("物品不夠細長，角度不可靠，沒有存")
            return 1
        set_perception_key(config_path, "grasp", "yaw_offset_deg", offset)
        save_status(cfg, yaw={"offset_deg": offset, "area": area, "across_mm": round(across, 1), "method": "auto"})
        (ok if abs(across) < 4 else warn)(f"已寫入 yaw_offset = {offset}°，手臂已回 home")
        return 0
    except KeyboardInterrupt:
        stopped = drv.stop_motion()
        bad("Ctrl+C：已送出停止" if stopped else "Ctrl+C：停止指令沒有送成功！請立刻按實體急停")
        return 130
    except (ArmDriverError, ArmInterrupted) as err:
        drv.stop_motion()
        bad(f"{getattr(err, 'code', getattr(err, 'reason', ''))}: {err}")
        return 1
    finally:
        sess.close()


if __name__ == "__main__":
    path = os.environ.get("TM5_CONFIG", os.path.expanduser("~/project_a_arm/tm5_site.json"))
    config = load_config(path)
    if robot_node_running():
        bad("robot_node 正在執行，請先停掉")
        sys.exit(2)
    sys.exit(run(config, Guide(), path))
