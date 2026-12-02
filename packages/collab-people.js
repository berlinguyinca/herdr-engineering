// Pure helpers for the People page (no DOM), so node can test them.
import { escapeHtml as esc } from './herdr-web-components/util.js';

const DANGER = 'var(--status-danger, #c0392b)';
export const USER_PILL = {
  pending: ['Waiting', 'var(--status-attention, #d89b1d)'], approved: ['Approved', 'var(--status-ok, #1a9b6c)'],
  denied: ['Declined', 'var(--text-muted)'], disabled: ['Disabled', DANGER], kicked: ['Removed', DANGER],
  revoked: ['Revoked', DANGER],
};
// An unknown status (a newer server) still renders: its own name in a neutral colour.
export const userPill = (status) => USER_PILL[status] || [String(status), 'var(--text-muted)'];

export function peopleButtons(u, manage) {
  const b = (act, label, cls = '') => `<button type="button" class="hd-btn hd-btn--sm${cls}" data-act="${act}" data-user="${esc(u.user_id)}">${label}</button>`;
  if (u.status === 'pending') return b('approve', 'Approve') + b('deny', 'Decline', ' hd-btn--ghost');
  if (!manage) return '';
  if (u.status === 'approved') return b('disable', 'Disable', ' hd-btn--ghost') + b('revoke', 'Revoke', ' hd-btn--ghost') + b('kick', 'Remove', ' hd-btn--danger');
  if (u.status === 'disabled') return b('enable', 'Enable') + b('kick', 'Remove', ' hd-btn--danger');
  return b('approve', 'Approve again', ' hd-btn--ghost');
}
