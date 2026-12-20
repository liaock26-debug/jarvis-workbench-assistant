#!/usr/bin/env python3
"""One-Enter trial of the `areas` grasp: photo -> grasp at the detected centre / angle -> lift -> photo (is the
spot empty?) -> put it back where it was -> photo -> home.

Uses the production detection and grasp geometry (Perception.choose / grasp_pose) without changing the saved
perception level.  Tries the heights in TRY_Z_MM from high to low until the item really leaves the table.  Closed fingers never go
back down onto an item: if the camera still sees it untouched, nothing is held and the fingers open up high."""
import math
import os
import sys
import time

import numpy as np

from project_a_arm_node.arm_check import Guide, bad, fmt, ok, robot_node_running, warn
from project_a_arm_node.arm_vision import Session, save_status
from project_a_arm_node.driver_base import ArmDriverError, ArmInterrupted
from project_a_arm_node.tm5_config import load_config
from project_a_arm_node.tm5_look import GraspRefused

TRY_Z_MM = (113.0, 112.0)  # flange heights; the fingertips touched the table at 110.6 when `floor` was taught
UNCLEAR_RELEASE_MM = 12.0  # release height above the grasp when the camera result is ambiguous
TRIAL_MAX_WIDTH_MM = 30.0  # the jaws open to 40 mm; 30 keeps 5 mm on each side


def across(det, pose, yaw_offset):
    """Item centre relative to the flange axis, along the closing direction of `pose` (tool-fixed sign)."""
    a = math.radians(pose[5] - yaw_offset)
    return float((np.array(det["center_mm"]) - np.array(pose[:2])) @ np.array([math.cos(a), math.sin(a)]))


def untouched(before, after):
    """Same place, same direction, same size: the item never left the table."""
    if before.get("yaw_deg") is None or after.get("yaw_deg") is None:
        return False
    turned = abs((after["yaw_deg"] - before["yaw_deg"] + 90.0) % 180.0 - 90.0)
    return (math.dist(before["center_mm"], after["center_mm"]) < 10.0 and turned < 15.0
            and abs(before["length_mm"] - after["length_mm"]) < 15.0)


