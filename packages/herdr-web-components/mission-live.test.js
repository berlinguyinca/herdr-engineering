import test from 'node:test';
import assert from 'node:assert/strict';
import { freshnessAt, missionHealth } from '../mission-live-view.js';
const now = Date.parse('2026-10-20T12:00:00Z');
const projection = {
  mission_key: 'pi:MSN-1', host_id: 'beast',
  mission: { id: 'MSN-1', title: 'Fix authentication', status: 'EXECUTING' },
  freshness: { state: 'live', age_seconds: 3, stale_after_seconds: 30, disconnect_after_seconds: 120 },
  activity: { health: 'active' },
};
test('freshness ages on the client and disconnection never implies stalled or crashed', () => {
  assert.equal(freshnessAt(projection, now, now + 30000).state, 'stale');
  assert.equal(freshnessAt(projection, now, now + 120000).state, 'disconnected');
  assert.equal(freshnessAt({ ...projection, connection: 'disconnected' }, now, now).state, 'disconnected');
});
test('mission lifecycle takes precedence over obsolete worker health', () => {
  for (const [status, expected] of [['COMPLETE', 'complete'], ['FAILED', 'failed'], ['CANCELED', 'canceled'], ['PAUSED_INFRASTRUCTURE', 'paused: infrastructure'], ['PAUSED', 'paused']]) {
    const activity = { health: 'stalled', workerDetails: [{ workerId: 'old-attempt', state: 'failed', health: 'failed', endedAt: '2026-10-20T11:00:00Z' }] };
    assert.equal(missionHealth(activity, { status }), expected, status);
  }
});
test('active mission health excludes finished attempts while preserving current stalls', () => {
  const activity = { health: 'active', workerDetails: [
    { workerId: 'old-failed', state: 'failed', health: 'failed' },
    { workerId: 'old-complete', state: 'completed', health: 'stalled' },
    { workerId: 'ended-running', state: 'running', health: 'failed', endedAt: '2026-10-20T11:00:00Z' },
    { workerId: 'retry', state: 'running', health: 'active' },
  ] };
  assert.equal(missionHealth(activity, projection.mission), 'active');
  activity.workerDetails.push({ workerId: 'current-stall', state: 'waiting', health: 'stalled' });
  assert.equal(missionHealth(activity, projection.mission), 'stalled');
  activity.health = 'failed';
  assert.equal(missionHealth(activity, projection.mission), 'failed');
});
