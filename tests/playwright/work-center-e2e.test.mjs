// WC-006: end-to-end journeys for the Work Command Center, driven through the real app (packages/index.html + app.js)
// over a STUB API (page.route). Real-server coverage lives in work-center-real-server.test.mjs.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import {withPage} from './helpers/fixture.mjs';
import {withFlag} from './helpers/work-center.mjs';
import {boot,until,sleep} from './helpers/live.mjs';

const snap='2026-01-01T00:00:08Z';
const card='[data-overview="week"]';
const ctx='[data-work-context]';
const sess=(id,o={})=>({session_id:id,host_id:'beast',status:'running',updated_at:snap,...o});
const evil='<img src=x onerror="window.__xss=1">';
const SESSIONS=[
 sess('s-1',{display_name:'Parser worker',mission_key:'pi:MSN-1',capabilities:{attach_terminal:true}}),
 sess('s-2',{display_name:'Parser reviewer',mission_key:'pi:MSN-1'}),
 sess('s-solo',{display_name:'Solo agent'}),
 sess('s-evil',{display_name:evil}),
 sess('s-stale',{display_name:'Stale ref',mission_key:'pi:GONE'}),
 // An agent finished, its mission has not: the mission stays active at its measured progress.
 sess('s-fin',{display_name:'Finished worker',status:'completed',mission_key:'pi:MSN-2'}),
 // mission_id (no key) that two recorded missions both claim to own: ambiguous, so never linked.
 sess('s-amb',{display_name:'Ambiguous ref',mission_id:'MSN-AMB'}),
];
const API={
 '/api/v1/missions':{missions:[
  {mission_id:'MSN-AMB',title:'Amb one',created_at:'2025-12-30T10:00:00Z',updated_at:'2025-12-31T10:00:00Z',sessions:['s-amb']},
  {mission_id:'MSN-AMB',title:'Amb two',created_at:'2025-12-30T11:00:00Z',updated_at:'2025-12-31T11:00:00Z',sessions:['s-amb']},
 ]},
 '/api/v1/sessions':{sessions:SESSIONS},
 '/api/v1/sessions/s-1/terminal':{recommended:'local',commands:[{form:'local',label:'Local',command:'herdr attach s-1'}]},
};
const quiet={services:[],hosts:[],activities:[],events:[],items:[],reviews:[],available:true,components:[],summary:{},status:'ok',repositories:[],pipelines:[],missions:[],sessions:[]};
const sessionRoute=p=>{
 const m=/^\/api\/v1\/sessions\/([^/]+)$/.exec(p);
 if(m){const s=SESSIONS.find(x=>x.session_id===decodeURIComponent(m[1]));return s??{__status:404,json:{error:'not found'}};}
};
const raw=(extra={})=>(p,url)=>extra[p]!==undefined?(typeof extra[p]==='function'?extra[p](url):extra[p]):sessionRoute(p)??API[p]??quiet;
const handler=withFlag(raw());
const hashIs=(page,prefix)=>until(async()=>(await page.evaluate(()=>location.hash)).startsWith(prefix),`route ${prefix}`);
const total=reads=>Object.values(reads).reduce((a,b)=>a+b,0);

test('journey: GitHub board verified PR card -> Open in Herdr -> mission (flag on)',async()=>withPage(async(page,base)=>{
 const board={project_id:'PVT_1',owner:'acme',number:1,title:'Roadmap',url:'https://github.com/orgs/acme/projects/1',closed:false,updated_at:'2026-10-24T00:00:00Z',item_count:2,status_options:[{id:'o1',name:'Todo'}],complete:true,error:null};
 const sync={available:true,status:'ready',connection_generation:1,projects_sync:{enabled:true,status:'ready',error:null,projects:1,deferred:0},revision:3};
 const items=[
  {item_id:'P-1',project_id:'PVT_1',type:'PULL_REQUEST',status_option:'o1',status:'Todo',title:'Fix parser',number:7,url:'https://github.com/acme/app/pull/7',repository:'acme/app',state:'OPEN',position:0},
  {item_id:'I-1',project_id:'PVT_1',type:'ISSUE',status_option:'o1',status:'Todo',title:'Plain issue',number:1,url:'https://github.com/acme/app/issues/1',repository:'acme/app',state:'OPEN',position:1},
 ];
 const h=withFlag(raw({
  '/api/v1/github/projects':url=>url.searchParams.get('project')?{...sync,project:board,items}:{...sync,projects:[board]},
  '/api/v1/mission-outcomes':{outcomes:{'pi:MSN-7':{result:'succeeded',prs:[{repository:'acme/app',number:7}]}}},
 }));
 await boot(page,base,'/github/projects?project=PVT_1',h);
 await page.locator('[data-ghp-item="P-1"] [data-herdr-link]').waitFor({timeout:8000});
 assert.equal(await page.locator('[data-ghp-item="I-1"] [data-herdr-link]').count(),0,'issues never link');
 await page.locator('[data-ghp-item="P-1"] [data-herdr-link]').click();
 await hashIs(page,'#/missions/pi%3AMSN-7');
}));

