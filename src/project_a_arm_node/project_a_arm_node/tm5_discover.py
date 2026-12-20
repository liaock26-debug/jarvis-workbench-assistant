"""READ-ONLY on-site discovery for the lab PC: where is the robot, how was the driver started, is it up?

  arm_check discover [--config site.json]        (start.sh discover)

Nothing here sends a command to the robot: it reads files on this PC, pings, opens and immediately
closes TCP connections to the TM ports (only while no driver is connected), and listens to ROS topics.
It ends with a plain-language verdict and the exact next command.
"""
import json
import os
import re
import socket
import subprocess
import time
from collections import Counter
from pathlib import Path

DEFAULT_ROBOT_IP = "192.168.50.108"  # teammate's classroom value
IPV4 = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(?![\d.])")
DOMAIN = re.compile(r"ROS_DOMAIN_ID\s*=\s*(\d{1,3})")
KEYS = ("tm_driver", "robot_ip", "ROS_DOMAIN_ID", "image_talker", "tm_image")
TEXT_SUFFIXES = {".md", ".txt", ".sh", ".py", ".yaml", ".yml", ".launch", ".xml", ".json", ""}
SKIP_DIRS = {"build", "install", "log", ".git", "__pycache__", "node_modules", ".cache"}
OUR_DIRS = {"project_a_arm_ws", "arm_lab_bundle", "project_a_arm"}  # our own files mention tm_driver too

GREEN, RED, YELLOW, END = "\033[32m", "\033[31m", "\033[33m", "\033[0m"


def _say(tag, color, text):
    print(f"{color}[{tag}]{END} {text}", flush=True)


def interfaces():
    """[(name, ipv4)] of this PC, loopback excluded."""
    out = []
    try:
        text = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=3).stdout
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[2] == "inet" and parts[1] != "lo" and not parts[3].startswith("127."):
                out.append((parts[1], parts[3].split("/")[0]))
    except (OSError, subprocess.TimeoutExpired):
        pass
    if not out:
        try:
            text = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=3).stdout
            out = [("?", ip) for ip in text.split() if "." in ip and not ip.startswith("127.")]
        except (OSError, subprocess.TimeoutExpired):
            pass
    return out


def _candidate_files(home):
    names = [".bash_history", ".zsh_history", ".history", ".bashrc", ".profile"]
    files = [home / n for n in names]
    for folder in (home, home / "Desktop", home / "桌面", home / "Documents", home / "文件"):
        if folder.is_dir():
            files += [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in TEXT_SUFFIXES - {""}]
    for ws in sorted(home.glob("*_ws")) + [home / "colcon_ws"]:
        if not ws.is_dir() or ws.name in OUR_DIRS:
            continue
        for root, dirs, fnames in os.walk(ws):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and d not in OUR_DIRS and d != "project_a_arm_node"]
            if root.count(os.sep) - str(ws).count(os.sep) > 4:
                dirs[:] = []
            for f in fnames:
                p = Path(root) / f
                if p.suffix.lower() in TEXT_SUFFIXES - {""} or f.lower().startswith("readme"):
                    files.append(p)
    seen, unique = set(), []
    for f in files:
        if f not in seen:
            seen.add(f)
            unique.append(f)
    return unique[:3000]


def driver_hints(home=None):
    """Lines that mention tm_driver / robot_ip / ROS_DOMAIN_ID, plus the IPs and domains in them."""
    home = Path(home or Path.home())
    lines, ips, domains = [], Counter(), Counter()
    for path in _candidate_files(home):
        try:
            if not path.is_file() or path.stat().st_size > 2_000_000:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line in text.splitlines():
            if not any(k in line for k in KEYS):
                continue
            line = line.strip()
            if len(line) > 200:
                line = line[:200] + "…"
            for ip in IPV4.findall(line):
                if all(0 <= int(p) <= 255 for p in ip.split(".")) and not ip.startswith(("127.", "0.")):
                    ips[ip] += 1
            for d in DOMAIN.findall(line):
                domains[int(d)] += 1
            entry = (str(path).replace(str(home), "~"), line)
            if entry not in lines:
                lines.append(entry)
    return lines, [ip for ip, _n in ips.most_common()], [d for d, _n in domains.most_common()]


