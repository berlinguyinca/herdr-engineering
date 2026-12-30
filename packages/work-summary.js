// Agent reports grouped by host and session identity.
import { normalize, recordOutcome, recordVisibility } from './record-state.js';
import { entityHref } from './entity-links.js';

const text = v => typeof v === 'string' ? v.trim() : '';
const records = v => Array.isArray(v) ? v.filter(x => x && typeof x === 'object' && !Array.isArray(x)) : [];
// Match work_weekly._component. Only a separator between components is literal.
const identity = v => typeof v === 'string' ? v : '';
const component = value => encodeURIComponent(value).replaceAll('%3A', ':');
const stamp = v => text(v) || undefined;
const compact = o => Object.fromEntries(Object.entries(o).filter(([, v]) => v !== undefined && v !== null));
const link = (kind, id) => { const href = entityHref(kind, id); return href ? {kind, entity_id: String(id), href} : null; };
function sessionLifecycle(record, now) {
  const outcome = recordOutcome(record);
  if (outcome === 'failed' || outcome === 'finished') return outcome;
  if (recordVisibility(record, now) !== 'current') return 'unconfirmed';
  const status = normalize(record.status);
  if (status === 'paused_quota') return 'paused_quota';
  if (status === 'paused' || status.startsWith('paused_')) return 'paused';
  if (status === 'review') return 'review';
  return ['blocked','stalled'].includes(status) ? 'blocked' : 'running';
}
function paneRef(s) {
  const ref = {host_id: identity(s.host_id), herdr_session: text(s.herdr_session), pane_id: text(s.pane_id), terminal_id: text(s.terminal_id), session_id: identity(s.session_id)};
  return ref.host_id && ref.herdr_session && ref.terminal_id ? compact(Object.fromEntries(Object.entries(ref).map(([k, v]) => [k, v || null]))) : null;
}


export function workSummaries({sessions = [], now = Date.now()} = {}) {
  const idHosts = new Map(); // bare session_id -> distinct hosts, to detect ambiguous IDs
  for (const s of records(sessions)) if (identity(s.session_id)) idHosts.set(identity(s.session_id), new Set([...(idHosts.get(identity(s.session_id)) || []), identity(s.host_id)]));
  const seen = new Set(), standalone = [];
  for (const s of records(sessions)) {
    const id = identity(s.session_id);
    if (!id) continue;
    const sref = identity(s.host_id) ? `${component(s.host_id)}/${component(id)}` : component(id);
    if (seen.has(sref)) continue;
    seen.add(sref);
    const ambiguousId = idHosts.get(id).size > 1;
    const pane = paneRef(s);
    const lifecycle = sessionLifecycle(s, now);
    const timestamp = stamp(s.last_seen_at ?? s.updated_at);
    const evidence = [{kind:'session_report', ref:id, timestamp}];
    if (lifecycle === 'paused_quota') evidence.push({kind:'quota_status',ref:id,timestamp});
    standalone.push(compact({
      work_id: `session:${sref}`, title: text(s.display_name) || text(s.agent_role) || id, source: 'session', source_ref: id,
      session_ids: [id], pane_refs: pane ? [pane] : [], links: ambiguousId ? [] : [link('session', id)].filter(Boolean),
      lifecycle, evidence,
      started_at: stamp(s.started_at ?? s.created_at), updated_at: stamp(s.updated_at),
      unassociated: true, coverage: ambiguousId ? 'partial' : 'unconfirmed',
    }));
  }
  return standalone;
}
