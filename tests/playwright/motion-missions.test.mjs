// Task 11: motion on Mission detail, Agents and Agent detail. Unchanged rows keep their
// nodes, new rows enter (not under calm), and the agent detail page appends to its
// recorded-event list and updates its head status from the live event bus.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {withPage} from './helpers/fixture.mjs';
import {boot,until,liveRefresh,sleep,T0} from './helpers/live.mjs';

const calm=(page,mode)=>page.addInitScript(m=>{try{localStorage.setItem('herdr.calm',m);}catch{}},mode);

// Records which nodes entered with data-entering (it is removed again after the animation, so a
// point-in-time read would race under load) and every text written into the current-tab count.
const ident=el=>el.dataset.missionKey??el.dataset.sessionId??el.dataset.messageSeq??el.dataset.activitySeq??el.getAttribute('data-key')??el.textContent;
const watch=page=>page.evaluate(src=>{
 const ident=eval(src);
 window.__entered=[];window.__counts=[];
 const root=document.getElementById('view')||document.body;
 const note=n=>{if(n.nodeType!==1)return;for(const el of [n,...n.querySelectorAll('[data-entering]')])if(el.hasAttribute('data-entering'))window.__entered.push(ident(el));};
 window.__w?.disconnect();
 window.__w=new MutationObserver(rs=>{for(const r of rs){
  if(r.type==='childList')r.addedNodes.forEach(note);
  if(r.type==='attributes'&&r.attributeName==='data-entering'&&r.target.hasAttribute('data-entering'))window.__entered.push(ident(r.target));
  const t=r.target.nodeType===1?r.target:r.target.parentElement;
  const count=t?.closest?.('[data-tab="current"] span')||(r.type==='childList'?[...r.addedNodes].find(n=>n.nodeType===1&&n.matches?.('[data-tab="current"]'))?.querySelector('span'):null);
  if(count)window.__counts.push(count.textContent);
 }});
 window.__w.observe(root,{subtree:true,childList:true,characterData:true,attributes:true,attributeFilter:['data-entering']});
},ident.toString());
const watched=page=>page.evaluate(()=>({entered:[...new Set(window.__entered)],counts:window.__counts}));
test('mission detail: a new timeline item slides in; unchanged, duplicate and edited items do not',async()=>withPage(async(page,base)=>{
 const item=(title,ts,extra={})=>({kind:'stage',title,ts,entity_id:'m1',...extra});
 const s={timeline:[item('Planned','2026-01-01T00:00:01Z'),item('Planned','2026-01-01T00:00:01Z'),item('Review','2026-01-01T00:00:02Z',{status:'pending'})]};
 await calm(page,'off');
 await boot(page,base,'/missions/m1',p=>{
  if(p==='/api/v1/missions/m1')return {mission_id:'m1',title:'Mission one',status:'running',sessions:[]};
  if(p==='/api/v1/missions/m1/timeline')return {timeline:structuredClone(s.timeline)};
  if(p==='/api/v1/events')return {events:[]};
  if(p==='/api/v1/missions')return {missions:[]};
  return {};
 });
 await until(()=>page.locator('#mission-timeline li').count().then(n=>n===3),'three timeline items');
 await page.evaluate(()=>{window.__items=[...document.querySelectorAll('#mission-timeline li')];});
 await watch(page);
 s.timeline[2]={...s.timeline[2],status:'done'};// edited
 s.timeline.push(item('Executing','2026-01-01T00:00:08Z'));
 await page.evaluate(()=>window.__emit({event_id:'x1',event_type:'MissionStageChanged'}));
 await page.clock.runFor(6000);
 await until(()=>page.locator('#mission-timeline li').count().then(n=>n===4),'fourth timeline item');
 const r=await page.evaluate(()=>{
  const items=[...document.querySelectorAll('#mission-timeline li')];
  return {kept:[0,1].map(i=>items[i]===window.__items[i]),edited:items[2].textContent.includes('Review'),
   entered:[...new Set(window.__entered)].map(k=>items.find(li=>li.getAttribute('data-key')===k)?.textContent.trim()||k)};
 });
 assert.deepEqual(r.kept,[true,true],'unchanged items (including the duplicate) keep their nodes');
 assert.equal(r.edited,true);
 assert.equal(r.entered.length,1,`only the new item enters, saw ${r.entered}`);
 assert.match(r.entered[0],/Executing/);
}));

