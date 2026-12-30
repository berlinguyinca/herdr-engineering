// WC-006: the Work Command Center against the REAL control-plane server (tests/playwright/server.py, in-memory repo).
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import {withPage} from './helpers/fixture.mjs';
import {until,sleep} from './helpers/live.mjs';

const REPO=path.resolve(import.meta.dirname,'..','..');
const PY=process.env.PYTHON||(fs.existsSync(path.join(REPO,'.venv','bin','python'))?path.join(REPO,'.venv','bin','python'):'python3');

async function startServer(env){
 const proc=spawn(PY,[path.join(REPO,'tests','playwright','server.py')],{env:{...process.env,BURST:'0',INSPECTOR_SEED:'0',CI_OFFLINE:'1',WEEKLY_SEED:'1',...env},stdio:['ignore','pipe','pipe']});
 const port=await new Promise((resolve,reject)=>{
  let buf='';const timer=setTimeout(()=>reject(new Error('server start timeout')),30000);
  proc.stdout.on('data',d=>{buf+=d.toString();const m=buf.match(/PORT=(\d+)/);if(m){clearTimeout(timer);resolve(Number(m[1]));}});
  proc.on('exit',c=>reject(new Error(`server exited early (${c})`)));
  proc.stderr.on('data',d=>process.stderr.write(`[srv] ${d}`));
 });
 return {proc,port,base:`http://127.0.0.1:${port}`};
}
const json=async(base,p)=>(await fetch(`${base}${p}`)).json();

async function withServer(env,run){
 const srv=await startServer(env);
 try{await withPage(async page=>run(page,srv.base));}
 finally{srv.proc.kill('SIGTERM');}
}

test('real server, flag ON: health advertises work_center_v1; weekly rows open real sessions',async()=>{
 await withServer({WORK_CENTER:'1'},async(page,base)=>{
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  const health=await json(base,'/api/v1/health?probe=1');
  assert.ok(health.capabilities.includes('work_center_v1'));
  const {sessions}=await json(base,'/api/v1/sessions');
  // Overview
  await page.goto(`${base}/index.html#/overview`);
  await page.locator('[data-overview="week"] .wk-row').first().waitFor({timeout:15000});
  const card=await page.locator('[data-overview="week"]').innerText();
  assert.match(card,/This week/);
  assert.match(card,/Partial data/,'real history is not proven, so the card says so');
  const rows=await page.locator('[data-overview="week"] .wk-row a').evaluateAll(a=>a.map(x=>x.getAttribute('href')));

  assert.ok(rows.length && rows.every(h=>sessions.some(s=>h==='#/herd/session/'+encodeURIComponent(s.session_id))));
  await page.locator('[data-overview="week"] .wk-row a').first().click();
  await page.locator('#session-terminal').waitFor({timeout:10000});
  assert.deepEqual(errors,[]);
 });
});

test('real server, flag OFF (the default): no capability, no This week card, no Work Context, no Open in Herdr',async()=>{
 await withServer({},async(page,base)=>{
  const health=await json(base,'/api/v1/health?probe=1');
  assert.ok(!health.capabilities.includes('work_center_v1'));
  await page.goto(`${base}/index.html#/overview`);
  await page.locator('[data-overview="sessions"]').waitFor({timeout:15000});
  await sleep(500);
  assert.equal(await page.locator('[data-overview="week"], .wk-row').count(),0);
  const {sessions}=await json(base,'/api/v1/sessions');
  await page.goto(`${base}/index.html#/herd/session/${encodeURIComponent(sessions[0].session_id)}`);
  await page.locator('#session-terminal').waitFor({timeout:15000});
  await sleep(500);
  assert.equal(await page.locator('[data-work-context]').count(),0);
  await page.route('**/api/v1/github/projects**',route=>route.fulfill({json:{available:true,status:'ready',projects:[],projects_sync:{enabled:true,status:'ready'},revision:1}}));
  await page.goto(`${base}/index.html#/github/projects`);
  await sleep(800);
  assert.equal(await page.locator('[data-herdr-link], [data-herdr-partial]').count(),0);
 });
});

