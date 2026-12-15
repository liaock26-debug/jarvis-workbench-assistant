"""Loopback browser UI for a remote Arm LAN gateway and a local test database."""

import argparse
import hashlib
import json
import os
import sqlite3
import urllib.error
import urllib.request
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit

from project_a_arm_node.lan_http import DaemonThreadingHTTPServer
from project_a_arm_node.protocol import LAN_HEADER, LAN_TOKEN_HEADER, STORAGE_SLOTS, TEAM_LOCATIONS
from project_a_arm_node.workbench_link import OBJECT_FIELDS, PATH as INVENTORY_PATH, WorkbenchLink

BASE = "/api/arm/v1/"
GET_PATHS = {"state", "stream", "health", "inventory"}
POST_PATHS = {"command", "control", "inventory", "config", "world"}
LOCAL_INVENTORY = BASE + "local_inventory"
LOCAL_PULL = LOCAL_INVENTORY + "/pull"


def inventory_rows(db):
    columns = ", ".join(OBJECT_FIELDS)
    rows = db.execute(f"SELECT {columns} FROM objects ORDER BY object_id")
    return [dict(zip(OBJECT_FIELDS, row)) for row in rows]


def read_inventory(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return {"objects": inventory_rows(db)}


def inventory_revision(rows):
    payload = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def save_inventory_positions(path, updates, *, entire_snapshot=False, expected_revision=None):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        rows = inventory_rows(db)
        if expected_revision is not None and inventory_revision(rows) != expected_revision:
            raise ValueError("主控台庫存剛有變動，請重新讀取再校正")
        by_id = {row["object_id"]: row for row in rows}
        requested = {}
        for row in updates:
            object_id = row["object_id"]
            if not isinstance(object_id, str) or object_id not in by_id or object_id in requested:
                raise ValueError("物品 ID 不存在或重複")
            requested[object_id] = (row["location"], row["home_location"])
        if not requested or (entire_snapshot and requested.keys() != by_id.keys()):
            raise ValueError("遠端與本機物品清單不一致")
        for object_id, (location, home) in requested.items():
            by_id[object_id].update(location=location, home_location=home)
        WorkbenchLink(lambda _: None).replace({"objects": rows})
        if sum(row["location"] == "GRIPPER" for row in rows) > 1:
            raise ValueError("夾爪最多只能登記一件物品")
        db.executemany(
            "UPDATE objects SET location = ?, home_location = ? WHERE object_id = ?",
            [(location, home, object_id) for object_id, (location, home) in requested.items()],
        )
    return len(requested)


def create_server(port, remote, token, db_path):
    panel = Path(__file__).with_name("remote_panel.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def reply(self, status, body, content_type="application/json; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def error_json(self, status, message):
            self.reply(status, json.dumps({"error": str(message)}, ensure_ascii=False).encode())

        def valid_host(self):
            port = self.server.server_port
            return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def do_GET(self):
            if not self.valid_host():
                return self.error_json(403, "Use the local panel URL")
            path = urlsplit(self.path).path
            if path == "/":
                return self.reply(200, panel, "text/html; charset=utf-8")
            if path == LOCAL_INVENTORY:
                try:
                    snapshot = read_inventory(db_path)
                    snapshot["storage_slots"] = STORAGE_SLOTS
                    snapshot["locations"] = (*TEAM_LOCATIONS, "GRIPPER", "UNKNOWN")
                    return self.reply(200, json.dumps(snapshot, ensure_ascii=False).encode())
                except sqlite3.Error as err:
                    return self.error_json(422, err)
            if path in {BASE + name for name in GET_PATHS}:
                return self.forward(self.path)
            return self.error_json(404, "Unknown local endpoint")

        def do_POST(self):
            if (not self.valid_host() or self.headers.get(LAN_HEADER) != "1"
                    or self.headers.get("Origin") not in (None, "http://" + self.headers["Host"])):
                return self.error_json(403, "Same-origin panel request required")
            if self.path not in {LOCAL_INVENTORY, LOCAL_PULL, *(BASE + name for name in POST_PATHS)}:
                return self.error_json(404, "Unknown local endpoint")
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 16384:
                    raise ValueError("Invalid body length")
                body = self.rfile.read(length)
                if self.path == LOCAL_INVENTORY:
                    count = save_inventory_positions(db_path, [json.loads(body)])
                    return self.reply(200, json.dumps({"saved": count}).encode())
                if self.path == LOCAL_PULL:
                    state = self.get_upstream_json(BASE + "state")
                    snapshot = state.get("state_snapshot") or {}
                    if (not state.get("executor_online") or snapshot.get("state") != "IDLE"
                            or snapshot.get("active_request_id")):
                        return self.error_json(409, "等遠端手臂 ONLINE / IDLE 後再讀回庫存")
                    rows = self.get_upstream_json(INVENTORY_PATH)["objects"]
                    count = save_inventory_positions(db_path, rows, entire_snapshot=True)
                    return self.reply(200, json.dumps({"saved": count}).encode())
                if self.path == INVENTORY_PATH:
                    body = json.dumps(read_inventory(db_path), ensure_ascii=False).encode()
            except (ValueError, KeyError, TypeError, sqlite3.Error) as err:
                return self.error_json(422, err)
            except OSError as err:
                return self.error_json(502, f"Cannot reach TM5 gateway: {err}")
            return self.forward(self.path, body)

        def get_upstream_json(self, path):
            headers = {LAN_TOKEN_HEADER: token} if token else {}
            request = urllib.request.Request(remote + path, headers=headers)
            with urllib.request.urlopen(request, timeout=5) as response:
                return json.load(response)

        def forward(self, path, data=None):
            headers = {LAN_TOKEN_HEADER: token} if token else {}
            if data is not None:
                headers.update({LAN_HEADER: "1", "Content-Type": "application/json"})
            request = urllib.request.Request(remote + path, data=data, headers=headers)
            streaming = urlsplit(path).path == BASE + "stream"
            try:
                upstream = urllib.request.urlopen(request, timeout=12 if streaming else 5)
            except urllib.error.HTTPError as err:
                with err:
                    return self.reply(err.code, err.read())
            except OSError as err:
                return self.error_json(502, f"Cannot reach TM5 gateway: {err}")
            with upstream:
                if not streaming:
                    return self.reply(upstream.status, upstream.read())
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    for line in upstream:
                        self.wfile.write(line)
                except OSError:
                    pass

    return DaemonThreadingHTTPServer(("127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="Remote gateway URL, e.g. http://192.168.1.50:8769")
    parser.add_argument("--db", required=True, type=Path, help="Path to a workbench SQLite test copy")
    parser.add_argument("--port", type=int, default=8770)
    args = parser.parse_args()
    remote = urlsplit(args.url)
    if (remote.scheme not in ("http", "https") or not remote.hostname or remote.username
            or remote.path not in ("", "/") or remote.query or remote.fragment):
        parser.error("--url must be the HTTP(S) origin of the robot gateway")
    try:
        read_inventory(args.db)
    except sqlite3.Error as err:
        parser.error(f"Cannot read workbench test database: {err}")
    token = os.environ.get("PROJECT_A_ARM_TOKEN", "")
    with create_server(args.port, args.url.rstrip("/"), token, args.db) as server:
        print(f"Local test UI http://127.0.0.1:{server.server_port}/ → {args.url}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
