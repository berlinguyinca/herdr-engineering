// WC-003: the "This week" card on #/overview, driven through the real app over a stub API.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import {withPage} from './helpers/fixture.mjs';
import {withFlag} from './helpers/work-center.mjs';
import {boot,until,sleep,T0} from './helpers/live.mjs';

const shots=path.resolve(import.meta.dirname,'../../.herdr-test');
const snap='2026-01-01T00:00:08Z';
const agent=(session_id,display_name,status='running',updated_at=snap)=>({session_id,display_name,host_id:'beast',status,updated_at});
const API={
 '/api/v1/sessions':{sessions:[agent('s-1','Repair parser'),agent('s-2','Stuck deploy','blocked'),agent('s-3','<img src=x onerror="window.__xss=1">hostile'),agent('s-solo','Solo agent')]},
};
const rawHandler=p=>API[p]??{services:[],hosts:[],activities:[],events:[],items:[],reviews:[],available:true,components:[],summary:{},status:'ok',repositories:[],pipelines:[]};
const card='[data-overview="week"]';

const handler=withFlag(rawHandler);
test('overview shows the This week card with honest coverage and measured progress only',async()=>withPage(async(page,base)=>{
 const errors=[];page.on('pageerror',e=>errors.push(e.message));
 await boot(page,base,'/overview',handler);
 await page.locator(`${card} .wk-row`).first().waitFor({timeout:8000});
 const text=await page.locator(card).innerText();
 assert.match(text,/This week/);
 assert.match(text,/Partial data/);
 assert.match(text,/snapshot/);
 assert.equal(await page.locator(`${card} progress`).count(),0,'activity alone supplies no percentage');
 assert.equal(await page.evaluate(()=>window.__xss),undefined,'hostile title did not execute');
 assert.equal(await page.locator(`${card} img`).count(),0);
 // Below Attention, and existing cards still render.
 const order=await page.evaluate(()=>[...document.querySelectorAll('[data-overview]')].map(e=>e.dataset.overview));
 assert.equal(order[0],'attention');assert.equal(order[1],'week');assert.ok(order.includes('sessions'));
 assert.deepEqual(errors,[]);
}));

test('a row opens the existing session routes in one click, by keyboard too',async()=>withPage(async(page,base)=>{
 await boot(page,base,'/overview',handler);
 await page.locator(`${card} .wk-row`).first().waitFor({timeout:8000});
 await page.locator(`${card} a`,{hasText:'Repair parser'}).click();
 await until(async()=>(await page.evaluate(()=>location.hash)).startsWith('#/herd/session/s-1'),'session route');
 await page.goBack();
 await page.locator(`${card} .wk-row`).first().waitFor({timeout:8000});
 const link=page.locator(`${card} a`,{hasText:'Solo agent'});
 await link.focus();
 assert.equal(await link.evaluate(el=>el===document.activeElement),true,'row link is keyboard focusable');
 await page.keyboard.press('Enter');
 await until(async()=>(await page.evaluate(()=>location.hash)).startsWith('#/herd/session/s-solo'),'session route');
}));

test('an unchanged refresh keeps the card and its focus, and a failing source shows a stale note',async()=>withPage(async(page,base)=>{
 let broken=false;
 await boot(page,base,'/overview',p=>p==='/api/v1/sessions'&&broken?{__status:500,json:{error:'down'}}:handler(p));
 await page.locator(`${card} .wk-row`).first().waitFor({timeout:8000});
 const link=page.locator(`${card} a`,{hasText:'Repair parser'});
 await link.focus();
 await page.clock.runFor(6000);await sleep(100);
 assert.equal(await link.evaluate(el=>el===document.activeElement),true,'focus survives refresh');
 broken=true;await page.clock.runFor(31000);
 await until(async()=>/Could not refresh agents/.test(await page.locator(card).innerText()),'stale note');
 assert.ok(await page.locator(`${card} .wk-row`).count()>0,'last data stays visible');
}));

