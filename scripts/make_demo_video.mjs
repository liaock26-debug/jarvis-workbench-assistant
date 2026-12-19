#!/usr/bin/env node
// Demo-simulation video: replays the demo script on the ISOLATED stack, records the audience
// screen (/stage) with the 3D arm twin as picture-in-picture, adds title/act/end cards, Jarvis's
// voice (the live system's own Windows TTS path) and writes docs/video/jarvis_demo_simulation.mp4.
//
// Prerequisites (nothing to install on this laptop): Windows Node 22+ (built-in WebSocket),
// Chrome or Edge (headless), ffmpeg/ffprobe on PATH (needs libx264), WSL Ubuntu-22.04 with the
// workspace built, and the isolated stack (chat 8777, arm twin 8778, ROS domain 89, mock notifier).
//
//   node scripts/make_demo_video.mjs                 # vision take + script take + build (one command)
//   node scripts/make_demo_video.mjs --capture script   # only re-record the main script
//   node scripts/make_demo_video.mjs --capture none     # rebuild from the last takes (no replay)
//   options: --work <dir> (default %TEMP%\jarvis_demo_video)  --out <mp4>  --no-audio  --arm-speed 3
//
// The vision take restarts ONLY the isolated stack in fake-vision mode (prepared desk photo and
// pre-recorded detections; no Gemini vision call) and afterwards restarts it plain.  The script
// take makes real Gemini chat calls (about 15) – run it once, not in a loop.  A take whose replay
// does not PASS is never used.  The live stack (8765/8767/8768) is never touched.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { Chrome, ROOT, getJSON, run, sleep, wsl, wslPath } from './make_demo_video_lib.mjs';
import { capture } from './make_demo_video_capture.mjs';
import { ACTS, BONUS, SPEAKERS, actCard, bonusOverlay, endCard, scriptOverlay, titleCard } from './make_demo_video_content.mjs';

const argv = process.argv.slice(2);
const opt = (name, dflt) => { const i = argv.indexOf(name); return i >= 0 ? argv[i + 1] : dflt; };
const CAPTURE = opt('--capture', 'both');
const WORK = path.resolve(opt('--work', path.join(os.tmpdir(), 'jarvis_demo_video')));
const OUT = path.resolve(opt('--out', path.join(ROOT, 'docs', 'video', 'jarvis_demo_simulation.mp4')));
const AUDIO = !argv.includes('--no-audio');
const ARM_SPEED = Number(opt('--arm-speed', '3'));
const CHAT_PORT = 8777, ARM_PORT = 8778, FPS = 30;
// Bonus step 4 (a second look that registers nothing new) is replayed and checked but not shown.
const VISION_OMIT = [4];
const SCRIPT_SCENARIO = 'scenarios/demo/full_script.json', VISION_SCENARIO = 'scenarios/demo/vision_register.json';
const log = (...a) => console.log(...a);

async function waitStack() {
  for (let i = 0; i < 120; i++) {
    if (await getJSON(CHAT_PORT, '/api/active-session') && await getJSON(ARM_PORT, '/api/state', { 'X-Arm-Sim': '1' })) return;
    await sleep(1000);
  }
  throw new Error('isolated stack (8777/8778) not reachable');
}

async function record() {
  fs.mkdirSync(WORK, { recursive: true });
  const want = CAPTURE === 'both' ? ['vision', 'script'] : CAPTURE === 'none' ? [] : [CAPTURE];
  if (!want.length) return;
  const chrome = await Chrome.launch(path.join(WORK, 'chrome-profile'));
  const common = { chrome, workDir: WORK, stageUrl: `http://localhost:${CHAT_PORT}/stage`,
    twinUrl: `http://localhost:${ARM_PORT}/`, chatPort: CHAT_PORT, armPort: ARM_PORT, log };
  try {
    if (want.includes('vision')) {
      log('restarting the isolated stack in fake-vision mode …');
      await wsl(['vision-stack'], l => log('  ' + l));
      await waitStack(); await sleep(4000);
      const tl = await capture({ ...common, name: 'vision', scenario: VISION_SCENARIO, stepOverlay: bonusOverlay });
      if (tl.result.result !== 'PASS') log(`!! vision take FAILED: ${tl.result.detail}`);
    }
    if (want.includes('script')) {
      await waitStack();
      const tl = await capture({ ...common, name: 'script', scenario: SCRIPT_SCENARIO, stepOverlay: scriptOverlay });
      if (tl.result.result !== 'PASS') log(`!! script take FAILED: ${tl.result.detail}`);
    }
  } finally {
    await chrome.close();
    if (want.includes('vision')) {
      log('restarting the isolated stack in its plain configuration …');
      await wsl(['plain-stack'], l => log('  ' + l));
    }
  }
}

