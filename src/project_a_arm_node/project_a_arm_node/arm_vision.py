"""On-site camera / gripper-sensor setup for the real TM5 (run with only the TM driver up, robot_node STOPPED).

  arm_vision gripper            # 2 min: does hw3's gripper tell "holding something"? (open / empty / pen)
  arm_vision reference [LOOK]   # empty-bench photo from the look pose
  arm_vision calib [LOOK]       # 5 coins: photo, touch each with the gripper tip -> pixel->mm homography
  arm_vision yaw [AREA]         # a pen laid where the gripper grasps it at the taught pose -> yaw offset
  arm_vision touch [AREA]       # detect an item, move ABOVE its centre for you to check by eye, then home
  arm_vision look [AREA|ALL]    # what the camera sees per area (table), nothing grasped
  arm_vision summary            # what is set up, what is missing, which level to try
  arm_vision level off|verify|areas   # write the site config AND tell a running robot_node (no restart)

Every motion first prints what will happen and waits for Enter ('s' skips, 'q' quits); Ctrl+C stops the
robot (StopAndClearBuffer).  Nothing here grasps.  Verified against the fake driver only.
"""
import argparse
import copy
import itertools
import json
import sys
import time
from pathlib import Path

from project_a_arm_node.arm_check import (
    Guide, _open_site, bad, fmt, init_ros_keep_sigint, ok, read_still_pose, robot_node_running, warn)
from project_a_arm_node.driver_base import ArmDriverError, ArmInterrupted
from project_a_arm_node.tm5_config import MODULES, ConfigError, load_config
from project_a_arm_node.tm5_driver import OPERATOR_TOPIC, Tm5Driver, _OperatorCtx

STATUS_FILE = "vision/status.json"


