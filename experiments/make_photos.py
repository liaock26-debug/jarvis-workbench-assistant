"""Crops the photographs used in the report (setup, detector example, strip of real runs)."""
import sys, cv2, numpy as np
W, M, F = sys.argv[1:4]
def save(n, a, q=90): cv2.imwrite(f"{F}/{n}.jpg", a, [cv2.IMWRITE_JPEG_QUALITY, q]); print(n, a.shape)
save("setup", cv2.imread(f"{M}/venue_setup.jpg")[225:1108, 0:1400])
s = cv2.imread(f"{F}/src_scene_view_A.png"); w = s.shape[1] // 3
for k, n in enumerate(("scene_empty", "scene_no_align", "scene_align")): save(n, s[10:486, k * w + 40:k * w + 632])
g = cv2.imread(f"{M}/lab_detections_grid.jpg")[808:1016, 300:560]; save("scene_real", cv2.resize(g, None, fx=2.2, fy=2.2, interpolation=cv2.INTER_CUBIC))
def fr(v, t): return cv2.imread(f"{W}/fr/{v}_{t}.png")
def crop(a, x, y, w, h=None):   # coordinates on the 420-px-wide contact sheet
    k = a.shape[1] / 420; h = h or w * .92; return a[int(y * k):int((y + h) * k), int(x * k):int((x + w) * k)]
P = {"run1a": ("register_new", 28, 20, 225, 330), "run1b": ("register_new", 42, 0, 300, 330), "run1c": ("register_new", 50, 20, 300, 330), "run1d": ("register_new", 53, 20, 330, 330),
     "run2a": ("grasp_selfcheck", 44.5, 0, 340, 330), "run2b": ("grasp_selfcheck", 46.5, 20, 290, 330), "run2c": ("grasp_selfcheck", 52, 0, 370, 330), "run2d": ("grasp_selfcheck", 56, 60, 200, 330),
     "run3a": ("discord_remote", 36, 0, 270, 330), "run3b": ("discord_remote", 48, 0, 190, 330), "run3c": ("discord_remote", 53, 20, 270, 330), "run3d": ("discord_remote", 56.5, 20, 130, 330)}
T = []
for n, (v, t, x, y, w) in P.items():
    a = cv2.resize(crop(fr(v, t), x, y, w), (560, 515), interpolation=cv2.INTER_AREA); save(n, a, 88); T.append(a)
cv2.imwrite(f"{W}/runs_preview.jpg", np.vstack([np.hstack(T[i:i + 4]) for i in (0, 4, 8)]))
