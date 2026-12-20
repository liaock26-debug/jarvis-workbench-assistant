"""Venue bring-up check for the real TM5 (run BEFORE robot_node, with only the TM driver up).

  arm_check check   --config site.json            # read-only: config, network, driver, feedback
  arm_check guided  --config site.json            # + step-by-step motion test, Enter before each step
  arm_check teach   --config site.json            # record poses: jog the arm to a spot, press Enter
  arm_check discover [--config site.json]         # READ-ONLY: find the robot IP, how the driver was started, status
  arm_check list    --config site.json            # which locations are taught / interpolated / missing
  arm_check goto A1 --config site.json [--touch]  # move slowly above a taught pose to check it by eye
  arm_check arm | disarm                          # unlock / lock a running robot_node (operator step)

Nothing moves without a keypress.  Every motion step first prints what will happen and the exact
poses, then waits for Enter ('s' + Enter skips, 'q' + Enter quits).  Ctrl+C sends StopAndClearBuffer.
Guided order: gripper open/close -> home -> hover above an EMPTY slot -> touch-free dry run of one
pick-and-place (all poses raised, gripper not used) -> one real pick-and-place and back.
"""
import argparse
import copy
import json
import math
import socket
import subprocess
import sys
import time

from project_a_arm_node.driver_base import ArmDriverError, ArmInterrupted
from project_a_arm_node.tm5_config import (
    ALL_LOCATIONS, MULTI_SPOT_LOCATIONS, ConfigError, effective_speeds, load_config, summarize, validate_config,
)
from project_a_arm_node.tm5_driver import OPERATOR_TOPIC, Tm5Driver, _OperatorCtx

GREEN, RED, YELLOW, END = "\033[32m", "\033[31m", "\033[33m", "\033[0m"


def ok(text):
    print(f"{GREEN}[OK]{END}   {text}", flush=True)


def bad(text):
    print(f"{RED}[FAIL]{END} {text}", flush=True)


def warn(text):
    print(f"{YELLOW}[WARN]{END} {text}", flush=True)


def init_ros_keep_sigint():
    """rclpy.init() whose default SIGINT handler does not shut ROS down: with the default one Ctrl+C killed
    the context first, so StopAndClearBuffer could never be sent and the arm kept moving."""
    import rclpy
    from rclpy.signals import SignalHandlerOptions
    if not rclpy.ok():
        rclpy.init(signal_handler_options=SignalHandlerOptions.NO)


def tcp_open(host, port, timeout=1.0):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def ping(host):
    try:
        return subprocess.run(["ping", "-c", "1", "-W", "1", host], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=3).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return None


class Guide:
    def __init__(self, auto_yes=False):
        self.auto_yes = auto_yes

    def confirm(self, title, lines):
        print(f"\n=== {title} ===")
        for line in lines:
            print("   " + line)
        if self.auto_yes:
            print("   (--yes: auto-confirmed, TEST ONLY)")
            return True
        while True:
            answer = input("   按 Enter 執行 / s+Enter 跳過 / q+Enter 結束 > ").strip().lower()
            if answer == "":
                return True
            if answer == "s":
                return False
            if answer == "q":
                raise SystemExit(0)


def fmt(pose):
    return "[" + ", ".join(f"{v:.1f}" for v in pose) + "]"


