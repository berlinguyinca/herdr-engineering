import { skeleton } from './motion.js';
// Operator Access page: who is waiting, who has access through which door, and the operator's decisions (Access API).
//
// createAccessController holds the page state and talks to the client; renderAccess turns that state into HTML built only
// from esc()-escaped values; mountAccessView binds the two to a container. The page hides itself when the API answers
// 401/403/404/503 on first load (not an operator, or Access is not enabled on this server).
import { escapeHtml as esc } from './herdr-web-components/util.js';

const READ_MS = 15000;
// The button that takes the focused one's place once the row is redrawn.
const AFTER = { revoke: 'ask-revoke', disable: 'enable', enable: 'disable' };
const NO_ANSWER = 'No answer yet \u2014 the action may have gone through; reloading';
const HIDING_STATUSES = new Set([401, 403, 404, 503]);
const DOORS = [['collab', 'Collab'], ['member_web', 'Member web'], ['lab_links', 'Lab links']];

export const REVOKE_CONFIRM = n => `Revoke removes their access everywhere and revokes the ${n} links they created. Their artifacts stay. They would have to ask again.`;

const nameOf = row => row.email || row.user_id;
const day = value => (value ? String(value).slice(0, 10) : '');
const doorText = (row, key) => {
  const value = row.doors?.[key];
  if (key === 'lab_links') return `invited to ${value?.invited_to ?? 0}`;
  return value ?? '';
};

/** The buttons a row offers, by status. The operator's own row offers none; a revoked row keeps Revoke only as the re-run path. */
/** What the nav badge needs from one Access answer; null (no badge) when nobody waits or the answer is unusable. */
export function accessBadge(body) {
  const n = body && typeof body === 'object' && body.counts ? body.counts.pending : null;
  return Number.isFinite(n) && n > 0 ? { count: n, critical: 0 } : null;
}

export function actionsFor(row) {
  if (row.why === 'operator') return [];
  if (row.status === 'approved') return ['disable', 'revoke'];
  if (row.status === 'disabled') return ['enable', 'revoke'];
  return ['revoke'];
}

