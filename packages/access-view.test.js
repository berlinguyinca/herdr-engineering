// The Access page against a real local HTTP server that serves fixture JSON from the Access API's shapes.
import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { HerdrClient } from './herdr-web-client/client.js';
import { createAccessController, renderAccess, REVOKE_CONFIRM, actionsFor, accessBadge } from './access-view.js';

const IMG = '<img src=x onerror=alert(1)>';
const row = (uid, status, extra = {}) => ({
  user_id: uid, email: `${uid}@example.org`, status, why: status === 'pending' ? 'waiting' : 'trusted:local.dev',
  requested_via: null, groups: ['local.dev'], links_created: 0,
  doors: { collab: status, member_web: 'admitted', lab_links: { invited_to: 0 } }, ...extra,
});

function fixture() {
  const people = new Map([
    ['bob', row('bob', 'pending', { requested_via: { door: 'lab_link', share_id: 's1', invited_by: 'lab' } })],
    ['carol', row('carol', 'approved', { groups: ['bio'], links_created: 3 })],
    ['dave', row('dave', 'approved', { links_created: 0 })],
  ]);
  const state = { people, posts: [], key: 'op', failRevoke: false, delay: 0, gets: [] };
  const next = { approve: 'approved', deny: 'denied', disable: 'disabled', enable: 'approved', revoke: 'revoked' };
  const server = http.createServer((req, res) => {
    const send = (status, body) => { res.writeHead(status, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(body)); };
    if (req.headers['x-api-key'] !== state.key && !(req.headers['x-api-key'] === undefined && state.key === 'op')) return send(403, { error: 'operator only' });
    const url = new URL(req.url, 'http://x');
    if (req.method === 'GET') state.gets.push(url.pathname);
    const post = url.pathname.match(/^\/api\/v1\/access\/people\/([^/]+)\/(\w+)$/);
    if (req.method === 'GET' && url.pathname === '/api/v1/access') {
      const all = [...people.values()];
      return send(200, { waiting: all.filter(r => r.status === 'pending'), everyone: all.filter(r => r.status !== 'pending'),
        counts: {}, roster: state.roster || 'ok', plan2: { assistant: 'not available yet' } });
    }
    const one = url.pathname.match(/^\/api\/v1\/access\/people\/([^/]+)$/);
    if (req.method === 'GET' && one) return send(200, { row: people.get(one[1]), history: [{ at: '2026-12-01T10:00:00Z', action: 'user.approve', by: 'op', status: 'approved', reason: null }] });
    if (req.method === 'POST' && post) {
      let body = '';
      req.on('data', c => { body += c; });
      req.on('end', () => {
        state.posts.push({ uid: post[1], action: post[2], body: JSON.parse(body || '{}') });
        const person = people.get(post[1]);
        person.status = next[post[2]];
        person.doors.collab = person.status;
        setTimeout(() => {
          if (post[2] === 'revoke' && state.failRevoke) return send(502, { error: 'access revoked in collab; revoking links failed \u2014 run revoke again' });
          return send(200, { row: person, links_revoked: post[2] === 'revoke' ? person.links_created : 0 });
        }, state.delay);
      });
      return undefined;
    }
    return send(404, { error: 'not found' });
  });
  return new Promise(resolve => server.listen(0, '127.0.0.1', () => resolve({ state, server, base: `http://127.0.0.1:${server.address().port}` })));
}

async function withAccess(run, key = 'op') {
  const f = await fixture();
  const client = new HerdrClient(f.base, { headers: { 'X-API-Key': key } });
  try { await run({ ...f, client, controller: createAccessController(client, { writeMs: 200 }) }); } finally { f.server.close(); }
}

test('renders waiting before everyone', async () => {
  await withAccess(async ({ controller }) => {
    await controller.load();
    const html = renderAccess(controller.state);
    assert.ok(html.indexOf('Waiting for you') < html.indexOf('Everyone with access'));
    assert.ok(html.indexOf('Everyone with access') < html.indexOf('Keys &amp; machines'));
    assert.match(html, /1 waiting/);
    assert.match(html, /bob@example\.org/);
    assert.match(html, /invited by lab via link/);
    assert.match(html, /not available yet/);
    assert.match(html, /coming in the next update/);
    assert.doesNotMatch(html, /data-access-banner-roster/);
  });
});

test('a stale or unavailable roster adds a warning', async () => {
  await withAccess(async ({ controller, state }) => {
    state.roster = 'stale';
    await controller.load();
    assert.match(renderAccess(controller.state), /member list is stale.*trusted-group status/i);
    state.roster = 'unavailable';
    await controller.load();
    assert.match(renderAccess(controller.state), /member list is unavailable/i);
  });
});

