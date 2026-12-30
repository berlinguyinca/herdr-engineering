import test from 'node:test';
import assert from 'node:assert/strict';
import {sessionEntries, selectSessions, sessionReport, compactSessionRow} from '../sessions-view.js';

const now = Date.parse('2026-10-21T12:00:00Z');
test('session tabs follow explicit outcomes, retaining old and unknown reports in Unconfirmed', () => {
  const entries = sessionEntries([
    {session_id:'old',status:'active',updated_at:'2020-01-01'},
    {session_id:'unknown',status:'unrecognized'},
    {session_id:'closed',status:'closed'},
    {session_id:'stopped',status:'stopped'},
    {session_id:'failed',status:'crashed'},
  ]);
  assert.deepEqual(selectSessions(entries,{tab:'unconfirmed'}).map(e=>e.id).sort(),['old','unknown']);
  assert.deepEqual(selectSessions(entries,{tab:'finished'}).map(e=>e.id).sort(),['closed','stopped']);
  assert.equal(selectSessions(entries,{tab:'failed'})[0].id,'failed');
  assert.match(sessionReport(entries.find(e=>e.id==='old').record,now),/Last reported active/);
  assert.doesNotMatch(sessionReport(entries.find(e=>e.id==='old').record,now),/running|live/i);
});
test('search combines project, model, host and role without exposing process commands', () => {
  const entries=sessionEntries([{session_id:'a',updated_at:new Date().toISOString(),cwd:'/work/project/',model:'qwen3',agent_role:'planner',host_id:'beast',status:'active',cmdline:'secretcommand'}]);
  assert.equal(entries[0].project,'project');
  assert.equal(selectSessions(entries,{search:'project qwen beast planner',host:'beast'}).length,1);
  assert.equal(selectSessions(entries,{search:'secretcommand'}).length,0);
  assert.equal(selectSessions(entries,{host:'bender'}).length,0);
});
test('the workspace label comes from workspace_name, then workspace_id, and nothing else', () => {
  const entries = sessionEntries([
    {session_id:'named',workspace_name:'Desktop',workspace_id:'w1'},
    {session_id:'id-only',workspace_id:'w2'},
    {session_id:'none',status:'active'},
    {session_id:'legacy-key',title:'Desktop'},
  ], now);
  assert.equal(entries.find(e=>e.id==='named').workspace,'Desktop');
  assert.equal(entries.find(e=>e.id==='id-only').workspace,'w2');
  assert.equal(entries.find(e=>e.id==='none').workspace,'');
  // A retired workspace key is not a workspace label: no association lookup remains to resolve it.
  assert.equal(entries.find(e=>e.id==='legacy-key').workspace,'');
});
test('the catalog carries no retired association fields and no association links', () => {
  const [entry]=sessionEntries([{session_id:'s',workspace_id:'w1'}],now);
  const html=compactSessionRow(entry,now);
  assert.deepEqual([...html.matchAll(/href="([^"]+)"/g)].map(m=>m[1]),['#/herd/session/s','#/llm/session/s']);
  assert.match(html,/Workspace: w1/);
});
test('unrecognized association metadata cannot change the published session row', () => {
  const session={session_id:'s',status:'active'};
  const [entry]=sessionEntries([{...session,external_key:'archive:old',parent_id:'private'}],now);
  assert.equal(compactSessionRow(entry,now),compactSessionRow(sessionEntries([session],now)[0],now));
  const html=compactSessionRow(entry,now);
  assert.doesNotMatch(html,/not resolved/i);
  assert.match(html,/#\/herd\/session\/s/);
});
test('rows escape markup and encode exact IDs without putting commands in the catalog', () => {
  const [entry]=sessionEntries([{session_id:'pi:s/a?#"',agent_role:'<img onerror=x>',summary:'<script>bad</script>',cmdline:'TOKEN=secret',host_id:'host"',status:'active'}]);
  const html=compactSessionRow(entry,now);
  assert.match(html,/#\/herd\/session\/pi%3As%2Fa%3F%23%22/);
  assert.match(html,/&lt;img onerror=x&gt;/);
  assert.match(html,/&lt;script&gt;/);
  assert.doesNotMatch(html,/<script>|TOKEN=secret/);
});
test('malformed inputs are tolerated, but invalid records cannot create broken detail links', () => {
  assert.deepEqual(sessionEntries(null,null),[]);
  const entries=sessionEntries([null,5,[],{}, {session_id:3}, {session_id:'valid',agent_role:{x:1},cwd:['bad'],status:{state:'active'}}]);
  assert.equal(entries.length,1);
  assert.equal(entries[0].project,'Project not reported');
  assert.equal(entries[0].workspace,'');
  assert.match(sessionReport(entries[0].record,now),/Status unknown/);
  assert.doesNotMatch(compactSessionRow(entries[0],now),/\[object Object\]/);
});
test('report timestamps use last observation and never infer completion from age', () => {
  assert.match(sessionReport({status:'active',updated_at:'2026-10-21T11:59:50Z'},now),/10s ago/);
  assert.match(sessionReport({status:'active',updated_at:'invalid'},now),/report time unknown/);
  assert.match(sessionReport({status:'finished',updated_at:'2026-10-21T12:00:10Z'},now),/0ms ago/);
  assert.match(sessionReport({status:'active',stage:'closed'},now),/Last reported closed/);
  assert.match(sessionReport({stage:'failed'},now),/Last reported failed/);
  assert.match(sessionReport({status:'running',stage:'failed'},now),/Last reported running/);
});