test('desktop and mobile layouts: no horizontal scroll, screenshots saved',async()=>withPage(async(page,base)=>{
 await boot(page,base,'/overview',handler);
 await page.locator(`${card} .wk-row`).first().waitFor({timeout:8000});
 await page.setViewportSize({width:1200,height:900});
 await page.locator(card).screenshot({path:path.join(shots,'wc003-overview-week-desktop.png')});
 await page.setViewportSize({width:390,height:844});
 await sleep(100);
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth),true,'no horizontal scroll on mobile');
 await page.locator(card).screenshot({path:path.join(shots,'wc003-overview-week-mobile.png')});
}));

// ---- G1: server weekly history (stub API) ----
const ev=(kind,id,at,o={})=>({kind,work_id:`session:${id}`,source:'session',entity_id:id,occurred_at:at,evidence:{ref:`e-${kind}-${id}`,event_type:'X'},...o});
const WEEKLY='/api/v1/work/weekly-events';
const weeklyBody=(coverage={})=>({window:{interval:'[since,until)'},next_cursor:null,events:[
 ev('started','beast/s-1','2025-12-31T12:00:00Z'),
 ev('started','beast/s-2','2025-12-30T12:00:00Z'),
 ev('started','pi:GONE','2025-12-30T13:00:00Z'),ev('finished','pi:GONE','2025-12-31T13:00:00Z'),
 ev('started','pi:LAST-MONTH','2025-11-30T13:00:00Z')],
 coverage:{complete:false,horizon:'2025-12-01T12:00:00Z',truncated:false,reasons:['start events are written when the control plane first sees the work'],...coverage}});

test('G1: one weekly-events read per load feeds Started/Finished; partial shows the history horizon',async()=>withPage(async(page,base)=>{
 const calls=[];
 const h=withFlag((p,url)=>{if(p===WEEKLY){calls.push(url.searchParams.toString());return weeklyBody();}return rawHandler(p);});
 await boot(page,base,'/overview',h);
 await page.locator(`${card} .wk-row`).first().waitFor({timeout:8000});
 await until(async()=>/history from/.test(await page.locator(card).innerText()),'history badge');
 await page.clock.runFor(750); // Allow the live metric animation to reach the reported count.
 const started=page.locator(`${card} .wk-metric`,{hasText:'Started'});
 assert.match(await started.innerText(),/^3\s/);                                   // Three distinct starts in the supplied window.
 assert.match(await started.innerText(),/at least 3 \(partial\) · history from 2025-12-01/);
 assert.match(await page.locator(`${card} .wk-metric`,{hasText:'Finished'}).innerText(),/^1\s/);
 assert.match(await page.locator(`${card} .wk-banner`).innerText(),/stored start and finish events since 2025-12-01/);
 await page.clock.runFor(95000);await sleep(100);                                    // three poll cycles
 assert.equal(calls.length,1,'one read per overview load, no polling');
 const q=new URLSearchParams(calls[0]);
 assert.match(q.get('since'),/Z$/);assert.match(q.get('until'),/Z$/);assert.equal(q.get('limit'),'500');
 assert.equal(Date.parse(q.get('until'))-Date.parse(q.get('since')),7*86400e3,'a 7-day (DST-free) half-open window');
 await page.setViewportSize({width:1200,height:900});
 await page.locator(card).screenshot({path:path.join(shots,'wc-g1-overview-week-partial-desktop.png')});
 await page.setViewportSize({width:390,height:844});await sleep(100);
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth),true);
 await page.locator(card).screenshot({path:path.join(shots,'wc-g1-overview-week-partial-mobile.png')});
}));

