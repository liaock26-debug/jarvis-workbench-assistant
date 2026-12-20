"""sensor_msgs/Image -> PNG bytes and HTTP delivery, standard library only (no numpy / OpenCV).

Used by the photo command: TMflow's vision job (Vision_DoJob(job1)) makes the TA's camera node
(`image_talker`) publish the eye-in-hand picture on /techman_image (hw3_team16 shows this works on the
lab PC); robot_node takes the next frame, saves it as PNG and POSTs it to the laptop's camera inbox
(`camera_inbox.py`, which accepts a raw image body on /api/DET and forwards it to the chat node).
"""
import struct
import time
import urllib.request
import zlib
from pathlib import Path

_CHANNELS = {"bgr8": 3, "rgb8": 3, "8uc3": 3, "bgra8": 4, "rgba8": 4, "mono8": 1, "8uc1": 1}


def image_to_rgb(width, height, step, encoding, data):
    """Return (rows of RGB bytes, color_type) ready for PNG; raises ValueError on odd encodings."""
    enc = (encoding or "").lower()
    if enc not in _CHANNELS:
        raise ValueError(f"unsupported image encoding {encoding!r}")
    ch = _CHANNELS[enc]
    data = bytes(data)
    width, height, step = int(width), int(height), int(step)
    if width <= 0 or height <= 0 or step < width * ch or len(data) < step * height:
        raise ValueError("incomplete image data")
    rows = []
    for r in range(height):
        row = data[r * step: r * step + width * ch]
        if ch == 1:
            rows.append(row)
            continue
        out = bytearray(width * 3)
        if enc in ("bgr8", "8uc3", "bgra8"):
            out[0::3], out[1::3], out[2::3] = row[2::ch], row[1::ch], row[0::ch]
        else:
            out[0::3], out[1::3], out[2::3] = row[0::ch], row[1::ch], row[2::ch]
        rows.append(bytes(out))
    return rows, (0 if ch == 1 else 2)


def encode_png(width, height, rows, color_type=2, level=3):
    def chunk(tag, payload):
        body = tag + payload
        return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + row for row in rows)
    header = struct.pack(">IIBBBBB", int(width), int(height), 8, color_type, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, level))
            + chunk(b"IEND", b""))


def ros_image_to_png(msg):
    rows, color = image_to_rgb(msg.width, msg.height, msg.step, msg.encoding, msg.data)
    return encode_png(msg.width, msg.height, rows, color)


def save_png(png, folder, prefix="tm"):
    path = Path(folder).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    now = time.time()
    out = path / f"{prefix}_{time.strftime('%Y%m%d_%H%M%S', time.localtime(now))}_{int(now * 1000) % 1000:03d}.png"
    out.write_bytes(png)
    return str(out)


def rgb_array_to_png(image):
    """numpy uint8 HxWx3 RGB -> PNG bytes (used for reference photos and test pictures)."""
    h, w = int(image.shape[0]), int(image.shape[1])
    rows = [bytes(image[r].tobytes()) for r in range(h)]
    return encode_png(w, h, rows, 2)


def post_png(url, png, timeout=10.0):
    """POST the PNG as a raw image body (camera_inbox accepts image/* on /api/<method>)."""
    req = urllib.request.Request(url, data=png, method="POST", headers={
        "Content-Type": "image/png", "X-Camera-Source": "tm5_robot_node", "X-Camera-Method": "DET"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return 200 <= resp.status < 300