def read_only_checks(drv, cfg, skip_network=False):
    """Return True when it is safe to try motion steps."""
    critical = True
    print(summarize(cfg))
    print()
    ok("config 格式與範圍正確")
    try:
        raw = json.load(open(cfg["_path"], encoding="utf-8"))
        todo = [loc for loc, e in (raw.get("locations") or {}).items() if isinstance(e, dict) and "_status" in e]
        if todo:
            warn(f"這些位置還是範本值、沒教過：{', '.join(todo)} → scripts/arm_check.sh teach")
    except (OSError, ValueError, KeyError):
        pass
    if cfg["untaught"]:
        warn(f"還沒教的位置：{', '.join(cfg['untaught'])}（手臂會拒絕需要它們的任務）→ arm_teach")
    if "Workbrench" in cfg["locations"] and len(cfg["locations"]["Workbrench"]["poses"]) < 2:
        warn("Workbrench 只教了 1 個放置點；示範時桌上會同時有筆和立可帶，請至少教 Workbrench#1、#2")
    if not cfg["operator_verified"]:
        warn("operator_verified=false：完成 guided 全部步驟並確認點位後，改成 true 才能讓 robot_node 啟動")
    ip = cfg["robot_ip"]
    if skip_network:
        warn("跳過網路檢查")
    else:
        p = ping(ip)
        (ok if p else warn)(f"ping {ip}: {'通' if p else '不通（有些網路擋 ping，看下面兩項）' if p is False else '無 ping 指令'}")
        for port, name in ((5891, "Ethernet Slave"), (5890, "Listen 節點")):
            if tcp_open(ip, port):
                ok(f"{ip}:{port} {name} 可連線")
            else:
                warn(f"{ip}:{port} {name} 連不上（driver 在別台電腦、或已被 driver 占用時也會這樣，以下面回饋為準）")
    end = time.monotonic() + 5
    while not drv.link.services_ready() and time.monotonic() < end:
        time.sleep(0.2)
    missing = drv.link.missing_services()
    if missing:
        bad(f"找不到 TM driver 服務 {missing}：driver 沒啟動，或 ROS_DOMAIN_ID / ROS_LOCALHOST_ONLY 跟 driver 不同")
        critical = False
    else:
        ok(f"TM driver 服務都在（介面 {cfg['driver']['interface']}）")
    end = time.monotonic() + 5
    while drv.link.feedback() is None and time.monotonic() < end:
        time.sleep(0.2)
    good, why, msg = drv.feedback_status()
    (ok if good else bad)(f"手臂回饋：{why}")
    critical = critical and good
    if msg is not None:
        from project_a_arm_node.tm5_discover import robot_status
        rows, action, extra = robot_status(msg)
        for row_ok, text in rows:
            if not row_ok:
                bad(text)
        for line in extra:
            print("       " + line)
        if action:
            warn(f"下一步：{action}")
    if msg is not None and len(msg.tool_pose) == 6:
        cur = drv._pose_mmdeg(msg)
        dist = math.dist(cur[:3], cfg["home"][:3])
        print(f"       目前 TCP（mm/deg，base）= {fmt(cur)}；離 home {dist:.0f} mm")
        sensor = cfg["gripper"]["grasp_sensor"]
        if sensor:
            print(f"       夾取感測器檢查：{'開' if cfg['gripper']['use_grasp_sensor'] else '關（gripper.use_grasp_sensor）'}")
            ins = msg.ee_digital_input if sensor["module"] == "end_effector" else msg.cb_digital_input
            val = ins[sensor["pin"]] if sensor["pin"] < len(ins) else "?"
            print(f"       夾爪感測器 DI{sensor['pin']} = {val}（active={sensor['active']}）")
    return critical


def raised_config(cfg, offset):
    dry = copy.deepcopy(cfg)
    zmax = cfg["workspace_limits_mm"]["z"][1]
    for loc in dry["locations"].values():
        loc["poses"] = [[p[0], p[1], min(p[2] + offset, zmax - loc["approach_height_mm"]), *p[3:]] for p in loc["poses"]]
    dry["items"] = {}
    return dry


def pick_place(drv, ctx, obj, src, dst, use_gripper=True):
    if not use_gripper:
        drv._gripper = lambda close, c: print(f"       （乾跑：略過夾爪{'夾緊' if close else '張開'}）")
    ctx.request = {"request_id": f"armcheck-{obj}-{time.time():.0f}", "command": "handover", "target_location": dst}
    ev = drv.verify_source(obj, src, ctx)
    for step, fn in (("移到來源上方", lambda: drv.approach_source(obj, src, ev, ctx)),
                     ("下降到夾取點", lambda: drv.descend_pick(obj, src, ev, ctx)),
                     ("夾緊", lambda: drv.grasp(obj, src, ctx)),
                     ("確認夾到", lambda: drv.verify_grasp(obj, src, ctx) if use_gripper else None),
                     ("抬起", lambda: drv.lift(obj, src, ctx)),
                     ("移到目的地上方", lambda: drv.move_to_target(obj, dst, ctx)),
                     ("下降到放置點", lambda: drv.descend_place(obj, dst, ctx)),
                     ("張開", lambda: drv.release(obj, dst, ctx)),
                     ("退回上方", lambda: drv.retreat(obj, dst, ctx))):
        print(f"       → {step}")
        fn()