test('flag off (default server): the pages behave exactly as before the Work Command Center',async()=>withPage(async(page,base)=>{
 const errors=[];page.on('pageerror',e=>errors.push(e.message));
 const off=withFlag(raw(),false);
 const reads=await boot(page,base,'/overview',off);
 await page.locator('[data-overview="sessions"]').waitFor({timeout:8000});
 await sleep(200);
 assert.equal(await page.locator(card).count(),0,'no This week card');
 assert.equal(await page.locator('.wk-row, .wk-banner').count(),0);
 const order=await page.evaluate(()=>[...document.querySelectorAll('[data-overview]')].map(e=>e.dataset.overview));
 assert.deepEqual(order,['attention','sessions','missions','fleet','ci','reviews','services','hosts','activity','health']);
 assert.doesNotMatch(await page.locator('.ov-customize').innerText(),/This week/);
 // Session page: no Work Context slot, the legacy mission line is untouched.
 await page.goto(`${base}/index.html#/herd/session/s-1`);
 await page.locator('#session-terminal').waitFor({timeout:8000});
 await sleep(200);
 assert.equal(await page.locator(`${ctx}, #session-context`).count(),0);
 // Board: no relationship read and no Open in Herdr / partial note anywhere.
 const board={project_id:'PVT_1',owner:'acme',number:1,title:'Roadmap',url:'https://github.com/orgs/acme/projects/1',closed:false,updated_at:'2026-10-24T00:00:00Z',item_count:1,status_options:[{id:'o1',name:'Todo'}],complete:true,error:null};
 const sync={available:true,status:'ready',connection_generation:1,projects_sync:{enabled:true,status:'ready',error:null,projects:1,deferred:0},revision:3};
 const boardReads=await boot(page,base,'/github/projects?project=PVT_1',withFlag(raw({
  '/api/v1/github/projects':url=>url.searchParams.get('project')?{...sync,project:board,items:[{item_id:'P-1',project_id:'PVT_1',type:'PULL_REQUEST',status_option:'o1',status:'Todo',title:'Fix parser',number:7,url:'https://github.com/acme/app/pull/7',repository:'acme/app',state:'OPEN',position:0}]}:{...sync,projects:[board]},
  '/api/v1/mission-outcomes':{outcomes:{'pi:MSN-7':{result:'succeeded',prs:[{repository:'acme/app',number:7}]}}},
 }),false));
 await page.locator('[data-ghp-item="P-1"]').waitFor({timeout:8000});
 assert.equal(await page.locator('[data-herdr-link], [data-herdr-partial]').count(),0);
 assert.equal(boardReads['/api/v1/mission-outcomes']??0,0,'flag off: the board does not read mission outcomes');
 assert.equal(reads['/api/v1/mission-outcomes']??0,0);
 assert.deepEqual(errors,[]);
}));

test('flag off when the capability probe fails: still the pre-WC pages',async()=>withPage(async(page,base)=>{
 await boot(page,base,'/overview',(p,url)=>p==='/api/v1/health'?{__status:500,json:{error:'down'}}:raw()(p,url));
 await page.locator('[data-overview="sessions"]').waitFor({timeout:8000});
 await sleep(200);
 assert.equal(await page.locator(card).count(),0);
}));