test('G1: complete is shown only when the server says complete; a failed read keeps the snapshot-only partial card',async()=>withPage(async(page,base)=>{
 const h=withFlag((p)=>p===WEEKLY?weeklyBody({complete:true}):rawHandler(p));
 await boot(page,base,'/overview',h);
 await page.locator(`${card} .wk-row`).first().waitFor({timeout:8000});
 await until(async()=>/complete/.test(await page.locator(`${card} .wk-metric`,{hasText:'Started'}).innerText()),'complete badge');
 assert.match(await page.locator(`${card} .wk-metric`,{hasText:'Finished'}).innerText(),/complete/);
 assert.doesNotMatch(await page.locator(card).innerText(),/Started and Finished only count|stored start and finish events/);
 await page.locator(card).screenshot({path:path.join(shots,'wc-g1-overview-week-server-complete.png')});
}));
test('G1: failed weekly read falls back to the snapshot and says so',async()=>withPage(async(page,base)=>{
 await boot(page,base,'/overview',withFlag((p)=>p===WEEKLY?{__status:500,json:{error:'down'}}:rawHandler(p)));
 await page.locator(`${card} .wk-row`).first().waitFor({timeout:8000});
 await until(async()=>/weekly history could not be read/i.test(await page.locator(card).innerText()),'fallback note');
 assert.doesNotMatch(await page.locator(card).innerText(),/history from/);
 assert.match(await page.locator(`${card} .wk-metric`,{hasText:'Started'}).getAttribute('aria-label'),/partial|unknown/);
}));

// ---- G4: time zone and week start controls ----
const weekQuery=[];
const g4Handler=withFlag((p,url)=>{if(p===WEEKLY){weekQuery.push(url.searchParams.get('since'));return {events:[],coverage:{complete:false,horizon:'2025-12-01T00:00:00Z',truncated:false,reasons:['x']}};}return rawHandler(p);});
test('G4: zone and week start controls persist, re-render the card, re-read the window and survive reload',async()=>withPage(async(page,base)=>{
 weekQuery.length=0;
 await boot(page,base,'/overview',g4Handler);
 await page.locator(`${card} .wk-row`).first().waitFor({timeout:8000});
 assert.match(await page.locator(card).innerText(),/week starts Monday/i,'default unchanged');
 const before=weekQuery.length;
 await page.locator(`${card} [data-week-zone]`).selectOption('Pacific/Auckland');
 await page.locator(`${card} [data-week-start]`).selectOption('sunday');
 await until(async()=>/Pacific\/Auckland/.test(await page.locator(`${card} .ov-note`).last().innerText()),'zone shown');
 assert.match(await page.locator(card).innerText(),/week starts Sunday/i);
 assert.ok(weekQuery.length>before,'weekly window re-read after a change');
 assert.equal(await page.evaluate(()=>JSON.parse(localStorage.getItem('herdr.overview.week.v1')).timeZone),'Pacific/Auckland');
 await page.reload();
 await page.locator(`${card} [data-week-zone]`).waitFor({timeout:8000});
 assert.equal(await page.locator(`${card} [data-week-zone]`).inputValue(),'Pacific/Auckland');
 assert.equal(await page.locator(`${card} [data-week-start]`).inputValue(),'sunday');
}));
test('G4: an invalid stored zone is ignored and a blocked localStorage still renders the card',async()=>withPage(async(page,base)=>{
 await page.addInitScript(()=>{localStorage.setItem('herdr.overview.week.v1',JSON.stringify({timeZone:'Mars/Base',weekStart:'friday'}));});
 const errors=[];page.on('pageerror',e=>errors.push(e.message));
 await boot(page,base,'/overview',g4Handler);
 await page.locator(`${card} .wk-row`).first().waitFor({timeout:8000});
 assert.match(await page.locator(card).innerText(),/week starts Monday/i);
 assert.notEqual(await page.locator(`${card} [data-week-zone]`).inputValue(),'Mars/Base');
 // Storage that throws on every call: choice still applies for this page.
 await page.evaluate(()=>{Storage.prototype.setItem=()=>{throw new Error('full');};});
 await page.locator(`${card} [data-week-start]`).selectOption('saturday');
 await until(async()=>/week starts Saturday/i.test(await page.locator(card).innerText()),'saturday applied without storage');
 assert.deepEqual(errors,[]);
}));