def guided(drv, cfg, guide, slot, obj, src, dst, dry_offset):
    ctx = _OperatorCtx()
    sp = effective_speeds(cfg)
    print(f"\n速度：直線 {sp['line_mps'] * 1000:.0f} mm/s，PTP {sp['ptp_percent']:.1f}%"
          + ("（首次慢速模式）" if cfg["motion"]["first_run"] else "（正常速度）"))
    print("現場一人手放在急停按鈕上；手臂工作範圍內不要有人。")
    g = cfg["gripper"]
    if guide.confirm("步驟 1：夾爪開合測試（手臂不移動）",
                     [f"{g['module']} DO{g['pin']} → {g['close_state']}（夾緊）等 {g['close_wait_sec']} 秒，"
                      f"再 → {1 - g['close_state']}（張開）", "請看夾爪是否真的夾緊再張開；不對就停，改 gripper.close_state"]):
        drv._gripper(True, ctx)
        drv._gripper(False, ctx)
        ok("夾爪指令已送出（請用眼睛確認夾爪真的有夾緊再張開）")
    if guide.confirm("步驟 2：回待命點 home", [f"目標 {fmt(cfg['home'])}（先升到 transit z {cfg['transit_z_mm']:.0f} mm）"]):
        drv._transit(list(cfg["home"]), ctx, "待命點")
        ok("已到 home")
    hover = drv._hover(cfg["locations"][slot]["poses"][0], slot) if slot in cfg["locations"] else None
    if hover is None:
        warn(f"步驟 3 跳過：{slot} 還沒教")
    elif guide.confirm(f"步驟 3：移到空格 {slot} 上方懸停（不下降）",
                       [f"目標 {fmt(hover)}", f"請確認夾爪中心正對 {slot}；偏了就重教 {slot} 的點位"]):
        drv._transit(hover, ctx, f"{slot}上方")
        ok(f"已在 {slot} 上方")
    dry = Tm5Driver(config=raised_config(cfg, dry_offset), link=drv.link, armed=True, allow_unverified=True)
    dry._need_home_check = False
    if guide.confirm(f"步驟 4：乾跑一次取放 {src} → {dst}（全部點位抬高 {dry_offset:.0f} mm、夾爪不動作）",
                     [f"夾取點 {fmt(dry.cfg['locations'][src]['poses'][0])}",
                      f"放置點 {fmt(dry.cfg['locations'][dst]['poses'][0])}", "確認路徑不會撞到東西"]):
        pick_place(dry, ctx, obj, src, dst, use_gripper=False)
        dry._transit(list(cfg["home"]), ctx, "待命點")
        ok("乾跑完成")
    if guide.confirm(f"步驟 5：真的取放一次 {obj}：{src} → {dst}",
                     [f"請先把 {obj} 放在 {src}", f"夾取點 {fmt(cfg['locations'][src]['poses'][0])}",
                      f"放置點 {fmt(cfg['locations'][dst]['poses'][0])}"]):
        pick_place(drv, ctx, obj, src, dst)
        ok(f"{obj} 已放到 {dst}")
        if guide.confirm(f"步驟 6：把 {obj} 放回 {src}", ["從剛剛的放置點夾起，放回原格，回 home"]):
            back = Tm5Driver(config=cfg, link=drv.link, armed=True, allow_unverified=True)
            back._need_home_check = False
            back._spots = dict(drv._spots)
            ctx.request = {"request_id": "armcheck-back", "command": "store"}
            pose = back._pick_pose(obj, dst, ctx)
            evidence = {"pose_mm_deg": pose}
            back.approach_source(obj, dst, evidence, ctx)
            back.descend_pick(obj, dst, evidence, ctx)
            back.grasp(obj, dst, ctx)
            back.verify_grasp(obj, dst, ctx)
            back.lift(obj, dst, ctx)
            back.move_to_target(obj, src, ctx)
            back.descend_place(obj, src, ctx)
            back.release(obj, src, ctx)
            back.retreat(obj, src, ctx)
            back._transit(list(cfg["home"]), ctx, "待命點")
            ok(f"{obj} 已放回 {src}，手臂在 home")
    print("\n全部完成。下一步：")
    print("  1. 確認點位都對 → 把 config 的 operator_verified 改成 true")
    print("  2. 啟動 robot_node：scripts/arm_check.sh start-node <config>")
    print("  3. 解鎖：scripts/arm_check.sh arm   （之後 Jarvis 才能動手臂）")


