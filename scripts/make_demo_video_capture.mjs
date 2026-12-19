// Capture one scenario replay from the audience screen (/stage) with the 3D arm twin as a
// picture-in-picture, timestamped against the replay's step lines.  Used by make_demo_video.mjs.
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { getJSON, sleep, wsl } from './make_demo_video_lib.mjs';

// The twin's 3D viewport inside its 1280x720 page, and where the PiP sits on the 1920x1080 stage:
// over the B3/B4 slots, which no scenario in this video uses.
const TWIN = { w: 1280, h: 720, crop: { x: 200, y: 268, w: 430, h: 320 } };
const PIP = { x: 1424, y: 614, w: 422, h: 344, label: 30 };

export function compositeHtml(stageUrl, twinUrl) {
  const s = PIP.w / TWIN.crop.w;
  return `<!doctype html><html><head><meta charset="utf-8"><style>
html,body{margin:0;width:1920px;height:1080px;overflow:hidden;background:#07101c;
 font-family:"Microsoft JhengHei","Noto Sans TC",sans-serif}
#stage{position:absolute;left:0;top:0;width:1920px;height:1080px;border:0}
#pip{position:absolute;left:${PIP.x}px;top:${PIP.y}px;width:${PIP.w}px;height:${PIP.h}px;border-radius:14px;
 overflow:hidden;background:#0b1622;border:2px solid #2b5672;box-shadow:0 0 24px #0008}
#pip .lbl{height:${PIP.label}px;line-height:${PIP.label}px;font-size:18px;color:#9fd8f0;padding-left:12px;
 background:#102436;letter-spacing:1px}
#pip .view{position:absolute;left:0;top:${PIP.label}px;width:${PIP.w}px;height:${PIP.h - PIP.label}px;overflow:hidden}
#twin{width:${TWIN.w}px;height:${TWIN.h}px;border:0;transform-origin:0 0;
 transform:scale(${s.toFixed(4)}) translate(${-TWIN.crop.x}px,${-TWIN.crop.y}px)}
#sim{position:absolute;left:22px;top:16px;padding:6px 16px;border-radius:8px;background:#e0464acc;color:#fff;
 font-size:26px;font-weight:700;letter-spacing:4px}
/* Bottom corners: /stage uses the top centre for its own pending-request banner. */
#act{position:absolute;left:40px;width:490px;top:1016px;font-size:25px;font-weight:700;color:#d9f2ff;
 text-shadow:0 2px 8px #000;line-height:1.3}
#banner{position:absolute;left:1398px;width:478px;top:1000px;display:none}
#banner span{display:block;padding:5px 12px;border-radius:10px;background:#3a2a08f0;border:2px solid #f5b83d;
 color:#ffe3a3;font-size:20px;font-weight:700;line-height:1.35;text-align:center;white-space:pre-line}
</style></head><body>
<iframe id="stage" src="${stageUrl}"></iframe>
<div id="pip"><div class="lbl">3D 模擬手臂（代替 TM5）</div><div class="view"><iframe id="twin" src="${twinUrl}"></iframe></div></div>
<div id="sim">模擬</div><div id="act"></div><div id="banner"><span></span></div>
<script>
window.setOverlay=function(o){
 if('act' in o)document.getElementById('act').textContent=o.act||'';
 if('banner' in o){const b=document.getElementById('banner');b.style.display=o.banner?'block':'none';
  b.querySelector('span').textContent=o.banner||''}};
</script></body></html>`;
}