# ------------------------------------------------------------------ small helpers
def save_raw(path, raw):
    import shutil
    backup = path.with_suffix(".json.bak")
    if not backup.exists():
        shutil.copy(path, backup)
    path.write_text(json.dumps(raw, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def set_perception_key(config_path, *keys_and_value):
    """set_perception_key(path, "grasp", "yaw_offset_deg", 3.5) -> writes raw JSON (validated first)."""
    from project_a_arm_node.tm5_config import validate_config
    path, raw = _open_site(config_path)
    trial = copy.deepcopy(raw)
    node = trial.setdefault("perception", {})
    *keys, last, value = keys_and_value
    for key in keys:
        node = node.setdefault(key, {})
    node[last] = value
    validate_config(copy.deepcopy(trial))
    save_raw(path, trial)
    return path


def status_path(cfg):
    return Path(cfg["_path"]).parent / STATUS_FILE


def load_status(cfg):
    try:
        return json.loads(status_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_status(cfg, **entries):
    data = load_status(cfg)
    data.update({k: dict(v, at=time.strftime("%Y-%m-%d %H:%M")) for k, v in entries.items()})
    p = status_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")


def publish_level(level):
    import rclpy
    from std_msgs.msg import String
    if not rclpy.ok():
        rclpy.init()
    node = rclpy.create_node("project_a_arm_vision_operator")
    pub = node.create_publisher(String, OPERATOR_TOPIC, 10)
    end = time.monotonic() + 3
    while pub.get_subscription_count() == 0 and time.monotonic() < end:
        rclpy.spin_once(node, timeout_sec=0.1)
    seen = pub.get_subscription_count() > 0
    for _ in range(3 if seen else 0):
        pub.publish(String(data=json.dumps({"action": "perception", "level": level})))
        rclpy.spin_once(node, timeout_sec=0.1)
    node.destroy_node()
    return seen


class Session:
    """A Tm5Driver used directly (robot_node stopped) for setup moves and pictures."""

    def __init__(self, cfg, guide, link=None):
        if link is None:
            init_ros_keep_sigint()
        self.own = link is None
        self.cfg = cfg
        self.guide = guide
        self.drv = Tm5Driver(config=cfg, armed=True, allow_unverified=True, logger=print, link=link)
        self.drv._need_home_check = False
        self.drv._enable_images()
        self.ctx = _OperatorCtx()
        if self.own:
            time.sleep(1.0)  # let the image subscription connect

    def vision(self):
        return self.drv.vision()

    def look_pose(self, name):
        try:
            return self.vision().look_pose(name)
        except Exception as err:
            raise SystemExit(bad(str(err)) or 2)

    def move(self, pose, label, lines=()):
        lines = [f"目標 {fmt(pose)}（先升到安全高度再 PTP，慢速）", *lines, "手放在急停上"]
        if not self.guide.confirm(f"移到{label}", lines):
            return False
        self.drv._transit(list(pose), self.ctx, label)
        return True

    def picture(self, name, label="視角"):
        """Move to look `name` (asks first), take a picture: (rgb image, actual pose) or (None, None)."""
        from project_a_arm_node import tm5_perception as tp
        pose = self.look_pose(name)
        if not self.move(pose, f"{label} {name}", ["相機會拍一張照片（TMflow 視覺工作 "
                                                   f"{self.cfg['photo']['vision_job']}）"]):
            return None, None
        self.ctx.sleep(max(0.3, self.cfg["perception"]["settle_sec"]))
        frame = self.drv._grab_frame(self.ctx)
        image = tp.ros_image_to_rgb(frame)
        actual = self.drv.current_pose_mmdeg() or pose
        ok(f"拍到 {image.shape[1]}x{image.shape[0]} 的照片，相機位置 {fmt(actual)}")
        return image, actual

    def look(self, area_or_name):
        look = self.drv._look(area_or_name, self.ctx)
        return look

    def home(self):
        if self.guide.confirm("回待命點", [f"目標 {fmt(self.cfg['home'])}"]):
            self.drv._transit(list(self.cfg["home"]), self.ctx, "待命點")

    def close(self):
        self.drv.close()
        if self.own:
            import rclpy
            rclpy.try_shutdown()


# ------------------------------------------------------------------ steps
def step_gripper(cfg, config_path, guide, link=None):
    """Read the digital inputs with the gripper open, closed on nothing, and closed on a pen."""
    from project_a_arm_node.tm5_link import TYPE_DIGITAL_OUT
    drv = Tm5Driver(config=cfg, armed=True, allow_unverified=True, logger=print, link=link)
    grip = cfg["gripper"]
    module = MODULES[grip["module"]]

    def set_grip(close):
        state = grip["close_state"] if close else 1 - grip["close_state"]
        okay = drv.link.io(module, TYPE_DIGITAL_OUT, grip["pin"], float(state))
        if not okay:
            raise SystemExit(bad("夾爪指令 /set_io 沒成功（TM driver？）") or 2)
        time.sleep(max(grip["close_wait_sec"], 0.8))
        entry = drv.link.feedback()
        if entry is None:
            raise SystemExit(bad("讀不到 /feedback_states") or 2)
        return list(entry[1].ee_digital_input), list(entry[1].cb_digital_input)

    print("夾爪感測器測試：手臂不會移動，只有夾爪開合。手指不要放在夾爪之間；筆拿尾端。")
    states = {}
    plan = [("open", False, "張開夾爪"), ("empty", True, "夾爪『空夾』（中間什麼都沒有）"),
            ("pen", True, "把一支筆放在夾爪中間（手拿筆的尾端），然後夾緊")]
    for key, close, title in plan:
        if key == "pen":
            set_grip(False)
        if not guide.confirm(title, ["只動夾爪；按 Enter 後會讀取所有數位輸入"]):
            return 0
        states[key] = set_grip(close)
        print(f"   末端 DI = {states[key][0]}   控制箱 DI = {states[key][1][:8]}")
    set_grip(False)
    found = []
    for bank, mod_name in ((0, "end_effector"), (1, "control_box")):
        empty, pen = states["empty"][bank], states["pen"][bank]
        for pin in range(min(len(empty), len(pen))):
            if empty[pin] != pen[pin]:
                found.append({"module": mod_name, "pin": pin, "active": int(pen[pin])})
    if not found:
        warn("空夾和夾筆時所有輸入都一樣：這個夾爪沒有『夾到東西』的訊號，夾取感測維持關閉（靠相機檢查）")
        save_status(cfg, gripper_sensor={"found": False})
        return 0
    best = found[0]
    ok(f"找到訊號：{best['module']} DI{best['pin']}，夾到東西時 = {best['active']}"
       + (f"（另有 {len(found) - 1} 個候選）" if len(found) > 1 else ""))
    if guide.confirm("把這個訊號設為夾取感測器並打開", [f"gripper.grasp_sensor = {best}", "use_grasp_sensor = true"]):
        from project_a_arm_node.tm5_config import validate_config
        path, raw = _open_site(config_path)
        trial = copy.deepcopy(raw)
        trial.setdefault("gripper", {})["grasp_sensor"] = best
        trial["gripper"]["use_grasp_sensor"] = True
        validate_config(copy.deepcopy(trial))
        save_raw(path, trial)
        ok(f"已寫入 {path.name}；robot_node 重開後生效")
    save_status(cfg, gripper_sensor={"found": True, **best})
    return 0


def step_reference(sess, name, config_path):
    from project_a_arm_node import tm5_image
    print(f"空桌參考照（視角 {name}）：把要搬的物品都拿開，只留下固定不動的東西（收納盒、膠帶標線）。")
    print("燈光、窗簾之後不要再改；改了就重拍這一步。")
    image, pose = sess.picture(name, "參考照視角")
    if image is None:
        return 0
    look = sess.cfg["perception"]["looks"][name]
    out = sess.vision().path(look.get("reference_image") or f"vision/{name}_reference.png")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(tm5_image.rgb_array_to_png(image))
    ok(f"參考照存到 {out}")
    save_status(sess.cfg, **{f"reference_{name}": {"file": str(out), "pose": pose}})
    return 0


def best_pairing(pixels, table):
    """Assign detected blobs (pixels) to touched points (table mm): (homography, rms_mm, order, ratio)."""
    from project_a_arm_node import tm5_perception as tp
    import numpy as np
    results = []
    for perm in itertools.permutations(range(len(pixels)), len(table)):
        px = [pixels[i] for i in perm]
        try:
            homo = tp.Homography.from_points(px, table)
        except (np.linalg.LinAlgError, ValueError):
            continue
        err = np.linalg.norm(homo.to_mm(np.array(px, float)) - np.array(table, float), axis=1)
        results.append((float(np.sqrt((err ** 2).mean())), perm, homo))
    results.sort(key=lambda r: r[0])
    if not results:
        return None, None, None, None
    rms, perm, homo = results[0]
    ratio = results[1][0] / max(rms, 1e-6) if len(results) > 1 else float("inf")
    return homo, rms, perm, ratio


def step_calib(sess, name, config_path, n_coins=5, marks=False, link_touch=None):
    from project_a_arm_node import tm5_perception as tp
    vis = sess.vision()
    look = sess.cfg["perception"]["looks"][name]
    ref_p = vis.path(look.get("reference_image"))
    if not ref_p or not ref_p.is_file():
        bad("先拍空桌參考照：start.sh vision-reference")
        return 2
    reference = tp.load_rgb_image(ref_p)
    print(f"視覺校正（視角 {name}）：在桌上放 {n_coins} 個硬幣或瓶蓋（顏色要和桌面不同），")
    print("分散放在 A/B 格、桌面和交付區附近（越分散越準），放好就不要再碰。")
    if not sess.guide.confirm("硬幣放好了", [f"{n_coins} 個，都在相機看得到的地方"]):
        return 0
    image, pose = sess.picture(name, "校正視角")
    if image is None:
        return 0
    probe = tp.Homography(vis.assets(name)[0].H) if vis.path(look.get("calibration")) and \
        vis.path(look.get("calibration")).is_file() else tp.Homography([[1, 0, 0], [0, 1, 0], [0, 0, 1]])
    blobs = tp.detect(image, probe, reference, min_area_mm2=4.0, threshold=sess.cfg["perception"]["threshold"])
    pixels = [b["center_px"] for b in blobs[:n_coins + 3]]
    if len(pixels) < n_coins:
        bad(f"只看到 {len(pixels)} 個東西（要 {n_coins} 個）：硬幣和桌面顏色太像，或在畫面外")
        return 1
    if len(pixels) > n_coins:
        warn(f"看到 {len(pixels)} 個東西，用最大的 {n_coins} 個（多的可能是陰影或雜物）")
        pixels = [b["center_px"] for b in blobs[:n_coins]]
    if marks:
        dm = sess.cfg.get("desk_marks") or {}
        table = [dm[k] for k in sorted(dm)][:n_coins]
        if len(table) < n_coins:
            bad(f"設定檔只有 {len(table)} 個 desk_marks（arm_teach mark1..）")
            return 2
    else:
        table = []
        print("現在用教導器或手拉，把夾爪尖端（夾爪閉合）移到每個硬幣的正中心上方輕碰，停好按 Enter。順序隨意。")
        for i in range(n_coins):
            answer = sess.guide.confirm(f"第 {i + 1}/{n_coins} 個硬幣", ["夾爪尖端對準硬幣中心、停好"])
            if not answer:
                return 0
            pose_i, problem = read_still_pose(link_touch or sess.drv.link)
            if pose_i is None:
                bad(problem)
                return 1
            table.append(pose_i[:2])
            ok(f"硬幣 {i + 1}: X={pose_i[0]:.1f} Y={pose_i[1]:.1f}")
    homo, rms, perm, ratio = best_pairing(pixels, table)
    if homo is None:
        bad("算不出校正（點太接近或排成一直線）：硬幣放分散一點再試")
        return 1
    verdict = "好" if rms < 3 else ("可用" if rms < 6 else "太差")
    (ok if rms < 6 else bad)(f"校正誤差 {rms:.1f} mm（{verdict}）；配對清楚度 {ratio:.1f}（>3 才算明確）")
    if ratio < 3:
        warn("硬幣配對不夠明確：放成不規則形狀（不要排成正方形或直線）再校正一次")
    if rms >= 6 and not sess.guide.confirm("誤差偏大，仍要存檔嗎？", ["建議重拍或硬幣碰準一點"]):
        return 1
    data = {"matrix": homo.H.tolist(), "pixels": [pixels[i] for i in perm], "table_mm": table,
            "image_size": [int(image.shape[1]), int(image.shape[0])], "pose": pose, "rms_mm": round(rms, 2),
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"), "note": f"{n_coins} coins, look {name}"}
    out = vis.path(look.get("calibration") or f"vision/{name}_calibration.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=1), encoding="utf-8")
    ok(f"校正存到 {out}；把硬幣拿走，然後重拍參考照（start.sh vision-reference）")
    save_status(sess.cfg, **{f"calib_{name}": {"rms_mm": round(rms, 2), "ratio": round(ratio, 1)}})
    return 0


def step_yaw(sess, area, config_path):
    from project_a_arm_node import tm5_perception as tp
    vis = sess.vision()
    ref = sess.drv._ref_pose(None, area)
    print(f"轉角校正：把一支筆（細長的東西）放在 {area}，擺成『手臂在教點姿態下夾得起來』的方向")
    print("（夾爪兩指會從筆的兩側夾）。筆中心大約對準教點。")
    if not sess.guide.confirm("筆放好了", []):
        return 0
    look = sess.look(area)
    det = vis.present(vis.area_dets(look.detections, area), ref[:2], radius=60)
    if det is None or det.get("yaw_deg") is None:
        bad(f"在 {area} 附近沒看到細長物品（看到 {len(look.detections)} 個東西）")
        return 1
    offset = round(tp.norm_yaw(ref[5] - det["yaw_deg"]), 1)
    old = sess.cfg["perception"]["grasp"]["yaw_offset_deg"]
    ok(f"相機看到夾的方向 {det['yaw_deg']:.1f}°，教點 Rz {ref[5]:.1f}° → yaw_offset = {offset}°（原本 {old}°）")
    if abs(offset) > 30:
        warn("偏差很大：確認筆真的擺成夾得起來的方向；或相機/工具座標的 Rz 定義不同（記下來告訴組員）")
    if sess.guide.confirm("寫入 perception.grasp.yaw_offset_deg", [f"{old} → {offset}"]):
        set_perception_key(config_path, "grasp", "yaw_offset_deg", offset)
        sess.cfg["perception"]["grasp"]["yaw_offset_deg"] = offset
        ok("已寫入；robot_node 重開後生效")
    save_status(sess.cfg, yaw={"offset_deg": offset, "area": area})
    return 0


def step_touch(sess, area):
    from project_a_arm_node.tm5_look import GraspRefused
    vis = sess.vision()
    ref = sess.drv._ref_pose(None, area)
    print(f"偵測再對準測試（{area}）：放一個要搬的物品在 {area} 區域內（可以故意放歪一點）。手臂只會停在物品上方。")
    if not sess.guide.confirm("物品放好了", []):
        return 0
    look = sess.look(area)
    dets = vis.area_dets(look.detections, area)
    det, why = vis.choose(dets, None, ref[:2])
    if det is None:
        bad(why)
        return 1
    try:
        pose = vis.grasp_pose(det, area, ref, [d for d in look.detections if d is not det])
    except GraspRefused as err:
        bad(f"會拒絕夾：{err}")
        save_status(sess.cfg, touch={"area": area, "result": "refused", "why": str(err)})
        return 1
    print(f"   相機：中心 {det['center_mm']}、夾的方向 {det['yaw_deg']}°、約 {det['length_mm']:.0f}×{det['width_mm']:.0f} mm")
    above = [pose[0], pose[1], max(pose[2] + 60, sess.cfg["transit_z_mm"]), *pose[3:]]
    if not sess.move(above, f"{area} 物品上方（安全高度）", ["看：夾爪中心是不是在物品正上方？兩指是不是在物品兩側？"]):
        return 0
    low = [pose[0], pose[1], pose[2] + 15, *pose[3:]]
    if sess.guide.confirm("再下降到夾取高度上方 15 mm（不夾）", [f"目標 {fmt(low)}", "看兩指和物品的相對位置"]):
        sess.drv._vertical(low, sess.ctx, "物品上方 15 mm")
        good = input("   夾爪有對準嗎？y=對準 / n=偏了 > ").strip().lower() == "y"
        sess.drv._vertical(above, sess.ctx, "升回安全高度")
    else:
        good = input("   從上方看，夾爪有對準嗎？y=對準 / n=偏了 > ").strip().lower() == "y"
    save_status(sess.cfg, touch={"area": area, "result": "aligned" if good else "off", "pose": pose})
    (ok if good else warn)("記錄：" + ("對準" if good else "偏了 → 重做 vision-calib / vision-yaw"))
    sess.home()
    return 0


def step_look(sess, where):
    vis = sess.vision()
    areas = sorted(sess.cfg["areas"]) if where in (None, "ALL") else [where]
    for name in vis.look_names_for(areas):
        look = sess.look(name)
        print(f"\n視角 {name}：看到 {len(look.detections)} 個東西（照片 {look.saved or '未存'}）")
        for loc in areas:
            if sess.cfg["areas"][loc]["look"] != name:
                continue
            dets = vis.area_dets(look.detections, loc)
            text = "、".join(f"({d['center_mm'][0]:.0f},{d['center_mm'][1]:.0f}) {d['length_mm']:.0f}×"
                            f"{d['width_mm']:.0f}mm" for d in dets) or "空"
            print(f"   {loc:<10} {text}")
    sess.home()
    return 0


def summary(cfg):
    from project_a_arm_node import tm5_look
    st = load_status(cfg)
    per = cfg["perception"]
    print(f"視覺等級（設定檔）: {per['level']}   夾取感測: {'開' if cfg['gripper']['use_grasp_sensor'] else '關'}")
    try:
        import numpy  # noqa: F401
        from project_a_arm_node import tm5_perception as tp
        ok(f"numpy 可用；偵測程式：{'vision-core 版（desk_vision）' if tp.BACKEND['name'] == 'desk_vision' else '內建簡易版'}")
    except ImportError:
        bad("沒有 numpy：sudo apt install python3-numpy")
        return 1
    vis = tm5_look.Perception(cfg)
    problems = vis.problems()
    for name in sorted(per["looks"]):
        cal = st.get(f"calib_{name}")
        print(f"視角 {name}: 校正 {('%.1f mm' % cal['rms_mm']) if cal else '沒有'}；"
              f"參考照 {'有' if st.get('reference_' + name) else '?'}")
    print(f"轉角偏移 yaw_offset = {per['grasp']['yaw_offset_deg']}°"
          + ("" if st.get("yaw") else "（還沒做 vision-yaw）"))
    touch = st.get("touch")
    print(f"對準測試: {touch['result'] + ' @ ' + touch['area'] if touch else '還沒做 vision-touch'}")
    gs = st.get("gripper_sensor")
    print(f"夾爪感測測試: {('有訊號 DI' + str(gs.get('pin'))) if gs and gs.get('found') else ('沒有訊號' if gs else '還沒做')}")
    for p in problems:
        warn(p)
    cal_ok = all((st.get(f"calib_{n}") or {}).get("rms_mm", 99) < 6 for n in vis.look_names_for(sorted(cfg["areas"])))
    ready = not problems and cal_ok
    aligned = (touch or {}).get("result") == "aligned"
    print("\n建議：", end="")
    if not ready:
        print("level off（視覺還沒準備好）；照 start.sh 的 vision 步驟做完再試 verify")
    elif not aligned:
        print("level verify（只檢查有沒有、不改夾取位置）；vision-touch 對準後才試 areas")
    else:
        print("level verify 跑一次正常搬運都過 → 再試 areas；areas 失敗一次就退回 verify")
    return 0


# ------------------------------------------------------------------ entry
def main(argv=None):
    import os
    parser = argparse.ArgumentParser(prog="arm_vision", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("verb", choices=("gripper", "reference", "calib", "yaw", "touch", "look", "summary", "level"))
    parser.add_argument("arg", nargs="?", help="look name, area, or level")
    parser.add_argument("--config", default=os.environ.get("TM5_CONFIG", "~/project_a_arm/tm5_site.json"))
    parser.add_argument("--coins", type=int, default=5, help="calib: number of coins (5..7)")
    parser.add_argument("--marks", action="store_true", help="calib: use desk_marks from arm_teach instead of touching")
    parser.add_argument("--yes", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except (ConfigError, OSError) as err:
        bad(f"設定檔有錯：{err}")
        return 2
    guide = Guide(args.yes)
    if args.verb == "summary":
        return summary(cfg)
    if args.verb == "level":
        if args.arg not in ("off", "verify", "areas"):
            bad("用法：arm_vision level off|verify|areas")
            return 2
        path = set_perception_key(args.config, "level", args.arg)
        ok(f"設定檔 {path.name}: perception.level = {args.arg}")
        if publish_level(args.arg):
            ok("已通知執行中的 robot_node（不用重開）")
        else:
            warn("沒有 robot_node 在跑；下次啟動 robot_node 就會用這個等級")
        return 0
    if robot_node_running():
        bad("robot_node 正在執行：設定步驟和 robot_node 不能同時控制手臂，請先停掉 robot_node")
        return 2
    if args.verb == "gripper":
        import rclpy
        init_ros_keep_sigint()
        try:
            return step_gripper(cfg, args.config, guide)
        finally:
            rclpy.try_shutdown()
    sess = Session(cfg, guide)
    look_name = args.arg or cfg["perception"]["default_look"]
    try:
        if args.verb == "reference":
            return step_reference(sess, look_name, args.config)
        if args.verb == "calib":
            return step_calib(sess, look_name, args.config, n_coins=max(5, min(7, args.coins)), marks=args.marks)
        if args.verb == "yaw":
            return step_yaw(sess, args.arg or "A1", args.config)
        if args.verb == "touch":
            return step_touch(sess, args.arg or "A1")
        if args.verb == "look":
            return step_look(sess, args.arg or "ALL")
    except KeyboardInterrupt:
        if sess.drv.stop_motion():
            bad("Ctrl+C：已送出停止")
        else:
            bad("Ctrl+C：停止指令沒有送成功！請立刻按實體急停")
        return 130
    except (ArmDriverError, ArmInterrupted) as err:
        sess.drv.stop_motion()
        bad(f"{getattr(err, 'code', getattr(err, 'reason', ''))}: {err}")
        return 1
    finally:
        sess.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