const agent=(id,extra={})=>({session_id:id,display_name:`Agent ${id}`,status:'running',host_id:'beast',cwd:'/w/proj',updated_at:T0,last_activity:T0,...extra});

test('agents: unchanged rows keep their nodes and a new agent enters',async()=>{
 for(const mode of ['off','on'])await withPage(async(page,base)=>{
  const s={sessions:[agent('a'),agent('b')]};
  await calm(page,mode);
  await boot(page,base,'/herd',p=>{
   if(p==='/api/v1/sessions')return {sessions:structuredClone(s.sessions)};
   if(p==='/api/v1/missions')return {missions:[]};
   return {};
  });
  await until(()=>page.locator('[data-session-id]').count().then(n=>n===2),'two agents');
  await page.evaluate(()=>{window.__a=document.querySelector('[data-session-id="a"]');});
  await watch(page);
  s.sessions.push(agent('c'));
  await page.clock.runFor(5500);
  await until(()=>page.locator('[data-session-id="c"]').count().then(n=>n===1),'third agent');
  const r=await page.evaluate(()=>({same:document.querySelector('[data-session-id="a"]')===window.__a,entered:[...new Set(window.__entered)]}));
  assert.equal(r.same,true,'an unchanged agent row keeps its node');
  assert.deepEqual(r.entered,mode==='off'?['c']:[],'only the new agent row enters (not under calm)');
 });
});

test('agent detail: the recorded event list appends and the head status follows live events',async()=>withPage(async(page,base)=>{
 const s={session:agent('x',{status:'working'}),events:[{event_id:'e1',sequence:1,event_type:'SessionStarted',source_timestamp:T0,payload:{}}]};
 await calm(page,'off');
 const reads=await boot(page,base,'/herd/session/x',p=>{
  if(p==='/api/v1/sessions/x')return structuredClone(s.session);
  if(p==='/api/v1/events')return {events:structuredClone(s.events)};
  if(p==='/api/v1/sessions')return {sessions:[]};
  if(p==='/api/v1/missions')return {missions:[]};
  if(/inspector/.test(p))return {events:[],epoch:'e',has_more:false,summary:{agents:[],association:{}}};
  return {};
 });
 await until(()=>page.locator('#session-stream [data-key]').count().then(n=>n===1),'one recorded event');
 await page.evaluate(()=>{window.__stream=document.querySelector('#session-stream [data-event-history-rows]');window.__row=window.__stream.firstElementChild;});
 assert.match(await page.locator('.sd-head strong').textContent(),/Last reported working/);
 await page.evaluate(()=>{window.__headFlashes=0;new MutationObserver(rs=>{for(const r of rs)if(r.target.hasAttribute('data-flash'))window.__headFlashes++;}).observe(document.querySelector('[data-session-head]'),{attributes:true,attributeFilter:['data-flash']});});
 // A heartbeat (only the report time moves) updates the time without flashing the head.
 s.session.updated_at='2026-01-01T00:00:12Z';
 await page.evaluate(()=>window.__emit({event_id:'hb',event_type:'SessionUpdated',entity_id:'x'}));
 await page.clock.runFor(6000);
 await until(()=>reads['/api/v1/sessions/x']>=2,'heartbeat refresh read the agent');
 await sleep(150);
 assert.equal(await page.evaluate(()=>window.__headFlashes),0,'a heartbeat does not flash the head');
 s.events=[...s.events,{event_id:'e2',sequence:2,event_type:'SessionUpdated',source_timestamp:T0,payload:{status:'waiting'}}];
 s.session.status='waiting';
 await page.evaluate(()=>window.__emit({event_id:'e2',event_type:'SessionUpdated',entity_id:'x'}));
 await page.clock.runFor(6000);
 await until(()=>page.locator('#session-stream [data-key]').count().then(n=>n===2),'second recorded event');
 const r=await page.evaluate(()=>({same:document.querySelector('#session-stream [data-event-history-rows]')===window.__stream,row:window.__stream.contains(window.__row),children:window.__stream.children.length}));
 assert.deepEqual(r,{same:true,row:true,children:2},'the list grows by one; container and earlier row survive');
 await until(()=>page.locator('.sd-head strong').textContent().then(t=>/Last reported waiting/.test(t)),'head status follows the live event');
 assert.equal(await page.evaluate(()=>window.__headFlashes),1,'a status change flashes the head once');
}));

