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
 assert.doesNotMatch(html, /<select\b/i);
});
test('API uses host session cookie and preserves exact plugin route',async()=>{
 globalThis.location={href:'https://host/',protocol:'https:',pathname:'/page/plugin/kira-ai-plugin-cc-bridge/dashboard/'};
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
 globalThis.WebSocket=class {
  static OPEN=1;
  readyState=1;
  sent=[];
  constructor(url){
   assert.equal(String(url),'wss://host/ws/plugin/kira-ai-plugin-cc-bridge/tasks');
   get.socket=this;
  }
  send(id){this.sent.push(id);}
  push(data){this.onmessage({data:JSON.stringify(data)});}
 };
 class Element {
  constructor(){this.value='';this.children=[];this.dataset={};}
  get textContent(){return this.children.map(node=>node.data).join('');}
  set textContent(value){this.children=[];if(value) this.append(value);}
  get firstChild(){return this.children[0];}
  append(data){
   const node={data,remove:()=>this.children.splice(this.children.indexOf(node),1),
    deleteData(start,count){this.data=this.data.slice(0,start)+this.data.slice(start+count);}};
   this.children.push(node);
  }
  replaceChildren(...children){this.children=children;}
  focus(){}
  setAttribute(){}
  showModal(){this.open=true;}
 }
 const elements=new Map();
 const get=id=>{if(!elements.has(id)) elements.set(id,new Element());return elements.get(id);};
 globalThis.document={getElementById:get,documentElement:{},querySelectorAll:()=>[],createElement:()=>new Element()};
 Object.defineProperty(globalThis,'navigator',{configurable:true,value:{language:'en'}});
 globalThis.location={href:'https://host/',protocol:'https:',pathname:'/page/plugin/kira-ai-plugin-cc-bridge/dashboard/'};
 get.snapshot=(tasks=[],sessions=tasks.map(t=>t.sid))=>get.socket.push({type:'snapshot',tasks:tasks.map(task=>({conversation_id:task.id,...task})),sessions,allow_custom_workspace:true});
 return get;
}

test('session picker filters tasks and updates the queue action',async()=>{
 const get=installPageFixture();
 const timer=globalThis.setTimeout;
 globalThis.setTimeout=()=>0;
 const tasks=['running','completed'].map((status,index)=>({
  id:String(index),sid:'chat:'+index,status,instruction:'task',created:1,agent:'codex'
 }));
 try {
  await import('../web/js/app.js?picker'); get.snapshot(tasks);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(get('sessions-menu').children.length,3);
  for(const [sid,label] of [['chat:0','queue'],['chat:1','submit'],['','submit']]){
   get('sessions-menu').hidePopover=()=>{};
   get('sessions').focus=()=>{};
   get('sessions-menu').children.find(item=>item.value===sid).onclick();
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
 try {
  await import('../web/js/app.js?drafts'); get.snapshot([],['A','B']);
  get('session').value='A'; get('session').oninput();
  get('agent').value='claude'; get('workspace').value='backend'; get('new-session').onclick();
  get('prompt').value='draft A';
  get('sessions').value='B'; get('sessions').onchange();
  assert.equal(get('prompt').value,'');
  assert.equal(get('agent').value,'codex'); assert.equal(get('workspace').value,'');
  get('prompt').value='draft B';
  get('session').value='A'; get('session').oninput();
  assert.equal(get('prompt').value,'draft A');
  assert.equal(get('agent').value,'claude'); assert.equal(get('workspace').value,'backend');
  assert.equal(get('new-session').dataset.pending,'true');
  let prevented=false;
  get('session').onkeydown({key:'Enter',preventDefault(){prevented=true;}});
  assert.equal(prevented,true);
 } finally {globalThis.setTimeout=timer;}
});

test('authentication failure stops retries before and after a snapshot',async t=>{
 const timer=t.mock.method(globalThis,'setTimeout',()=>0);
 for(const live of [false,true]){
  const get=installPageFixture();
  await import('../web/js/app.js?auth='+live);
  if(live) get.snapshot();
  get.socket.onclose({code:4003});
  assert.equal(get('connection').dataset.state,'offline');
  assert.equal(get('error').textContent,messages.en.authFailed);
  assert.equal(timer.mock.callCount(),0);
 }
});

test('stream applies deltas, resubscribes on reconnect and clears evicted details',async()=>{
 const get=installPageFixture();
 const timer=globalThis.setTimeout;
 let reconnect;
 globalThis.setTimeout=fn=>{reconnect=fn;};
 globalThis.fetch=()=>assert.fail('no polling');
 const task={id:'one',sid:'A',status:'running',created:1,agent:'codex',instruction:'preview'};
 try{
  await import('../web/js/app.js?stream');
  get.snapshot([task]);
  assert.equal(reconnect,undefined);
  get('history').children[0].children[0].onclick();
  assert.deepEqual(get.socket.sent,['one']);
  get.socket.push({type:'detail',detail:{...task,instruction:'full',first_seq:1,messages:[{seq:1,content:'你好'}]}});
  get.socket.push({type:'messages',id:'one',status:'running',first_seq:1,messages:[{seq:2,content:'🌧'}]});
  assert.equal(get('output').textContent,'你好\n🌧');
  assert.equal(get('instruction').textContent,'full');
  get.socket.push({type:'messages',id:'one',status:'completed',first_seq:2,final_seq:2,messages:[]});
  assert.equal(get('output').textContent,'🌧');
  assert.equal(get('truncated').hidden,false);
  get.socket.onclose({code:1006});
  assert.equal(get('connection').dataset.state,'offline');
  reconnect();
  get.snapshot([task]);
  assert.deepEqual(get.socket.sent,['one']);
  get.socket.push({type:'detail',detail:{...task,first_seq:2,messages:[{seq:2,content:'🌧!'}]}});
  assert.equal(get('output').textContent,'🌧!');
  get.socket.push({type:'task',task:{...task,status:'completed'}});
  assert.equal(get('submit-label').textContent,messages.en.submit);
  assert.equal(get('cancel').hidden,true);
  get.socket.push({type:'removed',id:'one'});
  assert.equal(get('detail').hidden,true);
  assert.equal(get('output').textContent,'');
  assert.equal(get('connection').dataset.state,'online');
 }finally{globalThis.setTimeout=timer;}
});

test('switching sessions ignores stale task details and pending submit responses',async()=>{
 const get=installPageFixture();
 const realTimeout=globalThis.setTimeout;
 globalThis.setTimeout=()=>0;
 let resolveSubmit;
 const task={id:'task-1',sid:'chat:1',agent:'codex',status:'running',created:1,instruction:'first'};
 globalThis.fetch=async(url,options)=>{
  if(options.method==='POST') return new Promise(resolve=>{resolveSubmit=()=>resolve({ok:true,json:async()=>({id:'task-1'})});});
 };
 const tick=()=>new Promise(resolve=>setImmediate(resolve));
 try{
  await import('../web/js/app.js'); get.snapshot([task]);
  get('history').children[0].children[0].onclick(); await tick();
  assert.deepEqual(get.socket.sent,[task.id]);
  get('session').value='chat:2';get('session').oninput();
  get.socket.push({type:'detail',detail:{...task,messages:[{seq:1,content:'old session output'}]}});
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
 const task={id:'first',sid:'chat:1',agent:'codex',status:'running',instruction:'go',created:1,first_seq:1,messages:[]};
 globalThis.fetch=async(url,options)=>{
  if(options.method==='POST') requests.push(url);
  return {ok:true,json:async()=>url.endsWith('/tasks') ? {sessions:[task.sid],tasks:[task]} : task};
 };
 try {
  await import('../web/js/app.js?dialog'); get.snapshot([task]);
  get('history').children[0].children[0].onclick(); get.socket.push({type:'detail',detail:{...task,messages:[]}});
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
 const task={id:'a',sid:'qq:dm:1',agent:'claude',status:'running',instruction:'work',created:1,first_seq:1,messages:[],workspace:'/project/api',requested_workspace:'api'};
 let payload;
 globalThis.fetch=async(url,options)=>{
  if(options.method==='POST')payload=JSON.parse(options.body);
  return {ok:true,json:async()=>options.method==='POST'||!url.endsWith('/tasks')?task:{sessions:[task.sid],tasks:[task]}};
 };
 try{
  await import('../web/js/app.js?workspace'); get.snapshot([task]);
  get('history').children[0].children[0].onclick(); get.socket.push({type:'detail',detail:{...task,messages:[]}});
  assert.equal(get('task-workspace').textContent,'/project/api');
  assert.equal(get('workspace').value,'api');
  assert.equal(get('agent').value,'claude');
  assert.equal(get('submit-label').textContent,messages.en.queue);
  get('workspace').value='another'; get('workspace').oninput();
  assert.equal(get('submit-label').textContent,messages.en.submit);
  get('new-session').onclick(); get('prompt').value='go';
  await get('compose').onsubmit({preventDefault(){}});
  assert.deepEqual(payload,{sid:task.sid,agent:'claude',workspace:'another',instruction:'go',queue:true,new_session:true});
  assert.equal(get('new-session').dataset.pending,'false');
  get('prompt').value='more';
  await get('compose').onsubmit({preventDefault(){}});
  assert.equal(payload.new_session,false);
 }finally{globalThis.setTimeout=timer;}
});

test('task events maintain wildcard session choices and preserve full instructions',async()=>{
 const get=installPageFixture();
 await import('../web/js/app.js?events');
 get.snapshot([],[]);
 const task={id:'new',sid:'B',agent:'codex',status:'queued',instruction:'preview',created:1};
 get.socket.push({type:'task',task});
 assert.deepEqual(get('sessions-menu').children.map(o=>o.value),['','B']);
 get('history').children[0].children[0].onclick();
 get.socket.push({type:'detail',detail:{...task,instruction:'full',messages:[]}});
 get.socket.push({type:'task',task:{...task,status:'running'}});
 assert.equal(get('instruction').textContent,'full');
 get.socket.push({type:'removed',id:task.id});
 assert.equal(get('sessions-menu').children.length,1);
 assert.equal(get('detail').hidden,true);
});

test('stream preserves existing output nodes and skips unrelated detail renders',async()=>{
 const get=installPageFixture();
 await import('../web/js/app.js?incremental');
 const task={id:'a',sid:'A',agent:'codex',status:'running',instruction:'go',created:1};
 get.snapshot([task]);
 get('history').children[0].children[0].onclick();
 get.socket.push({type:'detail',detail:{...task,first_seq:1,messages:[]}});
 const output=get('output');
 assert.equal(output.textContent,messages.en.waiting);
 const push=(first_seq,batch)=>get.socket.push({type:'messages',id:'a',first_seq,messages:batch});
 push(1,[{seq:1,content:'first'}]);
 const first=output.firstChild;
 assert.equal(output.textContent,'first');
 Object.defineProperty(output,'textContent',{
  configurable:true,
  get(){assert.fail('read full output');},
  set(){assert.fail('replaced full output');},
 });
 Object.defineProperty(get('status'),'textContent',{
  configurable:true,set(){assert.fail('redrew current detail');},
 });
 push(1,[{seq:2,content:'second'},{seq:3,content:'<html>',clipped:true}]);
 assert.equal(get('truncated').hidden,false);
 assert.equal(output.firstChild,first);
 get.socket.push({type:'task',task:{...task,id:'b'}});
 get.socket.push({type:'removed',id:'b'});
 const second=output.children[1];
 push(2,[{seq:4,content:'last'}]);
 assert.equal(output.firstChild,second);
 get.socket.push({type:'messages',id:'a',first_seq:2,final_seq:4,messages:[]});
 delete get('status').textContent;
 delete output.textContent;
 assert.equal(output.textContent,'second\n<html>…\nlast');
 get.socket.push({type:'task',task:{...task,status:'completed'}});
 assert.equal(output.firstChild,second);
 push(7,[{seq:7,content:'new window'}]);
 assert.equal(output.textContent,'new window');
});

test('chat combines turns, separates resets and resumes older conversations',async()=>{
 const get=installPageFixture();
 await import('../web/js/app.js?conversations');
 const tasks=['hello','directory','111','fresh','more'].map((instruction,i)=>({
  id:String(i),created:i+1,agent:'codex',sid:'chat:1',workspace:'a',instruction,
  status:'completed',conversation_id:i<3?'older':'newer',new_session:i===3,
 }));
 get.snapshot([...tasks].reverse());
 assert.equal(get('history').children.length,2);
 get('history').children[1].children[0].onclick();
 get.socket.push({type:'detail',detail:{...tasks[2],messages:[],turns:tasks.slice(0,2)}});
 assert.equal(get('turns').children.length,2);
 assert.equal(get('submit').disabled,false);
 get('prompt').value='draft in old';
 get('history').children[0].children[0].onclick();
 assert.equal(get('prompt').value,'');
 get.socket.push({type:'detail',detail:{...tasks[4],messages:[],turns:[tasks[3]]}});
 assert.equal(get('turns').children.length,1);
 assert.equal(get('submit').disabled,false);
 get('history').children[1].children[0].onclick();
 assert.equal(get('prompt').value,'draft in old');
 let payload;
 globalThis.fetch=async(url,options)=>{
  payload=JSON.parse(options.body);
  return {ok:true,json:async()=>({id:'revisit',conversation_id:'older'})};
 };
 await get('compose').onsubmit({preventDefault(){}});
 assert.equal(payload.conversation_id,'older');
 get.socket.push({type:'task',task:{...tasks[2],id:'revisit',created:8}});
 assert.equal(get('history').children.length,2);
});

test('failed first message stays writable and retains the CLI error after retry',async()=>{
 const get=installPageFixture();
 await import('../web/js/app.js?failed-reset');
 const failed={id:'first',conversation_id:'failed-chat',sid:'chat:1',agent:'claude',workspace:'/project',created:1,
  instruction:'hello',new_session:true,status:'failed',failure:'cliFailed',exit_code:1};
 get.snapshot([failed]);
 get('history').children[0].children[0].onclick();
 get.socket.push({type:'detail',detail:{...failed,messages:[]}});

 assert.equal(get('submit').disabled,false);
 let payload;
 globalThis.fetch=async(url,options)=>{
  payload=JSON.parse(options.body);
  return {ok:true,json:async()=>({id:'retry'})};
 };
 get('prompt').value='try again';
 await get('compose').onsubmit({preventDefault(){}});
 assert.equal(payload.new_session,false);
 const retry={...failed,id:'retry',new_session:false,status:'completed',created:2};
 get.socket.push({type:'task',task:retry});
 get.socket.push({type:'detail',detail:{...retry,messages:[],turns:[{...failed,reply:'model unavailable'}]}});
 assert.equal(get('history').children.length,1);
 const parts=get('turns').children[0].children;
 assert.equal(parts[2].textContent,messages.en.cliFailed+' (exit code 1)');
 assert.equal(parts[3].textContent,'model unavailable');
 assert.equal(get('submit').disabled,false);
});

test('conversation deletion requires confirmation and defaults to Bridge only',async()=>{
 const get=installPageFixture();
 const calls=[];
 globalThis.fetch=async(url,options)=>{
  calls.push([url,JSON.parse(options.body)]);
  return {ok:true,json:async()=>({})};
 };
 await import('../web/js/app.js?delete');
 const tasks=['a','b','c'].map((id,i)=>({id,conversation_id:id,sid:'chat:1',instruction:id,created:3-i,
  status:i===2?'running':'completed',agent:'codex'}));
 get.snapshot(tasks);
 const remove=()=>get('history').children[0].children[1].onclick();
 assert.equal(get('history').children[2].children[1].disabled,true);
 const dialog=get('delete-dialog');
 remove();
 get('delete-native').checked=true;
 dialog.returnValue='cancel';
 await dialog.onclose();
 assert.equal(calls.length,0);
 remove();
 assert.equal(get('delete-native').checked,false);
 dialog.returnValue='delete';
 await dialog.onclose();
 assert.deepEqual(calls[0],['/api/plugin/kira-ai-plugin-cc-bridge/conversations/a/delete',
  {sid:'chat:1',last_id:'a',native:false}]);
 assert.equal(get('history').children.length,2);
 remove();
 get('delete-native').checked=true;
 dialog.returnValue='delete';
 await dialog.onclose();
 assert.equal(calls[1][1].native,true);
 assert.equal(get('history').children.length,1);
 get.socket.push({type:'deleted',conversation_id:'b'});
 assert.equal(get('history').children.length,1);
});

test('reconnect without the selected conversation sends the draft only as a new chat',async()=>{
 const get=installPageFixture();
 await import('../web/js/app.js?lost-selection');
 const a={id:'a',conversation_id:'A',sid:'chat:1',agent:'codex',workspace:'/project',
  created:1,instruction:'one',status:'completed'};
 get.snapshot([a]);
 get('history').children[0].children[0].onclick();
 get('prompt').value='draft A';
 get.snapshot([{...a,id:'b',conversation_id:'B'}]);
 let payload;
 globalThis.fetch=async(url,options)=>{
  payload=JSON.parse(options.body);
  return {ok:true,json:async()=>({id:'c',conversation_id:'C'})};
 };
 await get('compose').onsubmit({preventDefault(){}});
 assert.equal(payload.instruction,'draft A');
 assert.equal(payload.new_session,true);
 assert.equal(payload.conversation_id,undefined);
});