test('approve posts and moves the row', async () => {
  await withAccess(async ({ controller, state }) => {
    await controller.load();
    await controller.decide('bob', 'approve');
    assert.deepEqual(state.posts, [{ uid: 'bob', action: 'approve', body: {} }]);
    assert.deepEqual(controller.state.data.waiting, []);
    assert.ok(controller.state.data.everyone.some(r => r.user_id === 'bob'));
  });
});

test('revoke requires inline confirm then posts', async () => {
  await withAccess(async ({ controller, state }) => {
    await controller.load();
    controller.askRevoke('carol');
    assert.equal(state.posts.length, 0);
    const html = renderAccess(controller.state);
    assert.ok(html.includes(REVOKE_CONFIRM(3)));
    assert.match(html, /revokes the 3 links they created/);
    controller.cancelRevoke();
    assert.doesNotMatch(renderAccess(controller.state), /revokes the 3 links/);
    controller.askRevoke('dave');
    assert.match(renderAccess(controller.state), /revokes the 0 links they created/);
    await controller.confirmRevoke();
    assert.deepEqual(state.posts, [{ uid: 'dave', action: 'revoke', body: {} }]);
    assert.equal(controller.state.confirming, null);
  });
});

test('a revoke whose links step failed shows the server message and keeps Revoke available', async () => {
  await withAccess(async ({ controller, state }) => {
    state.failRevoke = true;
    await controller.load();
    controller.askRevoke('carol');
    await controller.confirmRevoke();
    const html = renderAccess(controller.state);
    assert.ok(html.includes('access revoked in collab; revoking links failed — run revoke again'));
    assert.match(html, /data-access-action="ask-revoke" data-uid="carol"/);
  });
});

test('filter narrows everyone', async () => {
  await withAccess(async ({ controller }) => {
    await controller.load();
    assert.equal(controller.visibleEveryone().length, 2);
    controller.setFilter('CAROL');
    assert.deepEqual(controller.visibleEveryone().map(r => r.user_id), ['carol']);
    controller.setFilter('bio');                                   // by group
    assert.deepEqual(controller.visibleEveryone().map(r => r.user_id), ['carol']);
    controller.setFilter('dave@example');                          // by email
    assert.deepEqual(controller.visibleEveryone().map(r => r.user_id), ['dave']);
    controller.setFilter('nobody');
    assert.match(renderAccess(controller.state), /No one matches/);
  });
});

test('hides itself on 403', async () => {
  await withAccess(async ({ controller }) => {
    await controller.load();
    assert.equal(controller.state.phase, 'hidden');
    assert.equal(renderAccess(controller.state), '');
  }, 'viewer');
});

test('selecting a row loads every door and the decision history', async () => {
  await withAccess(async ({ controller }) => {
    await controller.load();
    await controller.select('carol');
    const html = renderAccess(controller.state);
    assert.match(html, /Member web/);
    assert.match(html, /user\.approve/);
  });
});

test('server strings are escaped', async () => {
  await withAccess(async ({ controller, state }) => {
    state.people.set('x', row(IMG, 'pending', { email: IMG, requested_via: { door: IMG, invited_by: IMG } }));
    state.people.set('y', row(IMG + 'y', 'approved', { email: IMG, why: IMG, groups: [IMG] }));
    await controller.load();
    controller.state.message = IMG;
    const html = renderAccess(controller.state);
    assert.doesNotMatch(html, /<img/i);
  });
});

test('actions follow status, and the operator has none', () => {
  const op = row('op', 'approved', { why: 'operator' });
  assert.deepEqual(actionsFor(op), []);
  assert.deepEqual(actionsFor(row('a', 'approved')), ['disable', 'revoke']);
  assert.deepEqual(actionsFor(row('a', 'disabled')), ['enable', 'revoke']);
  assert.deepEqual(actionsFor(row('a', 'revoked')), ['revoke']);
  assert.deepEqual(actionsFor(row('a', 'denied')), ['revoke']);
  assert.deepEqual(actionsFor(row('a', 'kicked')), ['revoke']);
});

test('the rendered rows offer only the mapped actions', async () => {
  await withAccess(async ({ controller, state }) => {
    state.people.set('op', row('op', 'approved', { why: 'operator' }));
    state.people.set('rev', row('rev', 'revoked', { why: 'revoked by op at 2026-06-15T13:03:09.872877+00:00' }));
    await controller.load();
    const html = renderAccess(controller.state);
    const rowOf = uid => html.match(new RegExp(`<tr data-access-row data-uid="${uid}">.*?</tr>`, 's'))[0];
    assert.doesNotMatch(rowOf('op'), /data-access-action="(disable|ask-revoke|enable)"/);
    assert.match(rowOf('op'), /operator/);
    assert.doesNotMatch(rowOf('rev'), /data-access-action="(disable|enable)"/);
    assert.match(rowOf('rev'), /Revoke again/);
    assert.match(rowOf('carol'), /data-access-action="disable"/);
  });
});

