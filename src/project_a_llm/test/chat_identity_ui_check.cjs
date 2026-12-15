// Verify real page handlers without contacting a running user's session.
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const page = fs.readFileSync(require('path').join(__dirname, '../project_a_llm/chat.html'), 'utf8');
const script = page.match(/<script>([\s\S]*?)<\/script>/)[1];
const elements = new Map();
const requests = [];
const element = id => {
  if (!elements.has(id)) elements.set(id, {value:'', checked:false, disabled:false,
    dataset:{}, textContent:'', style:{}, scrollHeight:0, scrollTop:0, clientHeight:0,
    children:[], replaceChildren(...items){this.children=items}, append(...items){this.children.push(...items)},
    querySelectorAll(){return []}});
  return elements.get(id);
};
const context = vm.createContext({console, Date, JSON, Number, Set,
  Option:function(label,value){this.label=label;this.value=value},
  sessionStorage:{getItem(){return 'test-session'},setItem(){}},
  document:{getElementById:element,createElement:()=>({children:[],append(...items){this.children.push(...items)}})},
  setTimeout(){}, fetch:async(path, options)=>{
    requests.push([path,options?.body && JSON.parse(options.body)]);
    return {ok:true,json:async()=>path==='/api/session'?{session_id:'new-session'}:
      path==='/api/voice/devices'?{devices:[{id:'',label:'預設'},{id:'wasapi:14',label:'Windows 測試麥克風'}],warnings:[]}:
      path==='/api/voice/capture'?{settings:{pause_seconds:1.5,max_seconds:25,start_seconds:0.3,floor_dbfs:-54},defaults:{pause_seconds:1.5,max_seconds:25,start_seconds:0.3,floor_dbfs:-54}}:
      path==='/api/tts'?{settings:{engine:'windows',speaker_id:58,speed:1.25,loudnorm:true,target_lufs:-13.5,gain_db:0,split_clauses:false},kokoro:{installed:true,variant:'kokoro-multi-lang-v1_1'},worker_ready:true}:
      path==='/api/identity'?{ok:true}:{session_id:'test-session',actor:'',identity_source:'speaker',
        speaker_diagnostics:{status:'unknown',score:.61,threshold:.65,score_gap:.02,scores:{second:.59,first:.61}},
        busy:false,voice:{active:false,phase:'off'},turns:[],events:[],service_ready:true}};
  }});
(async()=>{
  vm.runInContext(script,context);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(element('identityStatus').textContent,'目前：聲紋身分 · 等待有效觀測');
  assert.equal(element('voiceMic').children[1].value,'wasapi:14');
  element('voiceMic').value='wasapi:14';
  await element('voiceStart').onclick();
  assert.equal(requests.find(([path])=>path==='/api/voice')[1].microphone,'wasapi:14');
  assert.equal(element('speakerScoreRows').children[0].children[0].textContent,'first');
  assert.equal(element('speakerScores').hidden,false);
  assert(element('speakerScoreMetrics').textContent.includes('最高分低於門檻'));
  vm.runInContext("renderSpeakerScores({status:'unavailable'})",context);
  assert.equal(element('speakerScores').hidden,true);
  const voiceState = {session_id:'test-session', actor:'U_A', busy:false, assistant_name:'Computer',
    voice:{active:true, phase:'speaking_final', wake_name:'Computer', interruptible:true}, turns:[], events:[]};
  context.voiceState = voiceState;
  vm.runInContext('render(voiceState)',context);
  assert.equal(element('wakeHelpName').textContent,'Computer');
  assert.equal(element('voicePhase').textContent,'正在回答（可叫 Computer 打斷）');
  voiceState.voice.phase='interruption_reply';
  vm.runInContext('render(voiceState)',context);
  assert.equal(element('voicePhase').textContent,'怎麼了？');
  element('identityBypass').checked=true;
  element('bypassActor').value='U_A';
  await element('applyIdentity').onclick();
  const body=requests.find(([path])=>path==='/api/identity')[1];
  assert.equal(body.bypass_speaker_identity,true);
  assert.equal(body.user_id,'U_A');
  element('actor').value='U_B';
  await element('actor').onchange();
  assert.equal(requests.find(([path])=>path==='/api/session')[1].user_id,'U_B');
  element('ttsPreset').value='80';
  element('ttsPreset').onchange();
  assert.equal(element('ttsSpeakerId').value,'80');
  element('ttsSpeed').value='1.4';
  element('ttsSpeed').oninput();
  assert.equal(element('ttsSpeedNum').value,'1.4');
  await element('ttsSave').onclick();
  const ttsSaveReq=requests.filter(([path,b])=>path==='/api/tts'&&b?.action==='save').at(-1)[1];
  assert.equal(ttsSaveReq.settings.speaker_id,80);
  assert.equal(ttsSaveReq.settings.speed,1.4);
  assert.equal(element('max_seconds').value,25);
  element('pause_seconds').value='2.2';
  await element('captureForm').onsubmit({preventDefault(){}});
  assert.deepStrictEqual(requests.at(-1),['/api/voice/capture',{settings:{pause_seconds:2.2,max_seconds:25,start_seconds:0.3,floor_dbfs:-54}}]);
  element('captureReset').onclick();
  assert.equal(element('pause_seconds').value,1.5);
  console.log('PASS chat UI capture settings, microphone selection, score ranking/expiry, identity controls, TTS settings and interruption labels');
})().catch(error=>{console.error(error);process.exitCode=1});
