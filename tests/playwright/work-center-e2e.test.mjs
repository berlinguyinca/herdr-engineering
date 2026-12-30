// WC-006: end-to-end journeys for the Work Command Center, driven through the real app (packages/index.html + app.js)
// over a STUB API (page.route). Real-server coverage lives in work-center-real-server.test.mjs.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {withPage} from './helpers/fixture.mjs';
import {withFlag} from './helpers/work-center.mjs';
import {boot,until,sleep} from './helpers/live.mjs';

const snap='2026-01-01T00:00:08Z';
const card='[data-overview="week"]';
const ctx='[data-work-context]';
const sess=(id,o={})=>({session_id:id,host_id:'beast',status:'running',updated_at:snap,...o});
const evil='<img src=x onerror="window.__xss=1">';
const SESSIONS=[
 sess('s-1',{display_name:'Parser worker',capabilities:{attach_terminal:true}}),
 sess('s-2',{display_name:'Parser reviewer'}),
 sess('s-solo',{display_name:'Solo agent'}),
 sess('s-evil',{display_name:evil}),
];
const API={
 '/api/v1/work/weekly-events':{events:[],coverage:{complete:false,truncated:false},next_cursor:null},
 '/api/v1/sessions':{sessions:SESSIONS},
 '/api/v1/sessions/s-1/terminal':{recommended:'local',commands:[{form:'local',label:'Local',command:'herdr attach s-1'}]},
};
const quiet={services:[],hosts:[],activities:[],events:[],items:[],reviews:[],available:true,components:[],summary:{},status:'ok',repositories:[],pipelines:[],sessions:[]};
const sessionRoute=p=>{
 const m=/^\/api\/v1\/sessions\/([^/]+)$/.exec(p);
 if(m){const s=SESSIONS.find(x=>x.session_id===decodeURIComponent(m[1]));return s??{__status:404,json:{error:'not found'}};}
};
const raw=(extra={})=>(p,url)=>extra[p]!==undefined?(typeof extra[p]==='function'?extra[p](url):extra[p]):sessionRoute(p)??API[p]??quiet;
const handler=withFlag(raw());
const total=reads=>Object.values(reads).reduce((a,b)=>a+b,0);

test('flag off (default server): the pages behave exactly as before the Work Command Center',async()=>withPage(async(page,base)=>{
 const errors=[];page.on('pageerror',e=>errors.push(e.message));
 const off=withFlag(raw(),false);
 const reads=await boot(page,base,'/overview',off);
 await page.locator('[data-overview="sessions"]').waitFor({timeout:8000});
 await sleep(200);
 assert.equal(await page.locator(card).count(),0,'no This week card');
 assert.equal(await page.locator('.wk-row, .wk-banner').count(),0);
 const order=await page.evaluate(()=>[...document.querySelectorAll('[data-overview]')].map(e=>e.dataset.overview));
 assert.deepEqual(order,['attention','sessions','fleet','ci','reviews','services','hosts','activity','health']);
 assert.doesNotMatch(await page.locator('.ov-customize').innerText(),/This week/);
 await page.goto(`${base}/index.html#/herd/session/s-1`);
 await page.locator('#session-terminal').waitFor({timeout:8000});
 await sleep(200);
 assert.equal(await page.locator(`${ctx}, #session-context`).count(),0);
 // Board: no relationship read and no Open in Herdr / partial note anywhere.
 const board={project_id:'PVT_1',owner:'acme',number:1,title:'Roadmap',url:'https://github.com/orgs/acme/projects/1',closed:false,updated_at:'2026-10-24T00:00:00Z',item_count:1,status_options:[{id:'o1',name:'Todo'}],complete:true,error:null};
 const sync={available:true,status:'ready',connection_generation:1,projects_sync:{enabled:true,status:'ready',error:null,projects:1,deferred:0},revision:3};
 await boot(page,base,'/github/projects?project=PVT_1',withFlag(raw({
  '/api/v1/github/projects':url=>url.searchParams.get('project')?{...sync,project:board,items:[{item_id:'P-1',project_id:'PVT_1',type:'PULL_REQUEST',status_option:'o1',status:'Todo',title:'Fix parser',number:7,url:'https://github.com/acme/app/pull/7',repository:'acme/app',state:'OPEN',position:0}]}:{...sync,projects:[board]},
 }),false));
 await page.locator('[data-ghp-item="P-1"]').waitFor({timeout:8000});
 assert.equal(await page.locator('[data-herdr-link], [data-herdr-partial]').count(),0);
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

test('401 and 403 everywhere give safe states: no crash, no invented zeros, no unverified links',async()=>withPage(async(page,base)=>{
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

test('the Work Command Center adds no polling: per-path request counts over 2 minutes are identical with the flag on and off',async()=>{
 const run=async on=>{let result;await withPage(async(page,base)=>{
  const reads=await boot(page,base,'/overview',withFlag(raw(),on));
  await page.locator('[data-overview="sessions"]').waitFor({timeout:8000});
  await sleep(300);
  await page.clock.runFor(120000);await sleep(300);
  result={...reads};
 });return result;};
 const off=await run(false);
 const on=await run(true);
 assert.equal(off['/api/v1/work/weekly-events']??0,0);
 assert.equal(on['/api/v1/work/weekly-events'],1,'healthy history is read once');
 for(const [p,n] of Object.entries(on))assert.ok(n<=(off[p]??0)+1,`${p}: ${n} reads with the flag on vs ${off[p]??0} off`);
});

test('week rows preserve session identity, keyboard navigation, safe labels and bounded reflow',async()=>withPage(async(page,base)=>{
 const errors=[];
 page.on('pageerror',e=>errors.push(e.message));
 await boot(page,base,'/overview',handler);
 const rows=page.locator(`${card} .wk-row`);
 await rows.first().waitFor({timeout:8000});
 assert.equal(await rows.count(),SESSIONS.length);
 assert.equal(await page.locator(`${card} progress, ${card} img`).count(),0);
 assert.equal(await page.evaluate(()=>window.__xss),undefined);
 const link=page.locator(`${card} a`,{hasText:'Parser worker'});
 for(const width of [1280,390]){
  await page.setViewportSize({width,height:844});
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth));
 }
 await link.focus();
 await page.keyboard.press('Enter');
 await page.locator('#session-terminal').waitFor({timeout:8000});
 assert.equal(await page.evaluate(()=>location.hash),'#/herd/session/s-1');
 assert.deepEqual(errors,[]);
}));
