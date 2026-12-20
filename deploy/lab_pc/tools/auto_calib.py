#!/usr/bin/env python3
"""Hands-free camera calibration for the TM5 eye-in-hand camera (no coin touching).

The arm photographs the same 5 coins from 9 known poses at one height.  Because the robot knows exactly how far
it moved and turned between photos, the pixel -> table-mm mapping (and where the camera sits relative to the
gripper axis) can be solved without touching anything.  Writes vision/main_calibration.json in the same format
as `start.sh vision-calib`.     bash: source ~/project_a_arm/env.sh && python3 ~/project_a_arm/auto_calib.py
"""
import json
import math
import os
import sys
import time

import cv2
import numpy as np

from project_a_arm_node import tm5_image, tm5_perception as tp
from project_a_arm_node.arm_check import Guide, bad, fmt, ok, robot_node_running, warn
from project_a_arm_node.arm_vision import Session, save_status
from project_a_arm_node.driver_base import ArmDriverError, ArmInterrupted
from project_a_arm_node.tm5_config import load_config

COIN_MM = 26.0          # NT$10
CY0 = 100.0             # first guess: camera centre in front of the gripper axis (mm)
MAX_RMS = 1.5


def axes(rz):
    a = math.radians(rz)
    return np.array([math.cos(a), math.sin(a)]), np.array([math.sin(a), -math.cos(a)])


def plan(main, look=(44.0, -44.0)):
    """9 poses [x, y, z, rx, ry, rz]: the photo pose, then around the coins with shifts and turns."""
    tx, ty = axes(main[5])
    m = np.array(main[:2], float)
    centre = m + look[0] * tx + look[1] * ty
    target = centre + CY0 * ty
    out = [list(map(float, main))]
    for d in ((0, 0), (45, 0), (-45, 0), (0, 35)):
        p = centre + d[0] * tx + d[1] * ty
        out.append([*p, main[2], main[3], main[4], main[5]])
    for turn in (-40, -20, 20, 40):
        rz = main[5] + turn
        p = target - CY0 * axes(rz)[1]
        out.append([*p, main[2], main[3], main[4], rz])
    return [[round(float(v), 1) for v in p] for p in out]


def find_coins(rgb):
    """Round, coin-sized, not paper-white blobs on the dark bench: [(u, v, diameter_px)]."""
    g = cv2.GaussianBlur(rgb.max(axis=2), (9, 9), 0)
    mask = cv2.morphologyEx((g > 28).astype(np.uint8), cv2.MORPH_CLOSE, np.ones((15, 15), np.uint8))
    found = []
    h, w = g.shape
    for c in cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)[0]:
        area, per = cv2.contourArea(c), cv2.arcLength(cv2.convexHull(c), True)
        hull = cv2.contourArea(cv2.convexHull(c))
        dia = 2 * math.sqrt(hull / math.pi)
        if not 140 < dia < 250 or area < 0.9 * hull or 4 * math.pi * hull / per ** 2 < 0.93:
            continue
        (u, v), (a, b), _ = cv2.fitEllipse(cv2.convexHull(c))
        x, y, bw, bh = cv2.boundingRect(c)
        if min(a, b) / max(a, b) < 0.92 or x < 12 or y < 12 or x + bw > w - 12 or y + bh > h - 12:
            continue
        found.append((u, v, dia))
    return found


def to_mm(h8, px):
    q = np.c_[px, np.ones(len(px))] @ np.append(h8, 1.0).reshape(3, 3).T
    return q[:, :2] / q[:, 2:]


def moved(mm, p0, p1, sign=1.0):
    a = math.radians(sign * (p1[5] - p0[5]))
    rot = np.array([[math.cos(a), -math.sin(a)], [math.sin(a), math.cos(a)]])
    return (mm - np.array(p0[:2])) @ rot.T + np.array(p1[:2])