// ---- G5: expansion, filter chips, row details ----
const manyApi={...API,'/api/v1/sessions':{sessions:[agent('a','First'),agent('b','Second'),agent('stale','No updates','active','2025-12-31T20:00:00Z'),
 ...Array.from({length:8},(_,i)=>agent(`G${i}`,`Calm ${i}`)),
 agent('STUCK','Stuck one','blocked'),
 agent('OLD','Old report','running','2025-12-31T20:00:00Z')]}};
const g5=withFlag(p=>manyApi[p]??rawHandler(p));
const rowsIn=(page,group)=>page.locator(`${card} ul[aria-label="${group} work"] .wk-row`);
test('G5: Show all / Show fewer expands one group past the cap, by keyboard, and keeps focus',async()=>withPage(async(page,base)=>{
 await boot(page,base,'/overview',g5);
 await rowsIn(page,'Active').first().waitFor({timeout:8000});
 assert.equal(await rowsIn(page,'Active').count(),5);
 const more=page.locator(`${card} [data-week-more="active"]`);
 assert.equal(await more.getAttribute('aria-expanded'),'false');
 const headline=await page.locator(`${card} .wk-metrics`).innerText();
 await more.focus();await page.keyboard.press('Enter');
 await until(async()=>(await rowsIn(page,'Active').count())>5,'expanded');
 assert.equal(await rowsIn(page,'Active').count(),11,'8 calm + 1 stuck + 2 sessions');
 const again=page.locator(`${card} [data-week-more="active"]`);
 assert.equal(await again.getAttribute('aria-expanded'),'true');
 assert.equal(await again.innerText(),'Show fewer');
 assert.equal(await again.evaluate(el=>el===document.activeElement),true,'focus stays on the toggle');
 assert.equal(await page.locator(`${card} .wk-metrics`).innerText(),headline,'headline counts unchanged');
 await page.keyboard.press('Space');
 await until(async()=>(await rowsIn(page,'Active').count())===5,'collapsed');
}));
test('G5: filter chips narrow rows, are aria-pressed, never change the counts, and keep Unconfirmed rows',async()=>withPage(async(page,base)=>{
 await boot(page,base,'/overview',g5);
 await rowsIn(page,'Active').first().waitFor({timeout:8000});
 const headline=await page.locator(`${card} .wk-metrics`).innerText();
 const chip=page.locator(`${card} [data-week-filter="attention"]`);
 assert.equal(await chip.getAttribute('aria-pressed'),'false');
 await chip.focus();await page.keyboard.press('Enter');
 await until(async()=>(await rowsIn(page,'Active').count())===1,'filtered to attention');
 assert.match(await rowsIn(page,'Active').first().innerText(),/Stuck one/);
 assert.equal(await page.locator(`${card} [data-week-filter="attention"]`).getAttribute('aria-pressed'),'true');
 assert.equal(await page.locator(`${card} [data-week-filter="attention"]`).evaluate(el=>el===document.activeElement),true,'focus kept');
 assert.equal(await page.locator(`${card} .wk-metrics`).innerText(),headline);
 assert.equal(await rowsIn(page,'Unconfirmed').count(),2,'both unconfirmed rows (stale report + inactive agent) still listed');
 assert.match(await page.locator(`${card} .wk-filter-note`).innerText(),/Unconfirmed work is always listed/);
 assert.equal(await page.locator(`${card} [data-week-more]`).count(),0,'no expand button for a short filtered list');
 await page.keyboard.press('Space');
 await until(async()=>(await rowsIn(page,'Active').count())===5,'filter cleared');
 await page.locator(`${card} [data-week-filter="paused"]`).click();
 await until(async()=>/No listed work matches this filter/.test(await page.locator(card).innerText()),'empty filter message');
 assert.equal(await page.locator(`${card} .wk-metrics`).innerText(),headline);
}));
test('G5: row details open by button with only existing fields and verified links',async()=>withPage(async(page,base)=>{
 await boot(page,base,'/overview',g5);
 await rowsIn(page,'Active').first().waitFor({timeout:8000});
 const row=page.locator(`${card} .wk-row`,{hasText:'Stuck one'});
 const btn=row.locator('[data-week-detail]');
 assert.equal(await btn.getAttribute('aria-expanded'),'false');
 await btn.focus();await page.keyboard.press('Enter');
 const d=row.locator('dl.wk-details');
 await d.waitFor({timeout:4000});
 assert.equal(await row.locator('[data-week-detail]').getAttribute('aria-expanded'),'true');
 const t=await d.innerText();
 assert.match(t,/Status\s+blocked/);assert.match(t,/Coverage\s+unconfirmed/);assert.match(t,/Evidence/);
 assert.doesNotMatch(t,/Next action|Repository|Owner/i);
 assert.equal(await d.locator('a[href^="#/herd/session/"]').count(),1);
 assert.equal(await row.locator('[data-week-detail]').evaluate(el=>el===document.activeElement),true);
 await page.keyboard.press('Enter');
 await until(async()=>(await row.locator('dl.wk-details').count())===0,'details closed');
}));
test('G5: narrow viewport has no horizontal scroll with chips, expansion and details open',async()=>withPage(async(page,base)=>{
 await boot(page,base,'/overview',g5);
 await rowsIn(page,'Active').first().waitFor({timeout:8000});
 await page.setViewportSize({width:360,height:800});
 await page.locator(`${card} [data-week-more="active"]`).click();
 await page.locator(`${card} [data-week-detail]`).first().click();
 await sleep(100);
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth),true,'no horizontal scroll at 360px');
 await page.locator(card).screenshot({path:path.join(shots,'wc-g5-overview-week-expanded-mobile.png')});
}));
test('G5: flag off shows no card, chips or details',async()=>withPage(async(page,base)=>{
 await boot(page,base,'/overview',withFlag(p=>manyApi[p]??rawHandler(p),false));
 await sleep(500);
 assert.equal(await page.locator('[data-week-filter],[data-week-more],[data-week-detail]').count(),0);
 assert.equal(await page.locator(card).count(),0);
}));

