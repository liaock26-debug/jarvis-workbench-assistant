"""Bridge: ``tm5_perception`` / ``desk_local`` call ``detect_local`` here, backed by ``perception.Site``.

The adapters (``tm5_perception.detect``) look for this module and, when present, use it instead of their
small fallback. The output keeps the adapters' schema, so their matching and free-spot code is unchanged:

``{"center_mm", "yaw_deg" (finger-closing direction, None for round objects), "length_mm", "width_mm",
"area_mm2", "polygon_mm", "center_px", "signature" ([mean R, G, B, std R, G, B, length, width]),
"confidence"}`` plus extras from perception: ``axis_deg``, ``graspable``, ``reason``, ``open_mm``,
``score`` and ``signature_v1`` (the richer hue-histogram signature used by ``perception.match``).

What the backend adds over the fallback: empty-reference alignment (camera jitter of a few pixels),
exposure-gain correction, glare and shadow suppression, hysteresis thresholding, 8-connected
components with a minimum size in mm, and a finger-collision check against neighbours.
"""
import math

import numpy as np

from project_a_arm_node import perception as pc

_CACHE = {}

# Wire format for item identity (hints.signature + hints.signature_version): a flat list of 20 numbers.
# PUBLIC CONTRACT used by tm5_perception (arm side): keep the names SIGNATURE_VERSION, signature_vector,
# signature_distance, SAME_ITEM_MAX_DISTANCE and the detection key "signature_vector" stable. Change the vector
# layout only together with a new SIGNATURE_VERSION string (stored hints of the old version are then ignored).
SIGNATURE_VERSION = "hue12v1"
SAME_ITEM_MAX_DISTANCE = 0.45     # signature_distance <= this: the same item (similarity >= 0.55)


def _calibration(calib):
    """perception.Calibration from the adapter's Homography, a perception.Calibration, a dict or a path."""
    if isinstance(calib, pc.Calibration):
        return calib
    if isinstance(calib, dict):
        if calib.get("matrix"):
            return pc.Calibration(calib["matrix"], calib.get("pixels", ()), calib.get("table_mm", ()),
                                  calib.get("image_size"))
        return pc.Calibration.from_points(calib["pixels"], calib["table_mm"], calib.get("image_size"))
    matrix = getattr(calib, "H", None)
    if matrix is not None:
        return pc.Calibration(np.asarray(matrix, float).tolist(), image_size=getattr(calib, "image_size", None))
    return pc.Calibration.load(calib)


def _site(cal, reference, min_area_mm2):
    key = (tuple(round(v, 9) for row in cal.matrix for v in row), id(reference),
           None if reference is None else getattr(reference, "shape", None), float(min_area_mm2))
    hit = _CACHE.get("site")
    if hit is not None and hit[0] == key and hit[2] is reference:
        return hit[1]
    site = pc.Site([pc.View("look", cal, reference)], {}, {"min_area_mm2": float(min_area_mm2)})
    _CACHE["site"] = (key, site, reference)     # keep the reference alive so id() stays meaningful
    return site


def _polygon(det):
    a = math.radians(det["axis_deg"])
    u, v = (math.cos(a), math.sin(a)), (-math.sin(a), math.cos(a))
    hl, hw = det["long_mm"] / 2, det["short_mm"] / 2
    cx, cy = det["xy_mm"]
    return [[round(cx + u[0] * sl * hl + v[0] * sw * hw, 1), round(cy + u[1] * sl * hl + v[1] * sw * hw, 1)]
            for sl, sw in ((-1, -1), (1, -1), (1, 1), (-1, 1))]


def to_adapter(det):
    """One perception detection (internal or public dict) in the adapters' schema."""
    long_mm, short_mm = det["long_mm"], det["short_mm"]
    mean = det.get("_rgb_mean")
    std = det.get("_rgb_std")
    if mean is None:
        sig = det.get("signature") or {}
        mean, std = sig.get("rgb", [0, 0, 0]), [0.0, 0.0, 0.0]
    signature = [round(float(x), 1) for x in (*mean, *std)] + [round(long_mm, 1), round(short_mm, 1)]
    round_object = long_mm < 1.15 * short_mm
    return {"center_mm": list(det["xy_mm"]), "yaw_deg": None if round_object else det["yaw_deg"],
            "length_mm": long_mm, "width_mm": short_mm, "area_mm2": det.get("area_mm2"),
            "polygon_mm": _polygon(det), "center_px": det.get("center_px"), "signature": signature,
            "confidence": round(min(1.0, (det.get("area_mm2") or 0.0) / max(long_mm * short_mm, 1.0)), 2),
            "axis_deg": det["axis_deg"], "graspable": det.get("graspable"), "reason": det.get("reason"),
            "open_mm": det.get("open_mm"), "score": det.get("score"), "signature_v1": det.get("signature"),
            "signature_vector": signature_vector(det.get("signature"))}


def signature_vector(det_or_signature):
    """Flat list of 20 floats (version ``SIGNATURE_VERSION``): long, short, area mm2, median R, G, B,
    saturation, value, 12-bin hue histogram. Accepts a detection (``signature_v1`` / ``signature`` dict)
    or the signature dict itself. None if there is no signature."""
    sig = det_or_signature
    if isinstance(sig, dict) and "hue_hist" not in sig:
        sig = sig.get("signature_v1") or sig.get("signature")
    if not isinstance(sig, dict) or "hue_hist" not in sig:
        return None
    head = [sig.get("long_mm") or 0.0, sig.get("short_mm") or 0.0, sig.get("area_mm2") or 0.0]
    hist = list(sig.get("hue_hist") or [0.0] * 12)[:12]
    hist += [0.0] * (12 - len(hist))
    values = head + list(sig.get("rgb") or [0, 0, 0])[:3] + [sig.get("sat", 0.0), sig.get("val", 0.0)] + hist
    return [round(float(v), 4) for v in values]


def _from_vector(vec):
    v = [float(x) for x in vec]
    return {"long_mm": v[0] or None, "short_mm": v[1] or None, "area_mm2": v[2] or None, "rgb": v[3:6],
            "sat": v[6], "val": v[7], "hue_hist": v[8:20]}


def signature_distance(vec_a, vec_b):
    """0 (identical) .. 1 (unrelated) between two ``signature_vector`` lists; <= SAME_ITEM_MAX_DISTANCE
    means the same item. Same scale as ``1 - perception.similarity``."""
    if not vec_a or not vec_b or len(vec_a) < 20 or len(vec_b) < 20:
        return 1.0
    return round(1.0 - pc.similarity(_from_vector(vec_a), _from_vector(vec_b)), 4)


def detect_local(image, calib, reference=None, *, min_area_mm2=150.0, mask_polygons_mm=None):
    """Objects in a top-down photo, largest first, in the adapters' schema (see module doc).

    ``mask_polygons_mm``: bench regions (base mm) to ignore, e.g. where the gripper or a fixture shows.
    """
    cal = _calibration(calib)
    site = _site(cal, reference, min_area_mm2)
    site.views["look"].ignore_px = [[list(cal.to_pixel(x, y)) for x, y in poly] for poly in (mask_polygons_mm or [])]
    dets, _info = site._analyze(image, "look")
    out = [to_adapter(d) for d in dets]
    out.sort(key=lambda d: -(d["area_mm2"] or 0.0))
    return out
