import test from 'node:test';
import assert from 'node:assert/strict';
import { weeklyActivity, weekWindow } from './work-week.js';
import { workSummaries } from './work-summary.js';

const LA = 'America/Los_Angeles';
const now = Date.parse('2026-11-04T20:00:00Z'); // Wed, in the week starting Mon 2026-11-02 PST
const item = (id, o = {}) => ({work_id: `session:${id}`, title: id, source: 'session', source_ref: id, session_ids: [], links: [], evidence: [], lifecycle: 'running', coverage: 'complete', ...o});
const week = (items, o = {}) => weeklyActivity({items, now, timeZone: LA, weekStartsOn: 1, ...o});

test('window is half-open in the zone, Monday start', () => {
  const w = weekWindow({now, timeZone: LA, weekStartsOn: 1});
  assert.equal(new Date(w.start).toISOString(), '2026-11-02T08:00:00.000Z');
  assert.equal(new Date(w.end).toISOString(), '2026-11-09T08:00:00.000Z');
});
test('DST spring-forward week is 167h and fall-back week is 169h', () => {
  const spring = weekWindow({now: Date.parse('2026-03-10T12:00:00Z'), timeZone: LA, weekStartsOn: 0});
  assert.equal(new Date(spring.start).toISOString(), '2026-03-08T08:00:00.000Z'); // Sun 00:00 PST
  assert.equal(new Date(spring.end).toISOString(), '2026-03-15T07:00:00.000Z'); // Sun 00:00 PDT
  assert.equal((spring.end - spring.start) / 3600e3, 167);
  const fall = weekWindow({now: Date.parse('2026-11-03T12:00:00Z'), timeZone: LA, weekStartsOn: 0});
  assert.equal(new Date(fall.start).toISOString(), '2026-11-01T07:00:00.000Z'); // Sun 00:00 PDT
  assert.equal(new Date(fall.end).toISOString(), '2026-11-08T08:00:00.000Z');
  assert.equal((fall.end - fall.start) / 3600e3, 169);
});
test('window containing now on the DST day itself', () => {
  const w = weekWindow({now: Date.parse('2026-03-08T12:00:00Z'), timeZone: LA, weekStartsOn: 0});
  assert.equal(new Date(w.start).toISOString(), '2026-03-08T08:00:00.000Z');
});
test('boundary instants: start inclusive, end exclusive', () => {
  const w = weekWindow({now, timeZone: LA, weekStartsOn: 1});
  const at = ms => new Date(ms).toISOString();
  const out = week([
    item('first', {started_at: at(w.start)}), item('before', {started_at: at(w.start - 1)}),
    item('last', {started_at: at(w.end - 1)}), item('after', {started_at: at(w.end)})]);
  assert.equal(out.started.count, 2);
});
test('DST fall-back: an event in the repeated hour lands once, by instant', () => {
  const n = Date.parse('2026-11-03T12:00:00Z');
  const out = weeklyActivity({items: [item('a', {started_at: '2026-11-01T08:30:00Z'}), item('b', {started_at: '2026-11-01T06:59:59Z'})], now: n, timeZone: LA, weekStartsOn: 0});
  assert.equal(out.started.count, 1);
});
test('started and finished are counted independently by timestamp', () => {
  const out = week([
    item('a', {started_at: '2026-10-20T00:00:00Z', completed_at: '2026-11-03T00:00:00Z', lifecycle: 'finished'}),
    item('b', {started_at: '2026-11-03T00:00:00Z'}),
    item('c', {started_at: '2026-11-03T01:00:00Z', completed_at: '2026-11-03T02:00:00Z', lifecycle: 'finished'})]);
  assert.equal(out.started.count, 2);
  assert.equal(out.finished.count, 2);
});
test('finished without a completion timestamp is unknown, never 0', () => {
  const out = week([item('a', {lifecycle: 'finished', updated_at: '2026-11-03T00:00:00Z'})]);
  assert.equal(out.finished.coverage, 'unknown');
  assert.equal(out.finished.count, null);
});
test('some finished items lacking timestamps make the total partial', () => {
  const out = week([item('a', {lifecycle: 'finished', completed_at: '2026-11-03T00:00:00Z'}), item('b', {lifecycle: 'finished'})]);
  assert.equal(out.finished.coverage, 'partial');
  assert.equal(out.finished.count, 1);
});
test('a present snapshot is never a complete history; historyComplete must be asserted', () => {
  const items = [item('a', {started_at: '2026-11-03T00:00:00Z'})];
  assert.equal(week(items).started.coverage, 'partial');
  assert.equal(week(items, {historyComplete: true}).started.coverage, 'complete');
  assert.equal(week([], {historyComplete: false}).started.coverage, 'unknown');
});
test('no started timestamps at all is unknown', () => {
  const out = week([item('a')]);
  assert.equal(out.started.coverage, 'unknown');
  assert.equal(out.started.count, null);
});
test('stale or unconfirmed sources make metrics partial even with history asserted', () => {
  const out = week([item('a', {started_at: '2026-11-03T00:00:00Z', coverage: 'unconfirmed', lifecycle: 'unconfirmed'})], {historyComplete: true});
  assert.equal(out.started.coverage, 'partial');
  assert.equal(out.open.coverage, 'partial');
});
test('open is a labelled snapshot and excludes finished/failed/unconfirmed', () => {
  const out = week([item('a'), item('b', {lifecycle: 'blocked'}), item('c', {lifecycle: 'finished'}), item('d', {lifecycle: 'failed'}), item('e', {lifecycle: 'unconfirmed'})]);
  assert.equal(out.open.count, 2);
  assert.equal(out.open.basis, 'snapshot');
  assert.equal(out.open.as_of, new Date(now).toISOString());
});
test('paused_quota needs evidenced reason; unevidenced is not counted as paused', () => {
  const evid = [{kind: 'quota_status', ref: 'x', timestamp: '2026-11-03T00:00:00Z'}];
  const out = week([item('a', {lifecycle: 'paused_quota', evidence: evid}), item('b', {lifecycle: 'paused_quota'}), item('c', {lifecycle: 'failed', evidence: evid})]);
  assert.equal(out.paused_quota.count, 1);
  assert.equal(out.paused_quota.coverage, 'partial');
  assert.equal(out.paused_quota.basis, 'snapshot');
});
test('attention_needed counts blocked/review and failed-in-window, not quota pauses', () => {
  const out = week([item('a', {lifecycle: 'blocked'}), item('b', {lifecycle: 'review'}), item('c', {lifecycle: 'paused_quota'}),
    item('d', {lifecycle: 'failed', failed_at: '2026-11-03T00:00:00Z'}), item('e', {lifecycle: 'failed', failed_at: '2026-09-01T00:00:00Z'})]);
  assert.equal(out.attention_needed.count, 3);
});
test('duplicate work items are counted once', () => {
  const a = item('a', {started_at: '2026-11-03T00:00:00Z'});
  const out = week([a, {...a}, {...a, evidence: [{kind: 'x', ref: 'y'}]}]);
  assert.equal(out.started.count, 1);
  assert.equal(out.open.count, 1);
});
test('conflicting duplicate timestamps degrade coverage to partial', () => {
  const out = week([item('a', {started_at: '2026-11-03T00:00:00Z'}), item('a', {started_at: '2026-11-03T05:00:00Z'})], {historyComplete: true});
  assert.equal(out.started.count, 1);
  assert.equal(out.started.coverage, 'partial');
});
test('invalid timestamps and zone-less strings are treated as missing', () => {
  const out = week([item('a', {started_at: 'not a date'}), item('b', {started_at: '2026-11-03T00:00:00'})]);
  assert.equal(out.started.coverage, 'unknown');
});
test('rejects an invalid time zone', () => {
  assert.throws(() => weekWindow({now, timeZone: 'Mars/Base', weekStartsOn: 1}), RangeError);
});

