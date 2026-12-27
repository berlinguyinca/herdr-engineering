// The live terminal dialog against a stub gateway: what is sent, what is refused, and what the person is told.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {withPage} from './helpers/fixture.mjs';
import {boot,until} from './helpers/live.mjs';

const GATEWAY='http://beast.test:29990',TERM='term_abc';
const SESSION={session_id:'s-1',host_id:'beast',status:'running',display_name:'<b>Parser</b> worker',updated_at:'2026-01-01T00:00:08Z',capabilities:{attach_terminal:true}};
const ATTACH={recommended:'local',host_id:'beast',terminal_id:TERM,gateway:GATEWAY,commands:[{form:'local',label:'Local',command:'herdr attach s-1'}]};
const api=attach=>p=>p==='/api/v1/sessions'?{sessions:[SESSION],total:1}:p==='/api/v1/sessions/s-1'?SESSION:p==='/api/v1/sessions/s-1/terminal'?attach:{};

// Every stream opened, with the client messages it received. onOpen decides what the stub answers.
async function stub(page,{access='control',whoami,onOpen}={}){
 const streams=[];
 await page.route(`${GATEWAY}/v1/whoami`,r=>whoami?whoami(r):r.fulfill({json:{user:'a',node:'n',access},headers:{'access-control-allow-origin':'*'}}));
 await page.routeWebSocket(/beast\.test/,ws=>{
  const s={url:new URL(ws.url()),binary:[],text:[],ws,closed:false};
  streams.push(s);
  ws.onMessage(m=>{if(typeof m==='string')s.text.push(JSON.parse(m));else s.binary.push(m.toString());});
  ws.onClose(()=>{s.closed=true;});
  if(onOpen?.(s,streams.length))return;
  ws.send(JSON.stringify({type:'ready'}));ws.send(JSON.stringify({type:'size',cols:120,rows:40}));ws.send(Buffer.from('hello pane'));
 });
 return streams;
}
const statusIs=(page,re)=>until(async()=>re.test(await page.locator('.lt__status').textContent()),`status ${re}`);
async function openFromAgentPage(page,base,attach=ATTACH){
 await boot(page,base,'/herd/session/s-1',api(attach));
 await page.locator('#session-terminal [data-terminal]').click();
}

test('the Terminal button opens a watch-only stream of that terminal, and the commands stay available',()=>withPage(async(page,base)=>{
 const streams=await stub(page);
 await openFromAgentPage(page,base);
 await statusIs(page,/^Watching$/);
 assert.equal(streams[0].url.pathname,`/v1/panes/${TERM}/terminal`);
 assert.equal(streams[0].url.search,'','no mode and no size: watching, at the size of the pane');
 assert.equal(await page.locator('.lt__title').textContent(),'<b>Parser</b> worker on beast');
 const [title,bar]=await page.evaluate(()=>['.lt__title','.lt__bar'].map((s,i)=>getComputedStyle(document.querySelector(s))[i?'backgroundColor':'color']));
 assert.equal(title,'rgb(230, 232, 238)','light text');assert.equal(bar,'rgb(31, 35, 43)','on a dark bar');
 await page.locator('.lt textarea').focus();
 await page.keyboard.type('rm');
 assert.deepEqual([streams[0].binary,streams[0].text],[[],[]],'watching sends nothing');
 await page.getByRole('button',{name:'Close',exact:true}).click();
 await until(()=>streams[0].closed,'stream closed');
 assert.match(await page.locator('#session-terminal').innerText(),/herdr attach s-1/);
 await page.locator('[data-live-terminal]').click();
 await until(()=>streams.length===2,'reopened from the panel');
 await page.evaluate(()=>{location.hash='#/settings';});
 await until(async()=>await page.locator('dialog.lt').count()===0,'leaving the page closes it');
 await until(()=>streams[1].closed,'and its stream');
}));

test('without a gateway the button only shows the commands',()=>withPage(async(page,base)=>{
 await openFromAgentPage(page,base,{...ATTACH,gateway:null});
 await page.locator('#session-terminal [data-copy]').waitFor();
 assert.equal(await page.locator('dialog.lt, [data-live-terminal]').count(),0);
}));

test('Type opens a control stream; a pane in use offers Take over, never takes it by itself',()=>withPage(async(page,base)=>{
 const streams=await stub(page,{onOpen:(s,n)=>{
  if(n!==2)return false;
  s.ws.send(JSON.stringify({type:'closed',reason:'already has an attached client; retry with --takeover'}));s.ws.close({code:1000});return true;}});
 await openFromAgentPage(page,base);
 await statusIs(page,/^Watching$/);
 await page.getByRole('button',{name:'Type',exact:true}).click();
 await statusIs(page,/Someone else is typing/);
 assert.equal(streams[1].url.searchParams.get('mode'),'control');assert.equal(streams[1].url.searchParams.get('takeover'),null);
 assert.ok(streams[0].closed,'the watching stream is not left open');
 await page.getByRole('button',{name:'Take over'}).click();
 await statusIs(page,/^Typing/);
 assert.equal(streams[2].url.searchParams.get('takeover'),'1');
 await page.keyboard.type('ls');
 await until(()=>streams[2].binary.join('')==='ls','typed');
 await page.locator('.lt__screen').hover();
 await page.mouse.wheel(0,-200);
 await until(()=>streams[2].text.some(m=>m.type==='scroll'&&m.direction==='up'&&m.lines>0),'scrolled');
 await page.evaluate(()=>{const d=new DataTransfer();d.setData('text/plain','x'.repeat(1024*1024+1));document.querySelector('.lt textarea').dispatchEvent(new ClipboardEvent('paste',{clipboardData:d,bubbles:true}));});
 await statusIs(page,/over 1 MiB and was not sent/);
 assert.equal(streams[2].binary.join(''),'ls');
}));

test('a device that may only watch gets no Type button; a revoked one is told why',()=>withPage(async(page,base)=>{
 const streams=await stub(page,{access:'observe'});
 await openFromAgentPage(page,base);
 await statusIs(page,/This device may not type/);
 assert.equal(await page.getByRole('button',{name:'Type',exact:true}).count(),0);
 streams[0].ws.close({code:4403});
 await statusIs(page,/access was revoked/);
 await page.getByRole('button',{name:'Reconnect'}).click();
 await until(()=>streams.length===2,'reconnected');
}));

const REFUSALS={
 'a refusal shows the gateway\'s reason':[r=>r.fulfill({status:403,json:{error:'this user or device is not allowed'},headers:{'access-control-allow-origin':'*'}}),/not allowed/],
 'an unreachable gateway says what to check':[r=>r.abort(),/no answer from .*tailnet/],
};
for(const [name,[whoami,message]] of Object.entries(REFUSALS))test(`${name}, and no stream is opened`,()=>withPage(async(page,base)=>{
 const streams=await stub(page,{whoami});
 await openFromAgentPage(page,base);
 await statusIs(page,message);
 assert.equal(streams.length,0);
}));