LAB_TEMPLATE = "tm5_site.lab.json"


def _template_path(name=LAB_TEMPLATE):
    from pathlib import Path
    local = Path(__file__).resolve().parents[1] / "config" / name
    if local.is_file():
        return local
    from ament_index_python.packages import get_package_share_directory
    return Path(get_package_share_directory("project_a_arm_node")) / "config" / name


def _link_names(raw):
    names = {"interface": "send_script", "send_script": "/send_script", "set_positions": "/set_positions",
             "set_io": "/set_io", "set_event": "/set_event", "feedback": "/feedback_states"}
    names.update({k: v for k, v in (raw.get("driver") or {}).items() if k in names})
    return names


def read_still_pose(link, window=0.6, timeout=3.0):
    """(pose mm/deg, problem) from live feedback; refuses while the TCP still moves."""
    end = time.monotonic() + timeout
    entry = link.feedback()
    while (entry is None or time.monotonic() - entry[0] > 1.0) and time.monotonic() < end:
        time.sleep(0.1)
        entry = link.feedback()
    if entry is None or time.monotonic() - entry[0] > 1.0:
        return None, "讀不到 /feedback_states（TM driver 沒開、沒 source 驅動工作區，或 ROS domain 不同）"
    samples = []
    stop = time.monotonic() + window
    while time.monotonic() < stop:
        e = link.feedback()
        if e is not None and len(e[1].tool_pose) == 6:
            samples.append([v * 1000.0 for v in e[1].tool_pose[:3]] + [math.degrees(v) for v in e[1].tool_pose[3:]])
        time.sleep(0.05)
    if not samples:
        return None, "回饋沒有 TCP 座標"
    if max(math.dist(p[:3], samples[-1][:3]) for p in samples) > 0.5:
        return None, "手臂還在動，等它停好再記錄"
    last = samples[-1]
    return [round(v, 1) for v in last[:3]] + [round(v, 2) for v in last[3:]], None


def teach_status(raw):
    """{location: 'taught' | 'interpolated' | 'missing'} plus the validation error (if any)."""
    status = {}
    for loc in ALL_LOCATIONS:
        entry = (raw.get("locations") or {}).get(loc)
        taught = isinstance(entry, list) or (isinstance(entry, dict) and "_status" not in entry
                                             and (entry.get("pose") or entry.get("spots")))
        status[loc] = "taught" if taught else "missing"
    try:
        cfg = validate_config(copy.deepcopy(raw))
        for loc, entry in cfg["locations"].items():
            if entry.get("interpolated"):
                status[loc] = "interpolated"
        return status, None
    except ConfigError as err:
        return status, str(err)


def print_teach_list(raw):
    status, err = teach_status(raw)
    words = {"taught": f"{GREEN}已教{END}", "interpolated": f"{YELLOW}內插{END}", "missing": f"{RED}未教{END}"}
    print("  " + "  ".join(f"{loc}:{words[status[loc]]}" for loc in ALL_LOCATIONS))
    spots = ((raw.get("locations") or {}).get("Workbrench") or {})
    n_desk = len(spots.get("spots") or []) if isinstance(spots, dict) else 0
    print(f"  home:{'有' if raw.get('home') else '缺'}  photo:{'有' if raw.get('photo_pose') else '無'}  "
          f"桌面放置點 {n_desk} 個（建議至少 2）  桌面下限 z {((raw.get('workspace_limits_mm') or {}).get('z') or ['?'])[0]} mm")
    marks = raw.get("desk_marks") or {}
    if marks:
        pts = "; ".join(f"<{k} 的像素>={v[0]:.0f},{v[1]:.0f}" for k, v in sorted(marks.items()))
        print(f"  桌面標記（視覺校正用，手臂 mm）：{pts}")
        print("    → scripts/vision_probe.py --calibrate <照片> --points \"像素x,像素y=上面的mm; ...\"")
    missing = [loc for loc in ALL_LOCATIONS if status[loc] == "missing"]
    if missing:
        print(f"  還缺：{', '.join(missing)}（缺的地方手臂會拒絕去，並用中文說明原因）")
    if err:
        warn(f"設定檔目前不能用：{err}")
    return missing


