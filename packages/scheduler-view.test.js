import test from 'node:test';
import assert from 'node:assert/strict';
import { renderSchedulingView } from './scheduler-view.js';

test('dashboard exposes revision-bound policy controls and safe placement explanations', () => {
  const html = renderSchedulingView({ hosts: [{ host_uid: 'host-a', host_name: '<script>host</script>',
    policy: { mode: 'manual_only', revision: 7 }, telemetry: {} }], history: [{
    request_id: '<img src=x onerror=boom>', state: 'queued', agent_family: 'codex',
    explanations: { 'host-a': { reason_codes: ['HOST_MANUAL_ONLY'], score: 0 } },
  }], queue: [] });
  assert.match(html, /data-scheduler-policy/);
  assert.match(html, /data-policy-reload/);
  assert.match(html, /Recent placement requests/);
  assert.match(html, /HOST_MANUAL_ONLY/);
  assert.match(html, /&lt;img/);
  assert.doesNotMatch(html, /<script>|<img src=x/);
});

test('eligibility metrics exclude stale automatic hosts', () => {
  const html = renderSchedulingView({ hosts: [{ host_uid: 'stale', trusted: true,
    owned: true, reachable: true, policy: { mode: 'automatic' },
    telemetry: { freshness_seconds: 90 } }] });
  assert.match(html, /label="Eligible hosts" value="0"/);
});

test('execution claim metric does not present claims as running processes', () => {
  const html = renderSchedulingView({ hosts: [], claimed_executions: 2, running_agents: 99 });
  assert.match(html, /label="Claimed executions" value="2"/);
  assert.doesNotMatch(html, /label="Running agents"/);
});

test('scheduling view labels mac manual-only and stale telemetry explicitly', () => {
  const html = renderSchedulingView({ hosts: [
    { host_uid: 'mac-uid', host_name: 'mac.lan', platform: 'darwin', trusted: true, owned: true, reachable: true,
      policy: { mode: 'manual_only', revision: 3 }, telemetry: { freshness_seconds: 61 }, capacity: {} },
    { host_uid: 'beast-uid', host_name: 'beast', platform: 'linux', trusted: true, owned: true, reachable: true,
      policy: { mode: 'automatic', revision: 2 }, telemetry: { freshness_seconds: 2 }, capacity: { total_cpu: 16 } },
  ] });
  assert.match(html, /Manual only/);
  assert.match(html, /stale telemetry/);
  assert.match(html, /Eligible hosts/);
  assert.match(html, /Eligible hosts/);
  assert.match(html, /Preview placement/);
});


test('cluster controls are separate from native host policy and explain zero capacity', () => {
  const html = renderSchedulingView({ hosts: [] });
  assert.match(html, /data-cluster-capacity/);
  assert.match(html, /Slurm reservations/);
  assert.match(html, /zero/i);
});
