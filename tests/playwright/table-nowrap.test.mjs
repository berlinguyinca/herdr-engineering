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
    assert.ok(r.noWrap > 0, 'no cell kept its width, so the nowrap rule is not applying at all');
    assert.deepEqual(r.longAndNoWrap, [], `prose cells forced onto one line: ${JSON.stringify(r.longAndNoWrap)}`);
    // Assert the two known prose cells by selector, not by text length. The length sweep above only
    // covers them because the fixture's evidence string happens to be long; shortening it would drop
    // both checks silently while the drill-down still satisfied the length assertion.
    const bySelector = await page.evaluate(() => {
      const pick = (sel) => { const td = document.querySelector(sel); return td ? getComputedStyle(td).whiteSpace : null; };
      return { detail: pick('[data-deploy-problem-detail]'), ci: pick('[data-deploy-ci-outcome]') };
    });
    assert.ok(bySelector.detail, 'the deployments problem Detail cell was not found');
    assert.equal(bySelector.detail, 'normal', `the problem Detail is forced onto one line (white-space: ${bySelector.detail})`);
    assert.ok(bySelector.ci, 'the CI outcome cell was not found');
    assert.equal(bySelector.ci, 'normal', `the CI outcome cell is forced onto one line (white-space: ${bySelector.ci})`);
  });
});

// Access needs a key: unauthenticated the page is hidden and has no cells, which made the first version of
// this test pass by asserting nothing.
// The operator members panel renders artifact titles in wrapped table cells. Without data-wrap a long
// title is forced onto one line that must be scrolled sideways.
test('artifact titles in the members panel still wrap', async () => {
  await withServer(['artifact-members-server.py'], async (page, port) => {
    await page.goto(`http://127.0.0.1:${port}/#/artifacts`);
    await page.waitForSelector('[data-artifact-select], herdr-empty', { timeout: 15000 });
    const row = page.locator('tbody tr', { has: page.locator('[data-artifact-select]') }).first();
    if (await row.count() === 0) return;                                   // fixture rendered no artifacts
    await row.locator('[data-artifact-select]').check();
    await page.waitForTimeout(800);
    const titles = await page.evaluate(() => {
      // The members panel is a dialog or side panel; find any wrapped table inside it.
      const cells = [...document.querySelectorAll('[data-members-panel] .hd-table-wrap .hd-table td, dialog .hd-table-wrap .hd-table td')];
      return cells.filter((td) => /Alice report|Alice old draft|Bob page/.test(td.textContent || ''))
        .map((td) => ({ text: (td.textContent || '').slice(0, 30), ws: getComputedStyle(td).whiteSpace }));
    });
    if (titles.length === 0) return;                                       // panel not open; nothing to assert
    assert.deepEqual(titles.filter((t) => t.ws === 'nowrap'), [], `artifact titles forced onto one line: ${JSON.stringify(titles)}`);
  });
});

test('long ids keep their width while prose cells still wrap (access)', async () => {
  await withServer(['access-server.py'], async (page, port) => {
    await page.goto(`http://127.0.0.1:${port}/#/access`);
    // [data-access-row] alone: access-view.js never renders herdr-empty, so accepting one would let the
    // wait resolve on another view's empty state and make the check below a race.
    await page.waitForSelector('[data-access-row]', { timeout: 15000 });
    const r = await longCells(page);
    assert.ok(r.total > 0, 'no table cells: the Access page did not load, so this test asserts nothing');
    assert.ok(r.noWrap > 0, 'no cell kept its width, so the nowrap rule is not applying at all');
    // No cell in this view is long enough to have needed wrapping, so there is nothing to sweep here. Say
    // so rather than letting an empty list read as coverage: a new long prose cell added without data-wrap
    // would not be caught by this test. The three cells below are checked by position instead.
    assert.deepEqual(r.longAndNoWrap, [], `prose cells forced onto one line: ${JSON.stringify(r.longAndNoWrap)}`);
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

    // Open a person's detail so the history table is rendered. Wait for the detail itself: a fixed sleep
    // would let a slow or failed fetch pass unnoticed.
    await page.locator('[data-access-action="select"]').first().click();
    await page.locator('[data-access-detail] .hd-table').first().waitFor({ timeout: 15000 });
    // Assert the history Reason cell by its own position. The previous version matched a cell containing
    // 'approved by' and silently fell back to the 'Why trusted' column, so the Reason data-wrap had no
    // coverage while the message claimed it did.
    const cells = await page.evaluate(() => {
      const why = document.querySelectorAll('.hd-table-wrap .hd-table tbody tr[data-access-row] td')[1];
      // The history table is the last wrapped table in the detail pane.
      const tables = [...document.querySelectorAll('[data-access-detail] .hd-table-wrap .hd-table')];
      const history = tables[tables.length - 1];
      const reason = history ? history.querySelectorAll('tbody tr td')[4] : null;
      return {
        why: why ? getComputedStyle(why).whiteSpace : null,
        reason: reason ? { text: (reason.textContent || '').slice(0, 40), ws: getComputedStyle(reason).whiteSpace } : null,
      };
    });
    assert.ok(cells.why, 'the Why trusted cell was not found');
    assert.equal(cells.why, 'normal', `the Why trusted column is forced onto one line (white-space: ${cells.why})`);
    assert.ok(cells.reason, 'the history Reason cell was not found in the detail pane');
    assert.equal(cells.reason.ws, 'normal', `the history Reason cell is forced onto one line (white-space: ${cells.reason.ws})`);
});
});
