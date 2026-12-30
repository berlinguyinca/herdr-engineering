import test from 'node:test';
import assert from 'node:assert/strict';
import { ENTITY_KINDS, ENTITY_ROUTES, entityHref, entityLabel, forgePrUrl } from '../entity-links.js';

test('every kind builds the expected hash', () => {
  assert.equal(entityHref('session', 'herdr:beast:eng:p1'), '#/herd/session/herdr%3Abeast%3Aeng%3Ap1');
  assert.equal(entityHref('host', 'beast'), '#/hosts/beast');
  assert.equal(entityHref('service', 's'), '#/services/s');
  assert.equal(entityHref('ci', '12', { repository: 'o/r' }), '#/ci?search=12&repository=o%2Fr');
  assert.equal(entityHref('review', 'r1'), '#/reviews?search=r1');
  assert.equal(entityHref('project', 'o/r'), '#/github?repository=o%2Fr');
  assert.equal(entityHref('llm-session', 'x y'), '#/llm/session/x%20y');
  assert.equal(entityHref('intel-project', 'p-binbase', { event: 'e 1' }), '#/intelligence?project=p-binbase&event=e+1');
  assert.equal(entityHref('artifact', 'a/1'), '#/artifacts/a%2F1');
  assert.equal(entityHref('handoff', 'h 1'), '#/handoffs?open=h+1');
  assert.equal(ENTITY_KINDS.length, 11);
});

test('only supported entity kinds can supply a route or label', () => {
  assert.deepEqual(Object.keys(ENTITY_ROUTES).sort(), ['artifact','ci','handoff','host','intel-project','llm-session','pr','project','review','service','session']);
  assert.equal(Object.hasOwn(ENTITY_ROUTES, 'unknown'), false);
  assert.equal(ENTITY_KINDS.includes('unknown'), false);
  assert.equal(entityHref('unknown', 'm1'), null);
  // A retired kind has no name of its own: it falls back to the generic label, and a record's
  // own title still wins for any kind (labels prefer names; the kind only supplies the fallback).
  assert.equal(entityLabel('unknown', {}), 'Item');
  assert.equal(entityLabel('unknown', { id: 'm1' }), 'Item m1');
  assert.equal(entityLabel('session', { title: 'Fix parser', id: 's1' }), 'Fix parser');
});

test('unknown kind, empty or overlong id give null', () => {
  for (const bad of [['nope', 'a'], ['session', ''], ['session', null], ['session', undefined], ['__proto__', 'a'], ['toString', 'a'], ['session', 'x'.repeat(301)]]) {
    assert.equal(entityHref(...bad), null, String(bad));
  }
});

test('hostile ids are encoded and round-trip through decodeURIComponent', () => {
  for (const id of ['a/b', '100%', 'a:b', `q"uote'`, 'ünï/😀', '../../x', 'a?b#c', '<script>']) {
    const href = entityHref('session', id);
    assert.match(href, /^#\/herd\/session\/[^/?#"'<>\s]+$/);
    assert.equal(decodeURIComponent(href.slice('#/herd/session/'.length)), id);
  }
});

test('labels prefer names and never throw', () => {
  assert.equal(entityLabel('session', { title: 'Fix parser', id: 's1' }), 'Fix parser');
  assert.equal(entityLabel('ci', { repository: 'o/r', run_number: 4 }), 'o/r · run #4');
  assert.equal(entityLabel('pr', { repository: 'o/r', number: 9 }), 'o/r #9');
  assert.equal(entityLabel('host', { id: 'beast' }), 'Host beast');
  assert.equal(entityLabel('host', null), 'Host');
  assert.equal(entityLabel('zzz', {}), 'Item');
  assert.equal(entityLabel('session', { label: 'x'.repeat(500) }).length, 120);
});

test('forge urls come from structured fields only', () => {
  assert.equal(forgePrUrl('o/r', 5), 'https://github.com/o/r/pull/5');
  for (const bad of [['o/r/x', 1], ['javascript:alert(1)//x', 1], ['o/r', 0], ['o/r', '5'], [null, 1], ['o r/x', 1]]) assert.equal(forgePrUrl(...bad), null);
});