// ------------------------------------------------------------------------------------- editing
const readTime = text => Math.max(2.5, 1.6 + [...(text || '')].length / 7);
const stripPrefix = t => String(t || '').replace(/^模擬執行結果[^：]*：/, '');
const wavSeconds = file => {
  const b = fs.readFileSync(file);
  const byteRate = b.readUInt32LE(28);
  let i = 12;
  while (i < b.length - 8) { const id = b.toString('ascii', i, i + 4), size = b.readUInt32LE(i + 4); if (id === 'data') return size / byteRate; i += 8 + size; }
  return 0;
};

async function synthesize(texts) {
  const dir = path.join(WORK, 'tts');
  fs.mkdirSync(dir, { recursive: true });
  const indexFile = path.join(dir, 'index.json');
  const index = fs.existsSync(indexFile) ? JSON.parse(fs.readFileSync(indexFile, 'utf8')) : {};
  const jobs = [];
  for (const t of new Set(texts)) {
    if (index[t] && fs.existsSync(path.join(dir, index[t]))) continue;
    const file = `tts_${String(Object.keys(index).length + jobs.length + 1).padStart(3, '0')}.wav`;
    jobs.push({ text: t, file, out: wslPath(path.join(dir, file)) });
  }
  if (jobs.length) {
    log(`synthesising ${jobs.length} Jarvis lines (Windows voice, live TTS settings) …`);
    fs.writeFileSync(path.join(dir, 'jobs.json'), JSON.stringify(jobs));
    await wsl(['tts', wslPath(path.join(dir, 'jobs.json'))], line => {
      const r = JSON.parse(line); const job = jobs.find(j => j.out === r.out);
      if (r.ok && job) index[job.text] = job.file; else log('  TTS failed: ' + line);
    });
    fs.writeFileSync(indexFile, JSON.stringify(index, null, 1));
  }
  const out = {};
  for (const t of texts) if (index[t]) out[t] = { file: path.join(dir, index[t]), dur: wavSeconds(path.join(dir, index[t])) };
  return out;
}

function loadTake(name) {
  const file = path.join(WORK, name, 'timeline.json');
  if (!fs.existsSync(file)) throw new Error(`no ${name} take in ${WORK} (record it first)`);
  const tl = JSON.parse(fs.readFileSync(file, 'utf8'));
  if (tl.result.result !== 'PASS') throw new Error(`${name} take did not PASS (${tl.result.detail}); not used`);
  return tl;
}

function speechItems(tl) {
  const items = [];
  const finals = new Set();
  for (const l of tl.lines) if (l.ev === 'step_end' && l.turn?.final) {
    const text = stripPrefix(l.turn.final); finals.add(text);
    items.push({ src: l.t + 0.7, text, n: l.n });
  }
  for (const e of tl.events) if (e.kind === 'announcement' && e.text && !finals.has(e.text)) items.push({ src: e.t + 0.6, text: e.text });
  return items.sort((a, b) => a.src - b.src);
}

