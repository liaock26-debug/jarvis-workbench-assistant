"""Receive images pushed by the TM5's own camera (TMflow Vision node, "External Detection").

TMflow has no "give me a picture" service. When a TMflow project reaches a Vision node whose
external-detection HTTP setting is ``http://<pc_ip>:6189/api/DET``, the robot POSTs the frame to
that URL and waits for a JSON answer. This module implements that server with the standard library
only, so it runs inside the ROS node *and* standalone on plain Windows Python:

    python -m project_a_llm.camera_inbox --port 6189 --forward http://127.0.0.1:8767/api/camera
    python -m project_a_llm.camera_inbox --send photo.png --to http://127.0.0.1:6189   # robot emulator

Protocol matched against TechmanRobotInc/tm2_ros2 branch ``humble``,
``tm_image/tm_image/image_pub.py`` (entry point ``image_talker``; Flask app on port 6189):

* ``GET  /api``            -> ``{"result": "api", "message": "running"}``   (connectivity check)
* ``GET  /api/status``     -> ``{"result": "status", "message": "im ok"}``
* ``GET  /api/<other>``    -> ``{"result": "fail", "message": "wrong request"}``
* ``POST /api/<method>``   multipart/form-data, the frame is the file field ``image``
  (``request.files['image']``; no other field is read). Replies: ``CLS`` ->
  ``{"message": "success", "result": "NG", "score": 0.987}``; ``DET`` ->
  ``{"message": "success", "annotations": [...], "result": None}``; other -> ``{"message": "no method",
  "result": None}``. The official server returns three fixed placeholder boxes for DET; we return the
  same by default because that is the reply known to be accepted by TMflow (UNTESTED on our robot).
  A missing ``image`` field is a 400 (Flask's BadRequestKeyError).

Forwarding: the raw image bytes are POSTed to ``--forward`` with the sniffed ``Content-Type`` and the
headers ``X-Camera-Source`` / ``X-Camera-Method`` (WSL services cannot accept LAN connections, so the
Windows side runs this receiver and relays to the WSL web server on localhost).
"""
import argparse
import json
import os
import re
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import URLError
from urllib.request import Request, urlopen

MAX_IMAGE_BYTES = 40 * 1024 * 1024

# Verbatim from tm2_ros2 humble tm_image/tm_image/image_pub.py fake_result('DET') (including its
# inconsistent 'rotate'/'rotation' keys).
OFFICIAL_DET_ANNOTATIONS = [
    {"box_cx": 150, "box_cy": 150, "box_w": 100, "box_h": 100, "label": "apple", "score": 0.964, "rotate": -45},
    {"box_cx": 550, "box_cy": 550, "box_w": 100, "box_h": 100, "label": "car", "score": 1.000, "rotation": 0},
    {"box_cx": 350, "box_cy": 350, "box_w": 150, "box_h": 150, "label": "mobilephone", "score": 0.886,
     "rotation": 135},
]


def sniff_mime(data):
    head = bytes(data[:12])
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if head.startswith(b"BM"):
        return "image/bmp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


