// WC-004: Work Context model/render for the session page. Real code, no mocks.
import test from 'node:test';
import assert from 'node:assert/strict';
import { sessionContextModel, renderSessionContext } from './session-context.js';

const now = Date.parse('2026-11-04T12:00:00Z'), iso = ms => new Date(ms).toISOString();
const mission = (id, title) => ({mission_id: id, mission_key: id, title, status: 'active', updated_at: iso(now - 2000)});
const sess = (id, o = {}) => ({session_id: id, host_id: 'beast', status: 'running', updated_at: iso(now - 1000), ...o});
const model = (session, data = {}) => sessionContextModel({session, recorded: [], sessions: [session], received: now, now, ...data});

test('a session with an explicit mission key links to its parent mission through entityHref', () => {
  const s = sess('s-1', {mission_key: 'MSN-1'});
  const m = model(s, {recorded: [mission('MSN-1', 'Repair parser')]});
  assert.equal(m.state, 'linked');
  assert.equal(m.mission.title, 'Repair parser');
  assert.equal(m.mission.href, '#/missions/MSN-1');
  assert.match(renderSessionContext(m), /href="#\/missions\/MSN-1"/);
});

test('hostile titles are escaped everywhere', () => {
  const evil = '<img src=x onerror="window.__xss=1">';
  const s = sess('s-1', {mission_key: 'MSN-1'}), sib = sess('s-2', {mission_key: 'MSN-1', display_name: evil});
  const html = renderSessionContext(model(s, {recorded: [mission('MSN-1', evil)], sessions: [s, sib]}));
  assert.ok(!html.includes('<img'));
  assert.ok(html.includes('&lt;img'));
});

test('an ambiguous parent (two missions claim the bare id) is shown as not linked, never guessed', () => {
  const s = sess('s-1', {mission_id: 'M'});
  const a = {mission_id: 'M', mission_key: 'a:M', title: 'A', sessions: ['s-1']}, b = {mission_id: 'M', mission_key: 'b:M', title: 'B', sessions: ['s-1']};
  const m = model(s, {recorded: [a, b]});
  assert.equal(m.state, 'unlinked');
  assert.match(renderSessionContext(m), /Not linked to a mission/);
  assert.match(renderSessionContext(m), /could not be confirmed/);
});

test('a stale or unknown mission reference is unlinked, and a title match alone never links', () => {
  const s = sess('s-1', {mission_key: 'GONE', display_name: 'Repair parser'});
  const m = model(s, {recorded: [mission('MSN-1', 'Repair parser')]});
  assert.equal(m.state, 'unlinked');
  assert.equal(m.mission, undefined);
  const none = model(sess('s-9'), {recorded: [mission('MSN-1', 'Repair parser')]});
  assert.equal(none.state, 'unlinked');
  assert.match(renderSessionContext(none), /does not report a mission/);
});

test('sibling list excludes the session itself and links the others', () => {
  const s = sess('s-1', {mission_key: 'MSN-1'}), b = sess('s-2', {mission_key: 'MSN-1', display_name: 'Sibling B'}), c = sess('s-3', {display_name: 'Elsewhere'});
  const m = model(s, {recorded: [mission('MSN-1', 'T')], sessions: [s, b, c]});
  assert.deepEqual(m.siblings.map(x => x.id), ['s-2']);
  const html = renderSessionContext(m);
  assert.match(html, /href="#\/herd\/session\/s-2"/);
  assert.ok(!html.includes('Elsewhere'));
  assert.ok(!html.includes('href="#/herd/session/s-1"'));
});

test('loading and failed-source states do not claim "not linked"', () => {
  assert.match(renderSessionContext(null), /Loading work context/);
  const html = renderSessionContext(model(sess('s-1', {mission_key: 'X'}), {failed: ['missions']}));
  assert.match(html, /could not be read/);
  assert.ok(!html.includes('Not linked to a mission'));
});

test('the linked context has no progress or next-action rows, since no source reports them', () => {
  const html = renderSessionContext(model(sess('s-1', {mission_key: 'MSN-1'}), {recorded: [mission('MSN-1', 'T')]}));
  assert.ok(!html.includes('<progress'));
  assert.ok(!/next action/i.test(html));
});