def _write_pose(raw, name, pose):
    loc, _, idx = name.partition("#")
    spot = int(idx) - 1 if idx.isdigit() and int(idx) >= 1 else 0
    if loc == "home":
        raw["home"] = pose
    elif loc == "photo":
        raw["photo_pose"] = pose
    elif loc.startswith("mark") and loc[4:].isdigit() and 1 <= int(loc[4:]) <= 8:
        marks = raw.setdefault("desk_marks", {})
        marks[loc] = [pose[0], pose[1]]  # X, Y (mm, base) of a desk marker, for vision_probe --calibrate
    elif loc == "floor":
        lim = raw.setdefault("workspace_limits_mm", {})
        z = lim.get("z") or [60, 450]
        lim["z"] = [round(pose[2] + 3.0, 1), z[1]]
    else:
        locs = raw.setdefault("locations", {})
        old = locs.get(loc) if isinstance(locs.get(loc), dict) else {}
        keep = {k: v for k, v in old.items() if k in ("approach_height_mm", "grasp_z_offset_mm")}
        if loc in MULTI_SPOT_LOCATIONS:
            spots = [] if "_status" in old else list(old.get("spots") or ([old["pose"]] if old.get("pose") else []))
            if spot > len(spots):
                raise ValueError(f"請先教 {loc}#{len(spots) + 1}（放置點要依序教）")
            if spot == len(spots):
                spots.append(pose)
            else:
                spots[spot] = pose
            locs[loc] = {"spots": spots, **keep}
        else:
            locs[loc] = {"pose": pose, **keep}


def _open_site(config_path):
    import shutil
    from pathlib import Path
    path = Path(config_path).expanduser()
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(_template_path(), path)
        ok(f"新建設定檔 {path}（從 {LAB_TEMPLATE} 複製，什麼點都還沒教）")
    return path, json.loads(path.read_text(encoding="utf-8"))


