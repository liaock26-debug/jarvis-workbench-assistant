"""Several items in one photo: same rendering, detector and scoring rule as ablate.py, final code of the arm.
part "slots": 1 to 4 items, each in its own slot of one view (as in the storage areas).
part "gap":   two items side by side in one slot or on its border, with a known gap between their long sides.
Every detection is also given to the arm's own matching rule (Eq. 6), so that we can count right, missing and wrong names
for different acceptance limits.   usage: multi_item.py <repository> <seed> <seconds> slots|gap"""
import sys, json, math, time
import ablate as ab
np, cv2, tp = ab.np, ab.cv2, ab.tp
LOOKS = {o: p for o, p in json.load(open(ab.S/"item_looks.json"))["items"].items() if o in ("P01","E01","CT01","LEAD01")}
OID = dict(pen="P01", eraser="E01", tape="CT01", lead="LEAD01")
def draw(rng, v, items, amp, per):
    """items: (name, centre in mm, yaw in degrees) on the real empty-bench photo; no sheet movement."""
    ref, H, _ = ab.VIEWS[v]; Hi = np.linalg.inv(H); h, w = ref.shape[:2]; img = ref.astype(np.float32); px = 1/0.1354
    def fill(center, u, n, L, W, grow):
        P = [center+sx*u*(L/2+grow)+sy*n*(W/2+grow) for sx, sy in ((-1,-1),(1,-1),(1,1),(-1,1))]; q = np.c_[P, np.ones(4)] @ Hi.T
        m = np.zeros((h, w), np.float32); cv2.fillPoly(m, [np.round(q[:, :2]/q[:, 2:]*16).astype(np.int32)], 1.0, cv2.LINE_AA, 4); return m
    truth = []
    for name, c, yaw in items:
        L, W, col = ab.ITEMS[name]; u = np.array([math.cos(math.radians(yaw)), math.sin(math.radians(yaw))]); n = np.array([-u[1], u[0]])
        img *= 1-0.16*cv2.GaussianBlur(fill(c+rng.uniform(-2, 2, 2), u, n, L, W, 1.0), (0, 0), 2.0*px)[..., None]
        truth.append(dict(item=name, center=list(map(float, c)), L=L, W=W, yaw=yaw))
    for name, c, yaw in items:
        L, W, col = ab.ITEMS[name]; u = np.array([math.cos(math.radians(yaw)), math.sin(math.radians(yaw))]); n = np.array([-u[1], u[0]])
        m = cv2.GaussianBlur(fill(np.array(c), u, n, L, W, 0.0), (0, 0), 1.5)[..., None]
        body = np.array(col, np.float32)*(1+0.10*rng.standard_normal((h//24+1, w//24+1, 1))); body = cv2.resize(body.astype(np.float32), (w, h), interpolation=cv2.INTER_LINEAR); img = img*(1-m)+body*m
    rows = 1+amp*np.sin(2*math.pi*np.arange(h)/per+rng.uniform(0, 2*math.pi))
    return np.clip(img*rows[:, None, None]*rng.uniform(0.96, 1.04)+rng.normal(0, 2.0, img.shape).astype(np.float32), 0, 255).astype(np.uint8), truth
def rect_gap(a, b):
    """Distance in mm between two drawn items (0 if they overlap)."""
    def box(i): L, W, _ = ab.ITEMS[i[0]]; return cv2.boxPoints(((float(i[1][0]), float(i[1][1])), (L, W), i[2])).astype(np.float32)
    A, B = box(a), box(b)
    if cv2.intersectConvexConvex(A, B)[0] > 0: return 0.0
    return min(-cv2.pointPolygonTest(Q.reshape(-1, 1, 2), (float(x), float(y)), True) for P, Q in ((A, B), (B, A)) for k in range(4) for x, y in np.linspace(P[k], P[(k+1) % 4], 12))
def cost(look, d):  # = tm5_driver._look_cost
    off = lambda v, s, t: max(s[0]-v, v-s[1], 0.0)/t
    return math.sqrt(off(d["length_mm"], look["length_mm"], 25.0)**2+off(d["width_mm"], look["width_mm"], 5.0)**2+(0.8*math.dist(look["rgb"], d["signature"][:3])/60.0)**2)
def names(dets, limit, margin=0.15):  # = tm5_driver._identify without earlier placements
    c = {(o, i): cost(p, d) for o, p in LOOKS.items() for i, d in enumerate(dets)}; out, used = {}, set()
    for v, o, i in sorted((v, o, i) for (o, i), v in c.items()):
        if v > limit or o in out or i in used: continue
        rivals = [x for (k, j), x in c.items() if j == i and k != o and k not in out]
        used.add(i)
        if rivals and min(rivals)-v < margin: continue
        out[o] = i
    return {i: o for o, i in out.items()}
def score(dets, truth):
    res = []
    for t in truth:
        ang = math.radians(t["yaw"]); u = np.array([math.cos(ang), math.sin(ang)]); n = np.array([-u[1], u[0]]); mine = []
        for i, d in enumerate(dets):
            r = np.array(d["center_mm"])-t["center"]
            if abs(r@u) <= t["L"]/2 and abs(r@n) <= t["W"]/2+3: mine.append((-d["area_mm2"], i))
        i = min(mine)[1] if mine else None
        res.append(dict(item=t["item"], det=i, ok=int(i is not None and np.linalg.norm(np.array(dets[i]["center_mm"])-t["center"]) <= 5 and abs(dets[i]["width_mm"]-t["W"]) <= 5)))
    return res
if __name__ == "__main__":
    seed, budget, part = int(sys.argv[2]), float(sys.argv[3]), sys.argv[4]; t0 = time.time(); rng = np.random.default_rng(5000+seed+(500 if part == "gap" else 0)); out = []; k = 0
    B = {v: ab.banding(ab.VIEWS[v][0]) for v in ab.VIEWS}
    conds = [1, 2, 3, 4] if part == "slots" else [2, 5, 10, 15, 20, 30]
    while time.time()-t0 < budget:
        for c in conds:
            v = "view_A" if rng.random() < .5 else "view_B"; slots = ab.VIEWS[v][2]; mid = {s: np.array(ab.site["areas"][s]["polygon"]).mean(0) for s in slots}; order = list(rng.permutation(4)); keys = list(ab.ITEMS)
            if part == "slots":
                where = [mid[slots[j]]+rng.uniform(-6, 6, 2) for j in rng.permutation(4)[:c]]; items = []
                for j, p in enumerate(where):  # the pen is longer than a slot: only angles that keep items 15 mm apart
                    items.append((keys[order[j]], p, float(rng.uniform(-90, 90))))
                clear = lambda a, b: rect_gap(a, b) >= 15
                for _ in range(200):
                    if all(clear(a, b) for x, a in enumerate(items) for b in items[:x]): break
                    items = [(n, p, float(rng.uniform(-90, 90))) for n, p, _y in items]
                else: continue
            else:
                a, b = keys[order[0]], keys[order[1]]; yaw = float(rng.uniform(-90, 90)); n = np.array([-math.sin(math.radians(yaw)), math.cos(math.radians(yaw))]); d = ab.ITEMS[a][1]/2+ab.ITEMS[b][1]/2+c
                p = mid[slots[order[2]]]+rng.uniform(-6, 6, 2); items = [(a, p-n*d/2, yaw), (b, p+n*d/2, yaw)]
            img, truth = draw(rng, v, items, 0.04, B[v][1])
            try: dets = tp.detect(img, tp.Homography(ab.VIEWS[v][1], ab.cal["image_size"]), ab.VIEWS[v][0], min_area_mm2=ab.site["perception"].get("min_area_mm2", 150.0), threshold=ab.site["perception"].get("threshold", 40))
            except ValueError: dets = []
            s = score(dets, truth); hit = {x["det"] for x in s if x["det"] is not None}
            row = dict(part=part, cond=c, n=len(truth), ok=sum(x["ok"] for x in s), found=len(hit), false=len(dets)-len(hit), items=[x["item"] for x in s], oks=[x["ok"] for x in s],
                       seen=[None if x["det"] is None else [round(float(q), 1) for q in (dets[x["det"]]["length_mm"], dets[x["det"]]["width_mm"], *dets[x["det"]]["signature"][:3])] for x in s])
            for lim in (0.4, 0.6, 0.8, 1.0, 1.2, 1.4, 1.6, 2.0):
                nm = names(dets, lim); got = [nm.get(x["det"]) if x["det"] is not None else None for x in s]
                row[f"m{lim}"] = [("right" if g == OID[x["item"]] else "none" if g is None else "wrong") for g, x in zip(got, s)]
            out.append(row)
        k += 1
        json.dump(out, open(f"multi_{part}_{seed}.json", "w"))
    print(part, seed, "rounds", k)