test('failed weekly history recovers on a later session refresh and then stays idle',async()=>withPage(async(page,base)=>{
 let calls=0;
 await boot(page,base,'/overview',withFlag((p,url)=>p===WEEKLY
  ? (++calls===1 ? {__status:503,json:{error:'down'}} : weeklyBody())
  : rawHandler(p,url)));
 await until(async()=>/weekly history could not be read/i.test(await page.locator(card).innerText()),'failed initial history');
 await page.clock.runFor(20000);
 assert.equal(calls,1);
 await page.clock.runFor(20000);
 await until(async()=>/history from/.test(await page.locator(card).innerText()),'recovered history');
 await page.clock.runFor(40000);
 assert.equal(calls,2);
}));

test('a stalled weekly read times out and recovers through session refresh',async()=>withPage(async(page,base)=>{
 let calls=0;
 await boot(page,base,'/overview',withFlag((p,url)=>p===WEEKLY
  ? (++calls===1 ? {__hang:true} : weeklyBody())
  : rawHandler(p,url)));
 await until(()=>calls===1,'first history read');
 await page.clock.runFor(16000);
 await until(async()=>/weekly history could not be read/i.test(await page.locator(card).innerText()),'bounded weekly read',2000);
 await page.clock.runFor(40000);
 await until(async()=>/history from/.test(await page.locator(card).innerText()),'history restored');
 assert.equal(calls,2);
}));

