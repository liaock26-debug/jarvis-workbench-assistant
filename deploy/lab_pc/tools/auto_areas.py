#!/usr/bin/env python3
"""One-Enter acceptance run of the `areas` level: carries one item along a route with the same driver steps, in the
same order, as robot_node does (look, grasp at the detected angle, check, place at a free spot, check).

The level is switched on in memory only; the saved level stays as it is until the operator changes it."""
import os
import sys
import time

from project_a_arm_node.arm_check import Guide, bad, ok, robot_node_running, warn
from project_a_arm_node.arm_vision import Session, save_status
from project_a_arm_node.driver_base import ArmDriverError, ArmInterrupted
from project_a_arm_node.protocol import DELIVERY_LOCATIONS, STORAGE_SLOTS, WORKTOP
from project_a_arm_node.tm5_config import load_config
from project_a_arm_node.tm5_driver import _OperatorCtx

ROUTE = ("A1", WORKTOP, "B2", "Place_L")
OBJ = "areas-trial-item"


def route_problem(route):
    if len(route) < 2:
        return "至少要兩個地點"
    for src, dst in zip(route, route[1:]):
        if src in STORAGE_SLOTS and dst in (WORKTOP, *DELIVERY_LOCATIONS):
            continue
        if src == WORKTOP and dst in STORAGE_SLOTS:
            continue
        return f"正式任務不會從 {src} 搬到 {dst}"
    return None


def carry(drv, ctx, src, dst, rid):
    command = "store" if src == WORKTOP else "handover"
    ctx.request = {"request_id": rid, "command": command, "source_location": src, "target_location": dst}
    if command == "store":
        drv._report(ctx, reset=True)
    ev = drv.verify_source(OBJ, src, ctx)
    det = ev["detection"]
    ref = drv.cfg["locations"][src]["poses"][0]
    print(f"      看到：中心 {det['center_mm']}，{det['length_mm']:.0f}×{det['width_mm']:.0f} mm；"
          f"夾爪比教點多轉 {ev['pose_mm_deg'][5] - ref[5]:+.0f}°")
    drv.approach_source(OBJ, src, ev, ctx)
    drv.descend_pick(OBJ, src, ev, ctx)
    drv.grasp(OBJ, src, ctx)
    drv.verify_grasp(OBJ, src, ctx)
    drv.lift(OBJ, src, ctx)
    drv.move_to_target(OBJ, dst, ctx)
    drv.descend_place(OBJ, dst, ctx)
    drv.release(OBJ, dst, ctx)
    drv.verify_place(OBJ, dst, ctx)
    drv.retreat(OBJ, dst, ctx)
    return drv.task_report(rid)


def run(cfg, guide, route, sess=None):
    cfg["state_file"] = None  # do not touch the node's own bookkeeping
    sess = sess or Session(cfg, guide)
    drv = sess.drv
    moves = list(zip(route, route[1:]))
    done, where = [], ""
    try:
        end = time.monotonic() + 8
        while (drv.link.feedback() is None or not drv.link.services_ready()) and time.monotonic() < end:
            time.sleep(0.2)
        good, why, _m = drv.feedback_status()
        if not good or not drv.link.services_ready():
            bad(f"手臂還沒準備好：{why}（確認驅動視窗開著、專案有按 Play 停在 Listen）")
            return 1
        drv.set_perception("areas")
        drv.vision().require_ready(sorted(set(route)))
        if not guide.confirm(f"areas 試跑：{' → '.join(route)}，共 {len(moves)} 次搬運（中途不用再按 Enter）",
                             [f"物品故意擺歪放在 {route[0]} 格子裡，其他格子和區域全部清空",
                              "每次：看來源 → 夾 → 看有沒有夾起來 → 放到空位 → 看有沒有放好",
                              f"沒夾到會自動重試 {cfg['perception']['retry_grasp']} 次；失敗就停", "人退開，手放在急停上"]):
            return 0
        ctx = sess.ctx = _OperatorCtx()
        drv._gripper(False, ctx)
        for i, (src, dst) in enumerate(moves):
            where = f"{src} → {dst}"
            print(f"   第 {i + 1}/{len(moves)} 次：{where}")
            rep = carry(drv, ctx, src, dst, f"areas-trial-{i}-{time.time():.0f}")
            seen = [v.split("+")[0] for v in rep["verified"]]
            passed = all(v in seen for v in ("source_present", "grasp", "placed"))
            retries = rep.get("retries", 0)
            done.append({"move": where, "ok": passed, "retries": retries, "verified": rep["verified"]})
            placed = (rep["detections_used"].get("placed") or {}).get("center_mm")
            (ok if passed else bad)(f"{where}：" + (f"夾起來、放好，相機都確認了（放在 {placed}）" if passed
                                                   else f"有檢查沒做到：{rep['verified']} / {rep['skipped']}")
                                    + (f"，重試了 {retries} 次" if retries else ""))
            if not passed:
                break
        drv._transit(list(cfg["home"]), ctx, "待命點")
        n = sum(d["ok"] for d in done)
        save_status(cfg, areas_trial={"route": list(route), "passed": n, "of": len(moves), "moves": done})
        (ok if n == len(moves) else warn)(f"{n}/{len(moves)} 次成功，手臂已回 home")
        return 0 if n == len(moves) else 1
    except KeyboardInterrupt:
        stopped = drv.stop_motion()
        bad(f"Ctrl+C（{where}）：已送出停止" if stopped else "Ctrl+C：停止指令沒有送成功！請立刻按實體急停")
        return 130
    except (ArmDriverError, ArmInterrupted) as err:
        safe = bool(getattr(err, "details", {}).get("arm_safe"))
        if not safe:
            drv.stop_motion()
        bad(f"{where}：{getattr(err, 'code', getattr(err, 'reason', ''))}: {err}")
        n = sum(d["ok"] for d in done)
        save_status(cfg, areas_trial={"route": list(route), "passed": n, "of": len(moves), "moves": done,
                                      "stopped": f"{where}: {err}"})
        warn(f"{n}/{len(moves)} 次成功；" + ("手臂在安全位置" if safe else "手臂停在原地，請看夾爪上有沒有東西"))
        return 1
    except Exception as err:
        if type(err).__name__ != "PerceptionNotReady":
            drv.stop_motion()
            raise
        bad(str(err))
        return 1
    finally:
        sess.close()


if __name__ == "__main__":
    config = load_config(os.environ.get("TM5_CONFIG", os.path.expanduser("~/project_a_arm/tm5_site.json")))
    chosen = tuple(sys.argv[1:]) or ROUTE
    unknown = [n for n in chosen if n not in config["areas"] or n not in config["locations"]]
    problem = f"沒有這些地點：{unknown}" if unknown else route_problem(chosen)
    if problem:
        bad(problem)
        sys.exit(2)
    if robot_node_running():
        bad("robot_node 正在執行，請先停掉")
        sys.exit(2)
    sys.exit(run(config, Guide(), chosen))
