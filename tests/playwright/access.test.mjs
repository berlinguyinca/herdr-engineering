import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { chromium } from 'playwright';

const ROOT = path.resolve(import.meta.dirname, '../..');
const PYTHON = process.env.PYTHON || (fs.existsSync(path.join(ROOT, '.venv/bin/python')) ? path.join(ROOT, '.venv/bin/python') : 'python3');
const SHOTS = path.join(ROOT, '.superpowers/screenshots');

async function withAccess(callback, { key = 'op-key' } = {}) {
  const server = spawn(PYTHON, [path.join(ROOT, 'tests/playwright/access-server.py')], { cwd: ROOT, env: process.env, stdio: ['ignore', 'pipe', 'pipe'] });
  let browser, output = '';
  try {
    const port = await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => reject(new Error('Access server did not start')), 30000);
      server.stdout.on('data', data => { output += data; const match = output.match(/PORT=(\d+)/); if (match) { clearTimeout(timeout); resolve(Number(match[1])); } });
      server.stderr.on('data', data => process.stderr.write(`[access-server] ${data}`));
      server.once('exit', code => { clearTimeout(timeout); reject(new Error(`Access server exited ${code}`)); });
    });
    const options = { headless: true, args: ['--no-sandbox'] };
    if (process.env.PLAYWRIGHT_CHROMIUM) options.executablePath = process.env.PLAYWRIGHT_CHROMIUM;
    browser = await chromium.launch(options);
    const context = await browser.newContext({ extraHTTPHeaders: { 'X-API-Key': key }, viewport: { width: 1440, height: 1000 } });
    const page = await context.newPage();
    const dialogs = [], requests = [];
    page.on('request', request => requests.push({ url: request.url(), method: request.method(), body: request.postData() }));
    page.on('dialog', async dialog => { dialogs.push(dialog.message()); await dialog.accept(); });
    await page.goto(`http://127.0.0.1:${port}/#/access`);
    await callback({ page, dialogs, requests });
  } finally {
    await browser?.close();
    server.kill();
  }
}

async function until(check, ms = 8000) {
  const end = Date.now() + ms;
  for (;;) {
    try { return await check(); } catch (error) { if (Date.now() > end) throw error; await new Promise(r => setTimeout(r, 50)); }
  }
}
const count = (locator, n) => until(async () => assert.equal(await locator.count(), n));
const hasText = (locator, pattern) => until(async () => assert.match(await locator.first().innerText(), pattern));

test('operator approves a waiting person and revokes another', async () => {
  await withAccess(async ({ page, dialogs, requests }) => {
    const waiting = page.locator('[data-access-waiting-row]');
    const everyone = page.locator('[data-access-row]');
    await count(waiting, 2);
    await hasText(page.locator('[data-access-banner]'), /2 waiting/);
    await hasText(page.locator('[data-access-keys]'), /coming in the next update/);
    await count(everyone, 3);
    const op = everyone.filter({ hasText: 'operator' });
    await count(op.locator('[data-access-action="disable"], [data-access-action="ask-revoke"]'), 0);
    await until(async () => assert.doesNotMatch(await page.locator('herdr-freshness').first().innerText(), /waiting for first update/));
    await page.locator('[data-access-row][data-uid="carol"] [data-access-action="select"]').focus();
    await page.keyboard.press('Enter');
    await count(page.locator('[data-access-detail]'), 1);

    await waiting.filter({ hasText: 'bob@example.org' }).getByRole('button', { name: 'Approve' }).click();
    await count(waiting, 1);
    await count(everyone, 4);
    assert.ok(requests.some(r => r.method === 'POST' && /\/api\/v1\/access\/people\/bob\/approve$/.test(r.url)));

    const lab = everyone.filter({ hasText: 'lab@example.org' });
    await lab.getByRole('button', { name: 'Revoke' }).click();
    const confirm = page.locator('[data-access-confirm]');
    await hasText(confirm, /revokes the 2 links they created/);
    assert.equal(requests.filter(r => /\/lab\/revoke$/.test(r.url)).length, 0);
    await page.screenshot({ path: path.join(SHOTS, 'access-confirm.png'), fullPage: true });
    await confirm.getByRole('button', { name: 'Revoke access' }).click();
    await until(() => assert.ok(requests.some(r => r.method === 'POST' && /\/api\/v1\/access\/people\/lab\/revoke$/.test(r.url))));
    await count(page.locator('[data-access-confirm]'), 0);
    await hasText(page.locator('[data-access-row]', { hasText: 'lab@example.org' }), /revoked/);
    await hasText(page.locator('[data-access-row]', { hasText: 'lab@example.org' }), /Revoke again/);
    await count(page.locator('[data-access-row]', { hasText: 'lab@example.org' }).locator('[data-access-action="disable"], [data-access-action="enable"]'), 0);
    assert.deepEqual(dialogs, []);
    await page.screenshot({ path: path.join(SHOTS, 'access.png'), fullPage: true });

    await page.locator('[data-access-filter]').fill('carol');
    await count(everyone, 1);
  });
});

test('a viewer key sees no Access page', async () => {
  await withAccess(async ({ page }) => {
    await until(async () => assert.equal(await page.locator('#access-view').isVisible(), false));
    assert.equal(await page.locator('[data-access-waiting]').count(), 0);
  }, { key: 'view-key' });
});

test('keyboard only: focus follows the pane, the confirm row and Escape', async () => {
  await withAccess(async ({ page, requests }) => {
    const focused = () => page.evaluate(() => ({ action: document.activeElement?.dataset?.accessAction || '', title: document.activeElement?.hasAttribute('data-access-detail-title') }));
    await count(page.locator('[data-access-row]'), 3);
    await page.locator('[data-access-row][data-uid="carol"] [data-access-action="select"]').focus();
    await page.keyboard.press('Enter');
    await until(async () => assert.equal((await focused()).title, true));
    await page.keyboard.press('Escape');
    await count(page.locator('[data-access-detail]'), 0);
    await until(async () => assert.equal((await focused()).action, 'select'));

    await page.locator('[data-access-row][data-uid="carol"] [data-access-action="ask-revoke"]').focus();
    await page.keyboard.press('Enter');
    await until(async () => assert.equal((await focused()).action, 'cancel-revoke'));
    await page.keyboard.press('Escape');
    await count(page.locator('[data-access-confirm]'), 0);
    await until(async () => assert.equal((await focused()).action, 'ask-revoke'));
    assert.equal(requests.filter(r => r.method === 'POST').length, 0);

    // Disable keeps focus on the same row's button after the page redraws.
    await page.locator('[data-access-row][data-uid="carol"] [data-access-action="disable"]').focus();
    await page.keyboard.press('Enter');
    await hasText(page.locator('[data-access-row][data-uid="carol"]'), /disabled/);
    await until(async () => assert.equal((await focused()).action, 'enable'));
  });
});

test('every action button is disabled while a write is in flight', async () => {
  await withAccess(async ({ page }) => {
    await count(page.locator('[data-access-row]'), 3);
    await page.route('**/api/v1/access/people/dave/approve', async route => { await new Promise(r => setTimeout(r, 700)); await route.continue(); });
    await page.locator('[data-access-waiting-row][data-uid="dave"]').getByRole('button', { name: 'Approve' }).click();
    await until(async () => assert.equal(await page.locator('[data-access-action]:not([disabled])').count(), 0));
    await count(page.locator('[data-access-waiting-row]'), 1);          // the answer arrives and the buttons come back
    await until(async () => assert.ok(await page.locator('[data-access-action]:not([disabled])').count() > 0));
  });
});
