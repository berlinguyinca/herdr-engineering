// herdr-web-components — humanize raw control-plane events into readable
// "what happened, and why" sentences. Pure + node-testable (no DOM).
//
// The activity feed and per-entity event streams render raw event envelopes
// (event_type + JSON payload). This module turns those into a short headline and a description.

const KIND = {
  host: 'host',
  session: 'session',
  artifact: 'artifact',
  service: 'service',
  generic: 'event',
};


function roleOr(payload, fallback) {
  return payload?.agent_role || payload?.role || payload?.agent_kind
    || payload?.kind || fallback || 'agent';
}

// Map a control-plane event envelope to a human description.
// Returns { title, detail, kind, muted }. `muted` marks low-signal events
// (e.g. heartbeats) that the activity feed should de-emphasise.
export function describeEvent(event) {
  const p = event.payload || {};
  const name = p.host_name || p.title || p.name || p.model || '';
  const host = p.host_id || p.host_name || '';

  const context = workspaceLabel(p);
  switch (event.event_type) {
    case 'HostRegistered':
      return {
        kind: KIND.host,
        title: 'Host online',
        detail: `${p.host_name || event.entity_id} joined the fabric`
          + (p.tailnet_ip ? ` (${p.tailnet_ip})` : ''),
      };
    case 'HostHeartbeat':
      return {
        kind: KIND.host,
        title: 'Host heartbeat',
        detail: `${p.host_name || event.entity_id} reported healthy`,
        muted: true,
      };
    case 'HostUnavailable':
      return {
        kind: KIND.host,
        title: 'Host unavailable',
        detail: `${p.host_name || event.entity_id} stopped responding`,
      };


    case 'SessionStarted':
      return {
        kind: KIND.session,
        title: `${roleOr(p)} started`,
        detail: `${roleOr(p)} began working${context}`
          + (host ? ` on ${host}` : ''),
      };
    case 'SessionUpdated':
      return {
        kind: KIND.session,
        title: `${roleOr(p)} → ${p.status || 'active'}`,
        detail: `${roleOr(p)} is ${p.status || 'working'}${context}`,
      };
    case 'SessionTerminated':
      return {
        kind: KIND.session,
        title: `${roleOr(p)} stopped`,
        detail: `${roleOr(p)} stopped working${context}`,
      };

    case 'ServiceRegistered':
      return {
        kind: KIND.service,
        title: 'Service registered',
        detail: `${p.service_name || p.name || event.entity_id} at ${p.url || ''}`,
      };

    case 'ArtifactRegistered':
      return {
        kind: KIND.artifact,
        title: 'Artifact saved',
        detail: `${p.filename || 'artifact'} stored${context}`,
      };

    default:
      return {
        kind: KIND.generic,
        title: event.event_type || 'Event',
        detail: summarizePayload(p),
      };
  }
}

// Compact fallback summary of an arbitrary payload (no raw JSON dump).
function summarizePayload(p) {
  if (!p || typeof p !== 'object') return String(p ?? '');
  const parts = [];
  for (const [k, v] of Object.entries(p)) {
    if (v == null || v === '' || v === false) continue;
    if (typeof v === 'object') continue;
    parts.push(`${k}: ${v}`);
  }
  return parts.join(' · ') || '(no details)';
}

// A compact one-line summary for a session card. Shows what the session is
// doing (terminal title), where it runs, and its branch — hiding empty detail.
export function sessionSummary(session) {
  const role = session?.agent_role || 'agent session';
  const doing = session?.summary ? ` — ${session.summary}` : '';
  const branch = session?.branch ? ` [${session.branch}]` : '';
  const model = session?.model ? ` · ${session.model}` : '';
  const host = session?.host_id ? ` on ${session.host_id}` : '';
  const activity = (session?.messages || session?.tool_calls)
    ? ` · ${session.messages} msg / ${session.tool_calls} tool calls` : '';
  return `${role}${doing}${branch}${model}${workspaceLabel(session) ? ' ·' + workspaceLabel(session) : ''}${host}${activity}`;
}

function workspaceLabel(record) {
  const name = record?.workspace_name || record?.workspace_id;
  return name ? ` in “${name}”` : '';
}