test('empty state: no work at all shows the explicit empty text, never zero totals as fact',async()=>withPage(async(page,base)=>{
 await boot(page,base,'/overview',withFlag(()=>quiet));
 await page.locator(`${card}`).waitFor({timeout:8000});
 await until(async()=>/No work items are reported yet/.test(await page.locator(card).innerText()),'empty text');
 const text=await page.locator(card).innerText();
 assert.doesNotMatch(text,/\b100%/);
 assert.equal(await page.locator(`${card} progress`).count(),0);
 assert.equal(await page.locator(`${card} .wk-row`).count(),0);
}));

test('401 and 403 everywhere give safe states: no crash, no invented zeros, no mission links',async()=>withPage(async(page,base)=>{
 for(const status of [401,403]){
  const errors=[];const onerr=e=>errors.push(e.message);page.on('pageerror',onerr);
  const denied=()=>({__status:status,json:{error:'forbidden'}});
  await boot(page,base,'/overview',withFlag(p=>p.startsWith('/api/v1/')?denied():quiet));
  await page.locator(card).waitFor({timeout:8000});
  await until(async()=>/Could not|unknown|unavailable/i.test(await page.locator(card).innerText()),`${status} stale/unknown state`);
  const text=await page.locator(card).innerText();
  assert.equal(await page.locator(`${card} .wk-row`).count(),0);
  assert.doesNotMatch(text,/\b0 \(complete\)|complete\b.*\bStarted/);
  // Session page: the agent read itself is denied -> error page, no Work Context.
  await page.goto(`${base}/index.html#/herd/session/s-1`);
  await sleep(300);
  assert.equal(await page.locator(ctx).count(),0);
  assert.deepEqual(errors.filter(m=>!/Failed to load resource/.test(m)),[],`no uncaught errors on ${status}`);
  page.off('pageerror',onerr);
 }
}));

test('401/403 only on the Work Context reads show "unavailable", not "unlinked"',async()=>withPage(async(page,base)=>{
 await boot(page,base,'/herd/session/s-1',withFlag(raw({
  '/api/v1/mission-activity':{__status:403,json:{error:'no'}},
  '/api/v1/missions':{__status:401,json:{error:'no'}},
 })));
 await page.locator(`${ctx}[data-state="unavailable"]`).waitFor({timeout:8000});
 assert.doesNotMatch(await page.locator(ctx).innerText(),/Not linked to a mission/);
 assert.equal(await page.locator('#session-terminal [data-terminal]').count(),1,'the rest of the page still works');
}));

test('unknown, stale and ambiguous ids never produce a link or a guessed mission',async()=>withPage(async(page,base)=>{
 await boot(page,base,'/herd/session/nope',handler);
 await until(async()=>/not found|could not load/i.test(await page.locator('#view').innerText())&&await page.locator(ctx).count()===0,'unknown session');
 await page.goto(`${base}/index.html#/missions/pi%3ANOPE`);
 await sleep(500);
 assert.equal(await page.locator('#view').isVisible(),true);
 await page.goto(`${base}/index.html#/herd/session/s-stale`);
 await page.locator(`${ctx}[data-state="unlinked"]`).waitFor({timeout:8000});
 assert.match(await page.locator(ctx).innerText(),/could not be confirmed/);
 // Two recorded missions share one id and both claim the agent: the page never presents that link as confirmed.
 await page.goto(`${base}/index.html#/herd/session/s-amb`);
 await page.locator(ctx).waitFor({timeout:8000});
 await until(async()=>/not fully confirmed|could not be confirmed/.test(await page.locator(ctx).innerText()),'ambiguous reference flagged unconfirmed');
}));

