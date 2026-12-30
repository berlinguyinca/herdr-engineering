// Read-only overview: lifecycle records and current telemetry are separate evidence.
import { escapeHtml as esc } from './herdr-web-components/util.js';
import { formatDuration } from './herdr-web-components/format.js';
import { normalize, recordOutcome, recordVisibility, reportFreshness } from './record-state.js';
import { serviceState, serviceScope } from './services-view.js';
import { integrationEntries, integrationTimestamp } from './integrations-view.js';
import { isCalm, snapshotText, animateChanges, loadingProgress } from './motion.js';
import { freshnessSources } from './freshness.js';
import { createResourcePoller } from './refresh-bus.js';
import { requestErrorDetail } from './dashboard-load-state.js';
import { morph, handOff } from './patch.js';
import { workSummaries } from './work-summary.js';
import { isOpen, needsAttention, weeklyActivity, weekWindow, withWeeklyEvidence } from './work-week.js';

const records = value => Array.isArray(value) ? value.filter(v => v && typeof v === 'object' && !Array.isArray(v)) : [];
const text = value => typeof value === 'string' ? value : '';
const short = (value, limit = 120) => {
  const compact = text(value).replace(/\s+/g, ' ').trim();
  return compact.length > limit ? `${compact.slice(0, limit)}…` : compact;
};
const human = value => text(value).toLowerCase().replaceAll('_', ' ');
const link = (path, label) => `<a href="${esc(path)}">${esc(label)}</a>`;
const stamp = value => Date.parse(value) || 0;
const recent = (a,b) => stamp(b.updated_at || b.last_seen) - stamp(a.updated_at || a.last_seen);
const countByOutcome = (list,now) => ({
  current:list.filter(item => recordVisibility(item,now) === 'current'),
  unconfirmed:list.filter(item => recordVisibility(item,now) === 'unconfirmed'),
  failed:list.filter(item => recordOutcome(item) === 'failed'),
  finished:list.filter(item => recordOutcome(item) === 'finished'),
});

export function overviewModel(data = {}, received = Date.now(), now = Date.now()) {
  const sessions = countByOutcome(records(data.sessions).sort(recent),now);
  const services = {current:0,unavailable:0,archived:0,unknown:0};
  for (const service of records(data.services)) if (serviceScope(service) === 'herdr') services[serviceState(service,now)]++;
  return {sessions,services,hosts:records(data.hosts).sort((a,b)=>text(a.host_name || a.host_id).localeCompare(text(b.host_name || b.host_id)))};
}