// ---- G1: server lifecycle events (GET /api/v1/work/weekly-events) ----
const ev = (kind, work_id, occurred_at, o = {}) => ({kind, work_id, source: 'session', entity_id: work_id.split(':').slice(1).join(':'), occurred_at, evidence: {ref: `ev-${kind}-${work_id}`, event_type: 'X'}, ...o});
const cov = (o = {}) => ({complete: false, horizon: '2026-10-01T00:00:00Z', truncated: false, reasons: ['r'], ...o});
const hist = (events, coverage = cov()) => ({events, coverage});

test('G1: server started/finished events supply real timestamps, including work no longer in the snapshot', () => {
  const out = week([item('live')], {serverHistory: hist([
    ev('started', 'session:live', '2026-11-03T10:00:00Z'),
    ev('started', 'session:gone', '2026-11-03T11:00:00Z'), ev('finished', 'session:gone', '2026-11-04T09:00:00Z'),
    ev('started', 'session:old', '2026-10-20T11:00:00Z'), ev('finished', 'session:old', '2026-11-03T12:00:00Z')])});
  assert.equal(out.started.count, 2);          // live + gone; old started last month
  assert.equal(out.finished.count, 2);         // gone + old
  assert.equal(out.started.coverage, 'partial');
  assert.equal(out.started.horizon, '2026-10-01T00:00:00.000Z');
});
test('G1: complete only when the server says complete, untruncated, and the horizon precedes the window', () => {
  const events = [ev('started', 'session:a', '2026-11-03T10:00:00Z')];
  const ok = week([item('a')], {serverHistory: hist(events, cov({complete: true}))});
  assert.equal(ok.started.coverage, 'complete');
  assert.equal(ok.finished.coverage, 'complete');
  for (const bad of [cov({complete: true, truncated: true}), cov({complete: true, horizon: '2026-11-05T00:00:00Z'}), cov({complete: true, horizon: null}), cov({complete: 'true'}), cov({complete: false})]) {
    assert.equal(week([item('a')], {serverHistory: hist(events, bad)}).started.coverage, 'partial', JSON.stringify(bad));
  }
});
test('G1: historyComplete:true from the caller alone never makes server-less data complete', () => {
  assert.equal(week([item('a', {started_at: '2026-11-03T10:00:00Z'})], {serverHistory: hist([], cov({complete: false})), historyComplete: true}).started.coverage, 'partial');
});
test('G1: duplicate events and snapshot + event for the same work count once', () => {
  const out = week([item('a', {started_at: '2026-11-03T10:00:00Z'})], {serverHistory: hist([
    ev('started', 'session:a', '2026-11-03T10:00:00Z'), ev('started', 'session:a', '2026-11-03T10:00:00Z'),
    ev('started', 'session:a', '2026-11-03T10:00:00Z', {evidence: {ref: 'other'}})])});
  assert.equal(out.started.count, 1);
});
test('G1: conflicting server timestamps for one item degrade to partial and keep the earliest', () => {
  const out = week([], {serverHistory: hist([ev('started', 'session:a', '2026-11-03T10:00:00Z'), ev('started', 'session:a', '2026-11-03T12:00:00Z')], cov({complete: true}))});
  assert.equal(out.started.count, 1);
  assert.equal(out.started.coverage, 'partial');
});
test('G1: DST fall-back week window decides membership by instant (server events)', () => {
  const n = Date.parse('2026-11-03T12:00:00Z');
  const out = weeklyActivity({items: [], now: n, timeZone: LA, weekStartsOn: 0, serverHistory: hist([
    ev('started', 'session:a', '2026-11-01T06:59:59Z'),   // 23:59:59 PDT Sat: previous week
    ev('started', 'session:b', '2026-11-01T07:00:00Z'),   // 00:00 PDT Sun: in
    ev('started', 'session:c', '2026-11-01T08:30:00Z'),   // repeated 01:30 PST hour: in, once
    ev('started', 'session:d', '2026-11-08T08:00:00Z')])}); // next week start: out
  assert.equal(out.started.count, 2);
});
test('G1: horizon in the middle of the week stays partial and exposes the horizon', () => {
  const out = week([], {serverHistory: hist([ev('started', 'session:a', '2026-11-04T10:00:00Z')], cov({complete: true, horizon: '2026-11-04T00:00:00Z'}))});
  assert.equal(out.started.coverage, 'partial');
  assert.equal(out.started.horizon, '2026-11-04T00:00:00.000Z');
});
test('G1: no server history (read failed) keeps the old partial behaviour and shows no horizon', () => {
  const out = week([item('a', {started_at: '2026-11-03T10:00:00Z'})], {serverHistory: null});
  assert.equal(out.started.coverage, 'partial');
  assert.equal(out.started.horizon, undefined);
});
test('G1: a successful read with no events is a bounded zero, not unknown', () => {
  const out = week([], {serverHistory: hist([])});
  assert.equal(out.started.count, 0);
  assert.equal(out.started.coverage, 'partial');
  assert.equal(out.finished.count, 0);
});
test('G1: malformed events are ignored (no title/shape guessing)', () => {
  const out = week([], {serverHistory: hist([null, 7, {kind: 'started'}, ev('started', 'session:a', 'not-a-date'), ev('started', 'session:b', '2026-11-03T10:00:00'), ev('bogus', 'session:c', '2026-11-03T10:00:00Z'), ev('started', 'session:ok', '2026-11-03T10:00:00Z')])});
  assert.equal(out.started.count, 1);
});
test('G1: server quota-pause event supplies evidence for a snapshot paused item', () => {
  const paused = item('q', {lifecycle: 'paused_quota'});
  const out = week([paused], {serverHistory: hist([ev('paused_quota', 'session:q', '2026-11-03T10:00:00Z')])});
  assert.equal(out.paused_quota.count, 1);
  assert.equal(out.paused_quota.unevidenced, 0);
});

