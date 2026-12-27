import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {messages} from '../web/js/i18n.js';

test('Chinese and English have matching translation keys',()=>{assert.deepEqual(Object.keys(messages.en).sort(),Object.keys(messages.zh).sort());});
test('page translations exist and rendering uses textContent',async()=>{
 const html=await readFile(new URL('../web/index.html',import.meta.url),'utf8');
 for(const [,key] of html.matchAll(/data-i18n="([^"]+)"/g)) assert.ok(messages.en[key] && messages.zh[key]);
 const js=await readFile(new URL('../web/js/app.js',import.meta.url),'utf8');
 assert.ok(!js.includes('innerHTML'));
});
test('API uses host session cookie and preserves exact plugin route',async()=>{
 globalThis.location={pathname:'/page/plugin/kira-ai-plugin-cc-bridge/dashboard/'};
 let request;
 globalThis.fetch=async(...args)=>{request=args;return {ok:true,json:async()=>({tasks:[]})};};
 const {api}=await import('../web/js/api.js');
 await api('/tasks',{sid:'chat:1',instruction:'hello'});
 assert.equal(request[0],'/api/plugin/kira-ai-plugin-cc-bridge/tasks');
 assert.equal(request[1].credentials,'same-origin');
 assert.equal(request[1].method,'POST');
 assert.ok(!request[0].includes('token'));
});

function installPageFixture() {
 class Element {
  constructor(){this.value='';this.textContent='';this.children=[];this.dataset={};}
  replaceChildren(...children){this.children=children;}
  setAttribute(){}
  showModal(){this.open=true;}
 }
 const elements=new Map();
 const get=id=>{if(!elements.has(id)) elements.set(id,new Element());return elements.get(id);};
 globalThis.document={getElementById:get,documentElement:{},querySelectorAll:()=>[],createElement:()=>new Element()};
 Object.defineProperty(globalThis,'navigator',{configurable:true,value:{language:'en'}});
 globalThis.location={pathname:'/page/plugin/kira-ai-plugin-cc-bridge/dashboard/'};
 return get;
}

test('session picker filters tasks and updates the queue action',async()=>{
 const get=installPageFixture();
 const timer=globalThis.setTimeout;
 globalThis.setTimeout=()=>0;
 const tasks=['running','completed'].map((status,index)=>({
  id:String(index),sid:'chat:'+index,status,instruction:'task',created:1,agent:'codex'
 }));
 globalThis.fetch=async()=>({ok:true,json:async()=>({tasks,sessions:tasks.map(r=>r.sid)})});
 try {
  await import('../web/js/app.js?picker');
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(get('sessions').children.length,3);
  for(const [sid,label] of [['chat:0','queue'],['chat:1','submit'],['','submit']]){
   get('sessions').value=sid;
   get('sessions').onchange();
   assert.equal(get('session').value,sid);
   assert.equal(get('history').children.length,sid?1:2);
   assert.equal(get('submit-label').textContent,messages.en[label]);
  }
 } finally {globalThis.setTimeout=timer;}
});

test('session changes isolate drafts and Enter in the session field cannot submit',async()=>{
 const get=installPageFixture();
 const timer=globalThis.setTimeout;
 globalThis.setTimeout=()=>0;
 globalThis.fetch=async()=>({ok:true,json:async()=>({tasks:[],sessions:['A','B']})});
 try {
  await import('../web/js/app.js?drafts');
  get('session').value='A'; get('session').oninput();
  get('agent').value='claude'; get('workspace').value='backend'; get('new-session').checked=true;
  get('prompt').value='draft A';
  get('sessions').value='B'; get('sessions').onchange();
  assert.equal(get('prompt').value,'');
  assert.equal(get('agent').value,'codex'); assert.equal(get('workspace').value,'');
  get('prompt').value='draft B';
  get('session').value='A'; get('session').oninput();
  assert.equal(get('prompt').value,'draft A');
  assert.equal(get('agent').value,'claude'); assert.equal(get('workspace').value,'backend');
  assert.equal(get('new-session').checked,true);
  let prevented=false;
  get('session').onkeydown({key:'Enter',preventDefault(){prevented=true;}});
  assert.equal(prevented,true);
 } finally {globalThis.setTimeout=timer;}
});

for(const kind of ['evicted','404']){
 test('clears unavailable detail without disconnecting: '+kind,async()=>{
  const get=installPageFixture();
  const timer=globalThis.setTimeout;
  let poll, removed=false, reads=0;
  globalThis.setTimeout=fn=>{poll=fn;};
  const task={id:'one',sid:'A',status:'running',created:1,agent:'codex',instruction:'private',output:'secret',offset:6};
  globalThis.fetch=async url=>{
   if(url.endsWith('/tasks'))return {ok:true,json:async()=>({tasks:removed && kind==='evicted'?[]:[task],sessions:['A']})};
   reads++;
   return removed?{ok:false,status:404}:{ok:true,json:async()=>task};
  };
  try{
   await import('../web/js/app.js?removed='+kind);
   await new Promise(resolve=>setImmediate(resolve));
   get('history').children[0].onclick();
   await new Promise(resolve=>setImmediate(resolve));
   assert.equal(get('output').textContent,'secret');
   removed=true;
   await poll(); await poll();
   assert.equal(reads,kind==='evicted'?1:2);
   assert.equal(get('detail').hidden,true);
   assert.equal(get('output').textContent,'');
   assert.equal(get('connection').dataset.state,'online');
  }finally{globalThis.setTimeout=timer;}
 });
}