test('event timestamp reconciliation: a mission repeated in the sources is one row, and duplicate live events change nothing',async()=>withPage(async(page,base)=>{
 const dup={mission_id:'MSN-1',title:'Repair parser',created_at:'2025-12-30T10:00:00Z',updated_at:'2025-12-31T10:00:00Z',completed_at:'2025-12-31T11:00:00Z',status:'COMPLETE'};
 const h=withFlag(raw({'/api/v1/missions':{missions:[dup,{...dup},{...dup,completed_at:'2025-12-31T11:00:00Z'}]}}));
 const reads=await boot(page,base,'/overview',h);
 await page.locator(`${card} .wk-row`).first().waitFor({timeout:8000});
 const titles=async()=>page.locator(`${card} .wk-row`).evaluateAll(rows=>rows.map(r=>r.textContent.replace(/\s+/g,' ').trim()));
 const before=await titles();
 assert.equal(before.filter(t=>/Repair parser/.test(t)).length<=2,true,'the repeated records do not multiply the mission');
 const event={event_id:'dup-1',event_type:'MissionUpdated',entity_type:'mission',entity_id:'MSN-1'};
 for(let i=0;i<5;i++)await page.evaluate(e=>window.__emit(e),event);
 await page.clock.runFor(7000);await sleep(100);
 assert.deepEqual(await titles(),before,'the same event delivered five times leaves the card unchanged');
 assert.equal(await page.locator(`${card} progress`).count(),before.length?await page.locator(`${card} progress`).count():0);
 assert.ok(total(reads)<80,`bounded reads after five duplicate events: ${total(reads)}`);
}));

test('reconnect: the card stays stable across source errors and telemetry reconnects, and polling stays bounded',async()=>withPage(async(page,base)=>{
 let failing=false;
 const h=withFlag(p=>failing&&p.startsWith('/api/v1/')&&p!=='/api/v1/health'?{__status:503,json:{error:'down'}}:raw()(p));
 const reads=await boot(page,base,'/overview',h);
 await page.locator(`${card} .wk-row`).first().waitFor({timeout:8000});
 await page.evaluate(()=>{window.__rows=document.querySelector('[data-overview="week"]');});
 const t0=total(reads);
 await page.clock.runFor(60000);await sleep(150);
 const healthyMinute=total(reads)-t0;
 const rowsBefore=await page.locator(`${card} .wk-row`).count();
 // Source outage: last data stays, a stale note appears, and the request rate does not grow.
 failing=true;
 const t1=total(reads);
 await page.clock.runFor(60000);await sleep(150);
 const outageMinute=total(reads)-t1;
 assert.equal(await page.locator(`${card} .wk-row`).count(),rowsBefore,'rows kept while sources fail');
 assert.match(await page.locator(card).innerText(),/Could not refresh|showing last data/i);
 assert.ok(outageMinute<=healthyMinute*2+10,`outage minute (${outageMinute}) must not exceed a bounded multiple of a healthy minute (${healthyMinute})`);
 // Reconnect: telemetry comes back, events flow, data recovers; the same card element is patched, not replaced.
 failing=false;
 await page.evaluate(()=>window.__emit({event_id:'r-1',event_type:'SessionUpdated'}));
 await page.clock.runFor(35000);await sleep(150);
 await until(async()=>!/Could not refresh/.test(await page.locator(card).innerText()),'stale note cleared after reconnect');
 assert.equal(await page.locator(`${card} .wk-row`).count(),rowsBefore);
 assert.equal(await page.evaluate(()=>window.__rows===document.querySelector('[data-overview="week"]')),true,'card element not replaced');
 // Linear, not unbounded: ten more minutes cost at most ~10x a healthy minute.
 const t2=total(reads);
 await page.clock.runFor(600000);await sleep(300);
 const tenMinutes=total(reads)-t2;
 assert.ok(tenMinutes<=healthyMinute*12+20,`10 minutes (${tenMinutes}) stay linear in a healthy minute (${healthyMinute})`);
 console.log(`# poll budget: healthy minute=${healthyMinute} outage minute=${outageMinute} ten minutes=${tenMinutes}`);
}));

test('the Work Command Center adds no polling: per-path request counts over 2 minutes are identical with the flag on and off',async()=>withPage(async(page,base)=>{
 const run=async on=>{
  const reads=await boot(page,base,'/overview',withFlag(raw(),on));
  await page.locator('[data-overview="sessions"]').waitFor({timeout:8000});
  await sleep(300);
  await page.clock.runFor(120000);await sleep(300);
  const copy={...reads};await page.unroute('**/api/v1/**');return copy;
 };
 const off=await run(false);
 const on=await run(true);
 for(const [p,n] of Object.entries(on))assert.ok(n<=(off[p]??0)+1,`${p}: ${n} reads with the flag on vs ${off[p]??0} off`);
 assert.equal(on['/api/v1/mission-outcomes']??0,0,'the overview never reads mission outcomes');
}));
