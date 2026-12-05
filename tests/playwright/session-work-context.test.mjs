// WC-004: Work Context on the session page, driven through the real app over a stub API.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import {withPage} from './helpers/fixture.mjs';
import {withFlag} from './helpers/work-center.mjs';
import {boot,until,sleep} from './helpers/live.mjs';

const snap='2026-01-01T00:00:08Z';
const sess=(id,o={})=>({session_id:id,host_id:'beast',status:'running',updated_at:snap,...o});
const SESSIONS=[
 sess('s-1',{display_name:'Parser worker',mission_key:'pi:MSN-1',capabilities:{attach_terminal:true}}),
 sess('s-2',{display_name:'<img src=x onerror="window.__xss=1">',mission_key:'pi:MSN-1'}),
 sess('s-solo',{display_name:'Solo agent'}),
 sess('s-stale',{display_name:'Stale ref',mission_key:'pi:GONE'}),
];
const API={
 '/api/v1/missions':{missions:[]},
 '/api/v1/sessions':{sessions:SESSIONS},
 '/api/v1/sessions/s-1/terminal':{recommended:'local',commands:[{form:'local',label:'Local',command:'herdr attach s-1'}]},
};
const rawHandler=p=>{
 const m=/^\/api\/v1\/sessions\/([^/]+)$/.exec(p);
 if(m){const s=SESSIONS.find(x=>x.session_id===m[1]);return s??{__status:404,json:{error:'not found'}};}
 return API[p]??{services:[],hosts:[],activities:[],events:[],items:[],reviews:[],available:true,components:[],summary:{},status:'ok',repositories:[],pipelines:[]};
};
const ctx='[data-work-context]';

const handler=withFlag(rawHandler);
test('overview row opens the exact session, and browser back restores the overview address with its query',async()=>withPage(async(page,base)=>{
 await boot(page,base,'/overview?keep=1',handler);
 await page.locator('[data-overview="week"] .wk-row').first().waitFor({timeout:8000});
 await page.locator('[data-overview="week"] a',{hasText:'Solo agent'}).click();
 await until(async()=>(await page.evaluate(()=>location.hash))==='#/herd/session/s-solo','session route');
 await page.goBack();
 await until(async()=>(await page.evaluate(()=>location.hash))==='#/overview?keep=1','overview address restored');
 await page.locator('[data-overview="week"] .wk-row').first().waitFor({timeout:8000});
}));

test('unlinked and stale-reference sessions show the explicit unlinked state, no mission link',async()=>withPage(async(page,base)=>{
 await boot(page,base,'/herd/session/s-solo',handler);
 await page.locator(`${ctx}[data-state="unlinked"]`).waitFor({timeout:8000});
 assert.match(await page.locator(ctx).innerText(),/Not linked to a mission/);
 assert.equal(await page.locator(`${ctx} [data-mission-link]`).count(),0);
 await page.goto(`${base}/index.html#/herd/session/s-stale`);
 await page.locator(`${ctx}[data-state="unlinked"]`).waitFor({timeout:8000});
 assert.match(await page.locator(ctx).innerText(),/could not be confirmed/);
}));

test('an unknown session id gives the not-found page, not a Work Context',async()=>withPage(async(page,base)=>{
 await boot(page,base,'/herd/session/nope',handler);
 await until(async()=>(await page.locator('#view').innerText()).length>0&&await page.locator(ctx).count()===0&&/not found|could not load/i.test(await page.locator('#view').innerText()),'not found');
}));