// "approved by op at <ISO>" reads as "approved by op on 2 Dec 2026, 15:03" in the viewer's time zone; the ISO stays in a title.
function whyCell(why) {
  const text = String(why ?? '');
  const match = text.match(/^(.+? by .+?) at (\S+)$/);
  const date = match ? new Date(match[2]) : null;
  if (!date || Number.isNaN(date.getTime())) return esc(text);
  const local = date.toLocaleString([], { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' });
  return `<span title="${esc(text)}">${esc(match[1])} on ${esc(local)}</span>`;
}

export function filterEveryone(rows, text) {
  const needle = String(text || '').trim().toLowerCase();
  if (!needle) return rows;
  return rows.filter(row => [row.email, row.user_id, ...(row.groups || [])].some(v => String(v ?? '').toLowerCase().includes(needle)));
}

export function createAccessController(client, { signal, onChange = () => {}, onFreshness = () => {}, writeMs = READ_MS } = {}) {
  const state = { phase: 'loading', data: { waiting: [], everyone: [], counts: {}, roster: 'ok', plan2: {} },
    filter: '', confirming: null, selected: null, detail: null, message: '', busy: false, focus: null };
  const read = () => AbortSignal.any([AbortSignal.timeout(READ_MS), ...(signal ? [signal] : [])]);
  const write = () => AbortSignal.any([AbortSignal.timeout(writeMs), ...(signal ? [signal] : [])]);
  const alive = () => !signal?.aborted;
  const change = () => { if (alive()) onChange(state); };

  async function load() {
    try {
      const data = await client.access({ signal: read() });
      if (!alive()) return;
      state.data = data;
      state.phase = 'ready';
      if (state.selected) state.detail = await client.accessPerson(state.selected, { signal: read() });
      onFreshness(true);
    } catch (error) {
      if (!alive() || error?.name === 'AbortError') return;
      onFreshness(false, error?.message);
      if (state.phase === 'loading' && HIDING_STATUSES.has(error?.status)) state.phase = 'hidden';
      else { state.phase = state.phase === 'loading' ? 'error' : state.phase; state.message = error?.message || 'Access could not load.'; }
    }
    change();
  }

  async function decide(uid, action, reason) {
    if (state.busy) return;
    state.busy = true;
    state.message = '';
    change();
    try {
      await client.accessDecide(uid, action, reason, { signal: write() });
      state.message = '';
    } catch (error) {
      state.message = error?.name === 'TimeoutError' || error?.name === 'AbortError' ? NO_ANSWER : error?.message || 'The request could not be completed.';
    } finally { state.busy = false; state.confirming = null; if (AFTER[action]) state.focus = { action: AFTER[action], uid }; }
    await load();
  }

  return {
    state,
    load,
    decide,
    visibleEveryone: () => filterEveryone(state.data.everyone || [], state.filter),
    setFilter(text) { state.filter = String(text ?? ''); change(); },
    askRevoke(uid) { state.confirming = uid; state.focus = { action: 'cancel-revoke' }; change(); },
    cancelRevoke() {
      const uid = state.confirming;
      state.confirming = null;
      state.focus = uid ? { action: 'ask-revoke', uid } : null;
      change();
    },
    confirmRevoke() { return state.confirming ? decide(state.confirming, 'revoke') : Promise.resolve(); },
    // Only the person is fetched: the list and any earlier message stay as they are.
    async select(uid) {
      if (state.selected === uid) { this.closeDetail(); return; }
      state.selected = uid;
      state.detail = null;
      change();
      try {
        const detail = await client.accessPerson(uid, { signal: read() });
        if (state.selected !== uid) return;
        state.detail = detail;
        state.focus = 'detail';
      } catch (error) {
        if (!alive() || error?.name === 'AbortError') return;
        state.message = error?.message || 'The person could not load.';
      }
      change();
    },
    closeDetail() {
      const uid = state.selected;
      state.selected = null;
      state.detail = null;
      state.focus = uid ? { action: 'select', uid } : null;
      change();
    },
  };
}

function banner(state) {
  const { data } = state;
  const waiting = (data.waiting || []).length;
  const notes = [];
  if (waiting) notes.push(`<span class="hd-badge hd-badge--attention" data-access-waiting-count>${esc(waiting)} waiting</span>`);
  if (data.roster && data.roster !== 'ok') {
    notes.push(`<span class="hd-badge hd-badge--attention" data-access-roster>The member list is ${esc(data.roster)}, so trusted-group status cannot be shown.</span>`);
  }
  return `<div class="hd-inline" data-access-banner>${notes.join(' ')}</div>`;
}

function askedFor(row) {
  const via = row.requested_via;
  if (!via) return 'Collaboration';
  return `Collaboration${via.invited_by ? `, invited by ${esc(via.invited_by)} via link` : ''}${via.door ? ` <span class="hd-hint">(${esc(via.door)})</span>` : ''}`;
}

function waitingTable(rows) {
  if (!rows.length) return '<p data-access-empty-waiting>No one is waiting.</p>';
  const body = rows.map(row => `<tr data-access-waiting-row data-uid="${esc(row.user_id)}"><td>${esc(nameOf(row))}<div class="hd-hint">${esc(row.user_id)}</div></td>`
    + `<td data-wrap>${askedFor(row)}</td><td>not available yet</td>`
    + `<td><button type="button" class="hd-btn" data-access-action="approve" data-uid="${esc(row.user_id)}">Approve</button> `
    + `<button type="button" class="hd-btn hd-btn--danger" data-access-action="deny" data-uid="${esc(row.user_id)}">Deny</button></td></tr>`).join('');
  return '<div class="hd-table-wrap"><table class="hd-table"><thead><tr><th>Person</th><th>Asked for</th><th>Assistant</th><th></th></tr></thead>'
    + `<tbody>${body}</tbody></table></div>`;
}

function everyoneRow(state, row) {
  const uid = esc(row.user_id);
  const acts = actionsFor(row);
  const button = (action, label, cls = 'hd-btn--secondary') => `<button type="button" class="hd-btn ${cls}" data-access-action="${action}" data-uid="${uid}">${label}</button>`;
  const buttons = [
    acts.includes('disable') ? button('disable', 'Disable') : '',
    acts.includes('enable') ? button('enable', 'Enable') : '',
    acts.includes('revoke') ? button('ask-revoke', row.status === 'revoked' ? 'Revoke again' : 'Revoke', 'hd-btn--danger') : '',
  ].filter(Boolean).join(' ') || '<span class="hd-hint">operator</span>';
  const cells = DOORS.map(([key]) => `<td>${esc(doorText(row, key))}</td>`).join('');
  let html = `<tr data-access-row data-uid="${uid}"><td><button type="button" class="hd-btn hd-btn--quiet" data-access-action="select" data-uid="${uid}">${esc(nameOf(row))}</button>`
    + `${row.status === 'approved' ? '' : ` <span class="hd-badge">${esc(row.status)}</span>`}</td><td data-wrap>${whyCell(row.why)}</td>${cells}<td>${buttons}</td></tr>`;
  if (state.confirming === row.user_id) {
    html += `<tr data-access-confirm data-uid="${uid}"><td colspan="${DOORS.length + 3}" data-wrap><span role="alert">${esc(REVOKE_CONFIRM(row.links_created ?? 0))}</span> `
      + `<button type="button" class="hd-btn hd-btn--danger" data-access-action="confirm-revoke">Revoke access</button> `
      + '<button type="button" class="hd-btn" data-access-action="cancel-revoke">Cancel</button></td></tr>';
  }
  return html;
}

function detailPane(state) {
  const { detail } = state;
  if (!state.selected || !detail?.row) return '';
  const doors = DOORS.map(([key, label]) => `<li>${esc(label)}: ${esc(doorText(detail.row, key))}</li>`).join('');
  const history = (detail.history || []).map(e => `<tr><td>${esc(day(e.at))}</td><td>${esc(e.action)}</td><td>${esc(e.status)}</td><td>${esc(e.by ?? '')}</td><td data-wrap>${esc(e.reason ?? '')}</td></tr>`).join('');
  return `<div class="hd-card" data-access-detail><div class="hd-card__title" tabindex="-1" data-access-detail-title>${esc(nameOf(detail.row))} <span class="hd-hint">${esc(detail.row.user_id)}</span></div>`
    + '<button type="button" class="hd-btn hd-btn--secondary" data-access-action="close-detail">Close</button>'
    + `<ul>${doors}</ul><h4>History</h4>`
    + (history ? `<div class="hd-table-wrap"><table class="hd-table"><thead><tr><th>When</th><th>Action</th><th>Status</th><th>By</th><th>Reason</th></tr></thead><tbody>${history}</tbody></table></div>` : '<p>No history</p>')
    + '</div>';
}

function everyoneSection(state) {
  const rows = filterEveryone(state.data.everyone || [], state.filter);
  const head = DOORS.map(([, label]) => `<th>${esc(label)}</th>`).join('');
  const table = rows.length
    ? `<div class="hd-table-wrap"><table class="hd-table"><thead><tr><th>Person</th><th>Why trusted</th>${head}<th></th></tr></thead><tbody>${rows.map(r => everyoneRow(state, r)).join('')}</tbody></table></div>`
    : `<p>${state.filter.trim() ? 'No one matches that filter.' : 'No one has access yet.'}</p>`;
  return `<input class="hd-input" data-access-filter type="search" placeholder="Filter by email, user id or group" aria-label="Filter by email, user id or group" value="${esc(state.filter)}">${table}${detailPane(state)}`;
}

export function renderAccess(state) {
  if (state.phase === 'hidden') return '';
  if (state.phase === 'loading') return skeleton('Access',{rows:4,height:64});
  if (state.phase === 'error') return `<p role="status" data-access-state>${esc(state.message)}</p>`;
  const page = `${banner(state)}<p role="status" data-access-state>${esc(state.message)}</p>`
    + `<div class="hd-card" data-access-waiting><div class="hd-card__title">Waiting for you</div>${waitingTable(state.data.waiting || [])}</div>`
    + `<div class="hd-card" data-access-everyone><div class="hd-card__title">Everyone with access</div>${everyoneSection(state)}</div>`
    + '<div class="hd-card" data-access-keys><div class="hd-card__title">Keys &amp; machines</div><p>coming in the next update</p></div>';
  // One write at a time: every action button is off until the answer (or the timeout) is in.
  return state.busy ? page.replace(/<button type="button"([^>]*data-access-action)/g, '<button type="button" disabled$1') : page;
}

export function mountAccessView(container, client, { signal, onFreshness } = {}) {
  const stop = new AbortController();
  let lastFocus = null;     // {action, uid} of the last action button focused, put back after each redraw
  const focusTarget = wanted => {
    const target = wanted === 'detail' ? container.querySelector('[data-access-detail-title]')
      : [...container.querySelectorAll('[data-access-action]')].find(b => b.dataset.accessAction === wanted.action && (wanted.uid === undefined || b.dataset.uid === wanted.uid) && !b.disabled);
    target?.focus();
  };
  const both = signal ? AbortSignal.any([stop.signal, signal]) : stop.signal;
  const controller = createAccessController(client, {
    signal: both,
    onFreshness,
    onChange: state => {
      // Keep the filter box (and its caret) alive while typing: only the results below it are redrawn on each keystroke.
      const typing = container.contains(document.activeElement) && document.activeElement?.matches?.('[data-access-filter]');
      const caret = typing ? document.activeElement.selectionStart : 0;
      const wanted = state.focus || (typing ? null : lastFocus);
      const stealable = !document.activeElement || document.activeElement === document.body || container.contains(document.activeElement);
      state.focus = null;
      container.hidden = state.phase === 'hidden';
      container.innerHTML = renderAccess(state);
      if (typing) { const input = container.querySelector('[data-access-filter]'); input.focus(); input.setSelectionRange(caret, caret); }
      else if (wanted && (stealable || wanted !== lastFocus)) focusTarget(wanted);
    },
  });
  const onClick = event => {
    const button = event.target.closest?.('[data-access-action]');
    if (!button || button.disabled) return;
    const { uid } = button.dataset;
    switch (button.dataset.accessAction) {
      case 'approve': case 'deny': case 'disable': case 'enable': void controller.decide(uid, button.dataset.accessAction); break;
      case 'ask-revoke': controller.askRevoke(uid); break;
      case 'cancel-revoke': controller.cancelRevoke(); break;
      case 'confirm-revoke': void controller.confirmRevoke(); break;
      case 'select': void controller.select(uid); break;
      case 'close-detail': controller.closeDetail(); break;
      default: break;
    }
  };
  const onInput = event => { if (event.target.matches?.('[data-access-filter]')) controller.setFilter(event.target.value); };
  const onFocusIn = event => {
    const button = event.target.closest?.('[data-access-action]');
    if (button) lastFocus = { action: button.dataset.accessAction, uid: button.dataset.uid };
  };
  const onKeyDown = event => {
    if (event.key !== 'Escape') return;
    if (controller.state.confirming) controller.cancelRevoke();
    else if (controller.state.selected) controller.closeDetail();
  };
  container.addEventListener('focusin', onFocusIn);
  container.addEventListener('keydown', onKeyDown);
  container.addEventListener('click', onClick);
  container.addEventListener('input', onInput);
  container.innerHTML = renderAccess(controller.state);
  void controller.load();
  return {
    dispose() {
      stop.abort();
      container.removeEventListener('focusin', onFocusIn);
      container.removeEventListener('keydown', onKeyDown);
      container.removeEventListener('click', onClick);
      container.removeEventListener('input', onInput);
      container.replaceChildren();
    },
  };
}