test('G4: Monday, Sunday and Saturday starts are half-open local-midnight windows in a non-UTC zone', () => {
  const at = Date.parse('2026-11-04T12:00:00Z'); // Wed 04:00 PST
  const local = ms => new Date(ms).toLocaleString('en-CA', {timeZone: LA, hour12: false});
  for (const [ws, day] of [[1, '2026-11-02'], [0, '2026-11-01'], [6, '2026-10-31']]) {
    const w = weekWindow({now: at, timeZone: LA, weekStartsOn: ws});
    assert.match(local(w.start), new RegExp(`^${day}, 00:00:00`), `start ${ws}`);
    assert.equal(weekWindow({now: w.start, timeZone: LA, weekStartsOn: ws}).start, w.start, 'start inclusive');
    assert.equal(weekWindow({now: w.end - 1, timeZone: LA, weekStartsOn: ws}).start, w.start, 'last ms inside');
    assert.equal(weekWindow({now: w.end, timeZone: LA, weekStartsOn: ws}).start, w.end, 'end exclusive');
  }
});
test('G4: Saturday start across the fall-back change (Nov 1 2026, America/Los_Angeles) is 169h and DST-safe', () => {
  const w = weekWindow({now: Date.parse('2026-11-02T20:00:00Z'), timeZone: LA, weekStartsOn: 6});
  assert.equal(new Date(w.start).toISOString(), '2026-10-31T07:00:00.000Z');
  assert.equal(new Date(w.end).toISOString(), '2026-11-07T08:00:00.000Z');
});

test('weekly history ignores other event sources and counts each session once', () => {
  const at = '2026-11-03T10:00:00Z';
  const sessions = ['a','b','c'].map(session_id => ({session_id, status:'active', created_at:at}));
  const items = workSummaries({sessions, now});
  const events = [ev('started','other:x',at,{source:'other'}),ev('started','session:a',at)];
  assert.equal(week(items,{serverHistory:hist(events)}).started.count,3);
});

test('recovered failures and quota pauses use the latest episode without degrading coverage', () => {
  const events = ['failed','paused_quota'].flatMap(kind => [
    ev(kind,'session:a','2026-11-03T10:00:00Z',{evidence:{ref:'new-'+kind}}),
    ev(kind,'session:a','2026-10-31T12:00:00Z',{evidence:{ref:'old-'+kind}}),
  ]);
  const out = week([item('a',{lifecycle:'failed'})],{serverHistory:hist(events,cov({complete:true}))});
  assert.equal(out.attention_needed.count,1);
  assert.equal(out.started.coverage,'complete');
  assert.equal(out.finished.coverage,'complete');
});
