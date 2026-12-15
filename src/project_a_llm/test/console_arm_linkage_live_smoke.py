#!/usr/bin/env python3
"""Live Main Console -> Cross-Device Robot linkage toggle smoke test (disposable DB).

Verifies the exact operator workflow:
1. Launch remote `robot_node` on isolated Robot ROS_DOMAIN_ID (92) with LAN API port.
2. Launch Main Console (`admin` + `state`[normal] + `chat`) on Main ROS_DOMAIN_ID (93):
   - Verify `arm_bridge.enabled` is FALSE by default.
   - Verify Jarvis queries & `set_home` work while arm is OFF, and movement/control requests
     return `arm_disabled` without sending anything to the remote robot!
3. Run single-node connection probe (`POST /api/arm-bridge` `action="probe"`) from Main Console.
4. Enable linkage from Main Console (`POST /api/arm-bridge` `action="set_linkage", enabled=True, backend="lan"`):
   - Verify `lan_client` starts, `state` switches to `arm_tracking`, and `chat` `arm_enabled` flips to TRUE!
   - Drive the remote robot via `/api/chat` continuous dialogue phrases (using fast-path + deterministic replies
     or live model): `pick` (`grab`), `place`, `handover`, dynamic `set_home` + `store`, and `home`!
   - Verify Main PC SQLite matches remote robot locations 100%!
5. Disable linkage from Main Console (`enabled=False`) and verify arm commands are gated off again.
"""
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.request import ProxyHandler, Request, build_opener
from urllib.error import HTTPError

from project_a_llm.inventory import initialize

ROBOT_DOMAIN = "92"
MAIN_DOMAIN = "93"


def pick_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def stop_pg(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGINT)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=3)


def ollama_online():
    try:
        with socket.create_connection(("127.0.0.1", 11434), timeout=1.0):
            return True
    except OSError:
        return False


