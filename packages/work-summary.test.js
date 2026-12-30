import test from 'node:test';
import assert from 'node:assert/strict';
import { workSummaries } from './work-summary.js';

const now = Date.parse('2026-11-04T12:00:00Z');
const agent = (session_id, changes = {}) => ({
  session_id, host_id: 'h', status: 'running', updated_at: new Date(now).toISOString(), ...changes,
});
const report = (...sessions) => workSummaries({now, sessions});

test('matching titles and shared folders do not merge different sessions', () => {
  const sessions = ['a','b','c'].map(id => agent(id, {display_name: 'Parser', cwd: '/code'}));
  const rows = report(...sessions, ...sessions);
  assert.deepEqual(rows.map(row => row.work_id), ['session:h/a','session:h/b','session:h/c']);
  assert.equal(rows[0].links[0].href, '#/herd/session/a');
  assert.equal(rows[0].evidence[0].kind, 'session_report');
});

test('ambiguous IDs count separately without a misleading link', () => {
  const rows = report(agent('s'), agent('s', {host_id:'other'}));
  assert.equal(rows.length, 2);
  for (const row of rows) {
    assert.equal(row.coverage, 'partial');
    assert.deepEqual(row.links, []);
  }
});

test('session links encode reserved characters and omit incomplete pane coordinates', () => {
  const [row] = report(agent('a/b?', {pane_id:'p'}));
  assert.equal(row.links[0].href, '#/herd/session/a%2Fb%3F');
  assert.deepEqual(row.pane_refs, []);
});

test('only complete coordinates support terminal attachment', () => {
  const [row] = report(agent('a', {herdr_session:'s', terminal_id:'t', pane_id:'p'}));
  assert.equal(row.pane_refs[0].terminal_id, 't');
});

test('stale reports cannot establish active or blocked status', () => {
  for (const status of ['blocked','running']) {
    const [row] = report(agent('a', {status, updated_at:'2020-01-01T00:00:00Z'}));
    assert.equal(row.lifecycle, 'unconfirmed');
  }
});

test('outcomes are independent of report freshness and do not invent end times', () => {
  for (const status of ['failed','finished']) {
    const [row] = report(agent('a', {status, updated_at:null}));
    assert.equal(row.lifecycle, status);
    assert.equal(row.completed_at, undefined);
  }
});

test('skip invalid records and retain session identity when host is missing', () => {
  const [row] = report(null, [], {}, agent('',{}), agent('x',{host_id:null}));
  assert.equal(row.work_id, 'session:x');
});

test('host and session components cannot collide with literal separators', () => {
  const rows = report(agent('a/b',{host_id:null}),agent('b',{host_id:'a'}),agent('a%2Fb',{host_id:null}),agent('c',{host_id:'a/b'}));
  assert.deepEqual(rows.map(r=>r.work_id),['session:a%2Fb','session:a/b','session:a%252Fb','session:a%2Fb/c']);
});

test('raw identities retain spaces in links, storage and deduplication',()=>{
 const rows=report(agent('s'),agent(' s'),agent('s',{host_id:'h '}),agent('x',{host_id:' h'}));
 assert.deepEqual(rows.map(r=>r.work_id),['session:h/s','session:h/%20s','session:h%20/s','session:%20h/x']);
 assert.equal(rows[1].links[0].href,'#/herd/session/%20s');
});
