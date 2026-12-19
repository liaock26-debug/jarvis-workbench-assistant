// What the demo-simulation video says: acts, cards, overlays.  Wording follows docs/DEMO_SCRIPT.md.
export const SPEAKERS = { U_A: '員工A', U_B: '員工B' };

// Acts of scenarios/demo/full_script.json, by step number (1-based).
export const ACTS = [
  { first: 1, label: '第一幕｜認得人、記得上下文', no: '第一幕', title: '認得人、記得上下文',
    point: '兩個人的對話記憶是分開的：員工A 說的「它」是筆，不是員工B 剛問的立可帶。' },
  { first: 4, label: '第二幕｜不是你的不能直接拿，當面協調', no: '第二幕', title: '不是你的不能直接拿，Jarvis 當面協調',
    point: 'Jarvis 沒有拒絕了事，而是當場問物主；物主親口同意之後才動手。' },
  { first: 6, label: '第三幕｜用說的改收納位置，整理只收自己的', no: '第三幕', title: '用說的改收納位置，整理只收自己的',
    point: '同一句「清理桌面」只收說話者自己的東西，筆回到剛改的新位置 A3。' },
  { first: 9, label: '第四幕｜物主不在現場，改用訊息詢問', no: '第四幕', title: '物主不在現場，Jarvis 改用訊息詢問',
    point: '自稱管理員也沒用：權限由系統規則把關。物主不在，就改傳訊息問，同意後主動完成。',
    note: '本預覽裡員工B 在手機 Discord 上的 ❌／✅ 由腳本模擬注入，沒有真的發 Discord。' },
  { first: 14, label: '第五幕｜歸還與安全', no: '第五幕', title: '歸還與安全',
    point: '用完歸還、物主回來，桌面恢復乾淨。',
    note: '腳本中的「停！」「繼續」需要真實語音，文字重播不含這兩句；重播另多一句員工B「清理桌面」。' },
];

export const BONUS = { label: '加分段落｜視覺登記（模擬相機）', no: '加分段落', title: '視覺登記（模擬相機與預錄辨識結果）',
  point: '「看一下桌上有什麼」→ 新東西登記給說話的人 → 別人要拿會被物主權限擋下 → 一起收回收納格。',
  note: '相機畫面是預先準備的桌面照片，辨識結果是預錄的（不呼叫 Gemini 視覺）。' };

export function scriptOverlay(n, step) {
  const act = [...ACTS].reverse().find(a => n >= a.first) || ACTS[0];
  let banner = '';
  if (step?.coordinator_reply === 'deny') banner = '📱 員工B 在手機 Discord 按了 ❌ 拒絕\n（模擬：回覆由腳本注入）';
  if (step?.coordinator_reply === 'approve') banner = '📱 員工B 在手機 Discord 按了 ✅ 同意\n（模擬：回覆由腳本注入）';
  return { act: act.label, banner };
}
export function bonusOverlay(n, step) {
  return { act: BONUS.label, banner: step?.vision_fixture ? '準備模擬相機：預先拍好的桌面照片\n＋預錄的辨識結果' : '' };
}

const BASE_CSS = `html,body{margin:0;width:1920px;height:1080px;overflow:hidden;color:#e6f6ff;
 font-family:"Microsoft JhengHei","Noto Sans TC",sans-serif;
 background:radial-gradient(ellipse at 50% 35%,#12304a 0%,#0a1726 55%,#050b14 100%)}
body:before{content:"";position:absolute;inset:0;opacity:.18;
 background-image:linear-gradient(#2a5a7a 1px,transparent 1px),linear-gradient(90deg,#2a5a7a 1px,transparent 1px);background-size:64px 64px}
#sim{position:absolute;left:22px;top:16px;padding:6px 16px;border-radius:8px;background:#e0464acc;color:#fff;font-size:26px;font-weight:700;letter-spacing:4px}
.wrap{position:absolute;left:180px;right:180px;top:0;bottom:0;display:flex;flex-direction:column;justify-content:center}
.no{font-size:40px;color:#46d4ff;letter-spacing:8px;font-weight:700}
h1{font-size:76px;margin:14px 0 30px;font-weight:800;line-height:1.2}
.pt{font-size:40px;line-height:1.55;color:#bfeaff;border-left:8px solid #46d4ff;padding-left:28px}
.lines{margin-top:36px;font-size:29px;line-height:1.7;color:#8fb3c8}
.lines b{color:#cfe9f7;font-weight:700}
.note{margin-top:30px;font-size:28px;color:#ffd27a}
.foot{position:absolute;left:0;right:0;bottom:34px;text-align:center;font-size:24px;color:#6f93a8;letter-spacing:2px}`;

const esc = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;');
const page = body => `<!doctype html><html><head><meta charset="utf-8"><style>${BASE_CSS}</style></head><body>
<div id="sim">模擬</div>${body}<div class="foot">模擬預覽｜文字輸入代替語音、3D 模擬手臂代替 TM5｜不是真實展示的證據</div></body></html>`;

export function titleCard() {
  return page(`<div class="wrap" style="align-items:center;text-align:center">
<div class="no" style="font-size:36px">期末專題｜第二組</div>
<h1 style="font-size:96px;margin:24px 0">對話式智慧工作台助理 Jarvis</h1>
<div style="font-size:34px;color:#8fc9e6">TM5-900 手臂 × 語音互動 × 工作台物品管理</div>
<div style="margin-top:56px;font-size:44px;font-weight:700;color:#ffd27a;padding:18px 40px;border:3px solid #ffd27a;border-radius:16px">
模擬預覽：文字輸入代替語音、3D 模擬手臂代替 TM5</div></div>`);
}

export function actCard(act, lines) {
  const list = lines.map(l => `<div><b>${esc(l.who)}</b>　${esc(l.text)}</div>`).join('');
  return page(`<div class="wrap"><div class="no">${esc(act.no)}</div><h1>${esc(act.title)}</h1>
<div class="pt">${esc(act.point)}</div><div class="lines">${list}</div>
${act.note ? `<div class="note">※ ${esc(act.note)}</div>` : ''}</div>`);
}

export function endCard(stats) {
  const items = ['真實麥克風與語音辨識（喚醒詞、會場噪音、「停！」的收音）',
    '聲紋辨識認人（本片由腳本直接指定說話者是員工A 或員工B）',
    '真實 TM5 手臂（真實搬運比 3D 模擬慢，總長度會變長）',
    '會場網路（本片在測試環境的網路下錄製）',
    '真實 Discord 手機畫面（員工B 的回覆由腳本注入）'];
  return page(`<div class="wrap"><div class="no">這支預覽沒有呈現</div>
<div style="margin-top:26px;font-size:38px;line-height:1.75">${items.map(i => `<div>✕　${esc(i)}</div>`).join('')}</div>
<div class="lines" style="margin-top:44px;font-size:30px;color:#9fc4d8">${stats.map(esc).join('<br>')}</div></div>`);
}