// stepOverlay(n, step) -> {act, banner} for the composite page at each step_begin.
export async function capture({ chrome, workDir, name, scenario, stageUrl, twinUrl, chatPort, armPort, stepOverlay, log }) {
  const dir = path.join(workDir, name);
  const framesDir = path.join(dir, 'frames');
  fs.rmSync(dir, { recursive: true, force: true });
  fs.mkdirSync(framesDir, { recursive: true });
  const composite = path.join(dir, 'composite.html');
  fs.writeFileSync(composite, compositeHtml(stageUrl, twinUrl));

  const page = await chrome.newPage();
  await page.goto(pathToFileURL(composite).href, 5000);
  await page.eval(`setOverlay(${JSON.stringify(stepOverlay(0, null))})`);

  const t0 = performance.now();
  const now = () => (performance.now() - t0) / 1000;
  const frames = [], lines = [], events = [], arm = [], turns = [];
  let n = 0;
  chrome.on(msg => {
    if (msg.method !== 'Page.screencastFrame' || msg.sessionId !== page.sessionId) return;
    const file = `f_${String(++n).padStart(6, '0')}.jpg`;
    fs.writeFileSync(path.join(framesDir, file), Buffer.from(msg.params.data, 'base64'));
    frames.push({ t: now(), file });
    page.send('Page.screencastFrameAck', { sessionId: msg.params.sessionId }).catch(() => {});
  });
  await page.send('Page.startScreencast', { format: 'jpeg', quality: 88, maxWidth: 1920, maxHeight: 1080, everyNthFrame: 1 });

  // Poll what the stage polls (plus the arm twin) so pacing can follow arm motion and announcements.
  let polling = true, sid = '', lastSeq = 0, lastArm = '';
  const seenTurns = new Set();
  const poller = (async () => {
    while (polling) {
      const a = await getJSON(chatPort, '/api/active-session');
      if (a && a.session_id !== sid) { sid = a.session_id || ''; lastSeq = 0; }
      if (sid) {
        const s = await getJSON(chatPort, '/api/state?session_id=' + encodeURIComponent(sid));
        for (const e of s?.events || []) {
          if (e.seq > lastSeq) { lastSeq = e.seq; events.push({ t: now(), seq: e.seq, kind: e.kind, text: e.text || '' }); }
        }
        for (const tr of s?.turns || []) {
          if (tr.final && !seenTurns.has(tr.turn_id)) { seenTurns.add(tr.turn_id); turns.push({ t: now(), turn_id: tr.turn_id, final: tr.final }); }
        }
      }
      const as = await getJSON(armPort, '/api/state', { 'X-Arm-Sim': '1' });
      const key = as ? `${as.state}|${as.active_request_id ? 1 : 0}|${as.held_object || ''}` : '';
      if (as && key !== lastArm) { lastArm = key; arm.push({ t: now(), state: as.state, busy: as.state !== 'IDLE' || !!as.active_request_id, held: as.held_object || '' }); }
      await sleep(250);
    }
  })();

  await sleep(2500);
  log(`[${name}] replay ${scenario} …`);
  const { code, err } = await wsl(['replay', 'run_iso', scenario], line => {
    let obj;
    try { obj = JSON.parse(line); } catch { obj = { ev: 'text', text: line }; }
    lines.push({ t: now(), ...obj });
    if (obj.ev === 'step_begin') {
      page.eval(`setOverlay(${JSON.stringify(stepOverlay(obj.n, obj.step))})`).catch(() => {});
      log(`  step ${obj.n}: ${obj.step.say ? `[${obj.step.speaker}] ${obj.step.say}` : Object.keys(obj.step)[0]}`);
    } else if (obj.ev === 'step_end') log(`    -> ${(obj.turn?.final || obj.announcements?.join(' / ') || '').slice(0, 90)}`);
    else if (obj.ev === 'result') log(`  ${obj.result} ${obj.seconds}s ${obj.detail || ''}`);
  });
  await sleep(2500);
  polling = false;
  await poller;
  await page.send('Page.stopScreencast');
  const result = lines.find(l => l.ev === 'result') || { result: 'FAIL', detail: `replay exited ${code}: ${err.slice(-300)}` };
  const timeline = { name, scenario, recorded_at: new Date().toISOString(), result, frames, lines, events, arm, turns, stderr: err.slice(-2000) };
  fs.writeFileSync(path.join(dir, 'timeline.json'), JSON.stringify(timeline, null, 1));
  await page.send('Page.close').catch(() => {});
  return timeline;
}