test('two finishes during a slow history read cause one follow-up and no cancellation',async()=>withPage(async(page,base)=>{
 let completed=0, calls=0, release;
 const delay=new Promise(resolve=>{release=resolve;});
 const first='2025-12-31T12:00:00Z';
 const failed=[];
 page.on('requestfailed',r=>{if(r.url().includes(WEEKLY))failed.push(r.url());});
 await boot(page,base,'/overview',withFlag(async(p,url)=>{
  if(p==='/api/v1/sessions')return {sessions:['one','two'].map((id,i)=>agent(id,id,i<completed?'completed':'running'))};
  if(p!==WEEKLY)return rawHandler(p,url);
  const current=++calls;
  if(current===1)await delay;
  const events=current===1?[]:['one','two'].map(id=>ev('finished','beast/'+id,first,{entity_id:id,host_id:'beast'}));
  return {events,coverage:{complete:false,truncated:false}};
 }));
 const rows=page.locator(`${card} .wk-row`);
 await until(async()=>calls===1 && await rows.count()===2,'initial rows');
 for(completed=1;completed<=2;completed++){
  await page.clock.runFor(5300);
  await until(async()=>await rows.count()===2-completed,'session snapshot changed');
 }
 assert.equal(calls,1);
 release();
 await until(async()=>calls===2 && await rows.count()===2,'both finished rows');
 await page.clock.runFor(10000);
 assert.equal(calls,2);
 assert.deepEqual(failed,[]);
}));

test('returning to the dashboard reconciles a finish even after the agent restarted',async()=>withPage(async(page,base)=>{
 let calls=0;
 await boot(page,base,'/overview',withFlag((p,url)=>p===WEEKLY
  ? {events:++calls===1?[]:[ev('finished','beast/s-1','2025-12-31T12:00:00Z',{entity_id:'s-1',host_id:'beast'})],coverage:{complete:false,truncated:false}}
  :rawHandler(p,url)));
 await until(()=>calls===1,'first read');
 await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));
 await page.clock.runFor(6000);
 await until(()=>calls===2,'resume history read',2000);
 await page.locator(`${card} [data-week-filter="finished"]`).click();
 await until(async()=>/Repair parser/.test(await page.locator(card).innerText()),'matching finish');
}));

test('visible polling picks up a finish between two running snapshots only once',async()=>withPage(async(page,base)=>{
 let finished=false,calls=0;
 await boot(page,base,'/overview',withFlag((p,url)=>{
  if(p==='/api/v1/activity')return {events:[{event_id:'heartbeat',entity_type:'host',event_type:'HostHeartbeat'},...(finished?[{event_id:'changed',entity_type:'session',entity_id:'s-1',event_type:'SessionUpdated',payload:{status:'completed'}}]:[])]};
  if(p!==WEEKLY)return rawHandler(p,url);
  calls++;
  return {events:finished?[ev('finished','beast/s-1','2025-12-31T12:00:00Z',{entity_id:'s-1',host_id:'beast'})]:[],coverage:{complete:false,truncated:false}};
 }));
 await until(()=>calls===1,'initial history');
 finished=true;
 await page.clock.runFor(10000);
 await until(()=>calls===2,'new activity reconciled',2000);
 await page.clock.runFor(20000);
 assert.equal(calls,2);
}));

test('a delayed first activity response can reveal a finish missing from the initial history',async()=>withPage(async(page,base)=>{
 let calls=0, release;
 const pending=new Promise(resolve=>{release=resolve});
 await boot(page,base,'/overview',withFlag(async(p,url)=>{
  if(p==='/api/v1/activity'){
   await pending;
   return {events:[{event_id:'stop',entity_type:'session',entity_id:'s-1',event_type:'SessionTerminated'}]};
  }
  if(p===WEEKLY)return {events:++calls===1?[]:[ev('finished','beast/s-1','2025-12-31T12:00:00Z',{entity_id:'s-1',host_id:'beast',evidence:{ref:'stop'}})],coverage:{complete:false,horizon:'2025-12-01T12:00:00Z'}};
  return rawHandler(p,url);
 }));
 await page.locator(`${card} .wk-row`).first().waitFor();
 await page.clock.runFor(1000);
 await until(async()=>/history from/.test(await page.locator(card).innerText()),'initial history');
 release();
 await until(()=>calls===2,'reconcile first activity response',2000);
}));

