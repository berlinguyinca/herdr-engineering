import test from 'node:test';
import assert from 'node:assert/strict';
import { USER_PILL, peopleButtons, userPill } from './collab-people.js';

const row = (status) => ({ user_id: 'user-a', status });

test('a revoked person has a pill and can be approved again, by the operator only', () => {
  assert.equal(userPill('revoked')[0], 'Revoked');
  assert.match(peopleButtons(row('revoked'), true), /data-act="approve"[^>]*>Approve again/);
  assert.equal(peopleButtons(row('revoked'), false), '');
});

test('an unknown status renders without throwing', () => {
  assert.deepEqual(userPill('mystery'), ['mystery', 'var(--text-muted)']);
  assert.match(peopleButtons(row('mystery'), true), /Approve again/);
});

test('an approved person offers disable, revoke and remove', () => {
  const html = peopleButtons(row('approved'), true);
  for (const act of ['disable', 'revoke', 'kick']) assert.match(html, new RegExp(`data-act="${act}"`));
  assert.ok(USER_PILL.kicked && USER_PILL.revoked);
});