// Turn a take into output frames: real time while people talk, arm motion at ARM_SPEED, pauses
// trimmed to what is needed to read the reply and hear Jarvis say it.  cuts = step numbers before
// which a card is inserted.
function editTake(tl, speech, voice, cuts, omit = []) {
  const begin = {}, end = {}, steps = {};
  for (const l of tl.lines) {
    if (l.ev === 'step_begin') { begin[l.n] = l.t; steps[l.n] = l.step; }
    if (l.ev === 'step_end') end[l.n] = l;
  }
  const nSteps = Object.keys(begin).length;
  const clipStart = tl.lines.find(l => l.ev === 'reset_done').t;
  const lastPause = tl.lines.filter(l => l.ev === 'pause' && l.n === nSteps).map(l => l.seconds)[0] || 3;
  const clipEnd = Math.min(end[nSteps].t + lastPause, tl.lines.find(l => l.ev === 'result').t);
  const dur = s => (voice[s.text]?.dur || 0);
  const skip = [], fast = [], freeze = [], protect = [];

  for (let n = 1; n <= nSteps; n++) {
    const st = steps[n];
    if (st.say) protect.push([begin[n], begin[n] + 0.7 + readTime(st.say)]);
    const e = end[n];
    const next = n < nSteps ? begin[n + 1] : clipEnd;
    const own = speech.filter(s => s.n === n);
    const reply = stripPrefix(e.turn?.final || (e.announcements || []).slice(-1)[0] || '');
    let need = reply ? readTime(reply) : 1.0;
    for (const s of own) need = Math.max(need, s.src - e.t + dur(s) + 0.5);
    const lastAnn = speech.filter(s => s.n === undefined && s.src >= begin[n] && s.src <= next).pop();
    if (lastAnn) need = Math.max(need, lastAnn.src - e.t + Math.max(dur(lastAnn), readTime(lastAnn.text)) + 0.6);
    const avail = next - e.t;
    if (avail > need + 0.3) skip.push([e.t + need, next - 0.15]);
    else if (need > avail) freeze.push({ src: next - 0.2, dur: need - avail });
  }
  // Steps left out of the video entirely (still part of the PASSed replay).
  for (const n of omit) skip.push([begin[n], n < nSteps ? begin[n + 1] : clipEnd]);
  for (const s of speech) if (s.n === undefined) protect.push([s.src - 0.6, s.src + Math.max(dur(s), readTime(s.text)) + 0.4]);
  // Arm-busy intervals from the twin's state, minus everything that must stay at real speed.
  let busyFrom = null;
  for (const a of tl.arm) {
    if (a.busy && busyFrom === null) busyFrom = a.t;
    if (!a.busy && busyFrom !== null) { fast.push([busyFrom, a.t]); busyFrom = null; }
  }
  if (busyFrom !== null) fast.push([busyFrom, clipEnd]);
  const inAny = (t, list) => list.some(([a, b]) => t >= a && t < b);

  const points = new Set([clipStart, clipEnd]);
  for (const [a, b] of [...skip, ...fast, ...protect]) { points.add(a); points.add(b); }
  for (const n of cuts) points.add(begin[n]);
  for (const f of freeze) points.add(f.src);
  const pts = [...points].filter(t => t >= clipStart && t <= clipEnd).sort((a, b) => a - b);
  const segs = [];
  for (let i = 0; i < pts.length - 1; i++) {
    const [a, b] = [pts[i], pts[i + 1]], mid = (a + b) / 2;
    const speed = inAny(mid, skip) ? Infinity : (inAny(mid, fast) && !inAny(mid, protect)) ? ARM_SPEED : 1;
    segs.push({ a, b, speed });
  }
  // Short fast bursts are distracting: play anything under 1.5 s of arm motion at real speed.
  for (const s of segs) if (s.speed === ARM_SPEED && (s.b - s.a) / ARM_SPEED < 1.5) s.speed = 1;
  return { segs, freeze, cutTimes: cuts.map(n => begin[n]), clipStart, clipEnd, begin, end, nSteps };
}

class Timeline {
  constructor() { this.entries = []; this.out = 0; this.fastRanges = []; this.audio = []; this.marks = []; }
  add(file, seconds) {
    const last = this.entries[this.entries.length - 1];
    if (last && last.file === file) last.dur += seconds; else this.entries.push({ file, dur: seconds });
    this.out += seconds;
  }
  card(file, seconds, label) { this.marks.push({ t: this.out, label }); this.add(file, seconds); }
  clip(tl, edit, speech, voice, fromT, toT, label) {
    this.marks.push({ t: this.out, label });
    const frames = tl.frames, dir = tl.name + '/frames/';
    let fi = 0;
    const frameAt = t => { while (fi < frames.length - 1 && frames[fi + 1].t <= t) fi++; return dir + frames[fi].file; };
    const map = [];
    for (const s of edit.segs) {
      if (s.b <= fromT || s.a >= toT) continue;
      const a = Math.max(s.a, fromT), b = Math.min(s.b, toT);
      map.push({ a, b, outA: this.out, speed: s.speed });
      if (s.speed !== Infinity) {
        const n = Math.round((b - a) / s.speed * FPS);
        const o0 = this.out;
        for (let k = 0; k < n; k++) this.add(frameAt(a + k * s.speed / FPS), 1 / FPS);
        if (s.speed > 1 && n) this.fastRanges.push([o0, this.out]);
      }
      for (const f of edit.freeze) if (f.src >= a && f.src < b && !f.done) {
        f.done = true; this.add(frameAt(f.src), Math.round(f.dur * FPS) / FPS);
        map.push({ a: b, b, outA: this.out, speed: Infinity });
      }
    }
    const toOut = t => { const m = [...map].reverse().find(m => t >= m.a) || map[0]; return m.speed === Infinity ? m.outA : m.outA + (t - m.a) / m.speed; };
    for (const s of speech) if (s.src >= fromT && s.src < toT && voice[s.text]) this.audio.push({ t: toOut(s.src), ...voice[s.text], text: s.text });
  }
}