test('G1 real server: Started/Finished come from real stored lifecycle events, coverage stays partial with a horizon',async()=>{
 await withServer({WORK_CENTER:'1',WEEKLY_SEED:'1'},async(page,base)=>{
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  const cardSel='[data-overview="week"]';
  const calls=[];
  page.on('request',r=>{if(r.url().includes('/api/v1/work/weekly-events'))calls.push(r.url());});
  await page.goto(`${base}/index.html#/overview`);
  await page.locator(`${cardSel} .wk-row`).first().waitFor({timeout:15000});
  await until(async()=>/history from/.test(await page.locator(cardSel).innerText()),'server history badge',15000);
  assert.equal(calls.length,1,'one weekly read for this load');
  // Read the same window the page asked for, straight from the real endpoint.
  const q=new URL(calls[0]).searchParams;
  const body=await json(base,`/api/v1/work/weekly-events?since=${encodeURIComponent(q.get('since'))}&until=${encodeURIComponent(q.get('until'))}&limit=500`);
  assert.equal(body.coverage.complete,false,'the server cannot prove emission, so never complete');
  assert.ok(body.coverage.horizon,'a horizon is reported');
  assert.equal(body.coverage.truncated,false);
  const distinct=kind=>new Set(body.events.filter(e=>e.kind===kind&&e.source==='session').map(e=>e.work_id));
  const startedIds=distinct('started'),finishedIds=distinct('finished');
  assert.ok(startedIds.size>=4,`seed has several started works: ${[...startedIds]}`);
  assert.equal(finishedIds.size,2,'completed and stopped sessions count independently of failures');
  const metric=async label=>Number((await page.locator(`${cardSel} .wk-metric`,{hasText:label}).locator('strong').innerText()).trim());
  assert.equal(await metric('Finished'),2);
  assert.equal(await metric('Started'),startedIds.size);
  const badge=await page.locator(`${cardSel} .wk-metric`,{hasText:'Started'}).innerText();
  assert.match(badge,/at least \d+ \(partial\) · history from \d{4}-\d{2}-\d{2}/);
  assert.doesNotMatch(badge,/complete/);
  await page.setViewportSize({width:1200,height:900});
  await page.locator(cardSel).screenshot({path:path.join(REPO,'.herdr-test/wc-g1-real-server-overview.png')});
  assert.deepEqual(errors.filter(m=>!/Failed to load resource/.test(m)),[]);
 });
});

test('G1 real server, flag OFF: the weekly endpoint is 404 and the page never asks for it',async()=>{
 await withServer({},async(page,base)=>{
  const calls=[];
  page.on('request',r=>{if(r.url().includes('/api/v1/work/'))calls.push(r.url());});
  const res=await fetch(`${base}/api/v1/work/weekly-events?since=2026-01-01T00:00:00Z&until=2026-01-08T00:00:00Z`);
  assert.equal(res.status,404);
  await page.goto(`${base}/index.html#/overview`);
  await page.locator('[data-overview="sessions"]').waitFor({timeout:15000});
  await sleep(500);
  assert.deepEqual(calls,[]);
 });
});

test('weekly history reconciles after the first activity request fails',async()=>{
 await withServer({WORK_CENTER:'1'},async(page,base)=>{
  let historyReads=0, activityReads=0;
  page.on('request',r=>{if(r.url().includes('/api/v1/work/weekly-events'))historyReads++;});
  await page.route('**/api/v1/activity*',route=>{
    if(++activityReads===1)return route.abort('failed');
    return route.continue();
  });
  await page.goto(`${base}/index.html#/overview`);
  await until(()=>historyReads===1 && activityReads===1,'initial outage');
  await until(()=>activityReads>=2,'activity recovery',12000);
  await until(()=>historyReads===2,'history reconciliation',2000);
 });
});
