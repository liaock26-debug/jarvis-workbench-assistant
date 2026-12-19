// Shared helpers for scripts/make_demo_video.mjs: headless Chrome over the DevTools protocol,
// local HTTP polling, WSL calls.  Node 22+ only (uses the built-in WebSocket), no npm packages.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
export const sleep = ms => new Promise(r => setTimeout(r, ms));
export const wslPath = p => '/mnt/' + p[0].toLowerCase() + p.slice(2).replace(/\\/g, '/');

export function findChrome() {
  const candidates = [process.env.CHROME_PATH,
    'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
    'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe'];
  const found = candidates.find(c => c && fs.existsSync(c));
  if (!found) throw new Error('Chrome/Edge not found (set CHROME_PATH)');
  return found;
}

// GET JSON from the local stack (the chat node only answers Host: localhost:<port>).
export function getJSON(port, p, headers = {}) {
  return new Promise(resolve => {
    const req = http.get({ host: '127.0.0.1', port, path: p, timeout: 3000,
      headers: { Host: `localhost:${port}`, ...headers } }, res => {
      let body = '';
      res.setEncoding('utf8');
      res.on('data', d => (body += d));
      res.on('end', () => { try { resolve(JSON.parse(body)); } catch { resolve(null); } });
    });
    req.on('error', () => resolve(null));
    req.on('timeout', () => { req.destroy(); resolve(null); });
  });
}

export class Chrome {
  static async launch(profileDir, port = 9337) {
    const proc = spawn(findChrome(), ['--headless=new', `--remote-debugging-port=${port}`,
      `--user-data-dir=${profileDir}`, '--window-size=1920,1080', '--hide-scrollbars',
      '--force-device-scale-factor=1', '--enable-unsafe-swiftshader', '--mute-audio',
      '--disable-background-timer-throttling', '--disable-renderer-backgrounding',
      '--disable-backgrounding-occluded-windows', '--no-first-run', '--no-default-browser-check',
      '--allow-file-access-from-files', 'about:blank'], { stdio: 'ignore' });
    let wsUrl = null;
    for (let i = 0; i < 60 && !wsUrl; i++) {
      await sleep(250);
      wsUrl = (await getJSON(port, '/json/version'))?.webSocketDebuggerUrl;
    }
    if (!wsUrl) { proc.kill(); throw new Error('headless Chrome did not start'); }
    const c = new Chrome(proc, new WebSocket(wsUrl));
    await new Promise((res, rej) => { c.ws.onopen = res; c.ws.onerror = rej; });
    return c;
  }
  constructor(proc, ws) {
    this.proc = proc; this.ws = ws; this.id = 0; this.pending = new Map(); this.handlers = [];
    ws.onmessage = m => {
      const msg = JSON.parse(m.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { res, rej } = this.pending.get(msg.id); this.pending.delete(msg.id);
        msg.error ? rej(new Error(JSON.stringify(msg.error))) : res(msg.result);
      } else if (msg.method) this.handlers.forEach(h => h(msg));
    };
  }
  send(method, params = {}, sessionId) {
    const id = ++this.id;
    this.ws.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
    return new Promise((res, rej) => this.pending.set(id, { res, rej }));
  }
  on(fn) { this.handlers.push(fn); }
  async newPage(width = 1920, height = 1080) {
    const { targetId } = await this.send('Target.createTarget', { url: 'about:blank' });
    const { sessionId } = await this.send('Target.attachToTarget', { targetId, flatten: true });
    const page = { sessionId, send: (m, p) => this.send(m, p, sessionId) };
    await page.send('Page.enable');
    await page.send('Runtime.enable');
    await page.send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: false });
    page.goto = async (url, settleMs = 1500) => { await page.send('Page.navigate', { url }); await sleep(settleMs); };
    page.eval = expr => page.send('Runtime.evaluate', { expression: expr, returnByValue: true });
    page.shot = async (file, format = 'jpeg') => {
      const { data } = await page.send('Page.captureScreenshot', { format, quality: 92 });
      fs.writeFileSync(file, Buffer.from(data, 'base64'));
    };
    return page;
  }
  async close() { try { await this.send('Browser.close'); } catch { /* already gone */ } this.proc.kill(); }
}

// Run the WSL helper (scripts/make_demo_video.sh); onLine gets each stdout line as it arrives.
export function wsl(args, onLine = () => {}) {
  return new Promise(resolve => {
    const child = spawn('wsl.exe', ['-d', process.env.WSL_DISTRO || 'Ubuntu-22.04', '--', 'bash',
      wslPath(path.join(ROOT, 'scripts', 'make_demo_video.sh')), ...args], { windowsHide: true });
    let buf = '', err = '';
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', d => {
      buf += d;
      let i;
      while ((i = buf.indexOf('\n')) >= 0) { const line = buf.slice(0, i).trim(); buf = buf.slice(i + 1); if (line) onLine(line); }
    });
    child.stderr.on('data', d => (err += d));
    child.on('close', code => { if (buf.trim()) onLine(buf.trim()); resolve({ code, err }); });
  });
}

export function run(cmd, args, opts = {}) {
  return new Promise(resolve => {
    const child = spawn(cmd, args, { windowsHide: true, ...opts });
    let out = '', err = '';
    child.stdout?.on('data', d => (out += d));
    child.stderr?.on('data', d => (err += d));
    child.on('close', code => resolve({ code, out, err }));
  });
}