function actLines(steps, from, to) {
  const out = [];
  for (let n = from; n <= to; n++) {
    const st = steps[n - 1];
    if (st.say) out.push({ who: SPEAKERS[st.speaker] + '：', text: 'Jarvis，' + st.say });
    else if (st.coordinator_reply) out.push({ who: '員工B（手機）：', text: st.coordinator_reply === 'approve' ? '在 Discord 按 ✅ 同意' : '在 Discord 按 ❌ 拒絕' });
  }
  return out;
}

async function renderCards(cards) {
  const dir = path.join(WORK, 'cards');
  fs.mkdirSync(dir, { recursive: true });
  const chrome = await Chrome.launch(path.join(WORK, 'chrome-profile-cards'), 9338);
  try {
    const page = await chrome.newPage();
    for (const [name, html] of Object.entries(cards)) {
      fs.writeFileSync(path.join(dir, name + '.html'), html);
      await page.goto(pathToFileURL(path.join(dir, name + '.html')).href, 900);
      await page.shot(path.join(dir, name + '.jpg'));
    }
  } finally { await chrome.close(); }
}

async function build() {
  const script = loadTake('script'), vision = loadTake('vision');
  const scriptSteps = JSON.parse(fs.readFileSync(path.join(ROOT, SCRIPT_SCENARIO), 'utf8')).steps;
  const visionSteps = JSON.parse(fs.readFileSync(path.join(ROOT, VISION_SCENARIO), 'utf8')).steps;
  const sSpeech = speechItems(script), vSpeech = speechItems(vision);
  const voice = AUDIO ? await synthesize([...sSpeech, ...vSpeech].map(s => s.text)) : {};

  const sEdit = editTake(script, sSpeech, voice, ACTS.slice(1).map(a => a.first));
  const vEdit = editTake(vision, vSpeech, voice, [], VISION_OMIT);
  const sysTime = e => Object.keys(e.begin).reduce((s, n) => s + (e.end[n].t - e.begin[n]), 0);
  const stats = [
    `實際重播時間：主腳本 ${script.result.seconds.toFixed(0)} 秒（系統處理 ${sysTime(sEdit).toFixed(0)} 秒，其餘是句與句之間保留的閱讀／說話時間）；視覺段 ${vision.result.seconds.toFixed(0)} 秒。`,
    `影片中手臂移動的片段以 ×${ARM_SPEED} 快轉（右上角有標示），句與句之間的空檔依閱讀與 Jarvis 說話的長度剪短。`,
    `錄製：${script.recorded_at.slice(0, 10)}，測試環境（隔離的第二套服務），兩段重播皆 PASS。`];

  const cards = { title: titleCard(), bonus: actCard(BONUS, actLines(visionSteps, 2, visionSteps.length).filter((_, i) => !VISION_OMIT.includes(i + 2))), end: endCard(stats) };
  ACTS.forEach((a, i) => { cards['act' + (i + 1)] = actCard(a, actLines(scriptSteps, a.first, (ACTS[i + 1]?.first || scriptSteps.length + 1) - 1)); });
  log('rendering cards …');
  await renderCards(cards);

  const T = new Timeline();
  T.card('cards/title.jpg', 3, 'title');
  const bounds = [sEdit.clipStart, ...sEdit.cutTimes, sEdit.clipEnd];
  ACTS.forEach((a, i) => {
    T.card(`cards/act${i + 1}.jpg`, 4, `act${i + 1} card`);
    T.clip(script, sEdit, sSpeech, voice, bounds[i], bounds[i + 1], `act${i + 1}`);
  });
  T.card('cards/bonus.jpg', 4.5, 'bonus card');
  T.clip(vision, vEdit, vSpeech, voice, vEdit.clipStart, vEdit.clipEnd, 'bonus');
  T.card('cards/end.jpg', 9, 'end card');

  // Audio overlaps (rare): push the later line back.
  T.audio.sort((a, b) => a.t - b.t);
  for (let i = 1; i < T.audio.length; i++) T.audio[i].t = Math.max(T.audio[i].t, T.audio[i - 1].t + T.audio[i - 1].dur + 0.15);

  // concat list (paths relative to WORK), ×N label, audio mix.
  const last = T.entries[T.entries.length - 1];
  const list = ['ffconcat version 1.0', ...T.entries.flatMap(e => [`file '${e.file}'`, `duration ${e.dur.toFixed(4)}`]), `file '${last.file}'`];
  fs.writeFileSync(path.join(WORK, 'list.ffconcat'), list.join('\n'));
  fs.copyFileSync('C:\\Windows\\Fonts\\msjhbd.ttc', path.join(WORK, 'font.ttc'));
  fs.writeFileSync(path.join(WORK, 'fast.txt'), `快轉 ×${ARM_SPEED}`);
  const merged = [];
  for (const r of T.fastRanges) { const p = merged[merged.length - 1]; if (p && r[0] - p[1] < 0.4) p[1] = r[1]; else merged.push([...r]); }
  let vf = `[0:v]fps=${FPS},scale=1920:1080:out_range=tv,format=yuv420p`;
  if (merged.length) vf += `,drawtext=fontfile=font.ttc:textfile=fast.txt:fontsize=34:fontcolor=0x1b1405:box=1:boxcolor=0xFBBF24@0.93:boxborderw=12:x=w-tw-44:y=20:enable='${merged.map(([a, b]) => `between(t,${a.toFixed(2)},${b.toFixed(2)})`).join('+')}'`;
  vf += '[v]';
  const filters = [vf];
  const inputs = ['-f', 'concat', '-safe', '0', '-i', 'list.ffconcat'];
  if (T.audio.length) {
    T.audio.forEach((a, i) => { inputs.push('-i', a.file); filters.push(`[${i + 1}:a]aresample=48000,adelay=${Math.round(a.t * 1000)}:all=1[a${i}]`); });
    filters.push(`${T.audio.map((_, i) => `[a${i}]`).join('')}amix=inputs=${T.audio.length}:normalize=0:duration=longest,aformat=sample_rates=48000:channel_layouts=stereo,apad[a]`);
  }
  fs.writeFileSync(path.join(WORK, 'filter.txt'), filters.join(';\n'));
  fs.writeFileSync(path.join(WORK, 'edit.json'), JSON.stringify({ total: T.out, marks: T.marks, fast: merged, audio: T.audio, sEdit: { segs: sEdit.segs, freeze: sEdit.freeze }, vEdit: { segs: vEdit.segs, freeze: vEdit.freeze } }, null, 1));
  fs.mkdirSync(path.dirname(OUT), { recursive: true });
  const tmpOut = path.join(WORK, 'out.mp4');
  const args = ['-hide_banner', '-loglevel', 'error', '-y', ...inputs, '-/filter_complex', 'filter.txt', '-map', '[v]',
    ...(T.audio.length ? ['-map', '[a]', '-c:a', 'aac', '-b:a', '160k'] : []),
    '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-color_range', 'tv', '-preset', 'slow', '-crf', '21', '-profile:v', 'high', '-r', String(FPS),
    '-movflags', '+faststart', '-t', T.out.toFixed(2), tmpOut];
  log(`encoding ${T.out.toFixed(1)} s of video (${T.entries.length} concat entries, ${T.audio.length} voice lines) …`);
  const r = await run('ffmpeg', args, { cwd: WORK });
  if (r.code !== 0) throw new Error('ffmpeg failed: ' + r.err.slice(-1500));
  fs.copyFileSync(tmpOut, OUT);
  log(`wrote ${OUT}`);
  for (const m of T.marks) log(`  ${m.t.toFixed(1).padStart(6)} s  ${m.label}`);
  log(`  sped up ×${ARM_SPEED}: ${merged.reduce((s, [a, b]) => s + b - a, 0).toFixed(1)} s of output in ${merged.length} stretches`);
}

try {
  await record();
  await build();
} catch (e) { console.error('ERROR: ' + e.message); process.exit(1); }