def ping(host):
    try:
        return subprocess.run(["ping", "-c", "1", "-W", "1", host], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=3).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return None


def tcp_open(host, port, timeout=1.0):
    """Connect and close at once; no byte is sent."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def same_subnet(ip, ifaces):
    return any(ip.split(".")[:3] == mine.split(".")[:3] for _n, mine in ifaces)


def tm_packages():
    """{package: prefix} for installed tm_* packages (needs a sourced ROS environment)."""
    try:
        from ament_index_python.packages import get_packages_with_prefixes
        return {k: v for k, v in sorted(get_packages_with_prefixes().items()) if k.startswith("tm_")}
    except Exception:  # ament_index not importable: ROS not sourced
        return {}


def robot_status(msg):
    """[(good, text)] and the ONE next action, from a tm_msgs/FeedbackState (driver connected)."""
    g = lambda name, default=None: getattr(msg, name, default)  # noqa: E731
    rows = [
        (bool(g("is_svr_connected")), "驅動連上手臂的 Ethernet Slave（狀態資料）"),
        (bool(g("is_sct_connected")), "驅動連上 Listen 節點（才能下指令）"),
        (bool(g("robot_link", True)), "控制器連線"),
        (bool(g("is_data_table_correct", True)), "Ethernet Slave 資料表正確"),
        (not g("e_stop"), "急停沒有被按下"),
        (not g("robot_error"), f"控制器沒有錯誤（code {g('error_code', 0)} {g('error_content', '') or ''}）".strip()),
        (bool(g("project_run")), "TMflow 專案正在執行"),
        (not g("project_pause"), "TMflow 專案沒有暫停"),
    ]
    if not g("is_svr_connected"):
        action = ("教導器：設定 → 連線 → Ethernet Slave，把它打開（資料表選 TM ROS 預設），再重開驅動")
    elif g("e_stop"):
        action = "解除急停（急停鈕順時針轉開），教導器上確認錯誤後再按 Play"
    elif g("robot_error"):
        action = f"教導器上看錯誤（code {g('error_code', 0)}），排除後清除錯誤，再按 Play"
    elif not g("is_data_table_correct", True):
        action = "教導器：Ethernet Slave 的資料表要選 TM ROS 預設資料表，存檔後重開驅動"
    elif not g("project_run"):
        action = "到教導器打開作業三的 Listen 專案並按 Play，讓專案停在 Listen 節點"
    elif g("project_pause"):
        action = "教導器上專案是暫停的：按 Play 繼續，讓它停在 Listen 節點"
    elif not g("is_sct_connected"):
        action = "專案在跑但驅動沒連上 Listen 節點：確認流程裡真的停在 Listen 節點，然後重開驅動（Ctrl+C 再 start.sh driver）"
    else:
        action = None
    extra = []
    speed = g("project_speed")
    if isinstance(speed, int) and 0 < speed < 100:
        extra.append(f"教導器的專案速度是 {speed}%：我們的速度會再乘上它（要正常速度請在教導器調到 100%）【未驗證】")
    if g("ma_mode") is not None:
        extra.append(f"手動/自動模式代碼 ma_mode = {g('ma_mode')}（只是記錄）")
    return rows, action, extra


VERSION_NOTE = ("TMflow 版本：驅動回報的資料裡沒有版本欄位，所以這裡讀不到。對我們的做法不影響：作業三在同一台手臂、同一台電腦上"
                "就是用 /send_script（PTP 指令）和 /set_io，我們用的完全一樣。若是 TMflow 1.x，TA 用的應該是 tmr_ros2 驅動，"
                "服務名稱和 TMscript 寫法相同【未驗證】。")


def _ros_graph(seconds=3.0):
    """(node names, feedback publisher count, one feedback msg or None, tm_msgs importable)."""
    try:
        import rclpy
    except ImportError:
        return None, 0, None, False
    try:
        from tm_msgs.msg import FeedbackState
        have_msgs = True
    except ImportError:
        FeedbackState, have_msgs = None, False
    started = not rclpy.ok()
    if started:
        rclpy.init()
    node = rclpy.create_node("project_a_discover")
    got = []
    if have_msgs:
        node.create_subscription(FeedbackState, "/feedback_states", got.append, 10)
    end = time.monotonic() + seconds
    while time.monotonic() < end and not got:
        rclpy.spin_once(node, timeout_sec=0.1)
    names = [n for n, _ns in node.get_node_names_and_namespaces()]
    pubs = node.count_publishers("/feedback_states")
    node.destroy_node()
    if started:
        rclpy.try_shutdown()
    return names, pubs, (got[0] if got else None), have_msgs


def _driver_in_domain(domain):
    env = dict(os.environ, ROS_DOMAIN_ID=str(domain))
    try:
        out = subprocess.run(["ros2", "node", "list", "--no-daemon", "--spin-time", "3"], env=env,
                             capture_output=True, text=True, timeout=12).stdout
        return "tm_driver" in out
    except (OSError, subprocess.TimeoutExpired):
        return False


def discover(config_robot_ip=None, home=None, start_cmd="bash ~/project_a_arm/start.sh"):
    print("=== 1. 這台電腦 ===")
    ifaces = interfaces()
    for name, ip in ifaces:
        print(f"   網路介面 {name:<10} {ip}")
    if not ifaces:
        _say("WARN", YELLOW, "沒有任何網路位址：網路線有接嗎？")
    distro = os.environ.get("ROS_DISTRO", "")
    (_say("OK", GREEN, f"ROS 2 {distro}") if distro == "humble"
     else _say("WARN", YELLOW, f"ROS_DISTRO={distro or '（沒有）'}：預期 humble"))
    pkgs = tm_packages()
    if pkgs:
        for k, v in pkgs.items():
            print(f"   已安裝 {k:<14} {v}")
    else:
        _say("WARN", YELLOW, "看不到任何 tm_* 套件（TA 的驅動工作區沒載入？install.sh 會找它）")

    print("\n=== 2. 以前怎麼啟動驅動（搜尋指令紀錄與檔案）===")
    lines, hint_ips, hint_domains = driver_hints(home)
    for path, line in lines[:10]:
        print(f"   {path}: {line}")
    if not lines:
        print("   沒找到含 tm_driver / robot_ip 的紀錄")
    candidates = []
    for ip in [*hint_ips, config_robot_ip, DEFAULT_ROBOT_IP]:
        if ip and ip not in candidates and ip not in [i for _n, i in ifaces]:
            candidates.append(ip)

    print("\n=== 3. ROS 上有沒有已經在跑的驅動 ===")
    names, pubs, msg, have_msgs = _ros_graph()
    domain_now = os.environ.get("ROS_DOMAIN_ID", "0")
    driver_running = bool(names and "tm_driver" in names) or pubs > 0
    if names is None:
        _say("FAIL", RED, "rclpy 不能用：ROS 2 沒載入")
    elif driver_running:
        _say("OK", GREEN, f"tm_driver 正在跑（ROS_DOMAIN_ID={domain_now}），/feedback_states 發布者 {pubs} 個")
    else:
        print(f"   ROS_DOMAIN_ID={domain_now} 裡沒有 tm_driver")
    other_domain = None
    if names is not None and not driver_running:
        for d in [d for d in hint_domains if str(d) != domain_now][:3]:
            if _driver_in_domain(d):
                other_domain = d
                _say("WARN", YELLOW, f"tm_driver 在 ROS_DOMAIN_ID={d} 裡跑：每個終端先執行 export ROS_DOMAIN_ID={d}")
                break
    if not have_msgs:
        _say("FAIL", RED, "tm_msgs 載入不了：重新執行 install.sh（TM_DRIVER_WS=<TA 驅動工作區>）")

    print("\n=== 4. 手臂連得到嗎（只 ping 和開關 TCP 連線，不送任何指令）===")
    reach = {}
    for ip in candidates:
        p = ping(ip)
        if driver_running:
            slave = listen = None  # a running driver already holds the TM ports: do not touch them
        else:
            slave, listen = tcp_open(ip, 5891), tcp_open(ip, 5890)
        reach[ip] = (p, slave, listen)
        state = [f"ping {'通' if p else '不通' if p is False else '?'}"]
        if slave is not None:
            state.append(f"5891 狀態埠 {'開' if slave else '關'}")
            state.append(f"5890 Listen 埠 {'開' if listen else '關'}")
        note = "" if same_subnet(ip, ifaces) else "（這台電腦不在它的網段）"
        print(f"   {ip:<16} " + "，".join(state) + note)

    print("\n=== 5. 結論 ===")
    if msg is not None:
        rows, action, extra = robot_status(msg)
        for good, text in rows:
            _say("OK" if good else "FAIL", GREEN if good else RED, text)
        for line in extra:
            print("   " + line)
        print("   " + VERSION_NOTE)
        if action:
            _say("下一步", YELLOW, action)
        else:
            _say("下一步", GREEN, f"手臂和驅動都準備好了 → {start_cmd} check，然後 {start_cmd} teach")
        return 0
    if driver_running:
        _say("下一步", YELLOW, "驅動在跑但收不到 /feedback_states：確認 tm_msgs 版本和驅動一致，或重開驅動")
        return 0
    if other_domain is not None:
        _say("下一步", YELLOW, f"export ROS_DOMAIN_ID={other_domain}，然後再跑一次 {start_cmd} discover")
        return 0
    best = next((ip for ip, (p, s, _l) in reach.items() if s), None) or \
        next((ip for ip, (p, _s, _l) in reach.items() if p), None)
    if best is None:
        _say("下一步", RED, "找不到手臂：確認手臂電源開著、網路線接在手臂控制箱和這台電腦之間；"
             "這台電腦要有和手臂同網段的位址（例如手臂 192.168.50.108 → 電腦 192.168.50.x）。"
             "教導器上可以看手臂 IP：設定 → 網路。")
        return 0
    p, slave, listen = reach[best]
    cmd = f"{start_cmd} driver {best}"
    if best != config_robot_ip:
        cmd = f"{start_cmd} set-ip {best} ；然後 {start_cmd} driver"
    if not slave:
        _say("下一步", YELLOW, f"手臂 {best} ping 得到，但 5891 狀態埠沒開：教導器 設定 → 連線 → Ethernet Slave 打開"
             f"（資料表 TM ROS 預設），之後執行：{cmd}")
    elif not listen:
        _say("下一步", YELLOW, f"手臂 {best} 連得到；5890 沒開 = Listen 專案沒在跑：到教導器打開作業三的 Listen 專案按 Play，"
             f"然後執行（另開終端，一直開著）：{cmd}")
    else:
        _say("下一步", GREEN, f"手臂 {best} 連得到、Listen 節點在等 → 另開終端執行（一直開著）：{cmd}")
    print(f"   驅動起來後再跑一次 {start_cmd} discover，會讀出手臂狀態。")
    return 0


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(prog="arm_check discover", description=__doc__)
    parser.add_argument("--config")
    args = parser.parse_args(argv)
    ip = None
    if args.config and Path(args.config).expanduser().is_file():
        try:
            ip = json.loads(Path(args.config).expanduser().read_text(encoding="utf-8")).get("robot_ip")
        except ValueError:
            pass
    return discover(ip)
