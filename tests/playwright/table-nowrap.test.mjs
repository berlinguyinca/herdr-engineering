import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { chromium } from 'playwright';

const ROOT = path.resolve(import.meta.dirname, '../..');
const PYTHON = process.env.PYTHON || (fs.existsSync(path.join(ROOT, '.venv/bin/python')) ? path.join(ROOT, '.venv/bin/python') : 'python3');

async function withServer(args, callback) {
  const server = spawn(PYTHON, [path.join(ROOT, 'tests/playwright', args[0]), ...args.slice(1)], { cwd: ROOT, env: process.env, stdio: ['ignore', 'pipe', 'pipe'] });
  let browser, output = '';
  try {
    const port = await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => reject(new Error('server did not start')), 30000);
      server.stdout.on('data', data => { output += data; const m = output.match(/PORT=(\d+)/); if (m) { clearTimeout(timeout); resolve(Number(m[1])); } });
      server.stderr.on('data', d => process.stderr.write(`[server] ${d}`));
      server.once('exit', c => { clearTimeout(timeout); reject(new Error(`server exited ${c}`)); });
    });
    const options = { headless: true, args: ['--no-sandbox'] };
    if (process.env.PLAYWRIGHT_CHROMIUM) options.executablePath = process.env.PLAYWRIGHT_CHROMIUM;
    browser = await chromium.launch(options);
    const page = await browser.newPage();
    await page.setViewportSize({ width: 1100, height: 900 });
    await callback(page, port);
  } finally { await browser?.close(); server.kill(); }
}

// nowrap keeps long ids and hashes on one line so the table wrapper scrolls instead of the page. Applied
// to every cell it also turned prose into one line that had to be scrolled sideways on a desktop, so
// prose cells carry data-wrap. This asserts the two computed styles rather than describing them: the
// first attempt at this rule missed six prose cells and the regression was only found by review.
test('id cells keep their width while prose cells still wrap', async () => {
  await withServer(['deployments-server.py', 'ci'], async (page, port) => {
    await page.goto(`http://127.0.0.1:${port}/#/deployments`);
    await page.waitForSelector('.hd-table-wrap .hd-table td');
    await page.locator('[data-deploy-problem]').first().waitFor({ timeout: 15000 }).catch(() => {});
    const result = await page.evaluate(() => {
      const cells = [...document.querySelectorAll('.hd-table-wrap .hd-table td')];
      const wrapped = cells.filter((td) => getComputedStyle(td).whiteSpace === 'normal');
      const noWrap = cells.filter((td) => getComputedStyle(td).whiteSpace === 'nowrap');
      // A prose cell that did not wrap is the bug. Look for one that is long enough to have needed it.
      const proseNotWrapped = cells.filter((td) => (td.textContent || '').length > 80 && getComputedStyle(td).whiteSpace === 'nowrap');
      return { total: cells.length, wrapped: wrapped.length, noWrap: noWrap.length, proseNotWrapped: proseNotWrapped.map((td) => (td.textContent || '').slice(0, 70)) };
    });
    assert.ok(result.total > 0, 'no table cells found');
    assert.ok(result.noWrap > 0, 'no cell kept its width, so the nowrap rule is not applying at all');
    assert.deepEqual(result.proseNotWrapped, [], `prose cells forced onto one line: ${JSON.stringify(result.proseNotWrapped)}`);
  });
});
