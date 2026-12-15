#!/usr/bin/env python3
"""Launch a local chat demo against a disposable workbench database copy."""
import argparse
import os
import errno
import json
import re
import shutil
import time
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import tempfile
from urllib.request import ProxyHandler, Request, build_opener


def is_chat_monitor(port):
    """Recognize the existing local UI without creating or altering a session."""
    try:
        with build_opener(ProxyHandler({})).open(
                f"http://127.0.0.1:{port}/", timeout=2) as response:
            return "工作台控制室".encode("utf-8") in response.read(32768)
    except (OSError, UnicodeError):
        return False


def windows_excluded_tcp_ranges():
    """Return Windows WinNAT/Hyper-V excluded TCP port ranges when running under WSL2."""
    netsh = shutil.which("netsh.exe") or (
        "/mnt/c/Windows/System32/netsh.exe" if os.path.exists("/mnt/c/Windows/System32/netsh.exe") else None
    )
    if not netsh:
        return []
    try:
        out = subprocess.check_output(
            [netsh, "interface", "ipv4", "show", "excludedportrange", "protocol=tcp"],
            stderr=subprocess.DEVNULL,
            timeout=3,
        ).decode("utf-8", errors="ignore")
    except Exception:
        return []
    ranges = []
    for line in out.splitlines():
        m = re.match(r"^\s*(\d+)\s+(\d+)", line)
        if m:
            ranges.append((int(m.group(1)), int(m.group(2))))
    return ranges


def is_windows_excluded(port, ranges):
    return any(lo <= port <= hi for lo, hi in ranges)


def pick_accessible_port(preferred, ranges, used):
    if preferred not in used and not is_windows_excluded(preferred, ranges):
        return preferred
    for candidate in range(8750, 8999):
        if candidate in used or is_windows_excluded(candidate, ranges):
            continue
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", candidate))
                return candidate
            except OSError:
                continue
    return preferred


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="Start only the console and select a launch profile")
    quick = parser.parse_args().quick
    root = Path(__file__).resolve().parents[1]
    win_excluded = windows_excluded_tcp_ranges()
    raw_port = int(os.getenv("PROJECT_A_ADMIN_PORT", "8765"))
    port = raw_port if "PROJECT_A_ADMIN_PORT" in os.environ else pick_accessible_port(raw_port, win_excluded, set())
    if port != raw_port:
        print(f"[提示] Windows Hyper-V 保留埠段涵蓋 {raw_port}，主控台自動改用可用埠 {port}", flush=True)
    used_ports = {port}
    raw_chat = int(os.getenv("PROJECT_A_CHAT_PORT", "8767"))
    chat_port = raw_chat if "PROJECT_A_CHAT_PORT" in os.environ else pick_accessible_port(raw_chat, win_excluded, used_ports)
    used_ports.add(chat_port)
    raw_arm = int(os.getenv("PROJECT_A_ARM_PORT", "8768"))
    arm_port = raw_arm if "PROJECT_A_ARM_PORT" in os.environ else pick_accessible_port(raw_arm, win_excluded, used_ports)
    if (chat_port, arm_port) != (raw_chat, raw_arm):
        print(
            f"[提示] 偵測到 Windows Hyper-V 保留埠段涵蓋 {raw_chat}/{raw_arm}，"
            f"子節點自動避開並由主控台 http://localhost:{port}/ui/chat/ 與 /ui/arm/ 同埠代理（內部埠 chat={chat_port}, arm={arm_port}）。",
            flush=True,
        )
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
            if is_chat_monitor(port):
                suffix = "/quick" if quick else ""
                print(f"工作台控制室已在運行，請直接開啟 http://localhost:{port}{suffix}", flush=True)
                print("本次沒有啟動新節點，也沒有變更原會話、模型或資料庫。")
                print("需要重新啟動時，請先在原啟動終端按 Ctrl+C，再執行本指令。")
                return
            raise SystemExit(
                f"連接埠 {port} 已被其他服務占用，或既有服務尚未就緒。\n"
                "未停止任何程序；請確認占用服務，或使用不同的埠與 ROS domain：\n"
                "PROJECT_A_ADMIN_PORT=8775 PROJECT_A_CHAT_PORT=8777 PROJECT_A_CHAT_DOMAIN=89 python3 scripts/chat_demo.py")
    env = dict(os.environ, ROS_DOMAIN_ID=os.getenv("PROJECT_A_CHAT_DOMAIN", "88"))
    with tempfile.TemporaryDirectory(prefix="project-a-chat-demo-") as directory:
        path = Path(directory) / "workbench.sqlite3"
        with sqlite3.connect(f"file:{root / 'data/workbench.sqlite3'}?mode=ro", uri=True) as source:
            with sqlite3.connect(path) as dest:
                source.backup(dest)
        env["PROJECT_A_DB"] = str(path)
        env["PROJECT_A_DEMO_COPY"] = "1"
        processes = []
        print(f"http://localhost:{port} | ROS_DOMAIN_ID={env['ROS_DOMAIN_ID']} | DB copy={path}", flush=True)
        print("Ctrl+C stops the control room and its managed nodes, then removes the disposable database.", flush=True)
        try:
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    probe.bind(("127.0.0.1", chat_port))
                except OSError as error:
                    raise SystemExit(f"Jarvis 埠 {chat_port} 已被占用；請先停止舊獨立示範，再啟動控制室。") from error
            processes.append(subprocess.Popen(["ros2", "run", "project_a_llm", "admin",
                "--ros-args", "-p", f"port:={port}", "-p", f"chat_port:={chat_port}", "-p", f"arm_port:={arm_port}"],
                env=env, start_new_session=True))
            opener = build_opener(ProxyHandler({}))
            base = f"http://127.0.0.1:{port}"
            for _ in range(120):
                if processes[0].poll() is not None:
                    raise RuntimeError("控制室啟動失敗")
                try:
                    with opener.open(base+"/api/state", timeout=1) as response:
                        json.load(response)
                    break
                except OSError:
                    time.sleep(0.25)
            else:
                raise RuntimeError("控制室啟動逾時")
            auto_arm = os.getenv("PROJECT_A_AUTO_ENABLE_ARM", "0") == "1"
            startup_mode = "arm_simulation" if auto_arm else "normal"
            startup_nodes = ("state", "arm_sim", "chat") if auto_arm else ("state", "chat")
            for name in (() if quick else startup_nodes):
                payload = json.dumps({"node": name, "action": "start", "mode": startup_mode}).encode()
                request = Request(base + "/api/control", data=payload,
                    headers={"Content-Type": "application/json", "X-Workbench": "1"})
                with opener.open(request, timeout=15) as response:
                    json.load(response)
            if quick:
                print(f"快速啟動 http://localhost:{port}/quick ，選擇設定檔後啟動節點。", flush=True)
            elif auto_arm:
                print("控制室已啟動（已自動開啟 3D 模擬手臂串聯）：Jarvis → 3D 手臂 → 資料庫副本。", flush=True)
            else:
                print(
                    f"控制室已啟動（機械手臂串聯預設關閉）：請開啟 http://localhost:{port} "
                    "先測試單節點連線，確認無誤後即可從主控台一鍵開啟機械手臂串聯。",
                    flush=True,
                )
            while all(proc.poll() is None for proc in processes):
                try:
                    processes[-1].wait(timeout=1)
                except subprocess.TimeoutExpired:
                    continue
            raise RuntimeError("A demo node exited; see output above")
        except KeyboardInterrupt:
            pass
        finally:
            for proc in processes:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGINT)
            for proc in processes:
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()


if __name__ == "__main__":
    main()
