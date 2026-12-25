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

test('switching sessions ignores stale task details and pending submit responses',async()=>{
 class Element {
  constructor(){this.value='';this.textContent='';this.children=[];this.dataset={};}
  replaceChildren(...children){this.children=children;}
  setAttribute(){}
 }
 const elements=new Map();
 const get=id=>{if(!elements.has(id)) elements.set(id,new Element());return elements.get(id);};
 globalThis.document={getElementById:get,documentElement:{},querySelectorAll:()=>[],createElement:()=>new Element()};
 Object.defineProperty(globalThis,'navigator',{configurable:true,value:{language:'en'}});
 globalThis.location={pathname:'/page/plugin/kira-ai-plugin-cc-bridge/dashboard/'};
 const realTimeout=globalThis.setTimeout;
 globalThis.setTimeout=()=>0;
 let resolveDetail,resolveSubmit;
 const task={id:'task-1',sid:'chat:1',agent:'codex',status:'running',created:1,instruction:'first'};
 globalThis.fetch=async(url,options)=>{
  if(options.method==='POST') return new Promise(resolve=>{resolveSubmit=()=>resolve({ok:true,json:async()=>({id:'task-1'})});});
  if(url.includes('/tasks/task-1')) return new Promise(resolve=>{resolveDetail=()=>resolve({ok:true,json:async()=>({...task,output:'old session output',offset:18,diff:''})});});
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
