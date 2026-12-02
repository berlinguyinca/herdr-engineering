// The Access page against a real local HTTP server that serves fixture JSON from the Access API's shapes.
import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { HerdrClient } from './herdr-web-client/client.js';
import { createAccessController, renderAccess, REVOKE_CONFIRM } from './access-view.js';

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
  const state = { people, posts: [], key: 'op', failRevoke: false };
  const next = { approve: 'approved', deny: 'denied', disable: 'disabled', enable: 'approved', revoke: 'revoked' };
  const server = http.createServer((req, res) => {
    const send = (status, body) => { res.writeHead(status, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(body)); };
    if (req.headers['x-api-key'] !== state.key && !(req.headers['x-api-key'] === undefined && state.key === 'op')) return send(403, { error: 'operator only' });
    const url = new URL(req.url, 'http://x');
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
        if (post[2] === 'revoke' && state.failRevoke) return send(502, { error: 'access revoked in collab; revoking links failed — run revoke again' });
        send(200, { row: person, links_revoked: post[2] === 'revoke' ? person.links_created : 0 });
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
  try { await run({ ...f, client, controller: createAccessController(client) }); } finally { f.server.close(); }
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