def start_stub_ollama(port):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            msgs = body.get("messages", [])
            last = msgs[-1] if msgs else {}
            reply_text = "處理完成。"
            if last.get("role") == "tool":
                reply_text = f"工具結果已確認：{last.get('content', '')[:120]}"
            chunk = json.dumps({
                "message": {"role": "assistant", "content": reply_text},
                "done": True,
                "done_reason": "stop",
            }, ensure_ascii=False).encode("utf-8") + b"\n"
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    import threading
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main():
    root = Path(__file__).resolve().parents[3]
    opener = build_opener(ProxyHandler({}))
    robot_port = pick_free_port()
    admin_port = pick_free_port()
    chat_port = pick_free_port()
    arm_sim_port = pick_free_port()
    robot_url = f"http://127.0.0.1:{robot_port}"

    with tempfile.TemporaryDirectory(prefix="console-arm-link-") as folder:
        database = Path(folder) / "workbench.sqlite3"
        with sqlite3.connect(f"file:{root / 'data/workbench.sqlite3'}?mode=ro", uri=True) as src:
            with sqlite3.connect(database) as dst:
                src.backup(dst)
                initialize(dst)
                dst.execute("UPDATE objects SET location=home_location")

        def db_row(oid):
            with sqlite3.connect(database) as db:
                return db.execute(
                    "SELECT location, home_location FROM objects WHERE object_id=?", (oid,)
                ).fetchone()

        def api(port, path, data=None, extra_headers=None):
            hdrs = {
                "Content-Type": "application/json",
                "Host": f"127.0.0.1:{port}",
                "X-Workbench": "1",
                "X-Project-A-Arm": "1",
            }
            if extra_headers:
                hdrs.update(extra_headers)
            req = Request(
                f"http://127.0.0.1:{port}{path}",
                data=None if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8"),
                headers=hdrs,
            )
            with opener.open(req, timeout=15) as resp:
                return json.load(resp)

        def until(fn, seconds=30, desc="condition"):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                try:
                    val = fn()
                    if val:
                        return val
                except OSError:
                    pass
                time.sleep(0.12)
            raise AssertionError(f"Timeout waiting for {desc}")

        robot_env = dict(os.environ, ROS_DOMAIN_ID=ROBOT_DOMAIN, PYTHONUNBUFFERED="1")
        stub_srv = None
        ollama_url = os.environ.get("PROJECT_A_OLLAMA_URL", "")
        if not ollama_url and not ollama_online():
            stub_port = pick_free_port()
            stub_srv = start_stub_ollama(stub_port)
            ollama_url = f"http://127.0.0.1:{stub_port}/api/chat"
            print(f"[INFO] Local Ollama :11434 offline; using local HTTP stub at {ollama_url}")
        else:
            print("[INFO] Using live Ollama service at :11434")

        main_env = dict(
            os.environ,
            ROS_DOMAIN_ID=MAIN_DOMAIN,
            PROJECT_A_DB=str(database),
            XDG_STATE_HOME=folder,
            PYTHONUNBUFFERED="1",
        )
        if ollama_url:
            main_env["PROJECT_A_OLLAMA_URL"] = ollama_url

        robot_proc = subprocess.Popen(
            [
                "ros2", "run", "project_a_arm_node", "robot_node",
                "--ros-args",
                "-p", "lan_host:=127.0.0.1",
                "-p", f"lan_port:={robot_port}",
                "-p", "auth_token:=link-secret",
            ],
            env=robot_env,
            start_new_session=True,
        )
        admin_proc = subprocess.Popen(
            [
                "ros2", "run", "project_a_llm", "admin",
                "--ros-args",
                "-p", f"port:={admin_port}",
                "-p", f"chat_port:={chat_port}",
                "-p", f"arm_port:={arm_sim_port}",
            ],
            env=main_env,
            start_new_session=True,
        )

        try:
            # Speed up remote DryRun timings
            until(
                lambda: api(robot_port, "/api/arm/v1/health", extra_headers={"X-Arm-Token": "link-secret"}).get("executor_online"),
                desc="remote robot_node online",
            )
            api(
                robot_port,
                "/api/arm/v1/config",
                {"vision_sec": 0.04, "motion_sec": 0.06, "gripper_sec": 0.04},
                extra_headers={"X-Arm-Token": "link-secret"},
            )

            # 1. Start Main Console default nodes (`state` normal + `chat` with arm linkage OFF!)
            st = until(lambda: api(admin_port, "/api/state"), desc="admin online")
            assert st["arm_bridge"]["enabled"] is False, st["arm_bridge"]

            api(admin_port, "/api/control", {"node": "state", "action": "start", "mode": "normal"})
            api(admin_port, "/api/control", {"node": "chat", "action": "start", "mode": "normal"})

            sid = until(lambda: api(chat_port, "/api/session", {"user_id": "U_A"}), desc="chat session")["session_id"]
            chat_snap = until(
                lambda: s if (s := api(chat_port, f"/api/state?session_id={sid}")).get("service_ready") else None,
                desc="chat service_ready",
            )
            assert chat_snap["arm_enabled"] is False, chat_snap

            def chat_turn(text):
                tid = api(chat_port, "/api/chat", {"session_id": sid, "text": text})["turn_id"]
                done_snap = until(
                    lambda: s if not (s := api(chat_port, f"/api/state?session_id={sid}"))["busy"] else None,
                    seconds=90,
                    desc=f"chat turn {text}",
                )
                results = [
                    e["result"]
                    for e in done_snap["events"]
                    if e.get("turn_id") == tid and e["kind"] == "action_result"
                ]
                return done_snap["turns"][-1], results

            # 2. Verify arm commands are BLOCKED when arm linkage is OFF (default)
            turn_off, res_off = chat_turn("幫我拿我的筆")
            assert res_off and res_off[-1]["execution"] == "arm_disabled", res_off
            assert "尚未開啟" in turn_off["final"]
            assert db_row("P01") == ("A1", "A1")
            denied_turn, unauthorized = chat_turn("把立可帶的預設位置改為 B3。")
            assert unauthorized[-1]["execution"] == "rejected", unauthorized
            assert "只有物品擁有者" in denied_turn["final"]
            assert db_row("CT01") == ("B1", "B1")
            print("[PASS] Step 1: Arm linkage is OFF by default; movement requests are safely gated off")

            # 3. Single-node connection probe from Main Console
            probe = api(
                admin_port,
                "/api/arm-bridge",
                {"action": "probe", "remote_url": robot_url, "auth_token": "link-secret"},
            )
            assert probe["ok"] is True and probe["executor_online"] is True and probe["state"] == "IDLE", probe
            assert probe["simulated"] is True
            pushed = api(
                admin_port,
                "/api/arm-bridge",
                {"action": "push_inventory", "remote_url": robot_url, "auth_token": "link-secret"},
            )
            assert pushed["pushed"] == 4, pushed
            probe_after_push = api(
                admin_port,
                "/api/arm-bridge",
                {"action": "probe", "remote_url": robot_url},
            )
            assert probe_after_push["inventory_match"] == "match" and probe_after_push["remote_inventory_count"] == 4
            bridge_config = api(admin_port, "/api/arm-bridge")
            assert bridge_config["has_token"] is True and "auth_token" not in bridge_config
            print("[PASS] Step 2: Single-node connection probe succeeded from Main Console")

            def inventory_editor(data):
                return api(admin_port, "/api/workbench-inventory", data)

            def save_inventory(view, action, row):
                return inventory_editor(dict(
                    action=action, objects=[row], local_revision=view["local_revision"],
                    remote_revision=view["remote_revision"], remote_url=view["remote_url"],
                ))

            def remote_pen():
                return api(robot_port, "/api/arm/v1/inventory?object_id=P01",
                           extra_headers={"X-Arm-Token": "link-secret"})["objects"][0]

            original = inventory_editor({"action": "read", "compare_remote": True})
            assert original["editable"] and original["remote"] == original["local"]
            local_edit = save_inventory(original, "save", {"object_id": "P01", "location": "A2", "home_location": "A2"})
            assert local_edit == {"saved": 1, "synced": False}
            assert db_row("P01") == ("A2", "A2") and remote_pen()["location"] == "A1"
            try:
                save_inventory(original, "save", {"object_id": "P01", "location": "A3", "home_location": "A3"})
            except HTTPError as error:
                assert error.code == 400
            else:
                raise AssertionError("Stale editor revision was accepted")
            edited = inventory_editor({"action": "read", "compare_remote": True})
            result = inventory_editor(dict(
                action="save_and_sync", objects=[], local_revision=edited["local_revision"],
                remote_revision=edited["remote_revision"], remote_url=edited["remote_url"],
            ))
            assert result == {"saved": 0, "synced": True}
            assert remote_pen()["location"] == remote_pen()["home_location"] == "A2"
            aligned = inventory_editor({"action": "read", "compare_remote": True})
            restored = save_inventory(aligned, "save_and_sync",
                                      {"object_id": "P01", "location": "A1", "home_location": "A1"})
            assert restored == {"saved": 1, "synced": True}
            assert db_row("P01") == ("A1", "A1") and remote_pen()["location"] == "A1"
            print("[PASS] Inventory editor: local edit, stale revision, remote publishing and readback")

            # 4. Enable cross-device arm linkage from Main Console!
            bridge_on = api(
                admin_port,
                "/api/arm-bridge",
                {
                    "action": "set_linkage",
                    "enabled": True,
                    "backend": "lan",
                    "remote_url": robot_url,
                    "auth_token": "link-secret",
                },
            )
            assert bridge_on["enabled"] is True
            assert not inventory_editor({"action": "read"})["editable"]
            until(
                lambda: (s := api(chat_port, f"/api/state?session_id={sid}"))["arm_enabled"] is True
                and s["arm"]["online"] is True
                and s["arm"]["state"] == "IDLE",
                seconds=25,
                desc="chat sees online remote arm after Main Console toggle ON",
            )
            print("[PASS] Step 3: Main Console enabled cross-device arm linkage + live SQLite tracking")

            # 5. Continuous dialogue calls remote robot:
            # 5a) Handover pen to Workbrench
            _, r_pick = chat_turn("幫我拿我的筆")
            assert r_pick[-1]["execution"] in ("simulated_completed", "completed"), r_pick
            assert db_row("P01") == ("Workbrench", "A1")

            # 5b) Update pen default home_location to A3 (`set_home`), then run `store` ("把工作區的東西全部收回去")!
            _, r_home_rule = chat_turn("把我的筆的預設位置改為 A3")
            assert r_home_rule[-1]["execution"] == "updated"
            assert db_row("P01") == ("Workbrench", "A3")
            until(
                lambda: any(
                    row["location"] == "Workbrench" and row["home_location"] == "A3"
                    for row in api(
                        robot_port, "/api/arm/v1/inventory?object_id=P01",
                        extra_headers={"X-Arm-Token": "link-secret"},
                    )["objects"]
                ),
                desc="remote snapshot has updated P01 home without moving the object",
            )

            _, r_store = chat_turn("把工作區的東西全部收回去")
            assert r_store[-1]["execution"] in ("simulated_completed", "completed"), r_store
            assert r_store[-1]["receipts"][-1]["database_locations"] == {"P01": "A3"}
            assert r_store[-1]["receipts"][-1]["database_location"] == "A3"
            assert db_row("P01") == ("A3", "A3")
            snapshot = until(
                lambda: s if (s := api(admin_port, "/api/state")["snapshot"])
                and any(row["object_id"] == "P01" and row["location"] == "A3" for row in s["objects"])
                else None,
                desc="Main Console shows post-store SQLite snapshot",
            )
            assert snapshot["database"] == str(database.resolve())
            until(lambda: remote_pen()["location"] == "A3", desc="remote inventory shows stored location")

            # 5c) Standalone `grab` (`pick`) into gripper + `place` from gripper + `home`!
            _, r_grab = chat_turn("幫我把我的橡皮擦夾起來就好")
            assert r_grab[-1]["execution"] in ("simulated_completed", "completed"), r_grab
            assert db_row("E01")[0] == "GRIPPER"

            _, r_place = chat_turn("把我的橡皮擦放到左交付區")
            assert r_place[-1]["execution"] in ("simulated_completed", "completed"), r_place
            assert db_row("E01")[0] == "Place_L"

            _, r_arm_home = chat_turn("讓手臂回待命點")
            assert r_arm_home[-1]["execution"] in ("simulated_completed", "completed"), r_arm_home
            print("[PASS] Step 4: Continuous dialogue executed handover, set_home+store, standalone pick+place, and home across LAN!")

            # 6. Disable arm linkage from Main Console -> verify gated off again
            bridge_off = api(admin_port, "/api/arm-bridge", {"action": "set_linkage", "enabled": False})
            assert bridge_off["enabled"] is False
            until(
                lambda: (s := api(chat_port, f"/api/state?session_id={sid}"))["arm_enabled"] is False
                and s["service_ready"] is True,
                desc="chat arm_enabled turned back OFF and state normal service ready",
            )
            _, r_off2 = chat_turn("讓手臂回待命點")
            assert r_off2[-1]["execution"] == "arm_disabled"
            print("[PASS] Step 5: Disabling linkage in Main Console cleanly stops arm dispatch")
            print("ALL CONSOLE <-> LLM <-> CROSS-DEVICE ROBOT LINKAGE TESTS PASSED.")
        finally:
            stop_pg(admin_proc)
            stop_pg(robot_proc)
            if stub_srv is not None:
                stub_srv.shutdown()


if __name__ == "__main__":
    sys.exit(main())