def teach(config_path, auto_inputs=None, names=None, link=None):
    """Record poses from the live robot into the site JSON (no typing of numbers).

    names: list of location names to teach one after another (None = ask interactively).
    """
    import shutil
    path, raw = _open_site(config_path)
    backup = path.with_suffix(".json.bak")
    if not backup.exists():
        shutil.copy(path, backup)
    own_link = link is None
    if own_link:
        import rclpy
        from project_a_arm_node.tm5_link import TmRosLink
        if not rclpy.ok():
            rclpy.init()
        link = TmRosLink(_link_names(raw), 2.0, node_name="project_a_arm_teach")
    inputs = iter(auto_inputs) if auto_inputs is not None else None
    queue = list(names) if names else None

    def ask(prompt):
        if inputs is not None:
            value = next(inputs, "")
            print(prompt + value)
            return value
        return input(prompt)

    print("教點位：用教導器或手拉（FREE 鍵）把手臂移到位置：夾爪中心對準物品、停在『夾取高度』、姿態朝下。")
    print("名稱：A1..B4、Workbrench#1/#2…、Place_L、Place_R、home（待命點）、photo（拍照姿態）、")
    print("      floor（夾爪尖端輕碰桌面 → 桌面安全下限 = 此高度 + 3 mm）、mark1..mark8（夾爪尖端對準桌上")
    print("      的校正標記，記下 X、Y 給視覺校正）。只教 A1、A4 也行：A2、A3 會自動內插。")
    try:
        while True:
            print_teach_list(raw)
            if queue is not None:
                if not queue:
                    break
                name = queue.pop(0)
                if ask(f"把手臂移到 {name}，停好後按 Enter 記錄（s+Enter 跳過）> ").strip().lower() == "s":
                    continue
            else:
                name = ask("位置名稱（直接 Enter 結束）> ").strip()
                if not name:
                    break
            loc = name.partition("#")[0]
            is_mark = loc.startswith("mark") and loc[4:].isdigit() and 1 <= int(loc[4:]) <= 8
            if loc not in (*ALL_LOCATIONS, "home", "photo", "floor") and not is_mark:
                warn(f"{loc} 不是位置名稱")
                continue
            pose, problem = read_still_pose(link)
            if pose is None:
                bad(f"{problem}，沒有記錄")
                continue
            trial = copy.deepcopy(raw)
            try:
                _write_pose(trial, name, pose)
            except ValueError as err:
                bad(str(err))
                continue
            err = teach_status(trial)[1]
            if err and err != teach_status(raw)[1]:
                bad(f"{name} = {pose} 會讓設定檔出錯：{err}")
                if "outside workspace_limits_mm" in err:
                    print("       → 若是比桌面下限低：先教 floor；若是超出 x/y 範圍：改 workspace_limits_mm")
                continue
            raw = trial
            path.write_text(json.dumps(raw, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
            ok(f"{name} = {pose} 已寫入 {path.name}")
    finally:
        if own_link:
            link.close()
    missing = print_teach_list(raw)
    if not missing and teach_status(raw)[1] is None:
        ok("所有位置都有了：下一步 scripts/arm_check.sh goto <位置> 檢查，再跑 guided")
    print(f"（原檔備份在 {backup}）")
    return 0


def goto(drv, cfg, guide, name, hover=True):
    """Slowly move above (or onto) a taught pose so the operator can check it by eye."""
    ctx = _OperatorCtx()
    loc, _, idx = name.partition("#")
    if loc == "home":
        target, label = list(cfg["home"]), "home"
    elif loc == "photo":
        if cfg["photo_pose"] is None:
            bad("還沒教 photo")
            return 2
        target, label = list(cfg["photo_pose"]), "拍照姿態"
    else:
        if loc not in cfg["locations"]:
            bad(f"{loc} 還沒教（arm_teach {loc}）")
            return 2
        poses = cfg["locations"][loc]["poses"]
        spot = int(idx) - 1 if idx.isdigit() else 0
        if not 0 <= spot < len(poses):
            bad(f"{loc} 只有 {len(poses)} 個點")
            return 2
        target = drv._hover(poses[spot], loc) if hover else list(poses[spot])
        label = f"{name}{'上方' if hover else '夾取點'}"
    sp = effective_speeds(cfg)
    lines = [f"目標 {fmt(target)}（先升到 transit z {cfg['transit_z_mm']:.0f} mm，再 PTP {sp['ptp_percent']:.0f}%）",
             "手放在急停上；看夾爪中心是否正對位置"]
    if not hover:
        lines.append("這會下降到真正的夾取高度：位置上不要放東西")
    if not guide.confirm(f"移到 {label}", lines):
        return 0
    drv._need_home_check = False
    drv._transit(target, ctx, label)
    ok(f"已到 {label}；偏了就把手臂手動移到正確位置再 arm_teach {name}")
    return 0


def teach_main(argv=None):
    """arm_teach: arm_teach A1 [A4 ...] | arm_teach --list | arm_teach --goto A1 [--touch] | arm_teach (interactive)."""
    import os
    parser = argparse.ArgumentParser(prog="arm_teach", description=teach_main.__doc__)
    parser.add_argument("names", nargs="*", help="locations to record in order (A1 A4 B1 B4 Workbrench#1 ... home floor photo)")
    parser.add_argument("--config", default=os.environ.get("TM5_CONFIG", "~/project_a_arm/tm5_site.json"))
    parser.add_argument("--list", action="store_true", help="show taught / interpolated / missing locations")
    parser.add_argument("--goto", metavar="LOC", help="move slowly above a taught location to check it")
    parser.add_argument("--hover", action="store_true", default=True, help="(default) stop above the pose")
    parser.add_argument("--touch", action="store_true", help="with --goto: go down to the pose itself")
    parser.add_argument("--yes", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.list:
        path, raw = _open_site(args.config)
        print(f"設定檔 {path}")
        print_teach_list(raw)
        return 0
    if args.goto:
        return main(["goto", args.goto, "--config", args.config] + (["--touch"] if args.touch else [])
                    + (["--yes"] if args.yes else []))
    return teach(args.config, names=args.names or None)


def publish_operator(action):
    import rclpy
    from std_msgs.msg import String
    rclpy.init()
    node = rclpy.create_node("project_a_arm_check_operator")
    pub = node.create_publisher(String, OPERATOR_TOPIC, 10)
    end = time.monotonic() + 3
    while pub.get_subscription_count() == 0 and time.monotonic() < end:
        rclpy.spin_once(node, timeout_sec=0.1)
    if pub.get_subscription_count() == 0:
        bad("沒有 robot_node 在聽 /project_a/tm5/operator（robot_node 沒啟動或 ROS domain 不同）")
        return 2
    for _ in range(3):
        pub.publish(String(data=json.dumps({"action": action})))
        rclpy.spin_once(node, timeout_sec=0.1)
    ok(f"已送出 {action}；robot_node 日誌會顯示 operator {'ARMED' if action == 'arm' else 'DISARMED'}")
    node.destroy_node()
    rclpy.try_shutdown()
    return 0


def robot_node_running():
    import rclpy
    init_ros_keep_sigint()
    node = rclpy.create_node("project_a_arm_check_probe")
    time.sleep(1.5)
    names = [n for n, _ns in node.get_node_names_and_namespaces()]
    node.destroy_node()
    rclpy.try_shutdown()
    return "workbench_arm_robot" in names


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("verb", choices=("check", "guided", "teach", "goto", "list", "discover", "arm", "disarm"), nargs="?",
                        default="check")
    parser.add_argument("where", nargs="?", help="location for goto (A1, Workbrench#2, home, photo)")
    parser.add_argument("--touch", action="store_true", help="goto: go down to the pose instead of hovering above")
    parser.add_argument("--config", help="site JSON (see config/tm5_site.example.json)")
    parser.add_argument("--slot", default="A2", help="EMPTY slot for the hover test (default A2)")
    parser.add_argument("--object", default="P01", help="item for the real pick-and-place (default P01)")
    parser.add_argument("--source", default="A1", help="where that item sits (default A1)")
    parser.add_argument("--target", default="Workbrench", help="where to put it (default Workbrench)")
    parser.add_argument("--dry-offset", type=float, default=40.0, help="mm added to every pose in the dry run")
    parser.add_argument("--skip-network", action="store_true")
    parser.add_argument("--yes", action="store_true", help=argparse.SUPPRESS)  # automated tests only
    args = parser.parse_args(argv)
    if args.verb in ("arm", "disarm"):
        return publish_operator(args.verb)
    if args.verb == "discover":
        from project_a_arm_node import tm5_discover
        return tm5_discover.main(["--config", args.config] if args.config else [])
    if not args.config:
        parser.error("--config is required")
    if args.verb == "teach":
        return teach(args.config)
    if args.verb == "list":
        return teach_main(["--list", "--config", args.config])
    if args.verb == "goto" and not args.where:
        parser.error("goto needs a location, e.g. goto A1")
    try:
        cfg = load_config(args.config)
    except ConfigError as err:
        bad(f"config 有錯：{err}")
        return 2
    import rclpy
    if args.verb in ("guided", "goto") and robot_node_running():
        bad("robot_node 正在執行：guided / goto 和 robot_node 不能同時控制手臂，請先停掉 robot_node")
        return 2
    init_ros_keep_sigint()
    drv = Tm5Driver(config=cfg, armed=True, allow_unverified=True, logger=print)
    try:
        ready = read_only_checks(drv, cfg, args.skip_network)
        if args.verb == "check":
            print("\n" + ("唯讀檢查通過，可以跑 guided。" if ready else "有項目沒通過，先依上面訊息修正。"))
            return 0 if ready else 1
        if not ready:
            bad("唯讀檢查沒通過，不做任何動作")
            return 1
        if args.verb == "guided":
            for loc in (args.source, args.target):
                if loc not in cfg["locations"]:
                    bad(f"{loc} 還沒教，guided 需要它（arm_teach {loc}）")
                    return 2
        try:
            if args.verb == "goto":
                return goto(drv, cfg, Guide(args.yes), args.where, hover=not args.touch)
            guided(drv, cfg, Guide(args.yes), args.slot, args.object, args.source, args.target, args.dry_offset)
        except KeyboardInterrupt:
            if drv.stop_motion():
                bad("Ctrl+C：已送出停止（StopAndClearBuffer）")
            else:
                bad("Ctrl+C：停止指令沒有送成功！請立刻按實體急停")
            return 130
        except (ArmDriverError, ArmInterrupted) as err:
            drv.stop_motion()
            code = getattr(err, "code", getattr(err, "reason", ""))
            bad(f"{code}: {err}  → 已送出停止，請看 docs/ARM_BRINGUP.md 的錯誤表")
            return 1
        return 0
    finally:
        drv.close()
        rclpy.try_shutdown()


if __name__ == "__main__":
    sys.exit(main())