def solve(shots, size, sign=1.0):
    """shots: [(pose, [(u, v, dia)])].  -> dict(H, table, rms, n, per_shot) or None."""
    w, h = size
    p0, first = shots[0]
    s = COIN_MM / float(np.median([c[2] for _p, cs in shots for c in cs]))
    tx, ty = axes(p0[5])
    k = 1.0 / 1000.0                                   # pixels are scaled to keep the problem well conditioned
    o = np.array(p0[:2]) + s * w / 2 * tx + (CY0 + s * h / 2) * ty
    h8 = np.array([-s * tx[0] / k, -s * ty[0] / k, o[0], -s * tx[1] / k, -s * ty[1] / k, o[1], 0.0, 0.0])
    table = to_mm(h8, np.array([c[:2] for c in first]) * k)
    n = len(table)
    res = None
    for stage, gate in ((0, 35.0), (1, 35.0), (1, 12.0), (1, 6.0)):
        obs = []
        for i, (pose, cs) in enumerate(shots):
            if stage == 0 and abs(pose[5] - p0[5]) > 1.0:
                continue
            px = np.array([c[:2] for c in cs]) * k
            mm = moved(to_mm(h8, px), p0, pose, sign)
            used = set()
            for q, m in sorted(zip(px.tolist(), mm.tolist()), key=lambda t: np.linalg.norm(table - t[1], axis=1).min()):
                d = np.linalg.norm(table - m, axis=1)
                j = int(d.argmin())
                if d[j] < gate and j not in used:
                    used.add(j)
                    obs.append((i, j, q))
        if len(obs) < 4 + n:
            return None

        def residual(v):
            out = []
            tab = v[8:].reshape(-1, 2)
            for i in sorted({o[0] for o in obs}):
                js = [(o[1], o[2]) for o in obs if o[0] == i]
                mm = moved(to_mm(v[:8], np.array([q for _j, q in js])), p0, shots[i][0], sign)
                out.append(mm - tab[[j for j, _q in js]])
            r = np.concatenate(out)
            # stage 0 (shifts only) cannot see the absolute offset: hold it near the first guess
            extra = 1e-3 * (tab.mean(0) - table0) if stage == 0 else np.zeros(2)
            return np.append(r.ravel(), extra)

        table0 = table.mean(0).copy()
        v = np.append(h8, table.ravel())
        lam = 1e-6
        r = residual(v)
        for _ in range(60):
            step = np.maximum(1e-6, np.abs(v) * 1e-6)
            jac = np.stack([(residual(v + np.eye(len(v))[q] * step[q]) - r) / step[q] for q in range(len(v))], axis=1)
            a = jac.T @ jac
            dv = -np.linalg.solve(a + lam * np.diag(np.diag(a) + 1e-12), jac.T @ r)
            r2 = residual(v + dv)
            if r2 @ r2 <= r @ r:
                done = abs(r @ r - r2 @ r2) < 1e-10
                v, r, lam = v + dv, r2, max(lam / 5, 1e-9)
                if done:
                    break
            else:
                lam *= 10
        h8, table = v[:8], v[8:].reshape(-1, 2)
        e = np.linalg.norm(r[:-2].reshape(-1, 2), axis=1)
        res = (e, obs)
    e, obs = res
    H = np.append(h8, 1.0).reshape(3, 3) @ np.diag([k, k, 1.0])
    return {"H": H / H[2, 2], "table": table, "rms": float(np.sqrt((e ** 2).mean())), "worst": float(e.max()),
            "n": len(obs), "per_shot": {i: sum(1 for o in obs if o[0] == i) for i in range(len(shots))}}


def describe(res, shots, size):
    """Independent sanity numbers: coin diameter in mm, field of view, camera offset from the gripper axis."""
    homo = tp.Homography(res["H"])
    dias = []
    for u, v, d in shots[0][1]:
        m = homo.to_mm(np.array([[u - d / 2, v], [u + d / 2, v], [u, v - d / 2], [u, v + d / 2]], float))
        dias.append((np.linalg.norm(m[1] - m[0]) + np.linalg.norm(m[3] - m[2])) / 2)
    w, h = size
    c = homo.to_mm(np.array([[w / 2, h / 2], [0, h / 2], [w, h / 2], [w / 2, 0], [w / 2, h]], float))
    tx, ty = axes(shots[0][0][5])
    off = c[0] - np.array(shots[0][0][:2])
    return {"coin_mm": float(np.mean(dias)), "fov_mm": [float(np.linalg.norm(c[2] - c[1])), float(np.linalg.norm(c[4] - c[3]))],
            "offset_mm": [float(off @ tx), float(off @ ty)]}