test('switching sessions ignores stale task details and pending submit responses',async()=>{
 const get=installPageFixture();
 const realTimeout=globalThis.setTimeout;
 globalThis.setTimeout=()=>0;
 let resolveDetail,resolveSubmit;
 const task={id:'task-1',sid:'chat:1',agent:'codex',status:'running',created:1,instruction:'first'};
 globalThis.fetch=async(url,options)=>{
  if(options.method==='POST') return new Promise(resolve=>{resolveSubmit=()=>resolve({ok:true,json:async()=>({id:'task-1'})});});
  if(url.includes('/tasks/task-1')) return new Promise(resolve=>{resolveDetail=()=>resolve({ok:true,json:async()=>({...task,output:'old session output',offset:18})});});
  return {ok:true,json:async()=>({sessions:['chat:1','chat:2'],tasks:[task]})};
 };
 const tick=()=>new Promise(resolve=>setImmediate(resolve));
 try{
  await import('../web/js/app.js'); await tick();
  get('history').children[0].onclick(); await tick();
  assert.equal(typeof resolveDetail,'function');
  get('session').value='chat:2';get('session').oninput();
  resolveDetail(); await tick();
  assert.equal(get('output').textContent,'');
  get('session').value='chat:1';get('session').oninput();
  get('agent').value='codex';get('prompt').value='pending instruction';
  const submission=get('compose').onsubmit({preventDefault(){}});
  await tick();
  get('session').value='chat:2';get('session').oninput();
  get('prompt').value='new session draft';
  resolveSubmit();await submission;await tick();
  assert.equal(get('output').textContent,'');
  assert.equal(get('session').value,'chat:2');
  assert.equal(get('prompt').value,'new session draft');
 }finally{globalThis.setTimeout=realTimeout;}
});

test('embedded interrupt dialog only cancels the confirmed task',async()=>{
 const get=installPageFixture();
 const realTimeout=globalThis.setTimeout;
 globalThis.setTimeout=()=>0;
 const requests=[];
 const task={id:'first',sid:'chat:1',agent:'codex',status:'running',instruction:'go',created:1,offset:0,output:''};
 globalThis.fetch=async(url,options)=>{
  if(options.method==='POST') requests.push(url);
  return {ok:true,json:async()=>url.endsWith('/tasks') ? {sessions:[task.sid],tasks:[task]} : task};
 };
 const tick=()=>new Promise(resolve=>setImmediate(resolve));
 try {
  await import('../web/js/app.js?dialog'); await tick();
  get('history').children[0].onclick(); await tick();
  const dialog=get('interrupt');
  get('cancel').onclick();
  assert.equal(dialog.open,true);
  dialog.returnValue='keep'; await dialog.onclose();
  assert.deepEqual(requests,[]);
  get('cancel').onclick();
  dialog.returnValue='interrupt'; await dialog.onclose();
  assert.deepEqual(requests,['/api/plugin/kira-ai-plugin-cc-bridge/tasks/first/cancel']);
  get('cancel').onclick();
  assert.equal(dialog.returnValue,'');
  get('session').value='chat:2'; get('session').oninput();
  dialog.returnValue='interrupt'; await dialog.onclose();
  assert.equal(requests.length,1);
 } finally {globalThis.setTimeout=realTimeout;}
});

test('history restores project and agent, submit starts a fresh conversation once',async()=>{
 const get=installPageFixture();
 const timer=globalThis.setTimeout;
 globalThis.setTimeout=()=>0;
 const task={id:'a',sid:'qq:dm:1',agent:'claude',status:'running',instruction:'work',created:1,offset:0,output:'',workspace:'/project/api',requested_workspace:'api'};
 let payload;
 globalThis.fetch=async(url,options)=>{
  if(options.method==='POST')payload=JSON.parse(options.body);
  return {ok:true,json:async()=>options.method==='POST'||!url.endsWith('/tasks')?task:{sessions:[task.sid],tasks:[task]}};
 };
 const tick=()=>new Promise(resolve=>setImmediate(resolve));
 try{
  await import('../web/js/app.js?workspace'); await tick();
  get('history').children[0].onclick(); await tick();
  assert.equal(get('task-workspace').textContent,'/project/api');
  assert.equal(get('workspace').value,'api');
  assert.equal(get('agent').value,'claude');
  assert.equal(get('submit-label').textContent,messages.en.queue);
  get('workspace').value='another'; get('workspace').oninput();
  assert.equal(get('submit-label').textContent,messages.en.submit);
  get('new-session').checked=true; get('prompt').value='go';
  await get('compose').onsubmit({preventDefault(){}});
  assert.deepEqual(payload,{sid:task.sid,agent:'claude',workspace:'another',instruction:'go',queue:true,new_session:true});
  assert.equal(get('new-session').checked,false);
 }finally{globalThis.setTimeout=timer;}
});
