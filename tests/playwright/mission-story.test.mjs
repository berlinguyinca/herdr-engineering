// Mission page: the fallback when the story is unavailable and the stored result on catalog rows.
import { test } from 'node:test';
import assert from 'node:assert';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { chromium } from 'playwright';

const REPO = path.resolve(import.meta.dirname, '..', '..');
const PY = process.env.PYTHON
  || (fs.existsSync(path.join(REPO, '.venv', 'bin', 'python'))
    ? path.join(REPO, '.venv', 'bin', 'python') : 'python3');

async function startServer(env = {}) {
  const proc = spawn(PY, [path.join(REPO, 'tests', 'playwright', 'server.py')], {
    env: { ...process.env, ...env }, stdio: ['ignore', 'pipe', 'pipe'],
  });
  const port = await new Promise((resolve, reject) => {
    let buf = '';
    const timer = setTimeout(() => reject(new Error('server start timeout')), 20000);
    proc.stdout.on('data', (d) => {
      buf += d.toString();
      const m = buf.match(/PORT=(\d+)/);
      if (m) { clearTimeout(timer); resolve(Number(m[1])); }
    });
    proc.on('exit', (c) => reject(new Error(`server exited early (${c})`)));
    proc.stderr.on('data', (d) => process.stderr.write(`[srv] ${d}`));
  });
  return { proc, port };
}

async function withApp(fn, env = {}) {
  const srv = await startServer({ BURST: '0', MISSION_STORY_SEED: '1', CI_OFFLINE: '1', ...env });
  let browser;
  try {
    const args = ['--no-sandbox'];
    browser = await chromium.launch(process.env.PLAYWRIGHT_CHROMIUM
      ? { headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM, args } : { headless: true, args });
    const page = await browser.newPage();
    return await fn({ page, base: `http://127.0.0.1:${srv.port}` });
  } finally {
    if (browser) { try { await browser.close(); } catch { /* noop */ } }
    try { srv.proc.kill(); } catch { /* noop */ }
  }
}

async function open(page, base, title) {
  const { missions } = await (await fetch(`${base}/api/v1/missions`)).json();
  const m = missions.find((x) => x.title === title);
  await page.goto(`${base}/#/missions/${encodeURIComponent(m.mission_id)}`);
}

test('when the story cannot be loaded the page still shows the recorded history', async () => {
  await withApp(async ({ page, base }) => {
    await page.route('**/api/v1/missions/*/story', (route) => route.fulfill({ status: 500, contentType: 'application/json', body: '{"error":"boom"}' }));
    await open(page, base, 'Alpha');
    await page.locator('details[data-history-panel="brief"]').waitFor({ timeout: 8000 });
    assert.equal(await page.locator('.ms').count(), 0);
  });
});

test('catalog rows carry the stored result and the result and repository filters narrow them', async () => {
  await withApp(async ({ page, base }) => {
    await page.goto(`${base}/#/missions?tab=finished`);
    await page.locator('[data-mission-key] .mc-result').first().waitFor({ timeout: 8000 });
    const alpha = page.locator('[data-mission-key]', { hasText: 'Alpha' });
    assert.match(await alpha.locator('.mc-result').textContent(), /Succeeded/);
    assert.match(await alpha.textContent(), /Last: PR #214 open/);
    await page.selectOption('#mc-result-filter', 'failed');
    await page.locator('#mc-result', { hasText: '0 matching' }).waitFor();
    assert.equal(await page.locator('[data-mission-key]', { hasText: 'Alpha' }).count(), 0);
    await page.selectOption('#mc-result-filter', 'all');
    await page.selectOption('#mc-repository', 'org/app');
    await page.locator('[data-mission-key]', { hasText: 'Alpha' }).waitFor();
    await page.goto(`${base}/#/missions?tab=failed`);
    await page.locator('[data-mission-key]', { hasText: 'Gamma' }).locator('.mc-result').waitFor({ timeout: 8000 });
    assert.match(await page.locator('[data-mission-key]', { hasText: 'Gamma' }).locator('.mc-result').textContent(), /Failed/);
    await page.setViewportSize({ width: 390, height: 800 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
  });
});
