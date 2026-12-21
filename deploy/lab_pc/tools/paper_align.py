#!/usr/bin/env python3
"""紙張定位校正（選用）：手臂移到 5 張紙的拍照點、一直拍照，畫出紙「應該在的位置」，人推紙直到對準。

手臂的格子（A1-A4、B1-B4、桌面、左右交付區）是用手臂座標教的，不會跟著紙走：紙一移動，手臂就在
錯的地方找東西（2026-12-21 早上 A、B、桌面的紙各偏了 4-6 cm，幾乎每個指令都失敗）。
這個工具把每張紙推回「空桌參考照」（vision/view_*_reference.png）拍的位置。

  bash ~/project_a_arm/paper_align.sh               真的手臂（robot_node 要先關；start_demo.sh --align 會處理）
  bash ~/project_a_arm/paper_align.sh --replay      不動手臂：拿最近存的照片試用畫面
  選項：--port 8771  --no-browser  --tolerance 3  --views view_A,view_B

手臂只在頁面上按按鈕、再按一次確認之後才會移動，而且只去 400 mm 高的拍照點和待命點。
結束時回待命點。終端機按 Ctrl+C 會送出停止指令。
結束代碼：0 都對準了、4 做完但有紙沒對準（或沒看）、3 跳過、130 Ctrl+C、其他＝沒有做成。
"""
import argparse
import glob
import json
import math
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import cv2
import numpy as np

from project_a_arm_node import tm5_perception as tp
from project_a_arm_node.tm5_config import load_config

# Look name, what is printed on that sheet.  Same order as auto_views.py (the empty-bench photo run), which is
# known to move safely from one photo pose to the next.
SHEETS = [("view_R", "右交付區"), ("view_W", "桌面（回收區）"), ("view_A", "工作區 A"),
          ("view_B", "工作區 B"), ("view_L", "左交付區")]
STEP = 4            # measure at 1/4 resolution, like tm5_perception (about 0.54 mm per pixel)
PAD = 220           # how far the sheet may lie from its place and still be found (1/4 px: about 12 cm)
MIN_SCORE = 0.8     # ECC correlation needed to trust the measurement
SHOW = 2            # the page shows the photo at 1/2 resolution
TARGET_RGB = (255, 0, 255)   # where the printed lines must be
SLOT_RGB = (230, 30, 30)     # the arm's slot boxes
ARROW_RGB = (255, 215, 0)


# ------------------------------------------------------------------ measuring
def _to_px(matrix, xy):
    """robot mm -> image px through the px->mm homography `matrix`."""
    pts = np.c_[np.asarray(xy, float).reshape(-1, 2), np.ones(len(xy))] @ np.linalg.inv(matrix).T
    return pts[:, :2] / pts[:, 2:3]


def _to_mm(matrix, px):
    pts = np.c_[np.asarray(px, float).reshape(-1, 2), np.ones(len(px))] @ np.asarray(matrix).T
    return pts[:, :2] / pts[:, 2:3]


def _affine(m, px):
    return np.asarray(px, float).reshape(-1, 2) @ m[:, :2].T + m[:, 2]


def matrix_at(homo, cal_pose, pose, rz_sign=1.0):
    """px -> robot mm for a photo taken at `pose` (the same correction tm5_look.Perception.detect makes)."""
    if cal_pose and pose and (math.dist(cal_pose[:2], pose[:2]) > 2.0 or tp.angle_gap(cal_pose[5], pose[5]) > 0.5):
        return tp.planar_motion(homo.H, cal_pose, pose, rz_sign)
    return homo.H