class CameraInbox:
    """Thread-safe holder of the newest camera image."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.cond = threading.Condition()
        self.item = None
        self.count = 0

    def put(self, image, mime=None, source="tm"):
        item = {"image": bytes(image), "mime": mime or sniff_mime(image), "source": source,
                "received_at": self.clock()}
        with self.cond:
            self.item = item
            self.count += 1
            self.cond.notify_all()
        return item

    def latest(self, max_age_sec=None):
        with self.cond:
            item = self.item
        if item is None:
            return None
        if max_age_sec is not None and self.clock() - item["received_at"] > max_age_sec:
            return None
        return dict(item)

    def wait_newer(self, than_ts, timeout):
        """Block until an image newer than ``than_ts`` arrives (or ``timeout`` seconds pass)."""
        end = time.monotonic() + max(0.0, float(timeout))
        with self.cond:
            while self.item is None or self.item["received_at"] <= than_ts:
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self.cond.wait(left)
            return dict(self.item)


def parse_multipart(content_type, body):
    """``{field_name: (bytes, filename, content_type)}`` from a multipart/form-data body (binary-safe)."""
    match = re.search(r'boundary="?([^";]+)"?', content_type or "", re.I)
    if "multipart/" not in (content_type or "").lower() or not match:
        return {}
    delimiter = b"--" + match.group(1).strip().encode("latin-1")
    fields = {}
    for part in body.split(delimiter)[1:]:
        if part.startswith(b"--"):
            break
        part = part[2:] if part.startswith(b"\r\n") else part.lstrip(b"\n")
        head, sep, content = part.partition(b"\r\n\r\n")
        if not sep:
            head, sep, content = part.partition(b"\n\n")
        if content.endswith(b"\r\n"):
            content = content[:-2]
        elif content.endswith(b"\n"):
            content = content[:-1]
        headers = {}
        for line in head.decode("latin-1").splitlines():
            key, _, value = line.partition(":")
            headers[key.strip().lower()] = value.strip()
        disposition = headers.get("content-disposition", "")
        name = re.search(r'(?:^|;)\s*name="?([^";]*)"?', disposition)
        filename = re.search(r'filename="?([^";]*)"?', disposition)
        if name:
            fields[name.group(1)] = (content, filename.group(1) if filename else None,
                                     headers.get("content-type", "application/octet-stream"))
    return fields


def forward(url, image, mime, method="DET", source="tm", timeout=10):
    request = Request(url, data=bytes(image), method="POST", headers={
        "Content-Type": mime or sniff_mime(image), "X-Camera-Source": source, "X-Camera-Method": method})
    with urlopen(request, timeout=timeout) as response:
        return response.status, response.read()[:2000]


class _Handler(BaseHTTPRequestHandler):
    server_version = "TmImageReceiver/1.0"

    def log_message(self, fmt, *args):
        if self.server.owner.verbose:
            sys.stderr.write("[camera_inbox] %s - %s\n" % (self.address_string(), fmt % args))

    def _json(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _route(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "/api":
            return None
        match = re.fullmatch(r"/api/([^/]+)", path)
        return match.group(1) if match else False

    def do_GET(self):
        method = self._route()
        if method is None:
            self._json(200, {"result": "api", "message": "running"})
        elif method is False:
            self._json(404, {"result": "fail", "message": "not found"})
        elif method == "status":
            self._json(200, {"result": "status", "message": "im ok"})
        else:
            self._json(200, {"result": "fail", "message": "wrong request"})

    def do_POST(self):
        method = self._route()
        if not method:
            self._json(405 if method is None else 404, {"result": "fail", "message": "wrong request"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_IMAGE_BYTES:
            self._json(400 if length <= 0 else 413, {"message": "no image", "result": None})
            return
        body = self.rfile.read(length)
        content_type = self.headers.get("Content-Type", "")
        image, mime = None, None
        if "multipart/" in content_type.lower():
            part = parse_multipart(content_type, body).get("image")
            if part:
                image, mime = part[0], part[2]
        elif content_type.lower().startswith("image/") or content_type.lower() == "application/octet-stream":
            image, mime = body, content_type  # lenient: a raw image body
        if not image:
            self._json(400, {"message": "missing file field 'image'", "result": None})
            return
        sniffed = sniff_mime(image)
        mime = sniffed if sniffed != "application/octet-stream" else (mime or sniffed)
        self.server.owner.deliver(image, mime, method, self.client_address[0])
        self._json(200, self.server.owner.reply(method))


class TmImageReceiver:
    """HTTP server speaking TMflow's external-detection protocol; stores or forwards each frame.

    ``inbox_or_forward_url`` is a ``CameraInbox`` (images kept in memory) or an ``http://`` URL that
    every frame is POSTed to. ``det_reply="official"`` answers DET with the official placeholder boxes,
    ``"empty"`` with an empty annotation list.
    """

    def __init__(self, inbox_or_forward_url, host="0.0.0.0", port=6189, *, det_reply="official",
                 save_dir=None, verbose=False, on_image=None):
        if isinstance(inbox_or_forward_url, str):
            self.inbox, self.forward_url = None, inbox_or_forward_url
        else:
            self.inbox, self.forward_url = inbox_or_forward_url, None
        self.host, self.det_reply, self.save_dir = host, det_reply, save_dir
        self.verbose, self.on_image = verbose, on_image
        self.httpd = ThreadingHTTPServer((host, port), _Handler)
        self.httpd.daemon_threads = True
        self.httpd.owner = self
        self.thread = None
        self.received = 0
        self.last_error = ""

    @property
    def port(self):
        return self.httpd.server_address[1]

    def reply(self, method):
        if method == "CLS":
            return {"message": "success", "result": "NG", "score": 0.987}
        if method == "DET":
            annotations = OFFICIAL_DET_ANNOTATIONS if self.det_reply == "official" else []
            return {"message": "success", "annotations": annotations, "result": None}
        return {"message": "no method", "result": None}

    def deliver(self, image, mime, method, peer):
        self.received += 1
        if self.save_dir:
            os.makedirs(self.save_dir, exist_ok=True)
            ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/bmp": ".bmp"}.get(mime, ".bin")
            with open(os.path.join(self.save_dir, time.strftime("tm_%Y%m%d_%H%M%S") + f"_{self.received}{ext}"),
                      "wb") as handle:
                handle.write(image)
        source = f"tm:{method}:{peer}"
        if self.inbox is not None:
            self.inbox.put(image, mime, source)
        if self.forward_url:
            threading.Thread(target=self._forward, args=(image, mime, method, source), daemon=True).start()
        if self.on_image:
            self.on_image(image, mime, method)
        if self.verbose:
            sys.stderr.write(f"[camera_inbox] image {len(image)} bytes {mime} method={method} from {peer}\n")

    def _forward(self, image, mime, method, source):
        try:
            status, _ = forward(self.forward_url, image, mime, method, source)
            self.last_error = "" if status < 300 else f"forward HTTP {status}"
        except (URLError, OSError) as error:
            self.last_error = f"forward failed: {error}"
        if self.last_error:
            sys.stderr.write(f"[camera_inbox] {self.last_error}\n")

    def start(self):
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        self.thread.start()
        return self

    def serve_forever(self):
        self.httpd.serve_forever(poll_interval=0.5)

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        if self.thread:
            self.thread.join(timeout=2)


def send_image(path_or_bytes, to, method="DET", timeout=10, filename=None):
    """Emulate the robot: POST a frame as multipart field ``image`` to ``<to>/api/<method>``."""
    if isinstance(path_or_bytes, (bytes, bytearray)):
        data, filename = bytes(path_or_bytes), filename or "image"
    else:
        with open(path_or_bytes, "rb") as handle:
            data = handle.read()
        filename = filename or os.path.basename(path_or_bytes)
    mime = sniff_mime(data)
    boundary = "----tmflow" + uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{filename}\"\r\n"
            f"Content-Type: {mime}\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    url = to.rstrip("/") + ("" if to.rstrip("/").endswith("/api") else "/api") + "/" + method
    request = Request(url, data=body, method="POST",
                      headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def main(argv=None):
    parser = argparse.ArgumentParser(description="TM camera receiver (TMflow External Detection) / emulator")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=6189)
    parser.add_argument("--forward", help="POST every image to this URL, e.g. http://127.0.0.1:8767/api/camera")
    parser.add_argument("--save-dir", help="also save each received image here")
    parser.add_argument("--det-reply", choices=("official", "empty"), default="official")
    parser.add_argument("--send", help="emulator: image file to post the way the robot does")
    parser.add_argument("--to", default="http://127.0.0.1:6189", help="emulator target (receiver base URL)")
    parser.add_argument("--method", default="DET", help="emulator: method in /api/<method>")
    args = parser.parse_args(argv)
    if args.send:
        print(json.dumps(send_image(args.send, args.to, args.method), ensure_ascii=False))
        return 0
    inbox = CameraInbox()
    receiver = TmImageReceiver(args.forward or inbox, args.host, args.port, det_reply=args.det_reply,
                               save_dir=args.save_dir, verbose=True)
    target = args.forward or ("(memory only; add --save-dir or --forward)" if not args.save_dir else args.save_dir)
    print(f"TM camera receiver on http://{args.host}:{receiver.port}/api  ->  {target}", flush=True)
    print(f"TMflow Vision node > External Detection > HTTP: http://<this PC's LAN IP>:{receiver.port}/api/DET",
          flush=True)
    try:
        receiver.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        receiver.httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
