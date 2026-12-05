// Freshness and health classification of a mission activity report.
const list = (value) => Array.isArray(value) ? value : [];
const records = (value) => list(value).filter(item => item && typeof item === 'object' && !Array.isArray(item));
const text = (value) => typeof value === 'string' ? value : '';
const human = (value) => text(value).replaceAll('_', ' ');

export function freshnessAt(p, received, now = Date.now()) {
  const f = p.freshness || {};
  const seconds = Number.isFinite(f.age_seconds) ? f.age_seconds + Math.max(0, now - received) / 1000 : Infinity;
  let state = seconds >= (f.disconnect_after_seconds ?? 120) ? 'disconnected' : seconds >= (f.stale_after_seconds ?? 30) ? 'stale' : 'live';
  if (p.connection === 'disconnected' || f.state === 'disconnected') state = 'disconnected';
  else if (f.state === 'stale' && state === 'live') state = 'stale';
  if (state === 'live' && (p.connection === 'updating' || f.state === 'updating')) state = 'updating';
  return { state, age: seconds };
}
export function missionHealth(a = {}, mission = {}) {
  // Lifecycle is authoritative after completion or a pause. Failed attempts
  // remain inspectable, but cannot override a running replacement worker.
  const status = text(mission.status).toUpperCase();
  if (status === 'COMPLETE') return 'complete';
  if (status === 'FAILED') return 'failed';
  if (status === 'CANCELED') return 'canceled';
  if (status === 'PAUSED' || status.startsWith('PAUSED_')) {
    return status === 'PAUSED' ? 'paused' : `paused: ${human(status.slice(7).toLowerCase())}`;
  }
  const ranks = ['failed', 'stalled', 'blocked', 'slow', 'waiting', 'active', 'complete'];
  const currentWorkers = records(a.workerDetails).filter(w =>
    !w.endedAt && ['running', 'waiting', 'stalled', 'blocked'].includes(w.state));
  const health = [a.health, ...currentWorkers.map(w => w.health || (w.state === 'running' ? 'active' : w.state))];
  return ranks.find(h => health.includes(h)) || 'unknown';
}
