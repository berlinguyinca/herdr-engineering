// The dashboard app (packages/index.html) under the visual harness, WITHOUT a control-plane process.
//
// The collaboration surfaces are captured over a real server fixture (real_server.py). The Missions page
// lives in the dashboard app instead, which only needs a static file server over packages/ and the /api/v1 routes it calls. So
// the harness serves packages/ itself and answers /api/v1 from the deterministic fixtures below (page.route, like the live-view
// tests in helpers/live.mjs): no network, no server process, fixed ids and timestamps. The browser clock is fixed by capture()
// (page.clock.setFixedTime), so every "age" the pages print is computed against CFG.screenshots.fixed_clock.
//
// A surface opts in with `app: 'dashboard'`, a `hash` (the route) and optional `steps`. visual-baselines.mjs capture() calls
// openDashboard() for it instead of openReal().
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { CFG, REPO } from './ui-gates-lib.mjs';
import { routeFixture } from './dashboard-fixtures.mjs';

const PACKAGES = path.join(REPO, 'packages');
const TYPES = { '.js': 'text/javascript', '.mjs': 'text/javascript', '.css': 'text/css', '.html': 'text/html', '.json': 'application/json', '.svg': 'image/svg+xml', '.md': 'text/markdown', '.woff2': 'font/woff2' };

let serverPromise = null;
/** One static server for the whole process, unref'd so it never keeps a finished run alive. */
export function dashboardOrigin() {
  serverPromise ||= new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const url = new URL(req.url, 'http://x');
      const file = path.resolve(PACKAGES, '.' + decodeURIComponent(url.pathname === '/' ? '/index.html' : url.pathname));
      if (!file.startsWith(PACKAGES + path.sep) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) { res.writeHead(404); return res.end('not found'); }
      res.writeHead(200, { 'content-type': TYPES[path.extname(file)] || 'application/octet-stream' });
      fs.createReadStream(file).pipe(res);
    });
    server.listen(0, '127.0.0.1', () => { server.unref(); resolve(`http://127.0.0.1:${server.address().port}`); });
  });
  return serverPromise;
}

// ---- the fixed instant every fixture is relative to ------------------------------------------------------------------------
const NOW = Date.parse(CFG.screenshots.fixed_clock);
const ago = (seconds) => new Date(NOW - seconds * 1000).toISOString().replace('.000Z', 'Z');

// ---- Missions --------------------------------------------------------------------------------------------------------------
function projection(key, { title, status = 'EXECUTING', summary, health = 'active', host = 'beast', reportAge = 2, coverage, waiting, workers = [], output = 20 }) {
  const id = key.split(':')[1];
  return {
    contract_version: 1, mission_key: key, host_id: host, observed_at: ago(reportAge), snapshot_at: ago(reportAge), activity_snapshot_at: ago(reportAge), connection: 'connected',
    mission: { id, title, status },
    freshness: { state: 'live', age_seconds: reportAge, stale_after_seconds: 3600, disconnect_after_seconds: 7200 },
    activity: { health, currentActivity: { summary }, acceptanceCoverage: coverage, lastOutputAt: ago(output), workerDetails: workers,
      ...(waiting ? { waitingReason: waiting.reason, waitingSince: ago(waiting.since) } : {}) },
  };
}
const worker = (id, state, ended = false) => ({ id, state, ...(ended ? { endedAt: ago(600) } : {}) });
const MISSION_ACTIVITY = [
  projection('pi:M-201', { title: 'Add a health endpoint to the gateway', summary: 'Running the gateway test suite', coverage: { completed: 3, total: 5 }, host: 'beast', workers: [worker('w1', 'running'), worker('w2', 'running'), worker('w3', 'complete', true)] }),
  projection('pi:M-202', { title: 'Migrate the router tests to the new fixtures', summary: 'Rewriting fixtures for the hosts page', coverage: { completed: 1, total: 4 }, host: 'bender', workers: [worker('w4', 'running')], output: 95 }),
  projection('pi:M-203', { title: 'Fix the flaky relay sticky-bias test', health: 'blocked', summary: 'Waiting for a reviewer to unblock the branch', coverage: { completed: 0, total: 3 }, host: 'beast',
    waiting: { reason: 'review_required', since: 1500 }, workers: [worker('w5', 'blocked')], output: 1500 }),
  // a report older than its freshness window: last known, never counted as running
  { ...projection('pi:M-204', { title: 'Draft the quarterly capacity note', summary: 'Collecting GPU hours per model', host: 'nibbler', reportAge: 4 * 3600, output: 4 * 3600 }),
    freshness: { state: 'stale', age_seconds: 4 * 3600, stale_after_seconds: 3600, disconnect_after_seconds: 7200 } },
];
const MISSIONS = [
  { mission_id: 'M-301', source: 'herdr', title: 'Roll out the unified gateway scheduling image', status: 'active', stage: 'implementation', purpose: 'Roll the gateway image out to zapp and bender', host_id: 'zapp', updated_at: ago(7200), last_seen_at: ago(7200) },
  { mission_id: 'M-302', source: 'herdr', title: 'Replace the CI cache layer', status: 'failed', stage: 'verification', purpose: 'Swap the cache layer for the shared one', host_id: 'bender', updated_at: ago(86400), last_seen_at: ago(86400) },
  { mission_id: 'M-303', source: 'herdr', title: 'Publish the benchmark workspace', status: 'complete', stage: 'done', purpose: 'Publish the redesigned workspace', host_id: 'beast', updated_at: ago(172800), last_seen_at: ago(172800) },
  { mission_id: 'M-304', source: 'herdr', title: 'Tidy the host telemetry labels', status: 'closed', stage: 'done', purpose: 'Rename the telemetry labels', host_id: 'nibbler', updated_at: ago(259200), last_seen_at: ago(259200) },
];
const MISSION_OUTCOMES = {
  'M-302': { result: 'failed', duration_s: 5400, agent_count: 3, repository: 'org/ci', last_event: 'verification failed: cache key mismatch' },
  'M-303': { result: 'succeeded', duration_s: 12600, agent_count: 4, repository: 'org/bench', last_event: 'pull request merged' },
  'M-304': { result: 'succeeded', duration_s: 840, agent_count: 1, repository: 'org/herdr', last_event: 'labels renamed' },
};