def find_sheet(image, reference):
    """(m, score): 2x3 rigid map from reference-photo px to px in `image` (where each point of the sheet lies
    now), or (None, score) when the sheet cannot be told (hands in the picture, sheet far away, bad light)."""
    size = (image.shape[1] // STEP, image.shape[0] // STEP)
    now = cv2.resize(np.ascontiguousarray(image), size, interpolation=cv2.INTER_AREA).mean(axis=2).astype(np.float32)
    was = cv2.resize(np.ascontiguousarray(reference), size, interpolation=cv2.INTER_AREA).mean(axis=2).astype(np.float32)
    starts = [(0.0, 0.0)]
    far = tp._sheet_shift(cv2, now, was, pad=PAD)  # the bright paper as a whole: a start a few cm away
    if far is not None and math.hypot(*far) > 2.0:
        starts.insert(0, far)
    best = (-1.0, None)
    for dx, dy in starts:
        m = np.array([[1, 0, dx], [0, 1, dy]], dtype=np.float32)
        try:
            score, m = cv2.findTransformECC(was, now, m, cv2.MOTION_EUCLIDEAN,
                                            (cv2.TERM_CRITERIA_COUNT | cv2.TERM_CRITERIA_EPS, 200, 1e-6), None, 5)
        except cv2.error:
            continue
        if score > best[0]:
            best = (float(score), m)
    score, m = best
    if m is None or score < MIN_SCORE or abs(math.degrees(math.atan2(m[1, 0], m[0, 0]))) > 20.0:
        return None, max(score, 0.0)
    m = m.astype(np.float64)
    m[:, 2] *= STEP
    return m, score


def measure(image, reference, m_cur, m_ref, polygons):
    """How far the sheet is from its place.  m_cur / m_ref: px->mm of this photo / of the reference photo;
    polygons: the arm's slot boxes on this sheet (robot mm).  Returns a dict for the page."""
    m, score = find_sheet(image, reference)
    if m is None:
        return {"found": False, "score": round(score, 2)}
    corners = np.concatenate([np.asarray(p, float) for p in polygons]) if polygons else np.zeros((0, 2))
    if not len(corners):  # no slot on this sheet: use the picture centre
        corners = _to_mm(m_ref, [[reference.shape[1] / 2, reference.shape[0] / 2]])
    where_now = _to_mm(m_cur, _affine(m, _to_px(m_ref, corners)))   # each slot corner's spot on the sheet, now
    worst = float(np.linalg.norm(where_now - corners, axis=1).max())
    centre = corners.mean(axis=0)
    from_px = _affine(m, _to_px(m_ref, [centre]))[0]                 # the sheet's middle as it lies now
    to_px = _to_px(m_cur, [centre])[0]                               # where that middle has to go
    shift = float(np.linalg.norm(_to_mm(m_cur, [from_px])[0] - centre))
    return {"found": True, "score": round(score, 3), "worst_mm": round(worst, 1), "shift_mm": round(shift, 1),
            "turn_deg": round(math.degrees(math.atan2(m[1, 0], m[0, 0])), 2),
            "arrow_px": [[round(float(v), 1) for v in from_px], [round(float(v), 1) for v in to_px]], "m": m.tolist()}


def target_lines(reference):
    """Printed lines, text and sheet edges of the empty-bench photo, as a mask at 1/SHOW resolution."""
    size = (reference.shape[1] // SHOW, reference.shape[0] // SHOW)
    grey = cv2.resize(np.ascontiguousarray(reference), size, interpolation=cv2.INTER_AREA).mean(axis=2)
    grey = grey.astype(np.uint8)
    paper = (cv2.GaussianBlur(grey, (9, 9), 0) > 70).astype(np.uint8)
    paper = cv2.morphologyEx(paper, cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
    edge = cv2.morphologyEx(paper, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)) > 0
    ink = cv2.morphologyEx(grey, cv2.MORPH_BLACKHAT, cv2.getStructuringElement(cv2.MORPH_RECT, (15, 15))) > 22
    ink &= cv2.erode(paper, np.ones((11, 11), np.uint8)) > 0
    mask = (edge | ink).astype(np.uint8)
    n, labels, stats, _c = cv2.connectedComponentsWithStats(mask, connectivity=8)
    keep = np.zeros(n, bool)
    keep[1:] = stats[1:, cv2.CC_STAT_AREA] >= 25   # drop paper fibres and noise
    return keep[labels]


def render(image, lines, ref_to_cur, slots, result, tolerance):
    """The photo at 1/SHOW size with the target lines, the arm's slot boxes and the push arrow: JPEG bytes."""
    size = (image.shape[1] // SHOW, image.shape[0] // SHOW)
    out = cv2.resize(np.ascontiguousarray(image), size, interpolation=cv2.INTER_AREA)
    scale = np.diag([1.0 / SHOW, 1.0 / SHOW, 1.0])
    homo = scale @ ref_to_cur @ np.linalg.inv(scale)
    moved = cv2.warpPerspective(lines.astype(np.uint8), homo, size, flags=cv2.INTER_NEAREST) > 0
    moved = cv2.dilate(moved.astype(np.uint8), np.ones((2, 2), np.uint8)) > 0
    # blended, not painted: a printed black line right under it shows as dark magenta = in place
    out[moved] = (0.35 * out[moved] + 0.65 * np.array(TARGET_RGB)).astype(np.uint8)
    for name, px in slots:
        pts = np.round(np.asarray(px) / SHOW).astype(np.int32)
        cv2.polylines(out, [pts], True, SLOT_RGB, 2, cv2.LINE_AA)
        c = pts.mean(axis=0).astype(int)
        cv2.putText(out, name, (int(c[0]) - 22, int(c[1]) + 10), cv2.FONT_HERSHEY_SIMPLEX, 0.9, SLOT_RGB, 2, cv2.LINE_AA)
    if result.get("found") and result["worst_mm"] > tolerance:
        a, b = (np.asarray(result["arrow_px"]) / SHOW).round().astype(int)
        if np.linalg.norm(b - a) >= 6:
            for colour, width in (((0, 0, 0), 12), (ARROW_RGB, 6)):
                cv2.arrowedLine(out, tuple(map(int, a)), tuple(map(int, b)), colour, width, cv2.LINE_AA, tipLength=0.25)
    ok, jpg = cv2.imencode(".jpg", cv2.cvtColor(out, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 82])
    return jpg.tobytes() if ok else b""


# ------------------------------------------------------------------ the arm (or saved photos)
class RealArm:
    """Moves through the TM driver directly (robot_node stopped), like auto_views.py."""
    replay = False

    def __init__(self, cfg):
        from project_a_arm_node.arm_check import Guide
        from project_a_arm_node.arm_vision import Session
        self.cfg = cfg
        self.sess = Session(cfg, Guide())
        self.drv = self.sess.drv

    def vision(self):
        return self.sess.vision()

    def ready(self):
        end = time.monotonic() + 8
        while (self.drv.link.feedback() is None or not self.drv.link.services_ready()) and time.monotonic() < end:
            time.sleep(0.2)
        good, why, _msg = self.drv.feedback_status()
        if not self.drv.link.services_ready():
            return False, "TM 驅動的服務還沒好"
        return good, why

    def _ctx(self):
        from project_a_arm_node.tm5_driver import _OperatorCtx
        return _OperatorCtx(deadline_sec=120.0)  # a fresh one per action: the session may last long

    def goto(self, pose, label):
        self.drv._transit(list(pose), self._ctx(), label)

    def photo(self, name, settle=0.0):
        ctx = self._ctx()
        ctx.sleep(settle)
        image = tp.ros_image_to_rgb(self.drv._grab_frame(ctx))
        return image, self.drv.current_pose_mmdeg()

    def stop(self):
        return self.drv.stop_motion()

    def close(self):
        self.sess.close()


class ReplayArm:
    """No arm: the newest saved photo of each view (to try the page, and for tests)."""
    replay = True

    def __init__(self, cfg, shots=None):
        from project_a_arm_node import tm5_look
        self.cfg = cfg
        self.vis = tm5_look.Perception(cfg)
        self.shots = shots or str(self.vis.path(cfg["perception"]["save_dir"]))
        self.pose = None

    def vision(self):
        return self.vis

    def ready(self):
        return True, ""

    def goto(self, pose, label):
        time.sleep(0.3)
        self.pose = list(pose)

    def photo(self, name, settle=0.0):
        files = glob.glob(os.path.join(self.shots, f"look_{name}_*.png")) + \
            glob.glob(os.path.join(self.shots, f"align_{name}_*.png"))
        if not files:
            raise RuntimeError(f"{self.shots} 裡沒有 {name} 的照片")
        return tp.load_rgb_image(max(files, key=os.path.getmtime)), self.pose

    def stop(self):
        return True

    def close(self):
        pass


# ------------------------------------------------------------------ one session
class Aligner:
    def __init__(self, cfg, arm, names, tolerance):
        self.cfg, self.arm, self.tolerance = cfg, arm, tolerance
        self.vis = arm.vision()
        self.names = names
        self.label = dict(SHEETS)
        self.lock = threading.Lock()     # one arm action at a time
        self.at = None                   # look name the camera is above, None = home / unknown
        self.busy = ""
        self.error = ""
        self.done = False
        self.shots = 0
        self.results = {n: None for n in names}
        self.jpeg = {}
        self.frames = {}
        self._lines = {}
        status = {}
        try:
            from project_a_arm_node.arm_vision import load_status
            status = load_status(cfg)
        except Exception:
            pass
        # the reference photos were taken at the look pose; status.json has the pose measured then
        self.ref_pose = {n: (status.get(f"reference_{n}") or {}).get("pose") or self.vis.look_pose(n) for n in names}

    # --- helpers
    def _slots(self, name):
        return [(loc, a["polygon"]) for loc, a in sorted(self.cfg["areas"].items()) if a["look"] == name]

    def _assets(self, name):
        homo, ref, cal_pose, _ignore = self.vis.assets(name)
        if ref is None:
            raise RuntimeError(f"{name} 沒有空桌參考照，不能對紙")
        if name not in self._lines:
            self._lines[name] = target_lines(ref)
        return homo, ref, cal_pose

    def _job(self, busy, fn):
        if not self.lock.acquire(blocking=False):
            return {"ok": False, "error": f"手臂正在{self.busy or '忙'}，等它好了再按"}
        self.busy, self.error = busy, ""
        try:
            return dict(fn(), ok=True)
        except Exception as err:
            self.error = f"{getattr(err, 'code', type(err).__name__)}: {err}"
            print(f"  ✘ {self.error}", flush=True)
            return {"ok": False, "error": self.error}
        finally:
            self.busy = ""
            self.lock.release()

    def _shoot(self, name, settle=0.0):
        homo, ref, cal_pose = self._assets(name)
        image, actual = self.arm.photo(name, settle)
        if image.shape != ref.shape:
            raise RuntimeError(f"照片 {image.shape[1]}x{image.shape[0]} 和參考照 {ref.shape[1]}x{ref.shape[0]} 大小不同")
        rz = self.vis.per.get("rz_sign", 1.0)
        m_cur = matrix_at(homo, cal_pose, actual or self.vis.look_pose(name), rz)
        m_ref = matrix_at(homo, cal_pose, self.ref_pose[name], rz)
        slots = self._slots(name)
        result = measure(image, ref, m_cur, m_ref, [p for _n, p in slots])
        result["state"] = self._state_of(result)
        ref_to_cur = np.linalg.inv(m_cur) @ m_ref
        drawn = [(loc, _to_px(m_cur, poly)) for loc, poly in slots]
        self.jpeg[name] = render(image, self._lines[name], ref_to_cur, drawn, result, self.tolerance)
        self.frames[name] = image
        self.shots += 1
        result.pop("m", None)
        result["at"] = time.strftime("%H:%M:%S")
        old = self.results.get(name)
        self.results[name] = result
        if not old or old.get("state") != result["state"]:
            text = f"偏 {result['worst_mm']} mm、轉 {result['turn_deg']}°" if result["found"] else "看不出紙的位置"
            print(f"  {self.label.get(name, name)}：{text}", flush=True)
        return {"view": name, "result": result}

    def _state_of(self, r):
        if not r.get("found"):
            return "lost"
        if r["worst_mm"] <= self.tolerance:
            return "good"
        return "close" if r["worst_mm"] <= 2 * self.tolerance else "off"

    # --- actions (each from its own HTTP thread)
    def go(self, name):
        if name not in self.names:
            return {"ok": False, "error": f"沒有 {name}"}

        def run():
            self.at = None
            self.arm.goto(self.vis.look_pose(name), f"{self.label.get(name, name)} 的拍照點")
            self.at = name
            return self._shoot(name, settle=max(0.5, self.vis.per.get("settle_sec") or 0.0))
        return self._job("移動", run)

    def shot(self):
        if self.at is None:
            return {"ok": False, "error": "手臂不在任何一張紙上方：先按「移過去」"}
        return self._job("拍照", lambda: self._shoot(self.at))

    def home(self, finish=False):
        def run():
            self.at = None
            self.arm.goto(self.cfg["home"], "待命點")
            if finish:
                self.done = True
            return {}
        return self._job("回待命點", run)

    def stop(self):
        sent = self.arm.stop()
        self.at = None
        self.error = "已送出停止。確認安全後，按「移過去」繼續，或按「全部完成」回待命點"
        return {"ok": bool(sent), "error": "" if sent else "停止指令沒有送成功！請按實體急停"}

    def state(self):
        return {"at": self.at, "busy": self.busy, "error": self.error, "done": self.done, "shots": self.shots,
                "replay": self.arm.replay, "tolerance": self.tolerance,
                "sheets": [{"view": n, "label": self.label.get(n, n), "result": self.results[n],
                            "slots": [loc for loc, _p in self._slots(n)]} for n in self.names]}

    def summary(self):
        return {n: ({k: r[k] for k in ("worst_mm", "turn_deg", "state", "at")} if r and r.get("found")
                    else {"state": "lost" if r else "not_checked"}) for n, r in self.results.items()}


# ------------------------------------------------------------------ the page
PAGE = r"""<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><title>紙張定位校正</title>
<style>
body{margin:0;font:16px/1.45 "Noto Sans CJK TC","Noto Sans TC",sans-serif;background:#15181d;color:#e8e8e8}
header{display:flex;gap:16px;align-items:center;padding:10px 16px;background:#1f242c}
h1{font-size:20px;margin:0}#where{flex:1;color:#9fb3c8}
button{font:inherit;padding:8px 14px;border-radius:6px;border:1px solid #556;background:#2b3340;color:#fff;cursor:pointer}
button:disabled{opacity:.45;cursor:default}button.go{background:#28507a}button.done{background:#2e6b3a}
#stop{background:#a12020;border-color:#e55;font-weight:bold}
main{display:flex;gap:16px;padding:12px 16px}
#list{width:270px;flex:none}.sheet{border:1px solid #3a4250;border-radius:8px;padding:9px 10px;margin-bottom:9px}
.sheet.cur{border-color:#ffd700;box-shadow:0 0 0 1px #ffd700}.sheet b{font-size:17px}
.st{display:block;margin:3px 0 6px;font-size:14px;color:#aab}
.good{color:#5fd27a}.close{color:#f2c94c}.off,.lost{color:#ff6b6b}
#view{flex:1;min-width:0}#say{font-size:24px;font-weight:bold;margin:0 0 6px}#sub{color:#aab;margin:0 0 8px;min-height:1.4em}
#img{width:100%;max-width:1296px;background:#000;border-radius:6px;display:block}
.bar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:10px 0}
.legend span{margin-right:16px}.k{display:inline-block;width:14px;height:14px;border-radius:3px;vertical-align:-2px;margin-right:5px}
#err{color:#ff8a8a;min-height:1.3em}.help{color:#9aa;font-size:14px;margin-top:14px}
.help li{margin-bottom:3px}
</style></head><body>
<header><h1>紙張定位校正</h1><span id="where">…</span><button id="stop" onclick="stopArm()">停止手臂</button></header>
<main><div id="list"></div><div id="view">
<p id="say">先在左邊選一張紙，按「移過去」</p><p id="sub"></p>
<img id="img" alt="">
<div class="bar"><label><input type="checkbox" id="live" checked> 連續拍照</label>
<button onclick="shot()">重拍一張</button><button class="go" id="next" onclick="next()">下一張 ▶（手臂會移動）</button>
<button class="done" onclick="finish()">全部完成，回待命點</button></div>
<div class="legend"><span><i class="k" style="background:#f0f"></i>紙應該在的位置（空桌參考照的線）</span>
<span><i class="k" style="background:#e61e1e"></i>手臂的格子</span><span><i class="k" style="background:#ffd700"></i>紙要推的方向</span></div>
<div id="err"></div>
<ol class="help"><li>人退開、手放在急停旁，再按「移過去」：手臂會移到那張紙上方（400 mm 高）停住。</li>
<li>手臂停住之後才伸手推紙：讓照片裡紙上的黑線和<span style="color:#f0f">紫紅色線</span>重疊。照<span style="color:#ffd700">黃色箭頭</span>的方向推，第一次推一點點，看箭頭有沒有變短。</li>
<li>變<span class="good">綠色</span>就對準了：用膠帶貼住紙的四個角，再看一次還是綠色，就按「下一張」。</li>
<li>紙上的東西可以先拿開，對得比較準；手留在畫面裡時會顯示「看不出紙的位置」。</li></ol>
</div></main>
<script>
const H={'X-Paper-Align':'1'};let S=null,looping=false,shown=-1;
const $=id=>document.getElementById(id);
async function post(p){try{const r=await fetch(p,{method:'POST',headers:H});return await r.json()}catch(e){return{ok:false,error:'連不到校正程式（終端機那邊結束了？）'}}}
function label(v){const s=S&&S.sheets.find(x=>x.view==v);return s?s.label:v}
function words(r,tol){if(!r)return['還沒看過',''];if(!r.found)return['看不出紙的位置','lost'];
 const t=Math.abs(r.turn_deg)>=0.5?`、${r.turn_deg>0?'逆':'順'}時針轉約 ${Math.abs(r.turn_deg).toFixed(1)}°`:'';
 if(r.state=='good')return[`✔ 對準了（最多偏 ${r.worst_mm} mm）`,'good'];
 return[`偏 ${r.worst_mm} mm：照黃色箭頭推約 ${r.shift_mm} mm${t}`,r.state]}
function draw(){if(!S)return;const tol=S.tolerance;
 $('where').textContent=(S.replay?'【試用：用存下來的照片，手臂不會動】 ':'')+(S.busy?`手臂${S.busy}中…`:S.at?`手臂在「${label(S.at)}」上方`:'手臂在待命點（或位置不明）');
 $('list').innerHTML=S.sheets.map(s=>{const[w,c]=words(s.result,tol);
  return `<div class="sheet ${s.view==S.at?'cur':''}"><b>${s.label}</b><span class="st ${c}">${w}</span>`+
  `<span class="st">格子：${s.slots.join('、')||'無'}</span><button class="go" ${S.busy?'disabled':''} onclick="go('${s.view}')">移過去</button></div>`}).join('');
 const cur=S.sheets.find(s=>s.view==S.at);
 if(cur){const[w,c]=words(cur.result,tol);$('say').textContent=`${cur.label}：${w}`;$('say').className=c;
  $('sub').textContent=cur.result?`最後一張 ${cur.result.at}`+(cur.result.found?'':'：手拿開、紙放大概位置再等一下；一直不行就把紙放到紫紅線附近'):'';}
 else if(S.sheets.every(s=>s.result&&s.result.state=='good')){$('say').textContent='5 張都對準了，按「全部完成，回待命點」';$('say').className='good';$('sub').textContent=''}
 $('err').textContent=S.error||'';
 const ok=S.sheets.filter(s=>s.result&&s.result.state=='good').length;document.title=`紙張定位 ${ok}/${S.sheets.length}`;
 if(S.at&&S.shots!=shown){shown=S.shots;$('img').src=`/img/${S.at}.jpg?n=${S.shots}`}
 if(S.done){$('say').textContent='完成，手臂已回待命點。可以關掉這頁，回終端機看下一步';$('say').className='good';$('img').removeAttribute('src')}}
async function refresh(){try{S=await (await fetch('/api/state')).json();draw()}catch(e){$('where').textContent='校正程式已結束'}}
async function loop(){if(looping)return;looping=true;
 while($('live').checked&&S&&S.at&&!S.done){const r=await post('/api/shot');if(!r.ok&&r.error)$('err').textContent=r.error;await refresh();await new Promise(f=>setTimeout(f,300))}
 looping=false}
async function go(v){if(!confirm(`手臂要移到「${label(v)}」上方（400 mm 高）。\n手和東西都離開手臂附近了嗎？`))return;
 $('say').textContent=`手臂移動到「${label(v)}」…`;$('say').className='';const r=await post('/api/go?view='+v);
 if(!r.ok)$('err').textContent=r.error;await refresh();loop()}
function next(){if(!S)return;const i=S.sheets.findIndex(s=>s.view==S.at);const n=S.sheets[(i+1)%S.sheets.length];go(n.view)}
async function shot(){const r=await post('/api/shot');if(!r.ok)$('err').textContent=r.error;await refresh()}
async function finish(){const bad=S.sheets.filter(s=>!(s.result&&s.result.state=='good')).map(s=>s.label);
 if(!confirm((bad.length?`還沒對準：${bad.join('、')}。\n`:'')+'手臂要回待命點並結束校正。手和東西都離開手臂附近了嗎？'))return;
 $('say').textContent='手臂回待命點…';const r=await post('/api/finish');if(!r.ok)$('err').textContent=r.error;await refresh()}
async function stopArm(){const r=await post('/api/stop');$('err').textContent=r.error||'已送出停止';await refresh()}
$('live').onchange=()=>loop();refresh();setInterval(refresh,1000);
</script></body></html>"""


def make_handler(aligner, finished):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, body, kind="application/json; charset=utf-8"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            elif isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _local(self):  # this PC's own browser only (no other site, no DNS-rebinding)
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            return host in ("127.0.0.1", "localhost")

        def do_GET(self):
            if not self._local():
                return self._send(403, {"error": "only from this computer"})
            url = urlparse(self.path)
            if url.path in ("/", "/index.html"):
                return self._send(200, PAGE, "text/html; charset=utf-8")
            if url.path == "/api/state":
                return self._send(200, aligner.state())
            if url.path.startswith("/img/") and url.path.endswith(".jpg"):
                jpg = aligner.jpeg.get(url.path[5:-4])
                return self._send(200, jpg, "image/jpeg") if jpg else self._send(404, {"error": "no picture yet"})
            return self._send(404, {"error": "not found"})

        def do_POST(self):
            # A plain cross-site form cannot set this header, so another web page cannot move the arm.
            if not self._local() or self.headers.get("X-Paper-Align") != "1":
                return self._send(403, {"ok": False, "error": "forbidden"})
            url = urlparse(self.path)
            query = parse_qs(url.query)
            if url.path == "/api/stop":
                return self._send(200, aligner.stop())
            if aligner.done:
                return self._send(200, {"ok": False, "error": "校正已經結束"})
            if url.path == "/api/go":
                return self._send(200, aligner.go((query.get("view") or [""])[0]))
            if url.path == "/api/shot":
                return self._send(200, aligner.shot())
            if url.path == "/api/finish":
                out = aligner.home(finish=True)
                if out.get("ok"):
                    finished.set()
                return self._send(200, out)
            return self._send(404, {"ok": False, "error": "not found"})
    return Handler


def open_browser(url):
    for cmd in (["firefox", "--new-window", url], ["xdg-open", url]):
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return True
        except OSError:
            continue
    return False


def save_results(cfg, aligner):
    try:
        from project_a_arm_node import tm5_image
        from project_a_arm_node.arm_vision import save_status
        save_status(cfg, paper_align={"sheets": aligner.summary()})
        folder = aligner.vis.path(cfg["perception"]["save_dir"])
        stamp = time.strftime("%Y%m%d_%H%M%S")
        for name, image in aligner.frames.items():  # the last picture of each sheet, for later checks
            (folder / f"align_{name}_{stamp}.png").write_bytes(tm5_image.rgb_array_to_png(image))
    except Exception as err:
        print(f"  ! 結果沒有存好：{err}", flush=True)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=os.environ.get("TM5_CONFIG", os.path.expanduser("~/project_a_arm/tm5_site.json")))
    p.add_argument("--replay", action="store_true", help="不動手臂，用最近存的照片")
    p.add_argument("--shots", help="--replay 用的照片資料夾（預設 vision/shots）")
    p.add_argument("--port", type=int, default=int(os.environ.get("PAPER_ALIGN_PORT", 8771)))
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--tolerance", type=float, default=3.0, help="幾 mm 以內算對準（預設 3）")
    p.add_argument("--views", help="只對這些視角，例如 view_A,view_B")
    args = p.parse_args(argv)

    cfg = load_config(args.config)
    looks = cfg["perception"]["looks"]
    names = [n for n, _label in SHEETS if n in looks]
    names += sorted(n for n in looks if n.startswith("view_") and n not in names)
    if args.views:
        wanted = [v.strip() for v in args.views.split(",") if v.strip()]
        names = [n for n in names if n in wanted]
    if not names:
        print("  ✘ 設定檔裡沒有要對的視角", flush=True)
        return 2

    if args.replay:
        arm = ReplayArm(cfg, args.shots)
    else:
        from project_a_arm_node.arm_check import Guide, robot_node_running
        if robot_node_running():
            print("  ✘ 手臂節點（robot_node）正在跑：對紙時要先關掉它（start_demo.sh --align 會幫你關）", flush=True)
            return 2
        label = dict(SHEETS)
        if not Guide().confirm("紙張定位校正", [
                f"要對的紙：{'、'.join(label.get(n, n) for n in names)}",
                "等一下會打開一個網頁。手臂只有在網頁上按「移過去」並確認之後才會動，",
                "每次都只移到那張紙上方 400 mm 的拍照點；按「全部完成」回待命點。",
                "手臂附近淨空，有一個人的手放在急停旁。"]):
            print("  跳過紙張定位", flush=True)
            return 3
        arm = RealArm(cfg)
        good, why = arm.ready()
        if not good:
            print(f"  ✘ 手臂還沒準備好：{why}（驅動視窗開著、教導器專案按 Play 停在 Listen）", flush=True)
            arm.close()
            return 1

    aligner = Aligner(cfg, arm, names, args.tolerance)
    finished = threading.Event()
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(aligner, finished))
    except OSError as err:
        print(f"  ✘ 網頁開不起來（port {args.port}）：{err}", flush=True)
        arm.close()
        return 1
    server.daemon_threads = True
    url = f"http://localhost:{args.port}/"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"\n  紙張定位網頁：{url}" + ("（試用模式，手臂不會動）" if arm.replay else ""), flush=True)
    if not args.no_browser and not open_browser(url):
        print("  請自己用瀏覽器打開上面的網址", flush=True)
    print("  做完在網頁按「全部完成，回待命點」。網頁關掉了就再打開上面的網址。", flush=True)
    print("  要中止：在這裡按 Ctrl+C（會送出停止指令）", flush=True)
    code = 0
    try:
        while not finished.wait(0.5):
            pass
        time.sleep(1.0)  # let the page read "done"
    except KeyboardInterrupt:
        sent = arm.stop()
        print("\n  Ctrl+C：" + ("已送出停止，手臂停在原地" if sent else "停止指令沒有送成功！請立刻按實體急停"), flush=True)
        code = 130
    finally:
        server.shutdown()
        server.server_close()
        if not arm.replay:
            save_results(cfg, aligner)
        arm.close()
    summary = aligner.summary()
    word = {"good": "✔ 對準", "close": "差一點", "off": "沒對準", "lost": "看不出紙", "not_checked": "沒有看"}
    print("\n  結果：", flush=True)
    for name, r in summary.items():
        extra = f"（最多偏 {r['worst_mm']} mm）" if "worst_mm" in r else ""
        print(f"    {dict(SHEETS).get(name, name)}：{word.get(r['state'], r['state'])}{extra}", flush=True)
    if code == 0 and any(r["state"] != "good" for r in summary.values()):
        print("  有紙還沒對準：那幾區的格子可能找不到東西。", flush=True)
        code = 4
    return code


if __name__ == "__main__":
    sys.exit(main())