test('agent workspace: a streamed message appends with an enter transition; earlier rows keep their nodes',async()=>{
 for(const mode of ['off','on'])await withPage(async(page,base)=>{
  await page.goto(`${base}/__blank`);
  await page.evaluate(async mode=>{
   document.documentElement.dataset.calm=mode;
   document.body.innerHTML='<div id="host"></div>';
   const {mountSessionWorkspace}=await import('/session-workspace.js');
   const events=[{seq:1,rev:1,kind:'message',agent_id:'main',data:{role:'user',text:'Hello'}},{seq:2,rev:2,kind:'tool',agent_id:'main',data:{tool:'bash',status:'ok',output:'x'}}];
   const data={events,rev:2,epoch:'e',has_more:false,summary:{agents:[{agent_id:'main'}],association:{}}};
   const client={getInspector:async()=>structuredClone(data),inspectorStreamUrl:()=>'/stream',listSessions:async()=>({sessions:[]}),sendMessage:async()=>({status:'delivered'})};
   mountSessionWorkspace(document.querySelector('#host'),client,{session_id:'s',status:'working',host_id:'h'},{connect:o=>{window.stream=o;return ()=>{};}});
  },mode);
  await page.waitForSelector('[data-message-seq="1"]');
  await page.waitForSelector('[data-activity-seq="2"]');
  await page.evaluate(()=>{window.__m1=document.querySelector('[data-message-seq="1"]');window.__a2=document.querySelector('[data-activity-seq="2"]');});
  await watch(page);
  await page.evaluate(()=>{window.stream.onEvent({type:'event',event:{seq:3,rev:3,kind:'message',agent_id:'main',data:{role:'assistant',text:'Hi'}}});
   window.stream.onEvent({type:'event',event:{seq:4,rev:4,kind:'tool',agent_id:'main',data:{tool:'edit',status:'ok'}}});});
  await page.waitForSelector('[data-message-seq="3"]');await page.waitForSelector('[data-activity-seq="4"]');
  const r=await page.evaluate(()=>({m1:document.querySelector('[data-message-seq="1"]')===window.__m1,a2:document.querySelector('[data-activity-seq="2"]')===window.__a2,
   entered:[...new Set(window.__entered)].sort()}));
  assert.deepEqual(r,{m1:true,a2:true,entered:mode==='off'?['3','4']:[]});
 });
});

test('agent workspace: changing a filter shows its rows without the enter transition',async()=>withPage(async(page,base)=>{
 await page.goto(`${base}/__blank`);
 await page.evaluate(async()=>{
  document.documentElement.dataset.calm='off';
  document.body.innerHTML='<div id="host"></div>';
  const {mountSessionWorkspace}=await import('/session-workspace.js');
  const events=[{seq:1,rev:1,kind:'message',agent_id:'main',data:{role:'user',text:'Hello'}},{seq:2,rev:2,kind:'message',agent_id:'helper',data:{role:'assistant',text:'Helper here'}},
   {seq:3,rev:3,kind:'message',agent_id:'main',data:{role:'assistant',text:'Main again'}},{seq:4,rev:4,kind:'tool',agent_id:'main',data:{tool:'bash',status:'ok'}}];
  const data={events,rev:4,epoch:'e',has_more:false,summary:{agents:[{agent_id:'main'},{agent_id:'helper'}],association:{}}};
  const client={getInspector:async()=>structuredClone(data),inspectorStreamUrl:()=>'/stream',listSessions:async()=>({sessions:[]}),sendMessage:async()=>({status:'delivered'})};
  mountSessionWorkspace(document.querySelector('#host'),client,{session_id:'s',status:'working',host_id:'h'},{connect:o=>{window.stream=o;return ()=>{};}});
 });
 await page.waitForSelector('[data-message-seq="3"]');
 await watch(page);
 await page.locator('[data-agent-filter]').selectOption('helper');
 await page.waitForFunction(()=>document.querySelectorAll('[data-message-seq]').length===1);
 await page.locator('[data-agent-filter]').selectOption('');
 await page.waitForFunction(()=>document.querySelectorAll('[data-message-seq]').length===3);
 await sleep(200);
 assert.deepEqual((await watched(page)).entered,[],'rows a filter brings back do not slide in');
}));
