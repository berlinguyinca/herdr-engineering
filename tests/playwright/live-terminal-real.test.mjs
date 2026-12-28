// The live terminal end to end: this page, the real gateway and a real isolated Herdr. Skipped where they are missing.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import {spawn,spawnSync} from 'node:child_process';
import {withPage} from './helpers/fixture.mjs';
import {until} from './helpers/live.mjs';

const python=process.env.PYTHON||'python3';
const missing=process.platform!=='linux'?'needs Linux (127.0.0.2)'
 :spawnSync('herdr',['--version']).status!==0?'no herdr on PATH'
 :spawnSync(python,['-c','import aiohttp, herdr_engineering.terminal_gateway'],{cwd:path.resolve(import.meta.dirname,'../..')}).status!==0?'python lacks the terminal-gateway extra':false;

async function withGateway(run){
 await withPage(async(page,base)=>{
  const proc=spawn(python,[path.join(import.meta.dirname,'helpers/live_gateway.py'),base],{stdio:['pipe','pipe','inherit']});
  const exited=new Promise(resolve=>proc.once('exit',resolve));
  try{
   const line=await Promise.race([new Promise(resolve=>{let text='';proc.stdout.on('data',d=>{text+=d;if(text.includes('\n'))resolve(text);});}),
    exited.then(code=>{throw new Error(`gateway helper exited with ${code}`);})]);
   await run(page,base,JSON.parse(line));
  }finally{proc.stdin.end();await exited;}
 });
}
const rows=page=>page.evaluate(()=>[...document.querySelectorAll('.lt .xterm-rows > div')].map(r=>r.textContent.trimEnd()).join('\n'));
const shows=(page,text)=>until(async()=>(await rows(page)).includes(text),`"${text}" on screen`,15000);
const status=(page,text)=>until(async()=>(await page.locator('.lt__status').textContent()).startsWith(text),`status "${text}"`,15000);

test('watch, type, paste and stop on a real pane',{skip:missing,timeout:120000},()=>withGateway(async(page,base,{gateway,terminal_id})=>{
 const errors=[];
 page.on('pageerror',e=>errors.push(e.message));
 await page.setViewportSize({width:1100,height:700});
 await page.goto(`${base}/index.html#/settings`);
 await page.evaluate(async o=>{const m=await import('/live-terminal.js');await m.openLiveTerminal(o);},{gateway,terminalId:terminal_id,host:'beast',title:'Parser worker'});
 await status(page,'Watching');
 await page.keyboard.type('x');                                    // the Type button is not pressed: nothing may reach the pane
 await page.getByRole('button',{name:'Type',exact:true}).click();
 await status(page,'Typing');
 await page.keyboard.type('clear; echo A$((6*7))B; stty size\n');
 await shows(page,'A42B');
 assert.ok(!(await rows(page)).includes('command not found'),'the x typed while watching never arrived');
 const size=(await rows(page)).match(/^(\d+) (\d+)$/m);
 assert.ok(Number(size[1])>20&&Number(size[2])>100,`the pane took this screen's size, got ${size?.[0]}`);
 // A multi-line paste reaches a program that asked for paste marks as one paste, not as separate lines.
 await page.keyboard.type("clear; printf '\\033[?2004h'; cat -v\n");
 await until(async()=>!(await rows(page)).includes('A42B'),'cleared');
 await page.evaluate(()=>{const d=new DataTransfer();d.setData('text/plain','one\ntwo');document.querySelector('.lt textarea').dispatchEvent(new ClipboardEvent('paste',{clipboardData:d,bubbles:true}));});
 await shows(page,'^[[200~one');
 await page.keyboard.press('Escape');
 await page.getByRole('button',{name:'Up',exact:true}).click();
 await shows(page,'^[^[[A');
 assert.equal(await page.locator('dialog.lt').count(),1,'Esc goes to the terminal while typing');
 await page.getByRole('button',{name:/^Control, applies/}).click();
 await page.keyboard.type('c');                                    // Ctrl key of the key bar, then c
 await page.keyboard.type("printf '\\033[?2004l'; clear; echo Z$((9*11))Y\n");
 await shows(page,'Z99Y');
 if(process.env.LT_SHOT){await page.screenshot({path:`${process.env.LT_SHOT}-typing.png`});}

 // On a phone: everything typed stays inside the screen, and the pane is told the size that fits.
 await page.setViewportSize({width:390,height:844});
 await page.waitForTimeout(400);
 await page.keyboard.type('clear; stty size\n');
 await until(async()=>/^\d+ (3\d|4[0-5])$/m.test(await rows(page)),'a phone-sized pane',15000);
 assert.ok(await page.evaluate(()=>{const s=document.querySelector('.lt__screen');return s.scrollWidth<=s.clientWidth&&document.querySelector('.lt .xterm-screen').getBoundingClientRect().right<=innerWidth;}),'nothing is cut off at the right');
 if(process.env.LT_SHOT)await page.screenshot({path:`${process.env.LT_SHOT}-phone-typing.png`});
 await page.keyboard.type('clear; echo Z$((9*11))Y\n');
 await shows(page,'Z99Y');
 await page.keyboard.press('Control+Alt+q');
 await status(page,'Watching');
 await shows(page,'Z99Y');                                         // the watcher gets the whole desktop pane
 if(process.env.LT_SHOT)await page.screenshot({path:`${process.env.LT_SHOT}-phone.png`});
 await page.keyboard.press('Escape');
 await until(async()=>await page.locator('dialog.lt').count()===0,'Esc closes the dialog while watching');
 assert.deepEqual(errors,[]);
}));
