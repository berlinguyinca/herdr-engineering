import test from 'node:test';
import assert from 'node:assert/strict';
import { askGateway, closedText, streamUrl, withCtrl } from './live-terminal.js';

test('the stream address keeps the gateway and encodes the terminal id', () => {
  assert.equal(streamUrl('https://beast.t.ts.net:29990', 'term_a/b', { mode: 'control', cols: 80 }), 'wss://beast.t.ts.net:29990/v1/panes/term_a%2Fb/terminal?mode=control&cols=80');
  assert.equal(streamUrl('http://100.64.0.2:29990', 'term_a'), 'ws://100.64.0.2:29990/v1/panes/term_a/terminal');
});

test('Ctrl changes one key only', () => {
  assert.equal(withCtrl('c'), '\x03');
  assert.equal(withCtrl('['), '\x1b');
  assert.equal(withCtrl('ls'), 'ls');
  assert.equal(withCtrl('é'), 'é');
});

test('a closed stream says why', () => {
  assert.match(closedText(1000, 'terminal attach taken over'), /taken over/);
  assert.match(closedText(4403, ''), /revoked/);
  assert.match(closedText(1006, ''), /lost/);
});

test('an https page is told about a gateway without a certificate before any request', async () => {
  await assert.rejects(askGateway('http://beast:29990', { pageProtocol: 'https:', fetchImpl: () => assert.fail('no request') }), /certificate/);
  const ok = { ok: true, json: async () => ({ access: 'observe' }) };
  assert.deepEqual(await askGateway('https://beast:29990', { pageProtocol: 'https:', fetchImpl: async () => ok }), { access: 'observe' });
});