def run(cfg, guide, sess=None, area="A1"):
    grasp = cfg["perception"]["grasp"]
    grasp["max_width_mm"] = min(grasp["max_width_mm"], TRIAL_MAX_WIDTH_MM)  # in memory only
    sess = sess or Session(cfg, guide)
    vis = sess.vision()
    drv, ctx = sess.drv, sess.ctx
    ref = list(cfg["locations"][area]["poses"][0])
    holding = False
    try:
        end = time.monotonic() + 8
        while (drv.link.feedback() is None or not drv.link.services_ready()) and time.monotonic() < end:
            time.sleep(0.2)
        good, why, _m = drv.feedback_status()
        if not good or not drv.link.services_ready():
            bad(f"手臂還沒準備好：{why}（確認驅動視窗開著、專案有按 Play 停在 Listen）")
            return 1
        if not guide.confirm(f"試夾：相機找出 {area} 的物品，用對的角度夾起來再放回去（中途不用再按 Enter）",
                             [f"把筆隨便擺歪放在 {area} 格子裡（中心在格子內），其他格子清空",
                              "1. 張開夾爪、拍照、算夾的位置和角度", f"2. 從 z = {TRY_Z_MM[0]:.0f} 開始夾，拿著拍一張；沒夾到就降到 {TRY_Z_MM[-1]:.0f} 再試一次（碰桌面是 110.6）",
                              "3. 放回原位、拍一張、回 home", "人退開，手放在急停上"]):
            return 0
        home = list(cfg["home"])
        drv._gripper(False, ctx)
        look = sess.look(area)
        det, why = vis.choose(vis.area_dets(look.detections, area), None, ref[:2])
        if det is None:
            drv._transit(home, ctx, "待命點")
            bad(f"{area}：{why}，沒有去夾")
            return 1
        for n, z in enumerate(TRY_Z_MM):
            low = [ref[0], ref[1], z, *ref[3:]]
            print(f"   第 {n + 1} 次，高度 z = {z:.0f}：物品中心 {det['center_mm']}，"
                  f"{det['length_mm']:.0f}×{det['width_mm']:.0f} mm，夾的方向 {det['yaw_deg']}°")
            try:
                pose = vis.grasp_pose(det, area, low, [d for d in look.detections if d is not det])
                drv._check_target(pose, "夾取點")
            except GraspRefused as err:
                drv._transit(home, ctx, "待命點")
                bad(f"程式拒絕夾（沒有去夾）：{err}（試夾只接受 {TRIAL_MAX_WIDTH_MM:.0f} mm 以下的細長物品）")
                return 1
            turn = pose[5] - ref[5]
            print(f"   夾取點 {fmt(pose)}，比教點多轉 {turn:+.1f}°")
            hover = drv._hover(pose, area)
            drv._transit(hover, ctx, f"{area}物品上方")
            drv._vertical(pose, ctx, f"{area}夾取點")
            drv._gripper(True, ctx)
            holding = True
            drv._vertical(hover, ctx, f"{area}上方")
            held = sess.look(area)
            still = vis.present(vis.area_dets(held.detections, area), det["center_mm"])
            if still is not None and untouched(det, still):
                drv._gripper(False, ctx)  # nothing in the fingers: open up here, do not press on the item
                holding = False
                print("   這個高度沒夾起來（物品還在原位）")
                if n + 1 < len(TRY_Z_MM):
                    det, look = still, held
                    continue
                last = held
            else:
                # still None: picked.  Otherwise unclear (moved, or the held item is in view): let go well above the table
                lift = cfg["place_release_offset_mm"] if still is None else UNCLEAR_RELEASE_MM
                drv._transit(hover, ctx, f"放回{area}上方")
                drv._vertical([pose[0], pose[1], pose[2] + lift, *pose[3:]], ctx, f"放回{area}")
                drv._gripper(False, ctx)
                holding = False
                drv._vertical(hover, ctx, f"{area}上方")
                last = sess.look(area)
            back = vis.present(vis.area_dets(last.detections, area), det["center_mm"])
            break
        drv._transit(home, ctx, "待命點")
        result = {"area": area, "turn_deg": round(turn, 1), "z_mm": pose[2], "lifted": still is None, "seen_back": back is not None}
        if still is None:
            ok(f"在 z = {pose[2]:.0f} 夾起來了：拿走之後，相機看到原位是空的")
        else:
            bad("每個高度都沒夾起來" if not holding and untouched(det, still) else
                f"相機看到附近還有東西（中心 {still['center_mm']}）：夾歪了，或是鏡頭拍到夾著的物品")
        if back is None:
            bad("放回去之後，相機在原位附近沒看到物品")
        else:
            result["across_mm"] = round(across(back, pose, grasp["yaw_offset_deg"]), 1)
            result["across_before_mm"] = round(across(det, pose, grasp["yaw_offset_deg"]), 1)
            print(f"   放回後中心 {back['center_mm']}，夾的方向 {back['yaw_deg']}°；"
                  f"離夾爪中心 {result['across_mm']:+.1f} mm（夾之前 {result['across_before_mm']:+.1f}）")
        save_status(cfg, grasp_trial=result)
        good = still is None and back is not None
        (ok if good else warn)("試夾完成，手臂已回 home" if good else "試夾沒有完全成功，手臂已回 home")
        return 0 if good else 1
    except KeyboardInterrupt:
        stopped = drv.stop_motion()
        bad("Ctrl+C：已送出停止" if stopped else "Ctrl+C：停止指令沒有送成功！請立刻按實體急停")
        return 130
    except (ArmDriverError, ArmInterrupted) as err:
        drv.stop_motion()
        bad(f"{getattr(err, 'code', getattr(err, 'reason', ''))}: {err}" + ("（物品可能還在夾爪上）" if holding else ""))
        return 1
    finally:
        sess.close()


if __name__ == "__main__":
    path = os.environ.get("TM5_CONFIG", os.path.expanduser("~/project_a_arm/tm5_site.json"))
    config = load_config(path)
    where = sys.argv[1] if len(sys.argv) > 1 else "A1"
    if where not in config["areas"] or where not in config["locations"]:
        bad(f"沒有 {where} 這個區域")
        sys.exit(2)
    if robot_node_running():
        bad("robot_node 正在執行，請先停掉")
        sys.exit(2)
    sys.exit(run(config, Guide(), area=where))