// A failed CI run only matters until a later run of the same repository and branch has passed.
const PASSED=['success','passed','finished','complete','completed'];
export function unresolvedCiFailures(entries) {
  const prOf=r=>/^refs\/pull\/(\d+)\//.exec(r.ref || '')?.[1] || '', passedAt=new Map(), key=r=>`${r.repository || ''}\u0000${prOf(r) ? `pr${prOf(r)}` : r.branch || ''}`, when=r=>integrationTimestamp(r.updated_at || r.created_at);
  for(const e of entries)if(PASSED.includes(String(e.record.state || e.record.status || '').toLowerCase()))passedAt.set(key(e.record),Math.max(passedAt.get(key(e.record)) || 0,when(e.record)));
  // The server marks runs of merged pull requests (pr_merged); failing that, a passing run on the default branch whose message names the pull request ("... (#123)") closes that PR's failures.
  const merged=new Set();
  for(const e of entries)if(PASSED.includes(String(e.record.state || e.record.status || '').toLowerCase()) && /^(main|master)$/.test(e.record.branch || ''))
    for(const m of String(e.record.message || e.record.title || '').matchAll(/\(#(\d+)\)/g))merged.add(`${e.record.repository || ''}#${m[1]}`);
  const pr=r=>/^refs\/pull\/(\d+)\//.exec(r.ref || '')?.[1] || (String(r.event || '')==='pull_request' ? /^(\d+)$/.exec(String(r.pull_request ?? ''))?.[1] : null);
  return entries.filter(e=>e.tab==='failed' && !((passedAt.get(key(e.record)) || 0) > when(e.record)) && !e.record.pr_merged && !merged.has(`${e.record.repository || ''}#${pr(e.record)}`));
}
const OVERVIEW_CARDS = ['week','sessions','fleet','ci','reviews','services','hosts','activity'];
// WC-006: without the work_center_v1 capability the overview has exactly the cards it had before the Work Command Center.
export const overviewCards = (workCenter = true) => workCenter ? OVERVIEW_CARDS : OVERVIEW_CARDS.filter(key => key !== 'week');
const CARD_LABELS = {week:'This week',fleet:'Fleet health',sessions:'Agents',ci:'CI builds',reviews:'Reviews',services:'HerdR services',hosts:'Hosts',activity:'Recent changes'};
const PREFERENCES_KEY = 'herdr.overview.layout.v1';
export function sanitizeOverviewPreferences(value, cards = OVERVIEW_CARDS) {
  const valid = value && typeof value === 'object' && !Array.isArray(value) ? value : {};
  const order = [...new Set((Array.isArray(valid.order) ? valid.order : []).filter(key=>cards.includes(key)))];
  return {order:[...order,...cards.filter(key=>!order.includes(key))],hidden:[...new Set((Array.isArray(valid.hidden) ? valid.hidden : []).filter(key=>cards.includes(key)))]};
}

// Attention is a projection of the same retained observations as the cards.
export function overviewAttention(data = {}, states = {}, received = Date.now(), now = Date.now()) {
  const model=overviewModel(data,received,now), items=new Map();
  const add=(key,severity,actionability,title,detail,href,updated,source)=>{
    const item={key,severity,actionability,title:short(title),detail:short(detail),href,updated:integrationTimestamp(updated),source};
    if(!items.has(key) || item.updated>items.get(key).updated)items.set(key,item);
  };
  for(const session of model.sessions.failed)if(session.session_id)add(`session:${session.session_id}`,'critical',1,session.display_name || session.title || session.agent_role || 'Failed agent','Agent reported failed',`#/herd/session/${encodeURIComponent(session.session_id)}`,session.updated_at || session.last_activity,'sessions');
  for(const kind of ['ci','reviews']) {
   const seen=new Set();
   const all=integrationEntries(data[kind],kind), open=kind==='ci'?new Set(unresolvedCiFailures(all)):null;
   for(const entry of all) {
    if(open && entry.tab==='failed' && !open.has(entry))continue;
    if(seen.has(entry.id))continue;
    seen.add(entry.id);
    if(entry.tab!=='failed' && entry.tab!=='changes')continue;
    const r=entry.record;
    add(`${kind}:${entry.id}`,entry.tab==='failed'?'critical':'warning',entry.tab==='changes'?1:2,r.title || r.repository || (kind==='ci'?`CI run #${r.run_number}`:'Review'),`${human(r.state || r.status || r.decision)}${r.repository ? ` · ${r.repository}` : ''}${kind==='ci'?` · Run #${r.run_number}`:''}`,kind==='ci'?`#/ci?tab=failed&repository=${encodeURIComponent(r.provider_repo_id ?? r.repository_id ?? r.repository ?? '')}&provider=${encodeURIComponent(r.provider_url || '')}&search=${encodeURIComponent(r.run_number ?? '')}`:`#/reviews?tab=${entry.tab}&search=${encodeURIComponent(r.review_id || r.id || '')}`,r.updated_at || r.created_at,kind);
   }
  }
  for(const service of records(data.services))if(serviceScope(service)==='herdr' && serviceState(service,now)==='unavailable' && service.service_id)add(`service:${service.service_id}`,'critical',2,service.service_name || service.service_id,'Service reported unavailable',`#/services/${encodeURIComponent(service.service_id)}`,service.updated_at,'services');
  for(const host of model.hosts)if(host.host_id && (['unavailable','offline','failed'].includes(host.status) || reportFreshness(host.last_seen || host.updated_at,now)!=='current'))add(`host:${host.host_id}`,'warning',0,host.host_name || host.host_id,'No recent healthy host report',`#/hosts/${encodeURIComponent(host.host_id)}`,host.last_seen || host.updated_at,'hosts');
  if(data.health && data.health.status!=='ok')add('health','critical',2,'Control plane needs attention',human(data.health.status) || 'Status unknown','#/topology',null,'health');
  if(Number.isFinite(data.fleet?.summary?.drifted) && data.fleet.summary.drifted>0)add('fleet:drift','warning',1,'Fleet versions differ',`${data.fleet.summary.drifted} tool or plugin versions differ across hosts`,'#/hosts?drift=1',null,'fleet');
  const sources=['sessions','services','hosts','ci','reviews','health','fleet'];
  const unavailable=sources.filter(key=>!states[key]?.loaded || states[key]?.error || data[key]?.stale || data[key]?.available===false || data[key]?.status==='partial' || data[key]?.partial===true);
  const severity={critical:0,warning:1};
  return {items:[...items.values()].sort((a,b)=>severity[a.severity]-severity[b.severity] || b.actionability-a.actionability || b.updated-a.updated || a.key.localeCompare(b.key)),complete:!unavailable.length,unavailable};
}

// The server derives the same items for every browser (design 2026-10-24). A server answer that loaded
// is the source of truth; before it loads, or when it fails, the browser projection above is the fallback.
const SERVER_RANK = {critical:0,warning:1,info:2};
export function serverAttention(body, now = Date.now()) {
  const items = records(body?.items).filter(item=>item.state==='open' && typeof item.key==='string').map(item=>({
    key:item.key, severity:SERVER_RANK[item.severity]===undefined ? 'info' : item.severity, title:short(item.title), detail:short(item.detail),
    href:/^#\/\S*$/.test(item.href || '') ? item.href : '#/attention', updated:Date.parse(item.first_seen) || 0, source:text(item.source), count:Number(item.count) || 1,
  })).sort((a,b)=>SERVER_RANK[a.severity]-SERVER_RANK[b.severity] || b.updated-a.updated || a.key.localeCompare(b.key));
  const unavailable = (Array.isArray(body?.unavailable) ? body.unavailable : []).map(text).filter(Boolean);
  return {items,complete:body?.partial!==true && !unavailable.length,unavailable,server:true,acknowledged:Number(body?.counts?.acknowledged) || 0,snoozed:Number(body?.counts?.snoozed) || 0};
}

const eventLabels = {
  SessionStarted:'Agent started', SessionTerminated:'Agent stopped', SessionFailed:'Agent failed',
  HostUnavailable:'Host unavailable', ArtifactRegistered:'Artifact saved',
  PlannotatorReviewCompleted:'Review completed', PlannotatorReviewFailed:'Review failed',
  CIPipelineFinished:'CI run finished', CIPipelineFailed:'CI run failed',
};
function eventLabel(event) {
  if (eventLabels[event.event_type]) return eventLabels[event.event_type];
  if (event.event_type === 'SessionUpdated') {
    const payload=event.payload || {};
    const outcome=recordOutcome({...payload,status:payload.to || payload.status});
    if (outcome === 'failed' || outcome === 'finished') return `Agent reported ${outcome}`;
  }
  return null;
}
export function meaningfulEvents(events) {
  return records(events).filter(e => eventLabel(e)).slice(0,8);
}
function ageMarkup(value, now, label = 'Report') {
  const valid = Number.isFinite(Date.parse(value));
  return valid ? `${label} <span data-overview-stamp="${esc(value)}">${esc(formatDuration(Math.max(0,now-Date.parse(value))))}</span> ago` : `${label} time unknown`;
}
const metric = (value, label, href) => `<a class="ov-metric" href="${esc(href)}"><strong>${value}</strong><span>${esc(label)}</span></a>`;
const empty = label => `<p class="ov-note">${esc(label)}</p>`;
const SOURCE_LABELS = {sessions:'Agents',services:'Services',hosts:'Hosts',fleet:'Fleet versions',activity:'Recent activity',health:'Control plane',ci:'CI',reviews:'Reviews',attention:'Attention'};
function availability(keys, states) {
  return keys.map(key => {
    const state = states[key];
    const label = SOURCE_LABELS[key];
    if (state?.error) {
      // One short line per card; the full reason (rate limit, request id) is in the tooltip rather than three lines of text.
      const detail = typeof state.error === 'string' ? state.error : 'Could not refresh.';
      const limited = /too many requests/i.test(detail);
      const short = limited ? 'Could not refresh (rate limited)' : 'Could not refresh';
      return `<p class="ov-warning ov-stale" role="status" title="${esc(`${label}: ${detail}`)}">↻ ${short} · ${state.loaded ? 'showing last data' : 'retrying'}</p>`;
    }
    if (!state?.loaded) return `<div data-skeleton aria-busy="true" role="status" aria-label="Loading ${esc(label.toLowerCase())}"><div class="hd-skeleton ov-skeleton" aria-hidden="true"></div>${loadingProgress(label.toLowerCase())}</div>`;
    return '';
  }).join('');
}
function historyLinks(base, counts) {
  return `<nav class="ov-history" aria-label="Agent history">${link(`#/${base}?tab=unconfirmed`,`${counts.unconfirmed.length} unconfirmed`)}${link(`#/${base}?tab=failed`,`${counts.failed.length} failed`)}${link(`#/${base}?tab=finished`,`${counts.finished.length} finished / closed`)}</nav>`;
}
// WC-003: "This week" card. Pure projection of workSummaries + weeklyActivity; it reads the data the overview already loads.
const WEEK_SOURCES = ['sessions'];
const LIFECYCLE_LABEL = {running:'running', blocked:'blocked', review:'in review', paused:'paused', paused_quota:'paused (quota)', finished:'finished', failed:'failed', unconfirmed:'unconfirmed'};
const NEEDS_ATTENTION = new Set(['blocked', 'stalled', 'review', 'failed']);
const WEEK_ROW_LIMIT = 5;
const browserZone = () => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'; } catch { return 'UTC'; } };
const validZone = zone => { if (typeof zone !== 'string' || !zone) return false; try { new Intl.DateTimeFormat('en-US', {timeZone: zone}); return true; } catch { return false; } };
// G4: unknown zones are rejected and the browser zone is used; UTC only if the browser zone itself is unusable.
export function userTimeZone(data = {}) {
  if (validZone(data.timeZone)) return data.timeZone;
  const zone = browserZone();
  return validZone(zone) ? zone : 'UTC';
}
const WEEK_STARTS = {monday: 1, sunday: 0, saturday: 6};
const WEEK_PREFS_KEY = 'herdr.overview.week.v1';
export const sanitizeWeekPreferences = value => {
  const v = value && typeof value === 'object' && !Array.isArray(value) ? value : {};
  return {timeZone: validZone(v.timeZone) ? v.timeZone : null, weekStart: typeof v.weekStart === 'string' && Object.hasOwn(WEEK_STARTS, v.weekStart) ? v.weekStart : 'monday'};
};
export function loadWeekPreferences(storage) {
  try { return sanitizeWeekPreferences(JSON.parse(storage.getItem(WEEK_PREFS_KEY) || 'null')); } catch { return sanitizeWeekPreferences(undefined); }
}
export function saveWeekPreferences(storage, prefs) {
  try { storage.setItem(WEEK_PREFS_KEY, JSON.stringify(sanitizeWeekPreferences(prefs))); } catch { /* The choice then lasts for this page only. */ }
}
export const userWeekStart = (data = {}) => sanitizeWeekPreferences({weekStart: data.weekStart}).weekStart;
// Row predicates mirror the headline metric rules in work-week.js; they only choose which rows to list.
const WEEK_FILTERS = {
  started: inWindow => item => inWindow(item.started_at),
  finished: inWindow => item => inWindow(item.completed_at),
  open: () => isOpen,
  paused: () => item => item.lifecycle === 'paused_quota',
  attention: inWindow => item => needsAttention(item) || (item.lifecycle === 'failed' && inWindow(item.failed_at)),
};
const FILTER_LABEL = {started: 'Started', finished: 'Finished', open: 'Open', paused: 'Quota-paused', attention: 'Needs attention'};
const weekGroup = item => item.lifecycle === 'paused' ? 'paused_other' : item.lifecycle === 'paused_quota' ? 'paused' : item.lifecycle === 'finished' || item.lifecycle === 'failed' ? 'completed' : item.lifecycle === 'unconfirmed' ? 'unconfirmed' : 'active';
// The server groups by session identity and decorates events with the current
// host. A cached response can predate reassignment. Retain events for sessions
// missing from the snapshot and never guess between duplicate identities.
function sessionHistory(sessions, history, stale) {
  if (!history) return null;
  const current = new Map();
  for (const item of sessions) {
    const id = item.source_ref;
    current.set(id, current.has(id) ? null : item.work_id);
  }
  let changed = false;
  const events = records(history.events).map(event => {
    const id = current.get(event.entity_id);
    if (!id || event.source !== 'session' || event.work_id === id) return event;
    changed = true;
    return {...event, work_id: id};
  });
  return {...history, events, coverage: stale || changed ? {...history.coverage,complete:false} : history.coverage};
}

export function weekCardModel(data = {}, states = {}, received = Date.now(), now = Date.now()) {
  const timeZone = userTimeZone(data), weekStart = userWeekStart(data);
  const loaded = WEEK_SOURCES.filter(key => states[key]?.loaded), missing = WEEK_SOURCES.filter(key => !states[key]?.loaded);
  const sessions = workSummaries({sessions: records(data.sessions), now});
  const evidence = sessionHistory(sessions, data.weeklyHistory, states.weekly?.error);
  const items = withWeeklyEvidence(sessions, evidence);
  const week = weeklyActivity({items, now, timeZone, weekStartsOn: WEEK_STARTS[weekStart], historyComplete: false, serverHistory: evidence ?? null});
  const start = Date.parse(week.window.start), end = Date.parse(week.window.end);
  const inWindow = value => { const ms = Date.parse(text(value)); return ms >= start && ms < end; };
  const filter = typeof data.weekFilter === 'string' && Object.hasOwn(WEEK_FILTERS, data.weekFilter) ? data.weekFilter : null;
  const groupFor = item => weekGroup(item) === 'completed' && !inWindow(item.completed_at)
      && !(item.lifecycle === 'failed' && inWindow(item.failed_at)) ? 'ended' : weekGroup(item);
  const visible = items.filter(item => {
    if (filter === 'started' && inWindow(item.started_at)) return true;
    const group = weekGroup(item);
    if (group === 'completed') return inWindow(item.completed_at) || (item.lifecycle === 'failed' && inWindow(item.failed_at));
    return true;
  });
  const rank = item => NEEDS_ATTENTION.has(item.lifecycle) ? 0 : 1;
  const sorted = [...visible].sort((a, b) => rank(a) - rank(b) || (Date.parse(b.updated_at || '') || 0) - (Date.parse(a.updated_at || '') || 0));
  // G5: a filter narrows the listed rows only. Headline counts come from `week` (untouched); the Unconfirmed group is never filtered,
  // because its state is unknown and a metric cannot rule it out.
  const keep = filter ? WEEK_FILTERS[filter](inWindow) : () => true;
  const expandedKeys = new Set(Array.isArray(data.weekExpanded) ? data.weekExpanded : data.weekExpanded instanceof Set ? [...data.weekExpanded] : []);
  const detailIds = new Set(Array.isArray(data.weekDetails) ? data.weekDetails : data.weekDetails instanceof Set ? [...data.weekDetails] : []);
  const groups = ['active', 'paused', 'paused_other', 'completed', 'ended', 'unconfirmed'].map(key => {
    const all = sorted.filter(item => groupFor(item) === key);
    const items = key === 'unconfirmed' ? all : all.filter(keep);
    const expanded = expandedKeys.has(key) && items.length > WEEK_ROW_LIMIT;
    return {key, items, total: all.length, expanded, shown: expanded ? items : items.slice(0, WEEK_ROW_LIMIT)};
  }).filter(group => group.total);
  const partial = missing.length > 0 || ['started', 'finished', 'open', 'paused_quota', 'attention_needed'].some(key => week[key].coverage !== 'complete');
  return {week, groups, filter, detailIds, timeZone, weekStart, loaded, missing, partial, total: items.length, history: Boolean(data.weeklyHistory), historyFailed: Boolean(states.weekly?.error)};
}
const dayIn = (iso, timeZone) => { try { return new Intl.DateTimeFormat('en-CA', {timeZone, year: 'numeric', month: '2-digit', day: '2-digit'}).format(new Date(iso)); } catch { return String(iso).slice(0, 10); } };
function weekMetric(label, m, timeZone = 'UTC') {
  const unknown = m.count === null, partial = m.coverage === 'partial';
  const value = unknown ? '—' : String(m.count);
  const horizon = partial && m.horizon ? ` · history from ${dayIn(m.horizon, timeZone)}` : '';
  const badge = unknown ? 'unknown' : partial ? `at least ${m.count} (partial)${horizon}` : 'complete';
  const full = `${label}: ${unknown ? 'unknown' : partial ? `at least ${m.count}, partial data` : m.count}${m.basis === 'snapshot' ? ', current snapshot' : ''}`;
  return `<div class="ov-metric wk-metric" role="group" aria-label="${esc(full)}"><strong>${esc(value)}</strong><span>${esc(label)}</span><small class="wk-badge" data-coverage="${esc(m.coverage)}">${esc(badge)}${m.basis === 'snapshot' ? ' · snapshot' : ''}</small></div>`;
}
function weekRow(item, m) {
  const href = item.links?.[0]?.href;
  const title = short(text(item.title) || text(item.source_ref) || 'Untitled work', 90);
  const sessions = item.session_ids?.length || 0;
  const progress = item.progress && Number.isFinite(item.progress.percent) ? Math.max(0, Math.min(100, Math.round(item.progress.percent))) : null;
  const attention = NEEDS_ATTENTION.has(item.lifecycle);
  return `<li class="ov-row wk-row" data-work-id="${esc(item.work_id)}"><div>${href ? `<a href="${esc(href)}">${esc(title)}</a>` : `<span class="wk-title">${esc(title)}</span>`}
    <p>Agent · ${sessions} ${sessions === 1 ? 'session' : 'sessions'}</p>
    ${progress === null ? '' : `<progress class="wk-progress" max="100" value="${progress}" aria-label="${esc(`Measured progress for ${title}: ${item.progress.label || `${progress}%`}`)}">${progress}%</progress><p>${esc(short(text(item.progress.label), 80))}</p>`}</div>
    <span class="ov-tag ${attention ? 'ov-alert' : ''}">${esc(LIFECYCLE_LABEL[item.lifecycle] || item.lifecycle)}<br>${detailToggle(item, m.detailIds.has(item.work_id))}</span>${m.detailIds.has(item.work_id) ? weekDetails(item, m.timeZone) : ''}</li>`;
}
const detailToggle = (item, open) => `<button type="button" class="hd-btn hd-btn--quiet hd-btn--sm wk-detail-toggle" data-week-detail="${esc(item.work_id)}" aria-expanded="${open}" aria-controls="wk-d-${esc(domId(item.work_id))}">${open ? 'Hide details' : 'Details'}</button>`;
const domId = value => encodeURIComponent(value);
const stampIn = (iso, timeZone) => { try { return new Intl.DateTimeFormat('en-CA', {timeZone, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false}).format(new Date(iso)); } catch { return String(iso); } };
// Only fields that exist on the WorkSummary: lifecycle, coverage, timestamps, evidence entries, links, session ids.
function weekDetails(item, timeZone) {
  const row = (label, value) => value ? `<dt>${esc(label)}</dt><dd>${value}</dd>` : '';
  const when = value => text(value) ? `<time datetime="${esc(value)}">${esc(stampIn(value, timeZone))} ${esc(timeZone)}</time>` : '';
  const links = (item.links || []).filter(l => l && l.href).map(l => `<a href="${esc(l.href)}">${esc(l.kind === 'session' ? `Session ${short(String(l.entity_id), 40)}` : cap(String(l.kind)))}</a>`).join(' · ');
  const evidence = (item.evidence || []).map(e => `${esc(human(e.kind) || e.kind)}${e.timestamp ? ` (${when(e.timestamp)})` : ''}`).join('; ');
  const terminal = item.pane_refs?.length ? 'A verified pane is recorded; open the session page for the copyable attach command.' : '';
  return `<dl class="wk-details" id="wk-d-${esc(domId(item.work_id))}">${row('Status', esc(LIFECYCLE_LABEL[item.lifecycle] || item.lifecycle))}${row('Coverage', esc(item.coverage || 'unknown'))}${row('Started', when(item.started_at))}${row('Finished', when(item.completed_at))}${row('Updated', when(item.updated_at))}${row('Evidence', evidence)}${row('Links', links)}${row('Terminal', esc(terminal))}</dl>`;
}
const chipBar = (active) => `<div class="wk-filters" role="group" aria-label="Filter listed work by metric">${Object.entries(FILTER_LABEL).map(([key, label]) => `<button type="button" class="hd-btn hd-btn--secondary hd-btn--sm wk-chip" data-week-filter="${key}" aria-pressed="${active === key}">${esc(label)}</button>`).join('')}</div>`;
const cap = word => word[0].toUpperCase() + word.slice(1);
function weekControls(zone, weekStart) {
  let zones = [];
  try { zones = typeof Intl.supportedValuesOf === 'function' ? Intl.supportedValuesOf('timeZone') : []; } catch { zones = []; }
  if (!zones.includes(zone)) zones = [zone, ...zones];
  return `<div class="wk-controls"><label>Time zone <select data-week-zone>${zones.map(z => `<option value="${esc(z)}"${z === zone ? ' selected' : ''}>${esc(z)}</option>`).join('')}</select></label> <label>Week starts <select data-week-start>${Object.keys(WEEK_STARTS).map(k => `<option value="${k}"${k === weekStart ? ' selected' : ''}>${cap(k)}</option>`).join('')}</select></label></div>`;
}
const GROUP_LABEL = {active:'Active', paused:'Paused by quota', paused_other:'Other pauses', completed:'Completed this week', ended:'Ended without a finish recorded this week', unconfirmed:'Unconfirmed'};
export function renderWeekCard(data = {}, states = {}, received = Date.now(), now = Date.now()) {
  const heading = '<div class="ov-heading"><h2 tabindex="-1">This week</h2></div>';
  const failed = WEEK_SOURCES.filter(key => states[key]?.error);
  const errors = failed.length ? `<p class="ov-warning ov-stale" role="status" title="${esc(failed.map(key => `${SOURCE_LABELS[key]}: ${states[key].error}`).join('; '))}">↻ Could not refresh ${esc(failed.map(key => SOURCE_LABELS[key].toLowerCase()).join(', '))} · ${WEEK_SOURCES.some(key => states[key]?.loaded) ? 'showing last data' : 'retrying'}</p>` : '';
  if (!WEEK_SOURCES.some(key => states[key]?.loaded)) {
    return `${heading}${errors}${failed.length ? '' : `<div data-skeleton aria-busy="true" role="status" aria-label="Loading this week"><div class="hd-skeleton ov-skeleton" aria-hidden="true"></div>${loadingProgress('this week')}</div>`}`;
  }
  const m = weekCardModel(data, states, received, now), w = m.week;
  const historyComplete = w.started.coverage === 'complete' && w.finished.coverage === 'complete';
  const historyNote = m.historyFailed && m.history ? 'History refresh failed. Showing the last available events while retrying. ' : historyComplete ? ''
    : m.history ? `History is read from stored start and finish events since ${w.started.horizon ? esc(dayIn(w.started.horizon, m.timeZone)) : 'the first stored event'}; work before that, or work the control plane never saw start or finish, is not counted, so Started and Finished are lower bounds. `
    : `${m.historyFailed ? 'The weekly history could not be read, so ' : ''}Started and Finished only count work with recorded timestamps in the current snapshot, so they are lower bounds. `;
  const banner = m.partial ? `<p class="ov-warning wk-banner" role="status">Partial data: ${m.missing.length ? `still waiting for ${esc(m.missing.map(key => SOURCE_LABELS[key].toLowerCase()).join(', '))}. ` : ''}${historyNote}${data.weeklyHistory?.coverage?.truncated ? 'More events are available. This view includes only the first page. ' : ''}Open, Quota-paused and Needs attention are snapshots of right now.</p>` : '';
  const count = group => group.items.length === group.total ? `${group.total}` : `${group.items.length} of ${group.total}`;
  const rows = m.groups.filter(group => group.items.length).map(group => `<h3 class="ov-sub">${GROUP_LABEL[group.key]} <span class="wk-count">(${count(group)})</span></h3><ul class="ov-list" aria-label="${esc(GROUP_LABEL[group.key])} work">${group.shown.map(item => weekRow(item, m)).join('')}</ul>${group.items.length > WEEK_ROW_LIMIT ? `<p class="ov-note wk-more">Showing ${group.shown.length} of ${group.items.length}. <button type="button" class="hd-btn hd-btn--quiet hd-btn--sm" data-week-more="${group.key}" aria-expanded="${group.expanded}">${group.expanded ? 'Show fewer' : `Show all ${group.items.length}`}</button></p>` : ''}`).join('');
  const filterNote = m.filter ? `<p class="ov-note wk-filter-note" role="status">Filter: ${esc(FILTER_LABEL[m.filter])}. It only narrows the rows below; the counts above are unchanged.${m.groups.some(group => group.key === 'unconfirmed') ? ' Unconfirmed work is always listed, because its state is not known.' : ''}</p>${m.groups.some(group => group.key !== 'unconfirmed' && group.items.length) ? '' : empty('No listed work matches this filter.')}` : '';
  return `${heading}${errors}
    <div class="ov-metrics wk-metrics">${weekMetric('Started', w.started, m.timeZone)}${weekMetric('Finished', w.finished, m.timeZone)}${weekMetric('Open', w.open)}${weekMetric('Quota-paused', w.paused_quota)}${weekMetric('Needs attention', w.attention_needed)}</div>
    ${banner}${chipBar(m.filter)}${filterNote}${rows || (m.filter ? '' : empty('No work items are reported yet.'))}
    ${weekControls(m.timeZone, m.weekStart)}
    <p class="ov-note">Week of ${esc(dayIn(w.window.start, m.timeZone))} (${esc(m.timeZone)}), week starts ${esc(cap(m.weekStart))}, counted from recorded timestamps.</p>`;
}

export function renderOverviewSection(section, data = {}, states = {}, received = Date.now(), now = Date.now(), { workCenter = true } = {}) {
  const model = overviewModel(data,received,now);
  if (section === 'attention') {
    const mode=states.attention===undefined ? 'browser' : states.attention.error ? 'fallback' : states.attention.loaded && data.attention ? 'server' : states.attention.disabled ? 'browser' : states.attention.loaded ? 'browser' : 'loading';
    if(mode==='loading')return `<div class="ov-heading"><h2 tabindex="-1">Attention</h2></div><div data-skeleton aria-busy="true" role="status" aria-label="Loading attention"><div class="hd-skeleton ov-skeleton" aria-hidden="true"></div>${loadingProgress('attention')}</div>`;
    const attention=mode==='server' ? serverAttention(data.attention,now) : overviewAttention(data,states,received,now),expanded=data.attentionExpanded===true,limit=3;
    const visible=expanded?attention.items:attention.items.slice(0,limit);
    return `<div class="ov-heading"><h2 tabindex="-1">Attention</h2><span class="ov-tag">${attention.items.length ? `${attention.items.length}${attention.complete?'':'+'}` : attention.complete?'0':'—'} ${attention.server?'open':'observed'} items</span></div>
      ${mode==='fallback' ? '<p class="ov-warning" role="status">The shared attention list could not be loaded, so this list is computed in this browser and may differ from the Attention page.</p>' : ''}
      ${attention.server ? `<p class="ov-note">${link('#/attention','Open the Attention page →')}${attention.acknowledged || attention.snoozed ? ` · ${attention.acknowledged} acknowledged, ${attention.snoozed} snoozed` : ''}</p>` : ''}
      ${!attention.complete ? `<p class="ov-warning" role="status">Partial coverage: ${esc(attention.unavailable.map(key=>CARD_LABELS[key] || {health:'Control plane'}[key] || key).join(', '))}. Loading, unavailable, or stale sources may contain more items; retained reports remain visible.</p>` : ''}
      ${attention.items.length>limit ? `<div class="ov-attention-controls"><span class="ov-note">Showing ${visible.length} of ${attention.items.length} observed items</span><button type="button" class="hd-btn hd-btn--secondary" data-attention-toggle aria-expanded="${expanded}" aria-controls="ov-attention-items">${expanded?'Show fewer':`Show all ${attention.items.length}`}</button></div>` : ''}
      ${attention.items.length ? `<ul id="ov-attention-items" class="ov-list ov-attention-list${expanded?' is-expanded':''}" aria-label="Attention items"${expanded?' tabindex="0"':''}>${visible.map(item=>`<li class="ov-row" data-attention-key="${esc(item.key)}"${attention.server?' data-attention-origin="server"':''}><div>${link(item.href,item.title)}<p>${esc(item.detail)}</p></div><span class="ov-tag ov-alert">${esc(item.severity)}${item.updated?`<br>${ageMarkup(new Date(item.updated).toISOString(),now)}`:''}</span></li>`).join('')}</ul>` : empty(attention.complete?'No attention items in the received reports.':'Attention is not yet fully known.')}`;
  }
  if (section === 'week') return workCenter ? renderWeekCard(data, states, received, now) : '';
  if (section === 'sessions') {
    const s = model.sessions;
    return `<div class="ov-heading"><h2>Agents</h2>${link('#/herd','All agents →')}</div>${availability(['sessions'],states)}${states.sessions?.loaded ? `
      <div class="ov-metrics">${metric(s.current.length,'Recently reported agents','#/herd?tab=current')}</div>
      <p class="ov-note">Open agents reported in the last 15 minutes. Older reports are available in Unconfirmed.</p>
      ${s.current.length ? `<ul class="ov-list">${s.current.slice(0,5).map(session=>`<li class="ov-row"><div>${link(`#/herd/session/${encodeURIComponent(session.session_id)}`,short(session.display_name || session.title || session.summary || session.agent_role || 'Agent'))}<p>${esc(short(session.cwd || session.branch || session.model || 'Workspace not reported'))}</p></div><span class="ov-tag">Last reported ${esc(human(session.status) || 'unknown')}<br>${esc(session.host_id || 'Host unknown')} · ${ageMarkup(session.last_activity || session.updated_at,now)}</span></li>`).join('')}</ul>` : empty('No recently reported open agents.')}
      ${s.current.length > 5 ? empty(`Showing 5 of ${s.current.length} current agents.`) : ''}${historyLinks('herd',s)}` : ''}`;
  }
  if (section === 'ci' || section === 'reviews') {
    const isCi=section==='ci', snapshot=data[section], entries=integrationEntries(snapshot,section);
    const current=entries.filter(e=>e.tab==='current'), attention=isCi?unresolvedCiFailures(entries):entries.filter(e=>e.tab==='changes');
    const ready=states[section]?.loaded;
    const title=isCi?'CI builds':'Plan and code reviews';
    return `<div class="ov-heading"><h2>${title}</h2>${link(`#/${section}`,isCi?'All CI →':'All reviews →')}</div>${availability([section],states)}${ready ? `
      ${isCi && snapshot.available===false && !entries.length ? `<p class="ov-warning">${esc(snapshot.status==='auth_error'?'Woodpecker authentication needs attention.':snapshot.status==='not_configured'?'Woodpecker is not configured.':'CI reports are unavailable.')}</p>` : `<div class="ov-metrics">${metric(current.length,isCi?'Queued / running / unknown':'Awaiting review',`#/${section}`)}${metric(attention.length,isCi?'Failed':'Changes requested',`#/${section}?tab=${isCi?'failed':'changes'}`)}</div>`}
      ${snapshot.stale ? '<p class="ov-warning">Showing stale reports. Open the catalog for connection details.</p>' : ''}
      ${current.length ? `<ul class="ov-list">${current.slice(0,2).map(e=>`<li class="ov-row"><div>${link(`#/${section}?search=${encodeURIComponent(e.record.repository || e.record.review_id || '')}`,short(e.record.title || e.record.repository || (isCi?'CI run':'Review')))}<p>${esc(isCi?`Run #${e.record.run_number} · ${e.record.branch || 'Branch not reported'}`:e.record.repository || 'Repository not reported')}</p></div><span class="ov-tag">${esc(human(e.record.state || e.record.status) || 'Status unknown')}</span></li>`).join('')}</ul>` : ''}
      ${isCi && attention.length ? `<h3 class="ov-sub">Latest failures</h3><ul class="ov-list">${attention.slice(0,2).map(e=>`<li class="ov-row"><div>${link(`#/ci?search=${encodeURIComponent(e.record.repository || '')}`,short(e.record.repository || e.record.title || 'CI run'))}<p>${esc(`Run #${e.record.run_number} · ${e.record.branch || 'Branch not reported'}`)}</p></div><span class="ov-tag ov-alert">${esc(human(e.record.state || e.record.status) || 'failed')}</span></li>`).join('')}</ul>` : ''}
      <p class="ov-note">${isCi?'Recent pipeline window; inspect steps, output and provider refresh progress.':'Review decisions and revision links stay with Plannotator.'}</p>` : ''}`;
  }
  if (section === 'services') {
    const s=model.services;
    return `<div class="ov-heading"><h2>HerdR services</h2>${link('#/services','Service catalog →')}</div>${availability(['services'],states)}${states.services?.loaded ? `
      <div class="ov-metrics">${metric(s.current,'Reported healthy','#/services')}</div>
      <p class="ov-note">${link('#/services?status=unavailable',`${s.unavailable} unavailable`)} · ${link('#/services?status=unknown',`${s.unknown} unconfirmed`)} · ${link('#/services?status=archived',`${s.archived} archived`)}. History remains in the catalog. ${link('#/local-services','Local services →')} · ${link('#/system-services','System services →')}</p>` : ''}`;
  }
  if (section === 'fleet') {
    const hosts=model.hosts, fleet=data.fleet || {}, sum=fleet.summary || {};
    const stale=hosts.filter(h => reportFreshness(h.last_seen || h.updated_at,now) !== 'current');
    const fresh=hosts.length-stale.length;
    return `<div class="ov-heading"><h2>Fleet health</h2>${link('#/hosts','Hosts and versions →')}</div>${availability(['hosts'],states)}${states.hosts?.loaded ? `
      <div class="ov-metrics">${metric(`${fresh} / ${hosts.length}`,'Hosts reporting now','#/hosts')}${metric(states.fleet?.loaded ? (sum.drifted ?? 0) : '—','Versions that differ','#/hosts?drift=1')}${metric(states.fleet?.loaded ? (sum.missing ?? 0) : '—','Not installed on a host','#/hosts?drift=1')}</div>
      ${stale.length ? `<p class="ov-warning">No recent report from ${stale.map(h=>esc(h.host_name || h.host_id)).join(', ')}.</p>` : ''}
      ${states.fleet?.loaded && !(fleet.hosts || []).length ? empty('No host has reported its tool and plugin versions yet.') : ''}` : ''}`;
  }
  if (section === 'hosts') {
    return `<div class="ov-heading"><h2>Hosts</h2>${link('#/hosts','All hosts →')}</div>${availability(['hosts'],states)}${states.hosts?.loaded ? `
      ${model.hosts.length ? `<ul class="ov-list">${model.hosts.slice(0,5).map(host=>`<li class="ov-row"><div>${link(`#/hosts/${encodeURIComponent(host.host_id)}`,short(host.host_name || host.host_id || 'Unnamed host'))}<p>${ageMarkup(host.last_seen || host.last_heartbeat || host.updated_at,now)}</p></div><span class="ov-tag">Last reported ${esc(human(host.status) || 'unknown')}</span></li>`).join('')}</ul>` : empty('No host reports received.')}
      <p class="ov-note">${model.hosts.length} hosts recorded. Report age shows how recently each host was observed.</p>` : ''}`;
  }
  if (section === 'activity') {
    const events=meaningfulEvents(data.events);
    return `<div class="ov-heading"><h2>Recent changes</h2>${link('#/activity','All activity →')}</div>${availability(['activity'],states)}${states.activity?.loaded ? events.length ? `<ul class="ov-list">${events.map(event=>{
      const payload=event.payload || {};
      const title=eventLabel(event);
      const name=payload.title || payload.filename || payload.host_name || payload.agent_role || '';
      return `<li class="ov-row"><div><strong>${esc(title)}</strong>${name ? `<p>${esc(short(name))}</p>` : ''}</div><span class="ov-tag">${ageMarkup(event.source_timestamp || event.timestamp || event.occurred_at,now,'Changed')}</span></li>`;
    }).join('')}</ul>` : empty('No lifecycle changes in the latest activity window. Routine telemetry is hidden here.') : ''}`;
  }
  if (section === 'health') {
    return `${availability(['health'],states)}${states.health?.loaded ? `<span>Control plane: ${esc(data.health?.status === 'ok' ? 'responding' : human(data.health?.status) || 'status unknown')}</span><span>Read-only refresh every 5 seconds</span>` : ''}`;
  }
  return '';
}

const styles = `<style>
.ov-sub{font-size:13px;margin:14px 0 0}.ov-stale{font-size:12px;margin:8px 0 0;color:var(--status-attention)}.ov-panel .ov-note,.ov-panel p.ov-note{font-size:12px;color:var(--text-muted);margin:8px 0 0}.ov-skeleton{height:58px;margin:10px 0}.ov-health .ov-skeleton{height:1em;width:16em;margin:0}.ov-snooze{margin-top:6px}.ov-intro,.ov-note{color:var(--text-secondary);font-size:13px;line-height:1.6}.ov-intro{max-width:75ch;margin:0 0 18px}.ov-layout{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;align-items:start}.ov-panel{min-width:0;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:16px;overflow-wrap:anywhere}.ov-panel[data-overview=sessions]{grid-column:span 2}.ov-panel[data-empty]{display:none}.ov-panel[data-overview=fleet]{grid-column:auto}.ov-heading{display:flex;justify-content:space-between;align-items:baseline;gap:12px;margin-bottom:12px}.ov-heading h2{font-size:17px;margin:0}.ov-heading>a{font-size:12px;white-space:nowrap}.ov-metrics{display:flex;flex-wrap:wrap;gap:10px;margin:10px 0}.ov-metric{display:flex;flex-direction:column;gap:4px;padding:9px 12px;background:var(--bg);border:1px solid var(--border-subtle);border-radius:var(--radius-sm);font-size:12px;color:var(--text);text-decoration:none}.ov-metric strong{font-size:23px;line-height:1.2}.ov-list{list-style:none;padding:0;margin:0}.ov-row{display:flex;justify-content:space-between;align-items:start;gap:14px;padding:9px 0;border-top:1px solid var(--border-subtle);font-size:13px;line-height:1.45}.ov-row>div{min-width:0;flex:1}.ov-row>div>a{font-weight:600;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}.ov-row p{margin:3px 0 0;color:var(--text-secondary);font-size:12px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}.ov-tag{font-size:12px;color:var(--text-secondary);max-width:45%;text-align:right}.ov-alert,.ov-warning{color:var(--status-attention)}.ov-warning{font-size:12px;line-height:1.6}.ov-history{display:flex;flex-wrap:wrap;gap:14px;border-top:1px solid var(--border-subtle);padding-top:10px;margin-top:10px;font-size:12px}.ov-health{display:flex;flex-wrap:wrap;gap:16px;color:var(--text-secondary);font-size:12px;margin:18px 0}.ov-health p{margin:0}
@media(min-width:2200px){.ov-layout{grid-template-columns:repeat(4,minmax(0,1fr))}.ov-panel[data-overview=sessions],.ov-panel[data-overview=hosts],.ov-panel[data-overview=activity]{grid-column:span 2}}
@media(max-width:1180px){.ov-layout{grid-template-columns:repeat(2,minmax(0,1fr))}.ov-panel[data-overview=sessions]{grid-column:1/-1;grid-row:auto}}
@media(max-width:960px){.ov-layout{grid-template-columns:minmax(0,1fr)}.ov-panel[data-overview=sessions]{grid-column:auto}.ov-panel{padding:14px}.ov-row{gap:10px}.ov-tag{max-width:42%}.ov-metric{padding:9px}.ov-metrics{gap:8px}.ov-heading{gap:8px}}
.ov-attention{margin-bottom:16px}.ov-attention-list{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,340px),1fr));gap:0 24px}.ov-attention-list.is-expanded{max-height:min(60vh,560px);overflow:auto;overscroll-behavior:contain;scrollbar-gutter:stable}.ov-attention-controls{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:8px}.ov-attention-controls button:focus-visible,.ov-attention-list:focus-visible{outline:2px solid var(--accent);outline-offset:3px}.ov-panel[hidden]{display:none}.ov-customize{margin:0 0 16px;font-size:13px}.ov-customize>summary{cursor:pointer;width:fit-content;padding:8px 0}.ov-control-row{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:8px 0}.ov-control-row strong{min-width:145px}.ov-customize button:focus-visible,.ov-customize summary:focus-visible{outline:2px solid var(--accent);outline-offset:3px}.ov-layout:has(>[hidden]){grid-template-columns:repeat(auto-fit,minmax(min(100%,360px),1fr))}.ov-layout:has(>[hidden])>.ov-panel{grid-column:auto}
@media(max-width:960px){.ov-layout:has(>[hidden]){grid-template-columns:minmax(0,1fr)}.ov-control-row{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));padding-bottom:8px;border-bottom:1px solid var(--border)}.ov-control-row strong{grid-column:1/-1}}
.wk-metrics{align-items:stretch}.wk-badge{font-size:11px;color:var(--text-secondary);line-height:1.3}.wk-badge[data-coverage=partial],.wk-badge[data-coverage=unknown]{color:var(--status-attention)}.wk-count{color:var(--text-muted);font-weight:400}.wk-progress{display:block;width:100%;max-width:260px;height:8px;margin-top:6px;accent-color:var(--accent)}.wk-filters{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0}.wk-chip[aria-pressed=true]{background:var(--accent);color:var(--bg,#fff);border-color:var(--accent)}.wk-more{margin:4px 0 8px}.wk-row{flex-wrap:wrap}.wk-details{flex:1 0 100%;display:grid;grid-template-columns:max-content minmax(0,1fr);gap:2px 12px;margin:8px 0 0;font-size:13px;overflow-wrap:anywhere}.wk-details dt{color:var(--text-secondary)}.wk-details dd{margin:0}
.wk-row a:focus-visible,.wk-row .wk-title{outline-offset:2px}.ov-panel[data-overview=week]{grid-column:1/-1}
@media(max-width:960px){.wk-metrics{display:grid;grid-template-columns:repeat(2,minmax(0,1fr))}.wk-progress{max-width:none}}
@media(prefers-reduced-motion:reduce){.wk-progress{transition:none}}
</style>`;

const toggled=(list,key)=>{const set=new Set(Array.isArray(list)?list:[]);if(!set.delete(key))set.add(key);return [...set];};
function eventKey(event) {
    return event.event_id && JSON.stringify([event.actor?.id ?? '',event.event_id]);
  }
// A recovery and second failure can arrive between session polls. The feed
// deduplicates the actual receipts. The history reader folds repeated states.
export function weeklySignal(event) {
  if (event?.entity_type !== 'session' || !event.event_id) return null;
  if (['SessionFailed','SessionTerminated'].includes(event.event_type)) return eventKey(event);
  if (!['SessionStarted','SessionUpdated'].includes(event.event_type)) return null;
  return ['finished','failed'].includes(recordOutcome(event.payload || {}))
    || normalize(event.payload?.status)==='paused_quota' ? eventKey(event) : null;
}

export function hasNewSessionOutcome(previous, next) {
  const key = s => JSON.stringify([s.host_id,s.session_id]);
  const known = new Map(records(previous).map(s=>[key(s), recordOutcome(s)]));
  const ids = new Set(records(previous).map(s=>s.session_id));
  return records(next).some(s => {
    if (ids.has(s.session_id) && !known.has(key(s))) return true;
    const outcome = recordOutcome(s);
    return ['finished','failed'].includes(outcome) && known.get(key(s)) !== outcome;
  });
}

export function mountOverview(container, client, { freshness = () => null, workCenter = false } = {}) {
  const CARDS=overviewCards(workCenter);
  let disposed=false, clock=null, received=Date.now();
  const data={}, states={}, signatures=new Map();
  // G4: the week's time zone and first day live beside the layout preference (same localStorage pattern, own key).
  let weekStore=null;
  try { weekStore=window.localStorage; } catch { /* Choices then last for this page only. */ }
  const applyWeekPrefs=prefs=>{data.timeZone=prefs.timeZone||undefined;data.weekStart=prefs.weekStart;};
  applyWeekPrefs(loadWeekPreferences(weekStore));
  const chip=freshnessSources(freshness);
  const panels=['attention',...CARDS,'health'];
  let preferences;
  try { preferences=sanitizeOverviewPreferences(JSON.parse(localStorage.getItem(PREFERENCES_KEY) || 'null'),CARDS); } catch { preferences=sanitizeOverviewPreferences(undefined,CARDS); }
  const sources={
    sessions:signal=>client.listSessions(undefined,{signal}),
    services:signal=>client.listServices({signal}),
    hosts:signal=>client.listHosts({signal}),
    fleet:signal=>client.request('/api/v1/fleet/inventory',{signal}),
    activity:signal=>client.activity(50,{signal}),
    health:signal=>client.health({ probe: true, signal }),
    ci:signal=>client.getCi({signal}),
    reviews:signal=>client.listReviews({signal}),
    // Disabled on the server (404) is not an error: the browser projection stays, with no warning.
    attention:signal=>client.attention({state:'open'},{signal}).catch(error=>{if(error?.status===404)return {disabled:true};throw error;}),
  };
  states.attention={loaded:false,error:false};
  container.innerHTML=`${styles}<details class="ov-customize"><summary>Customize Overview</summary><p class="ov-note">Attention is always visible. Health stays in the footer.</p><div data-overview-controls></div><button type="button" class="hd-btn hd-btn--secondary hd-btn--sm" data-overview-reset>Reset layout</button></details><section class="ov-panel ov-attention" data-overview="attention" aria-label="Attention"></section><div class="ov-layout">${CARDS.map(key=>`<section class="ov-panel" data-overview="${key}" aria-label="${key==='week'?'This week':key}"></section>`).join('')}</div><footer class="ov-health" data-overview="health"></footer>`;
  function applyPreferences() {
    const focused=document.activeElement;
    const action=focused?.dataset.overviewAction, card=focused?.dataset.card;
    const layout=container.querySelector('.ov-layout');
    preferences.order.forEach(key=>{
      const panel=container.querySelector(`[data-overview="${key}"]`);
      panel.hidden=preferences.hidden.includes(key);layout.append(panel);
    });
    container.querySelector('[data-overview-controls]').innerHTML=preferences.order.map((key,index)=>`<div class="ov-control-row"><strong>${CARD_LABELS[key]}</strong><button type="button" class="hd-btn hd-btn--secondary hd-btn--sm" data-overview-action="toggle" data-card="${key}" aria-pressed="${!preferences.hidden.includes(key)}" aria-label="${preferences.hidden.includes(key)?'Show':'Hide'} ${CARD_LABELS[key]}">${preferences.hidden.includes(key)?'Show':'Hide'}</button><button type="button" class="hd-btn hd-btn--secondary hd-btn--sm" data-overview-action="up" data-card="${key}" aria-label="Move ${CARD_LABELS[key]} up" ${index===0?'disabled':''}>Move up</button><button type="button" class="hd-btn hd-btn--secondary hd-btn--sm" data-overview-action="down" data-card="${key}" aria-label="Move ${CARD_LABELS[key]} down" ${index===preferences.order.length-1?'disabled':''}>Move down</button></div>`).join('');
    if(action && card) {
      const target=container.querySelector(`[data-overview-action="${action}"][data-card="${card}"]`);
      (target?.disabled?container.querySelector(`[data-overview-action="toggle"][data-card="${card}"]`):target)?.focus({preventScroll:true});
    }
  }
  applyPreferences();
  // Motion pairs morphed metric tiles by link + label, attention rows by data-attention-key.
  const metricKey=el=>{const a=el.closest('.ov-metric');return a?`${a.getAttribute('href')}|${a.querySelector('span')?.textContent}`:null;};
  const PULSE_MS=6000;
  const pulseUntil=new Map();
  const ATTENTION_SOURCES={session:'sessions',ci:'ci',reviews:'reviews',service:'services',host:'hosts',health:'health',fleet:'fleet'};
  let shownCritical=null, loadedAtLastAttention=new Set();
  function markNewCritical(element) {
    const now=Date.now();
    const rows=[...element.querySelectorAll('[data-attention-key]')].filter(row=>row.querySelector('.ov-alert')?.textContent.startsWith('critical'));
    const critical=rows.map(row=>row.getAttribute('data-attention-key'));
    // A critical item is "new" only when its source had already loaded at the previous render:
    // everything on first load, and items arriving with a source's first response, stay still.
    // Server inbox items (any key shape) come from the attention source itself.
    if(shownCritical && !isCalm())for(const row of rows){
      const key=row.getAttribute('data-attention-key');
      const source=row.hasAttribute('data-attention-origin') ? 'attention' : ATTENTION_SOURCES[key.split(':')[0]];
      if(!shownCritical.has(key) && loadedAtLastAttention.has(source))pulseUntil.set(key,now+PULSE_MS);
    }
    shownCritical=new Set(critical);
    loadedAtLastAttention=new Set(Object.keys(states).filter(key=>states[key]?.loaded));
  }
  function applyPulses() {
    const now=Date.now();
    for(const [key,until] of pulseUntil)if(until<=now || isCalm())pulseUntil.delete(key);
    container.querySelectorAll('[data-overview="attention"] [data-attention-key]').forEach(row=>{
      const alert=row.querySelector('.ov-alert');
      if(!alert)return;
      if(pulseUntil.has(row.getAttribute('data-attention-key'))){if(alert.getAttribute('data-pulse')!=='once')alert.setAttribute('data-pulse','once');}
      else if(alert.hasAttribute('data-pulse'))alert.removeAttribute('data-pulse');
    });
  }
  // Begin animating counter updates once the initial requests settle.
  let motionSettled=false;
  // A card with nothing active (loaded, no rows, every tile zero, no warning) is not drawn; it returns when something happens.
  const EMPTY_SOURCE={sessions:'sessions',fleet:'fleet',ci:'ci',reviews:'reviews',services:'services',hosts:'hosts',activity:'activity'};
  function setEmpty(panel,element) {
    const source=EMPTY_SOURCE[panel];
    if(!source)return;
    // A refresh that failed after data had loaded (a rate limit, a blip) does not bring an empty card back.
    const ready=states[source]?.loaded;
    const empty=ready && !element.querySelector('.ov-row,.ov-warning:not(.ov-stale),[data-skeleton],herdr-error') && (m=>m.length>0 && m.every(n=>/^[0—]$/.test(n.textContent.trim())))([...element.querySelectorAll('.ov-metric strong')]) && !/\b[1-9]\d*\s+(unavailable|unconfirmed|failed|archived)/i.test([...element.querySelectorAll('.ov-note')].map(n=>n.textContent).join(' '));
    if(empty)element.setAttribute('data-empty','');else element.removeAttribute('data-empty');
  }
  function draw() {
    if(disposed || document.hidden)return;
    // Settled = every source has answered once, with data or an error: a source that keeps failing
    // must not hold the counters still for ever.
    const settled=Object.keys(sources).every(key=>states[key]?.loaded || states[key]?.error);
    const live=settled&&motionSettled;
    motionSettled=settled;
    for(const panel of panels) {
      const element=container.querySelector(`[data-overview="${panel}"]`);
      const html=renderOverviewSection(panel,data,states,received,Date.now(),{workCenter});
      // Ignore clock text in the signature so an unchanged report keeps DOM/focus.
      const signature=html.replace(/(<span data-overview-stamp="[^"]+">)[^<]*(<\/span>)/g,'$1$2');
      if(signature===signatures.get(panel))continue;
      signatures.set(panel,signature);
      const focused=document.activeElement;
      const hadFocus=element.contains(focused);
      const href=hadFocus ? focused.closest('a')?.getAttribute('href') : null;
      const attentionToggle=hadFocus && focused.hasAttribute('data-attention-toggle');
      const attentionList=hadFocus && focused.id==='ov-attention-items';
      const weekControl=hadFocus ? ['weekFilter','weekMore','weekDetail'].map(k=>[k,focused.dataset?.[k]]).find(([,v])=>v!==undefined) : null;
      const attentionScroll=element.querySelector('.ov-attention-list.is-expanded')?.scrollTop || 0;
      const metrics=live?snapshotText(element,'.ov-metric strong',metricKey):null;
      // Morphed in place: unchanged rows and metric tiles keep their nodes (and any focus/scroll),
      // so a quiet refresh writes nothing. Focus is then restored by the same href/toggle
      // lookup as before, so a focused control that left is handed to its equivalent (or the panel
      // heading) instead of dropping to <body>; handOff cleans up any node morph kept only because
      // the user was in it.
      const stranded=morph(element,html);
      setEmpty(panel,element);
      animateChanges(element,'.ov-metric strong',metrics,metricKey);
      if(panel==='attention')markNewCritical(element);
      const expandedList=element.querySelector('.ov-attention-list.is-expanded');
      if(expandedList)expandedList.scrollTop=attentionScroll;
      if(hadFocus) {
        const target=attentionToggle ? element.querySelector('[data-attention-toggle]') : attentionList ? expandedList : weekControl ? [...element.querySelectorAll('button')].find(b=>b.dataset[weekControl[0]]===weekControl[1]) : href ? [...element.querySelectorAll('a')].find(a=>a.getAttribute('href')===href) : null;
        const fallback=element.querySelector('h2');
        if(fallback)fallback.tabIndex=-1;
        (target || fallback)?.focus({preventScroll:true});
      }
      handOff(stranded, () => null);
    }
    applyPulses();
    tickClocks();
  }
  function tickClocks() {
    const now=Date.now();
    container.querySelectorAll('[data-overview-stamp]').forEach(el=>{el.textContent=formatDuration(Math.max(0,now-Date.parse(el.dataset.overviewStamp)));});
  }
  function activityGap(events) {
    // The activity endpoint applies visibility checks after limiting rows.
    // A partial page can lose all previous event IDs just like a full page.
    if (states.activity?.error) return true;
    if (!states.activity?.loaded) return Boolean(weeklyAbort || states.weekly?.loaded);
    const previous = new Set(records(data.events).map(eventKey).filter(Boolean));
    // Filtering may leave successive pages empty even as sessions finish.
    // Reuse the activity poll and cap these reconciliations at one per five minutes.
    if (!previous.size && !events.length) return Date.now() >= emptyFeedRecheckAt;
    return !records(events).some(e=>previous.has(eventKey(e)));
  }
  const terminalEvents = new Set();
  const pendingEvents = new Set();
  function hasUnrecordedFinish() {
    const seen = new Set(records(data.weeklyHistory?.events).map(({evidence})=>eventKey({event_id:evidence?.ref,actor:{id:evidence?.actor_id}})));
    return [...pendingEvents].some(id=>!seen.has(id));
  }
  function newTerminalEvent(events) {
    let found=false;
    for (const event of records(events)) {
      const key=weeklySignal(event);
      if (!key || terminalEvents.has(key)) continue;
      terminalEvents.add(key);
      if (workCenter) pendingEvents.add(key);
      if (terminalEvents.size>500) terminalEvents.delete(terminalEvents.values().next().value);
      found=true;
    }
    return found;
  }
  let reconcileHistory = false, baselineTimer=null;
  function afterSessionSnapshot() {
    if (states.activity?.loaded || states.activity?.error || states.weekly || !workCenter) return loadWeekly();
    // Let the first feed establish an overlap baseline. A slow feed must
    // neither block the card indefinitely nor leave a gap when it arrives.
    if (baselineTimer===null) baselineTimer=setTimeout(()=>loadWeekly(),750);
  }
  const polling = createResourcePoller({ attention: sources.attention, ...sources }, {
    apply(key, response) {
      const field={activity:'events'}[key] || key;
      const objectSource=['health','ci','reviews','fleet','attention'].includes(key);
      if (objectSource ? !response || (key==='attention' ? !response.disabled && !Array.isArray(response.items) : key==='health' ? typeof response.status!=='string' : key==='ci' ? typeof response.available!=='boolean' : key==='fleet' ? !Array.isArray(response.components) : !Array.isArray(response.reviews)) : !Array.isArray(response?.[field])) throw new Error('Invalid response');
      // Query history after the first successful snapshot, so its finish
      // evidence cannot predate the terminal state we have just observed.
      const newFinish = key==='activity' && newTerminalEvent(response.events);
      const missedActivity = key==='activity' && activityGap(response.events);
      const refreshHistory = key==='sessions' && (reconcileHistory || !states.sessions?.loaded ||
          hasNewSessionOutcome(data.sessions,response.sessions) || Date.now() >= retryHistoryAt);
      data[key==='activity' ? 'events' : key]=objectSource ? response : records(response?.[field]);
      if(key==='attention' && response.disabled)data.attention=null;
      states[key]={loaded:true,error:false,...(key==='attention' && response.disabled ? {disabled:true} : {})};
      if ((key==='activity' && baselineTimer!==null) || missedActivity || (newFinish && !weeklyAbort && hasUnrecordedFinish())) loadWeekly();
      if (refreshHistory) {reconcileHistory=false;afterSessionSnapshot();}
      chip.ok(key); draw();
    },
    onError(key, error) {
      if (key==='sessions') reconcileHistory=true;
      if (key==='activity' && baselineTimer!==null) loadWeekly();
      const detail = requestErrorDetail(error);
      states[key]={...states[key],error:`Could not refresh: ${detail}`};
      chip.fail(key,/too many requests|rate.?limit|429/i.test(detail)?`${SOURCE_LABELS[key]} rate limited`:`${SOURCE_LABELS[key]}: ${String(detail).split(/\s*·\s*Request\b/)[0].slice(0,80)}`); draw();
    },
  });
  function refresh() { polling.refresh(); }
  function visibility() {
    clearInterval(clock);
    if(document.hidden){polling.pause();return;}
    reconcileHistory=true;
    draw();polling.resume();clock=setInterval(draw,1000);
  }
  container.addEventListener('change',event=>{
    const zone=event.target.closest?.('[data-week-zone]'), start=event.target.closest?.('[data-week-start]');
    if(!zone && !start)return;
    const next=sanitizeWeekPreferences({timeZone:zone?zone.value:data.timeZone,weekStart:start?start.value:data.weekStart});
    applyWeekPrefs(next);saveWeekPreferences(weekStore,next);
    terminalEvents.clear();delete data.weeklyHistory;loadWeekly(true);draw();
  });
  container.addEventListener('click',event=>{
    // G5: in-memory only (per page); keys come from our own markup and are validated by weekCardModel.
    const wkFilter=event.target.closest?.('[data-week-filter]'), wkMore=event.target.closest?.('[data-week-more]'), wkDetail=event.target.closest?.('[data-week-detail]');
    if(wkFilter){data.weekFilter=data.weekFilter===wkFilter.dataset.weekFilter?undefined:wkFilter.dataset.weekFilter;draw();return;}
    if(wkMore){data.weekExpanded=toggled(data.weekExpanded,wkMore.dataset.weekMore);draw();return;}
    if(wkDetail){data.weekDetails=toggled(data.weekDetails,wkDetail.dataset.weekDetail);draw();return;}
    if(event.target.closest?.('[data-attention-toggle]')){data.attentionExpanded=!data.attentionExpanded;draw();return;}
    const control=event.target.closest?.('[data-overview-action], [data-overview-reset]');
    if(control) {
      if(control.hasAttribute('data-overview-reset'))preferences=sanitizeOverviewPreferences(undefined,CARDS);
      else {
        const key=control.dataset.card, action=control.dataset.overviewAction,index=preferences.order.indexOf(key);
        if(action==='toggle')preferences.hidden=preferences.hidden.includes(key)?preferences.hidden.filter(value=>value!==key):[...preferences.hidden,key];
        else {const next=index+(action==='up'?-1:1);if(next>=0 && next<preferences.order.length)[preferences.order[index],preferences.order[next]]=[preferences.order[next],preferences.order[index]];}
      }
      try {localStorage.setItem(PREFERENCES_KEY,JSON.stringify(preferences));}catch { /* Session preferences remain usable. */ }
      applyPreferences();return;
    }
  });
  // Refresh on a terminal transition or preference change. Use existing session
  // polls to retry failed history reads without adding a background timer.
  let weeklyAbort=null, weeklyPending=false, retryHistoryAt=Infinity, emptyFeedRecheckAt=Infinity;
  async function loadWeekly(windowChanged=false) {
    if(disposed || !states.sessions?.loaded || !workCenter || typeof client.weeklyEvents!=='function')return;
    clearTimeout(baselineTimer);baselineTimer=null;
    if(!windowChanged && retryHistoryAt !== Infinity && Date.now() < retryHistoryAt)return;
    if(weeklyAbort && !windowChanged){weeklyPending=true;return;}
    weeklyAbort?.abort();
    const controller=new AbortController();
    weeklyAbort=controller;
    weeklyPending=false;
    pendingEvents.clear();
    emptyFeedRecheckAt=Date.now()+300000;
    retryHistoryAt=Infinity;
    states.weekly={loaded:false,error:states.weekly?.error || false};
    const timeout=setTimeout(()=>controller.abort(),15000);
    try {
      const win=weekWindow({now:Date.now(),timeZone:userTimeZone(data),weekStartsOn:WEEK_STARTS[userWeekStart(data)]});
      const body=await client.weeklyEvents({since:new Date(win.start).toISOString(),until:new Date(win.end).toISOString(),limit:500,signal:controller.signal});
      if(disposed || weeklyAbort!==controller)return;
      if(controller.signal.aborted)throw new Error('Weekly history timed out');
      if(!Array.isArray(body?.events) || !body.coverage || typeof body.coverage!=='object')throw new Error('Invalid response');
      data.weeklyHistory={events:body.events,coverage:body.coverage};
      states.weekly={loaded:true,error:false};
    } catch(error) {
      if(disposed || weeklyAbort!==controller)return;
      retryHistoryAt=Date.now()+30000;
      states.weekly={loaded:false,error:`Could not read weekly history: ${requestErrorDetail(error)}`};
    } finally {
      clearTimeout(timeout);
      if(weeklyAbort===controller){
        weeklyAbort=null;
        if(!disposed){
          draw();
          if(!states.weekly.error && (weeklyPending || hasUnrecordedFinish()))void loadWeekly();
        }
      }
    }
  }
  document.addEventListener('visibilitychange',visibility);visibility();
  return {refresh,dispose(){disposed=true;clearTimeout(baselineTimer);weeklyAbort?.abort();clearInterval(clock);polling.dispose();document.removeEventListener('visibilitychange',visibility);}};
}