for (const size of [0,3,50]) test('a disjoint activity page ('+size+' visible events)  reconciles once without waiting for a visible status change',async()=>withPage(async(page,base)=>{
 let pageNumber=1, activityReads=0, histories=0;
 await boot(page,base,'/overview',withFlag((p,url)=>{
  if(p==='/api/v1/activity'){
   activityReads++;
   return {events:Array.from({length:pageNumber===1 ? size : 50},(_,i)=>({entity_id:'node',actor:{id:'actor-'+pageNumber},event_id:size===3?'shared-'+i:pageNumber+'-'+i,entity_type:'host',event_type:'HostHeartbeat'}))};
  }
  if(p===WEEKLY){histories++;return weeklyBody();}
  return rawHandler(p,url);
 }));
 await until(()=>activityReads===1&&histories===1,'first snapshot');
 await until(async()=>/history from/.test(await page.locator(card).innerText()),'history applied');
 pageNumber++;
 await page.clock.runFor(10000);
 await until(()=>histories===2,'rolling activity page',2000);
 await page.clock.runFor(15000);
 assert.equal(histories,2);
}));

test('a delayed initial feed with unrelated events reconciles once after history',async()=>withPage(async(page,base)=>{
 let calls=0,release;
 const waiting=new Promise(resolve=>{release=resolve});
 await boot(page,base,'/overview',withFlag(async(p,url)=>{
  if(p==='/api/v1/activity'){
   await waiting;
   return {events:[{actor:{id:'other'},event_id:'tick',entity_type:'host',event_type:'HostHeartbeat'}]};
  }
  if(p===WEEKLY){calls++;return weeklyBody();}
  return rawHandler(p,url);
 }));
 await page.locator(`${card} .wk-row`).first().waitFor();
 await page.clock.runFor(1000);
 await until(async()=>/history from/.test(await page.locator(card).innerText()),'initial weekly read');
 release();
 await until(()=>calls===2,'first activity baseline',2000);
 await page.clock.runFor(15000);
 assert.equal(calls,2);
}));

test('continuously empty activity pages recheck weekly history on a bounded schedule',async()=>withPage(async(page,base)=>{
 let calls=0;
 await boot(page,base,'/overview',withFlag((p,url)=>{
  if(p===WEEKLY){calls++;return weeklyBody();}
  if(p==='/api/v1/activity')return {events:[]};
  return rawHandler(p,url);
 }));
 await until(async()=>/history from/.test(await page.locator(card).innerText()),'first history');
 await page.clock.runFor(120000);
 assert.equal(calls,1);
 await page.clock.runFor(190000);
 await until(()=>calls===2,'bounded empty-page reconciliation',2500);
 await page.clock.runFor(10000);
 assert.equal(calls,2);
}));

test('feed rollovers during a history outage respect the retry deadline',async()=>withPage(async(page,base)=>{
 let reads=0,calls=0;
 await boot(page,base,'/overview',withFlag((p,url)=>{
  if(p==='/api/v1/activity') return {events:[{entity_type:'host',event_id:String(++reads),event_type:'HostHeartbeat'}]};
  if(p===WEEKLY){calls++;return {__status:503,json:{error:'down'}};}
  return rawHandler(p,url);
 }));
 await until(async()=>/weekly history could not be read/i.test(await page.locator(card).innerText()),'initial failure');
 await page.clock.runFor(25000);
 assert.ok(reads>1);
 assert.equal(calls,1);
 await page.clock.runFor(13000);
 await until(()=>calls===2,'bounded retry');
}));
