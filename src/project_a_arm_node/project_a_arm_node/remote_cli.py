"""Zero-ROS cross-device HTTP/SSE CLI & client library for Arm API v1."""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

from project_a_arm_node.protocol import (
    DEFAULT_ACTION_TIMEOUT_SEC,
    INJECTABLE_FAULTS,
    LAN_HEADER,
    LAN_TOKEN_HEADER,
    PICK_ALLOWED_LOCATIONS,
    PLACE_ALLOWED_LOCATIONS,
    build_command,
    build_control,
)


class RemoteArmClient:
    """Pure-Python HTTP + SSE client for talking to robot_node or lan_gateway over LAN."""

    def __init__(self, base_url, token="", timeout=5.0):
        self.base_url = base_url.rstrip("/")
        self.token = token or ""
        self.timeout = float(timeout)

    def _headers(self, mutation=False):
        hdrs = {"Accept": "application/json"}
        if mutation:
            hdrs["Content-Type"] = "application/json; charset=utf-8"
            hdrs[LAN_HEADER] = "1"
        if self.token:
            hdrs[LAN_TOKEN_HEADER] = self.token
        return hdrs

    def get_json(self, path):
        req = urllib.request.Request(self.base_url + path, headers=self._headers(False))
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def health(self):
        return self.get_json("/api/arm/v1/health")

    def state(self, after_stream_id=0):
        return self.get_json(f"/api/arm/v1/state?after_stream_id={int(after_stream_id)}")

    def events(self, after_stream_id=0):
        return self.get_json(f"/api/arm/v1/events?after_stream_id={int(after_stream_id)}")

    def inventory(self, object_id=""):
        q = f"?object_id={object_id}" if object_id else ""
        return self.get_json(f"/api/arm/v1/inventory{q}")

    def post(self, path, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base_url + path,
            data=body,
            headers=self._headers(True),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            if err.code in (400, 409, 503):
                raw = err.read().decode("utf-8", errors="replace")
                try:
                    return err.code, json.loads(raw)
                except ValueError:
                    raise
            raise

    def wait_for_request(self, request_id, after_stream_id=0, timeout_sec=DEFAULT_ACTION_TIMEOUT_SEC + 10, on_event=None):
        """Stream SSE events (with polling fallback) until `request_id` reaches terminal=True."""
        deadline = time.monotonic() + float(timeout_sec)
        cursor = int(after_stream_id)
        hdrs = self._headers(False)
        hdrs["Accept"] = "text/event-stream"

        while time.monotonic() < deadline:
            rem = max(1.0, min(10.0, deadline - time.monotonic()))
            req = urllib.request.Request(
                f"{self.base_url}/api/arm/v1/stream?after_stream_id={cursor}",
                headers=hdrs,
            )
            try:
                with urllib.request.urlopen(req, timeout=rem) as resp:
                    ev_type = None
                    for raw_line in resp:
                        if time.monotonic() >= deadline:
                            break
                        line = raw_line.decode("utf-8").rstrip("\r\n")
                        if line.startswith("event:"):
                            ev_type = line[6:].strip()
                        elif line.startswith("data:") and ev_type == "arm_event":
                            wrapper = json.loads(line[5:].strip())
                            cursor = max(cursor, int(wrapper.get("stream_id", cursor)))
                            ev = wrapper.get("event", wrapper)
                            if ev.get("request_id") == request_id:
                                if on_event:
                                    on_event(ev)
                                if ev.get("terminal"):
                                    return ev
            except (urllib.error.URLError, TimeoutError, OSError):
                try:
                    polled = self.events(after_stream_id=cursor)
                    for wrapper in polled.get("events", []):
                        cursor = max(cursor, int(wrapper.get("stream_id", cursor)))
                        ev = wrapper.get("event", wrapper)
                        if ev.get("request_id") == request_id:
                            if on_event:
                                on_event(ev)
                            if ev.get("terminal"):
                                return ev
                except Exception:
                    pass
                time.sleep(0.15)
        raise TimeoutError(f"Timed out waiting for terminal event of {request_id}")


def build_parser():
    p = argparse.ArgumentParser(
        prog="remote_cli",
        description="Cross-device LAN CLI for Project A Arm API v1 ROS 2 robot node.",
    )
    p.add_argument(
        "--url",
        default=os.environ.get("PROJECT_A_ARM_URL", "http://127.0.0.1:8769"),
        help="Robot LAN endpoint URL (default: $PROJECT_A_ARM_URL or http://127.0.0.1:8769)",
    )
    p.add_argument(
        "--token",
        default=os.environ.get("PROJECT_A_ARM_TOKEN", ""),
        help="Optional X-Arm-Token shared secret",
    )
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.add_argument("--no-wait", action="store_true", help="Return right after accepted")
    p.add_argument(
        "--local-clock",
        action="store_true",
        help="Do not compensate sent_at with remote server_time offset",
    )

    sub = p.add_subparsers(dest="subcmd", required=True)
    sub.add_parser("status", help="Check LAN connectivity, ROS 2 executor status, and clock skew")
    sub.add_parser("health", help="Alias for status")
    invp = sub.add_parser("inventory", help="Query synced SQLite inventory & home_location on robot node")
    invp.add_argument("--object", default="", dest="object_id", help="Optional object_id filter")

    for name in ("pick", "place", "handover"):
        sp = sub.add_parser(name, help=f"Send {name} command")
        sp.add_argument("--object", required=True, dest="object_id", help="Object ID (e.g. P01)")
        if name in ("pick", "handover"):
            sp.add_argument(
                "--source",
                required=True,
                choices=PICK_ALLOWED_LOCATIONS,
                help="Source storage slot (A1-A4, B1-B4)",
            )
        if name in ("place", "handover"):
            sp.add_argument(
                "--target",
                required=True,
                choices=PLACE_ALLOWED_LOCATIONS,
                help="Target placement zone (Workbrench, Place_L, Place_R)",
            )
        sp.add_argument("--timeout", type=float, default=DEFAULT_ACTION_TIMEOUT_SEC)
        sp.add_argument("--user", default="U_A")
        sp.add_argument("--request-id", default=None)

    stp = sub.add_parser(
        "store",
        help="Scan Workbrench with camera and return items to their SQLite home_location",
    )
    stp.add_argument(
        "--objects",
        nargs="*",
        default=None,
        dest="object_ids",
        help="Optional object IDs to return (omit to return all recognized items on Workbrench)",
    )
    stp.add_argument("--timeout", type=float, default=DEFAULT_ACTION_TIMEOUT_SEC)
    stp.add_argument("--user", default="U_A")
    stp.add_argument("--request-id", default=None)

    hp = sub.add_parser("home", help="Move empty gripper to standby home pose")
    hp.add_argument("--timeout", type=float, default=DEFAULT_ACTION_TIMEOUT_SEC)
    hp.add_argument("--request-id", default=None)

    sub.add_parser("stop", help="Pause current arm execution safely (keep gripper state)")
    sub.add_parser("resume", help="Resume a PAUSED arm task")
    sub.add_parser("abort", help="Abandon PAUSED/active task, put held object back safely, and home")
    sub.add_parser("estop", help="Trigger hard software emergency_stop latch")
    sub.add_parser("reset-stop", help="Clear ESTOP/PAUSED latch back to IDLE without motion")
    sub.add_parser("reset-fault", help="Clear FAULT latch back to IDLE")
    cp = sub.add_parser("cancel", help="Cancel active request by target_request_id")
    cp.add_argument("--target-id", required=True, help="Active request_id to cancel")

    cfgp = sub.add_parser("config", help="Update DryRunDriver timing/fault/vision parameters")
    cfgp.add_argument("--vision-sec", type=float, default=None)
    cfgp.add_argument("--motion-sec", type=float, default=None)
    cfgp.add_argument("--gripper-sec", type=float, default=None)
    cfgp.add_argument("--fault", choices=INJECTABLE_FAULTS, default=None)
    cfgp.add_argument("--strict-world", dest="strict_world", action="store_true", default=None)
    cfgp.add_argument("--no-strict-world", dest="strict_world", action="store_false")
    cfgp.add_argument("--unknown-objects", nargs="*", default=None, help="Simulated unknown labels on Workbrench")

    sub.add_parser("reset-world", help="Reset DryRunDriver virtual object locations")
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    client = RemoteArmClient(args.url, token=args.token)

    try:
        if args.subcmd in ("status", "health"):
            local_now = time.time()
            st = client.state()
            skew = st.get("server_time", local_now) - local_now
            out = {
                "url": args.url,
                "mode": st.get("mode"),
                "executor_online": st.get("executor_online"),
                "clock_skew_sec": round(skew, 3),
                "latest_stream_id": st.get("latest_stream_id"),
                "state": st.get("state_snapshot"),
            }
            if args.json:
                print(json.dumps(out, ensure_ascii=False))
            else:
                snap = out["state"] or {}
                print(
                    f"[{out['url']}] mode={out['mode']} online={out['executor_online']} "
                    f"state={snap.get('state')} phase={snap.get('phase')} "
                    f"held={snap.get('held_object')} skew={out['clock_skew_sec']:+.3f}s"
                )
            return 0 if out["executor_online"] else 2

        if args.subcmd == "inventory":
            ans = client.inventory(args.object_id)
            print(json.dumps(ans, ensure_ascii=False, indent=None if args.json else 2))
            return 0

        if args.subcmd == "config":
            patch = {}
            if args.vision_sec is not None:
                patch["vision_sec"] = args.vision_sec
            if args.motion_sec is not None:
                patch["motion_sec"] = args.motion_sec
            if args.gripper_sec is not None:
                patch["gripper_sec"] = args.gripper_sec
            if args.fault is not None:
                patch["fault"] = args.fault
            if args.strict_world is not None:
                patch["strict_world"] = args.strict_world
            if args.unknown_objects is not None:
                patch["unknown_worktop_objects"] = list(args.unknown_objects)
            _, ans = client.post("/api/arm/v1/config", patch)
            print(json.dumps(ans, ensure_ascii=False))
            return 0

        if args.subcmd == "reset-world":
            _, ans = client.post("/api/arm/v1/world", {})
            print(json.dumps(ans, ensure_ascii=False))
            return 0

        pre = client.health()
        cursor = int(pre.get("latest_stream_id", 0))
        sent_at = time.time() if args.local_clock else float(pre.get("server_time", time.time()))

        control_map = {
            "stop": "stop",
            "resume": "resume",
            "abort": "abort",
            "estop": "emergency_stop",
            "reset-stop": "reset_stop",
            "reset-fault": "reset_fault",
            "cancel": "cancel",
        }
        if args.subcmd in control_map:
            payload = build_control(
                control_map[args.subcmd],
                target_request_id=getattr(args, "target_id", None),
                sent_at=sent_at,
            )
            http_code, ans = client.post("/api/arm/v1/control", payload)
            if http_code == 202 and ans.get("event") == "dispatched" and not args.no_wait:
                ans = client.wait_for_request(
                    payload["request_id"], after_stream_id=cursor, timeout_sec=10.0
                )
            if (
                args.subcmd == "abort"
                and http_code == 202
                and not args.no_wait
                and ans.get("target_request_id")
            ):
                aborted_ev = client.wait_for_request(
                    ans["target_request_id"], after_stream_id=cursor, timeout_sec=70.0
                )
                ans = {"control": ans, "aborted_task": aborted_ev}
            if args.json:
                print(json.dumps(ans, ensure_ascii=False))
            else:
                print(f"HTTP {http_code}: {json.dumps(ans, ensure_ascii=False)}")
            if http_code != 202 or ans.get("event") == "rejected":
                return 1
            return 0

        payload = build_command(
            args.subcmd,
            object_id=getattr(args, "object_id", None),
            source_location=getattr(args, "source", None),
            target_location=getattr(args, "target", None),
            object_ids=getattr(args, "object_ids", None),
            timeout_sec=args.timeout,
            user_id=getattr(args, "user", ""),
            request_id=args.request_id,
            sent_at=sent_at,
        )
        http_code, ack = client.post("/api/arm/v1/command", payload)
        if http_code != 202 or ack.get("event") == "rejected":
            print(json.dumps(ack, ensure_ascii=False), file=sys.stderr)
            return 1

        if args.no_wait or ack.get("terminal"):
            print(json.dumps(ack, ensure_ascii=False))
            return 0 if ack.get("outcome", "SUCCEEDED") == "SUCCEEDED" else 1

        def printer(ev):
            if not args.json:
                extra = ""
                if ev.get("outcome"):
                    extra = f" outcome={ev['outcome']}"
                if ev.get("error"):
                    extra += f" error={ev['error']}"
                if ev.get("store_result"):
                    extra += f" store_result={json.dumps(ev['store_result'], ensure_ascii=False)}"
                print(
                    f"  -> {ev.get('event')} | state={ev.get('state')} "
                    f"phase={ev.get('phase')}{extra}",
                    flush=True,
                )

        final = client.wait_for_request(
            payload["request_id"],
            after_stream_id=cursor,
            timeout_sec=args.timeout + 10.0,
            on_event=printer,
        )
        if args.json:
            print(json.dumps(final, ensure_ascii=False))
        return 0 if final.get("outcome") == "SUCCEEDED" else 1
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