/** The Missions answers above first, then the fixtures of every other dashboard route (dashboard-fixtures.mjs). */
export const fixtureAnswer = (pathname, method, params = new URLSearchParams()) => apiAnswer(pathname, method) ?? routeFixture(pathname, method, params, { now: NOW, ago });

/** Every API request the pages made, "METHOD path -> fixture|MISS": the capture entry point reports misses, never hides them. */
export const API_LOG = new Set();

/** The /api/v1 answers. Reads only: a surface never mutates anything. Unknown routes answer {} like the live-view tests do. */
export function apiAnswer(pathname, method = 'GET') {
  switch (pathname) {
    case '/api/v1/health': return { status: 'ok', capabilities: [] };
    case '/api/v1/mission-activity': return { activities: MISSION_ACTIVITY };
    case '/api/v1/missions': return { missions: MISSIONS };
    case '/api/v1/mission-outcomes': return { outcomes: MISSION_OUTCOMES };
    default:
      return undefined;   // not a missions answer: dashboard-fixtures.mjs has the rest, and an unknown route is a MISS, never {}
  }
}

/**
 * Open the dashboard at `hash` in a fresh context. The caller (capture) fixes the clock and injects the bundled fonts; this sets up
 * what only this app needs: the stubbed API, a silent event stream, and no calm/theme state from storage.
 * Returns { ctx, page } like openReal.
 */
/** `log` given (the capture matrix): strict, an unanswered route is a logged 404 MISS. Omitted (the pinned baselines and the a11y gate): the original behaviour, unknown routes answer {}. */
export async function openDashboard(browser, hash, ctxOpts = {}, log) {
  const origin = await dashboardOrigin();
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, ...ctxOpts });
  const page = await ctx.newPage();
  // no network beyond the loopback static server: any other request is refused
  await ctx.route('**/*', (route) => (route.request().url().startsWith(origin) || route.request().url().startsWith('data:') ? route.fallback() : route.abort()));
  await page.route('**/api/v1/**', (route) => {
    const u = new URL(route.request().url());
    const answer = fixtureAnswer(u.pathname, route.request().method(), u.searchParams);
    if (!log) return route.fulfill({ json: apiAnswer(u.pathname, route.request().method()) ?? {} });
    log.add(`${route.request().method()} ${u.pathname} -> ${answer === undefined ? 'MISS' : 'fixture'}`);
    return answer === undefined ? route.fulfill({ status: 404, json: { error: 'no fixture for ' + u.pathname } }) : route.fulfill({ json: answer });
  });
  await page.addInitScript(() => {
    window.EventSource = class { constructor(url) { this.url = String(url); } close() {} };
  });
  await page.clock.setFixedTime(new Date(CFG.screenshots.fixed_clock));
  await page.goto(`${origin}/index.html#${hash}`);
  // Form controls the dashboard leaves unstyled take the browser's own default font (here fontconfig's Liberation Mono), which is a host
  // font and not a bundled one. The harness gives them the design system's sans so the pixels do not depend on the host.
  await page.addStyleTag({ content: 'input,textarea,select,button{font-family:var(--font-sans)}' });
  return { ctx, page };
}

// Size cap (6144 KB for all baselines): the pages are tall (Missions 961px) and 100 baselines already take 4.5 MB,
// so the matrix is desktop light, desktop dark and mobile light. Left out: tablet (768px uses the same collapsed layout as mobile, 375px, so
// the mobile baseline covers the layout) and mobile dark (the colours are pinned by desktop dark). Listed in the test matrix as a known limit.
// Desktop only (2026-11-11): the dashboard is used on desktops, so phone and tablet pixel baselines are not kept; phone reflow stays gated by
// ui-gates-dashboard-a11y.
const SKIP = ['tablet-light', 'tablet-dark', 'mobile-light', 'mobile-dark'];
export const DASHBOARD_SURFACES = [
  { slug: 'dashboard-missions', app: 'dashboard', fullPage: true, skip: SKIP, hash: '/missions', proof: '[data-mission-key]',
    steps: async (page) => { await page.locator('[data-mission-key="pi:M-203"]').waitFor(); await page.locator('#mc-result').filter({ hasText: 'matching current missions' }).waitFor(); await page.evaluate(() => document.activeElement?.blur()); },
    regions: [{ name: 'groups', selector: '#mc-groups' }] }
];
