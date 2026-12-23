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
    const page = await browser.newPage({ extraHTTPHeaders: { 'X-API-Key': 'op-key' } });
    await page.setViewportSize({ width: 1100, height: 900 });
    await callback(page, port);
  } finally { await browser?.close(); server.kill(); }
}

// nowrap keeps long ids and hashes on one line so the table wrapper scrolls instead of the page. Applied
// to every cell it also turned prose into one line that had to be scrolled sideways on a desktop, so prose
// cells carry data-wrap. This asserts computed styles rather than describing them: the opt-out was applied
// by inspection twice and each time missed cells. Both assertions guard the other -- that something long
// exists to wrap, and that nothing long is forced onto one line.
async function longCells(page) {
  return page.evaluate(() => {
    const cells = [...document.querySelectorAll('.hd-table-wrap .hd-table td')];
    const text = (td) => (td.textContent || '').trim();
    return {
      total: cells.length,
      noWrap: cells.filter((td) => getComputedStyle(td).whiteSpace === 'nowrap').length,
      long: cells.filter((td) => text(td).length > 80).map((td) => text(td).slice(0, 60)),
      longAndNoWrap: cells.filter((td) => text(td).length > 80 && getComputedStyle(td).whiteSpace === 'nowrap').map((td) => text(td).slice(0, 60)),
    };
  });
}

test('long ids keep their width while prose cells still wrap (deployments)', async () => {
  await withServer(['deployments-server.py', 'ci'], async (page, port) => {
    await page.goto(`http://127.0.0.1:${port}/#/deployments`);
    await page.waitForSelector('.hd-table-wrap .hd-table td');
    await page.waitForTimeout(600);
    // Open a drill-down so the timeline and escalation cells are rendered. The toggle is the button; the
    // row it controls is hidden until this fires.
    await page.locator('[data-deploy-toggle]').first().click();
    await page.locator('[data-deploy-timeline]:not([hidden])').first().waitFor();
    const r = await longCells(page);
    assert.ok(r.total > 0, 'no table cells found: the fixture produced no table');
    assert.ok(r.long.length > 0, `no cell longer than 80 characters, so the wrap assertion proves nothing: ${JSON.stringify(r)}`);
    assert.ok(r.noWrap > 0, 'no cell kept its width, so the nowrap rule is not applying at all');
    assert.deepEqual(r.longAndNoWrap, [], `prose cells forced onto one line: ${JSON.stringify(r.longAndNoWrap)}`);
  });
});

// Access needs a key: unauthenticated the page is hidden and has no cells, which made the first version of
// this test pass by asserting nothing.
test('long ids keep their width while prose cells still wrap (access)', async () => {
  await withServer(['access-server.py'], async (page, port) => {
    await page.goto(`http://127.0.0.1:${port}/#/access`);
    // [data-access-row] alone: access-view.js never renders herdr-empty, so accepting one would let the
    // wait resolve on another view's empty state and make the check below a race.
    await page.waitForSelector('[data-access-row]', { timeout: 15000 });
    const r = await longCells(page);
    assert.ok(r.total > 0, 'no table cells: the Access page did not load, so this test asserts nothing');
    // The revoke confirmation is the long prose cell in this view; it only appears once asked for.
    await page.locator('[data-access-action="ask-revoke"]').first().click();
    await page.locator('[data-access-confirm]').first().waitFor({ timeout: 10000 });
    const confirm = await page.evaluate(() => {
      const td = document.querySelector('[data-access-confirm] td');
      if (!td) return null;
      return { length: (td.textContent || '').length, ws: getComputedStyle(td).whiteSpace };
    });
    assert.ok(confirm, 'the revoke confirmation cell was not found');
    assert.ok(confirm.length > 80, `the confirmation cell is unexpectedly short: ${confirm.length}`);
    assert.equal(confirm.ws, 'normal', `the revoke confirmation is forced onto one line (white-space: ${confirm.ws})`);

    // Open a person's detail so the history Reason cell is rendered, and assert on the 'Why trusted'
    // column by position rather than by text length: this fixture has no long prose there, so a length
    // filter would skip the very cell that can lose its data-wrap unnoticed.
    await page.locator('[data-access-action="select"]').first().click();
    await page.waitForTimeout(600);
    const cells = await page.evaluate(() => {
      const why = document.querySelectorAll('.hd-table-wrap .hd-table tbody tr[data-access-row] td')[1];
      const reason = [...document.querySelectorAll('.hd-table-wrap .hd-table tbody td')].find((td) => (td.textContent || '').includes('approved by'));
      return { why: why ? getComputedStyle(why).whiteSpace : null, reason: reason ? getComputedStyle(reason).whiteSpace : null };
    });
    assert.ok(cells.why, 'the Why trusted cell was not found');
    assert.equal(cells.why, 'normal', `the Why trusted column is forced onto one line (white-space: ${cells.why})`);
    if (cells.reason !== null) {
      assert.equal(cells.reason, 'normal', `the history Reason cell is forced onto one line (white-space: ${cells.reason})`);
    }
  });
});