test('why trusted shows a readable local date-time with the ISO kept in a title', async () => {
  await withAccess(async ({ controller, state }) => {
    state.people.get('dave').why = 'approved by op at 2026-06-15T13:03:09.872877+00:00';
    await controller.load();
    const html = renderAccess(controller.state);
    assert.match(html, /approved by op on [^<]*2026/);
    assert.match(html, /title="approved by op at 2026-06-15T13:03:09\.872877\+00:00"/);
    assert.doesNotMatch(html.replace(/title="[^"]*"/g, ''), /872877/);
  });
});

test('the person is a quiet link-style button and the first load reports freshness', async () => {
  await withAccess(async ({ client, controller }) => {
    await controller.load();
    assert.match(renderAccess(controller.state), /class="hd-btn hd-btn--quiet" data-access-action="select"/);
    const seen = [];
    const c = createAccessController(client, { onFreshness: (ok, message) => seen.push([ok, message]) });
    await c.load();
    assert.deepEqual(seen, [[true, undefined]]);
  });
  await withAccess(async ({ client }) => {
    const seen = [];
    await createAccessController(client, { onFreshness: (ok) => seen.push(ok) }).load();
    assert.deepEqual(seen, [false]);
  }, 'viewer');
});

test('every action button is disabled while a write is in flight', async () => {
  await withAccess(async ({ controller, state }) => {
    await controller.load();
    state.delay = 80;
    const pending = controller.decide('bob', 'approve');
    assert.equal(controller.state.busy, true);
    const html = renderAccess(controller.state);
    const buttons = html.match(/<button[^>]*data-access-action[^>]*>/g);
    assert.ok(buttons.length > 3);
    assert.ok(buttons.every(b => /\sdisabled[\s>]/.test(b)), buttons.join('\n'));
    await pending;
    assert.doesNotMatch(renderAccess(controller.state), /<button[^>]*disabled[^>]*data-access-action/);
  });
});

test('the confirm row buttons are disabled while the revoke is in flight', async () => {
  await withAccess(async ({ controller, state }) => {
    await controller.load();
    controller.askRevoke('carol');
    state.delay = 80;
    const pending = controller.confirmRevoke();
    assert.match(renderAccess(controller.state), /<button[^>]*disabled[^>]*data-access-action="confirm-revoke"|<button[^>]*data-access-action="confirm-revoke"[^>]*disabled/);
    await pending;
  });
});

test('a write that gets no answer says so and reloads', async () => {
  await withAccess(async ({ controller, state }) => {
    await controller.load();
    state.delay = 600;
    await controller.decide('bob', 'approve');
    assert.equal(controller.state.message, 'No answer yet \u2014 the action may have gone through; reloading');
    assert.equal(controller.state.busy, false);
    assert.ok(state.gets.filter(g => g === '/api/v1/access').length >= 2);
  });
});

test('select fetches only the person and keeps an earlier message', async () => {
  await withAccess(async ({ controller, state }) => {
    await controller.load();
    controller.state.message = 'Approved bob';
    state.gets.length = 0;
    await controller.select('carol');
    assert.deepEqual(state.gets, ['/api/v1/access/people/carol']);
    assert.equal(controller.state.message, 'Approved bob');
    assert.equal(controller.state.focus, 'detail');
    assert.match(renderAccess(controller.state), /data-access-detail-title tabindex="-1"|tabindex="-1" data-access-detail-title/);
  });
});

test('the detail pane has a Close button, and asking to revoke focuses Cancel', async () => {
  await withAccess(async ({ controller }) => {
    await controller.load();
    await controller.select('carol');
    assert.match(renderAccess(controller.state), /data-access-action="close-detail"/);
    controller.closeDetail();
    assert.equal(controller.state.selected, null);
    assert.doesNotMatch(renderAccess(controller.state), /data-access-detail/);
    controller.askRevoke('carol');
    assert.deepEqual(controller.state.focus, { action: 'cancel-revoke' });
    controller.cancelRevoke();
    assert.deepEqual(controller.state.focus, { action: 'ask-revoke', uid: 'carol' });
  });
});

test('the nav badge shows how many wait and hides at zero or on an unusable answer', () => {
  assert.deepEqual(accessBadge({ counts: { pending: 3, approved: 9 } }), { count: 3, critical: 0 });
  for (const body of [{ counts: { pending: 0 } }, { counts: {} }, {}, null, undefined, 'x']) assert.equal(accessBadge(body), null);
});