def run(cfg, guide, sess=None):
    sess = sess or Session(cfg, guide)
    vis_dir = os.path.join(os.path.dirname(cfg["_path"]), "vision")
    os.makedirs(os.path.join(vis_dir, "shots"), exist_ok=True)
    main = sess.look_pose("main")
    poses = plan(main)
    try:
        end = time.monotonic() + 8
        while (sess.drv.link.feedback() is None or not sess.drv.link.services_ready()) and time.monotonic() < end:
            time.sleep(0.2)
        good, why, _msg = sess.drv.feedback_status()
        if not good or not sess.drv.link.services_ready():
            bad(f"手臂還沒準備好：{why}（確認驅動視窗開著、專案有按 Play 停在 Listen）")
            return 1
        if not guide.confirm("自動校正：手臂會自己拍 9 張照片（中途不用再按 Enter）",
                             ["5 個硬幣留在黑色桌面上，人退開，手放在急停上",
                              f"全部在高度 {main[2]:.0f} mm，拍照點周圍約 10 cm 內，夾爪最多轉 40 度",
                              *[f"{i + 1}. {fmt(p)}" for i, p in enumerate(poses)]]):
            return 0
        shots, size = [], None
        for i, p in enumerate(poses):
            sess.drv._transit(list(p), sess.ctx, f"校正照 {i + 1}")
            sess.ctx.sleep(0.8)
            img = tp.ros_image_to_rgb(sess.drv._grab_frame(sess.ctx))
            actual = sess.drv.current_pose_mmdeg() or p
            size = (img.shape[1], img.shape[0])
            open(os.path.join(vis_dir, "shots", f"autocal_{i + 1}.png"), "wb").write(tm5_image.rgb_array_to_png(img))
            coins = find_coins(img)
            shots.append(([float(v) for v in actual], coins))
            print(f"   第 {i + 1}/9 張：看到 {len(coins)} 個硬幣", flush=True)
        json.dump([{"pose": p, "coins": c} for p, c in shots], open(os.path.join(vis_dir, "autocal_shots.json"), "w"))
        if len(shots[0][1]) < 4 or sum(len(c) >= 3 for _p, c in shots) < 7:
            bad("看到的硬幣太少，沒有校正。硬幣請放在黑色桌面、不要碰到白紙")
            return 1
        shots = [s for s in shots if len(s[1]) >= 2]
        res = solve(shots, size)
        if res is None:
            bad("算不出校正（硬幣對不起來）")
            return 1
        flipped = solve(shots, size, sign=-1.0)
        d = describe(res, shots, size)
        total = sum(len(c) for _p, c in shots)
        rival = bool(flipped and flipped["n"] > 0.9 * res["n"] and flipped["rms"] < 3 * max(res["rms"], 0.3))
        print(f"   誤差 {res['rms']:.2f} mm（最大 {res['worst']:.2f}），{total} 個觀測用了 {res['n']} 個"
              f"（反向旋轉假設只對得上 {flipped['n'] if flipped else 0} 個）")
        print(f"   量到的硬幣直徑 {d['coin_mm']:.1f} mm（10 元硬幣應為 26.0）；一張照片拍到 {d['fov_mm'][0]:.0f}×{d['fov_mm'][1]:.0f} mm；"
              f"相機離夾爪軸心 {d['offset_mm'][0]:.1f}, {d['offset_mm'][1]:.1f} mm")
        if res["rms"] > MAX_RMS or abs(d["coin_mm"] - COIN_MM) > 1.5 or res["n"] < 0.85 * total or rival:
            bad("結果不夠可靠，沒有存檔（請把畫面留著）")
            return 1
        out = os.path.join(vis_dir, "main_calibration.json")
        if os.path.exists(out):
            os.replace(out, out + ".bak")
        px0 = [[c[0], c[1]] for c in shots[0][1]]
        json.dump({"matrix": res["H"].tolist(), "pixels": px0, "table_mm": tp.Homography(res["H"]).to_mm(np.array(px0)).tolist(),
                   "image_size": list(size), "pose": shots[0][0], "rms_mm": round(res["rms"], 2),
                   "created_at": time.strftime("%Y-%m-%d %H:%M:%S"), "note": "auto_calib.py, 9 poses, no touching"},
                  open(out, "w"), indent=1)
        save_status(cfg, calib_main={"rms_mm": round(res["rms"], 2), "ratio": 99.0, "method": "auto"})
        ok(f"校正存到 {out}（誤差 {res['rms']:.2f} mm）")
        mid = np.array(main[:2]) + 100 * axes(main[5])[1]
        coin = min(res["table"].tolist(), key=lambda t: math.dist(t, mid))
        above = [round(coin[0], 1), round(coin[1], 1), cfg["transit_z_mm"], main[3], main[4], main[5]]
        low = [*above[:2], 140.0, *above[3:]]
        if guide.confirm("對準檢查：移到一個硬幣的正上方", [f"先到 {fmt(above)}", f"再下降到 {fmt(low)}（尖端離桌面約 3 cm，不會碰到）",
                                                   "看夾爪尖端是不是正對硬幣中心"]):
            sess.drv._transit(above, sess.ctx, "硬幣上方")
            sess.drv._vertical(low, sess.ctx, "硬幣上方 3 cm")
            ans = input("   尖端對準硬幣中心嗎？y=對準 / n=偏了（請記下往哪邊偏幾 mm）> ").strip().lower()
            sess.drv._vertical(above, sess.ctx, "升回安全高度")
            save_status(cfg, autocal_check={"aligned": ans == "y", "coin_mm": [round(v, 1) for v in coin]})
            (ok if ans == "y" else warn)("對準" if ans == "y" else "偏了：跟 Claude 說往哪邊偏、偏多少")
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
    sys.exit(run(config, Guide()))
