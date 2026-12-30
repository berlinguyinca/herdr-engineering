// Keyboard use of the Personal Assistant view in a real browser: shortcut sheet, command palette, tab roving, composer, and
// the rule that keys only move focus (nothing is approved or sent by a bare key). Mounts the real view against an in-page
// fake of the /api/v1 routes and records every call. Run: npm run test:ui
import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import { extname } from 'node:path';
import { chromium } from 'playwright';

const TYPES = { '.js': 'application/javascript', '.css': 'text/css', '.html': 'text/html', '.woff2': 'font/woff2', '.svg': 'image/svg+xml' };
const PAGE = `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="/herdr-design-system/theme.css"><link rel="stylesheet" href="/herdr-design-system/base.css">
<link rel="stylesheet" href="/herdr-web-components/components.css"><link rel="stylesheet" href="/personal-assistant.css"></head>
<body><main id="stage"></main></body></html>`;

async function withPage(fn, { width = 1100 } = {}) {
  const server = createServer(async (req, res) => {
    const path = req.url.split('?')[0];
    if (path === '/') { res.setHeader('Content-Type', 'text/html'); res.end(PAGE); return; }
    try {
      res.setHeader('Content-Type', TYPES[extname(path)] || 'application/octet-stream');
      res.end(await readFile(new URL(`../../packages${path}`, import.meta.url)));
    } catch { res.writeHead(404); res.end(); }
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  let browser;
  try {
    const fallback = (process.env.HOME+'/.cache/ms-playwright/chromium-1243/chrome-linux64/chrome');
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'], executablePath: existsSync(fallback) ? fallback : undefined });
    const page = await browser.newPage({ viewport: { width, height: 900 } });
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    await page.evaluate(FAKE_BACKEND);
    await fn(page);
  } finally { await browser?.close(); await new Promise((r) => server.close(r)); }
}

const FAKE_BACKEND = async () => {
  const { HerdrClient } = await import('/herdr-web-client/client.js');
  const { defineComponents } = await import('/herdr-web-components/index.js');
  const { mountPersonalAssistant } = await import('/personal-assistant-view.js');
  defineComponents();
  const now = '2026-10-29T10:00:00Z';
  const mk = (id, name) => ({ assistant_id: id, name, persona: 'helpful', status: 'ready', instructions: '', model_policy: 'auto', enabled: true, created_at: now, updated_at: now });
  const db = {
    assistants: [mk('asst_1', 'Mail assistant'), mk('asst_2', 'CI assistant')],
    approvals: [{ approval_id: 'appr_1', assistant_id: 'asst_1', decision: 'pending', policy_snapshot: 'send_email', tool_id: 'send_email', requested_by: 'assistant:asst_1', expires_at: '2026-10-29T11:00:00Z' }],
    threadsByAssistant: {
      asst_1: [{ thread_id: 'thr_1', title: 'Inbox watch' }, { thread_id: 'thr_2', title: 'Planning' }],
      asst_2: [{ thread_id: 'thr_b1', title: 'CI triage' }],
    },
  };
  const calls = [];
  const reply = (status, json) => ({ ok: status < 400, status, headers: { get: () => null }, text: async () => JSON.stringify(json) });
  const fetchImpl = async (url, opts = {}) => {
    const method = opts.method || 'GET', path = url.split('?')[0];
    calls.push({ method, path, body: opts.body ? JSON.parse(opts.body) : {} });
    let m;
    if (method === 'GET' && path === '/api/v1/assistants') return reply(200, { assistants: db.assistants });
    if (method === 'GET' && path === '/api/v1/assistant-approvals') return reply(200, { approvals: db.approvals });
    // Threads are per assistant, matching the real API. A single shared list would let every id be
    // everyone's, and then a stale selection could not be told apart from a correct one.
    if (method === 'GET' && (m = /\/assistants\/([^/]+)\/threads$/.exec(path))) {
      if (window.__delay) await new Promise((r) => setTimeout(r, window.__delay));
      if (window.__failNextList) { window.__failNextList=false; return reply(500, {error:'list unavailable'}); }
      if (window.__postResponseDelay && !window.__emptyAssistant) return reply(200, { threads: [...db.threadsByAssistant[m[1]]].reverse() });
      if (window.__emptyAssistant && m[1] === 'asst_2') return reply(200, { threads: [] });
      return reply(200, { threads: db.threadsByAssistant[m[1]] || [] });
    }
    if (method === 'GET' && (m = /\/assistants\/([^/]+)\/diagnostics$/.exec(path))) {
      // The Diagnostics table renders whatever the backend returns, so this is a realistic long value.
      return reply(200, { last_error: 'the assistant process exited with status 1 and the supervisor restarted it twice' });
    }
    if (method === 'GET' && (m = /\/threads\/([^/]+)$/.exec(path))) return reply(200, { thread: { thread_id: m[1] }, messages: [{ role: 'assistant', content: `hello from ${m[1]}`, provenance: 'direct' }] });
    if (method === 'POST' && (m = /\/assistants\/([^/]+)\/threads$/.exec(path))) {
      // The real route returns the thread object flat with a 201 (`self._json(thread.as_dict(), 201)`) and
      // HerdrClient.request hands the body back unwrapped, so wrapping it as `{ thread: t }` left
      // created.thread_id undefined and exercised none of the success path.
      if (window.__createDelay) await new Promise((r) => setTimeout(r, window.__createDelay));
      if (window.__failCreate) return reply(500, { error: 'boom' });
      const t = { thread_id: `thr_${m[1]}_${Date.now()}`, assistant_id: m[1], title: 'New conversation', created_at: now, last_activity_at: now };
      (db.threadsByAssistant[m[1]] ||= []).push(t);
      if (window.__postResponseDelay) await new Promise(r=>setTimeout(r, window.__postResponseDelay));
      return reply(201, t);
    }
    if (method === 'POST' && /\/messages$/.test(path)) return reply(202, { run: { run_id: 'run_1', state: 'completed' } });
    if (method === 'POST' && /\/decision$/.test(path)) return reply(200, { decision: 'approved' });
    if (method === 'PATCH' && /\/assistants\/[^/]+$/.test(path)) return reply(200, { assistant: db.assistants[0] });
    return reply(404, { error: 'not found' });
  };
  window.__calls = calls;
  mountPersonalAssistant(document.getElementById('stage'), new HerdrClient('', { fetchImpl }));
  await new Promise((r) => setTimeout(r, 120));
};

const mutations = (page) => page.evaluate(() => window.__calls.filter((c) => c.method !== 'GET'));

test('? opens the shortcut sheet, traps focus, and Escape closes it back to where focus was', () => withPage(async (page) => {
  await page.locator('[data-config]').focus();
  await page.keyboard.press('?');
  const dialog = page.getByRole('dialog', { name: 'Keyboard shortcuts' });
  await dialog.waitFor();
  assert.ok(await dialog.getByText('Command palette').isVisible());
  await page.keyboard.press('Tab'); await page.keyboard.press('Tab');
  assert.equal(await page.evaluate(() => !!document.activeElement.closest('[role=dialog]')), true);   // focus never leaves the dialog
  await page.keyboard.press('Escape');
  assert.equal(await dialog.count(), 0);
  assert.equal(await page.evaluate(() => document.activeElement.dataset.config !== undefined), true);
}));

// The assistant picker became a tablist of groups (e8b2a3a2); the selected assistant is the one tab with aria-selected=true there.
const selectedAssistant = (page) => page.locator('[data-atab][aria-selected=true]').getAttribute('data-atab');

// The Diagnostics table renders arbitrary backend values in a wrapped table. Without data-wrap a long
// value is held on one line that must be scrolled sideways, where it wrapped before.
test('a long Diagnostics value wraps instead of forcing the page wide', () => withPage(async (page) => {
  // The Configure panel opens on the first key press; Diagnostics is the last tab (index 9, key 0).
  await page.keyboard.press('1');
  await page.keyboard.press('0');
  const value = page.locator('#pa-diagnostics [data-wrap]');
  await value.waitFor({ timeout: 15000 });
  const cell = await value.evaluate((el) => ({ text: (el.textContent || '').slice(0, 30), ws: getComputedStyle(el).whiteSpace }));
  assert.match(cell.text, /assistant process exited/,
    `this is not the Diagnostics value cell (${JSON.stringify(cell)})`);
  assert.equal(cell.ws, 'normal', `the Diagnostics value is forced onto one line (white-space: ${cell.ws})`);
}));

test('digits and arrows move between Configure tabs, which are a real tablist', () => withPage(async (page) => {
  await page.keyboard.press('2');
  assert.equal(await page.locator('.pa-tabs [role=tab][aria-selected=true]').innerText(), 'Permissions');
  assert.equal(await page.evaluate(() => document.activeElement.dataset.tab), 'Permissions');
  await page.keyboard.press('ArrowRight');
  assert.equal(await page.locator('.pa-tabs [role=tab][aria-selected=true]').innerText(), 'Memory');
  assert.equal(await page.evaluate(() => document.activeElement.dataset.tab), 'Memory');
  await page.keyboard.press('End');
  assert.equal(await page.locator('.pa-tabs [role=tab][aria-selected=true]').innerText(), 'Diagnostics');
  await page.keyboard.press('ArrowRight');                                   // wraps
  assert.equal(await page.locator('.pa-tabs [role=tab][aria-selected=true]').innerText(), 'General');
  assert.equal(await page.locator('.pa-tabs [role=tab][tabindex="0"]').count(), 1);   // roving tabindex: one tab stop
}));

test('Ctrl+K filters commands by words and Enter runs the first match', () => withPage(async (page) => {
  await page.keyboard.press('Control+k');
  const palette = page.getByRole('dialog', { name: 'Command palette' });
  await palette.waitFor();
  await page.keyboard.type('config diag');
  assert.equal(await palette.getByRole('option').count(), 1);
  await page.keyboard.press('Enter');
  assert.equal(await palette.count(), 0);
  assert.equal(await page.locator('.pa-tabs [role=tab][aria-selected=true]').innerText(), 'Diagnostics');
  await page.keyboard.press('Control+k'); await page.keyboard.type('switch ci'); await page.keyboard.press('Enter');
  assert.equal(await selectedAssistant(page), 'asst_2');
}));

test('/ focuses the message box, Enter sends, bare keys do nothing while typing, Escape leaves the box', () => withPage(async (page) => {
  await page.keyboard.press('/');
  assert.equal(await page.evaluate(() => document.activeElement.dataset.msg !== undefined), true);
  await page.keyboard.type('nnn 2 ? / hello');                               // every one of these is plain text here
  assert.equal(await page.locator('[data-msg]').inputValue(), 'nnn 2 ? / hello');
  assert.equal(await page.getByRole('dialog').count(), 0);
  await page.keyboard.press('Enter');
  await page.waitForFunction(() => window.__calls.some((c) => c.method === 'POST' && c.path.endsWith('/messages')));
  assert.equal((await mutations(page)).find((c) => c.path.endsWith('/messages')).body.content, 'nnn 2 ? / hello');
  assert.equal(await page.locator('[data-msg]').inputValue(), '');                                // cleared after sending
  assert.equal(await page.evaluate(() => document.activeElement.dataset.msg !== undefined), true); // and still focused: keep typing
  await page.keyboard.press('/'); await page.keyboard.press('Escape');
  assert.equal(await page.evaluate(() => document.activeElement.dataset.msg), undefined);
}));

test('a focuses the Approve button but never approves; Enter on the button does', () => withPage(async (page) => {
  await page.keyboard.press('a');
  assert.equal(await page.evaluate(() => document.activeElement.dataset.stripApprove), 'appr_1');
  assert.equal((await mutations(page)).filter((c) => c.path.endsWith('/decision')).length, 0);
  await page.keyboard.press('Enter');
  await page.waitForFunction(() => window.__calls.some((c) => c.path.endsWith('/decision')));
  assert.deepEqual((await mutations(page)).filter((c) => c.path.endsWith('/decision')).map((c) => c.body.decision), ['approved']);
}));

test('[ and ] switch assistant, j and k step through threads, n starts a new one', () => withPage(async (page) => {
  await page.keyboard.press(']');
  assert.equal(await selectedAssistant(page), 'asst_2');
  await page.keyboard.press('[');
  assert.equal(await selectedAssistant(page), 'asst_1');
  await page.locator('#pa-threads [data-t]').first().waitFor();
  await page.keyboard.press('j');
  assert.equal(await page.evaluate(() => document.activeElement.textContent), 'Planning');
  await page.getByText('hello from thr_2').waitFor();
  await page.keyboard.press('k');
  await page.getByText('hello from thr_1').waitFor();
  await page.locator('[data-newthread]').waitFor();
  await page.keyboard.press('n');
  await page.waitForFunction(() => window.__calls.some((c) => c.method === 'POST' && c.path.endsWith('/threads')));
}));

test('typing in a Configure form field does not trigger shortcuts', () => withPage(async (page) => {
  // The assistant picker (a <select>) became tabs, which are buttons and keep shortcuts live; the form fields are the typing targets now.
  await page.keyboard.press('1');
  await page.locator('[data-f=name]').focus();
  await page.keyboard.press('n'); await page.keyboard.press('?');
  assert.equal(await page.getByRole('dialog').count(), 0);
  assert.equal((await mutations(page)).length, 0);
}));


test('n works while the thread list is still loading and creates exactly one thread per press', () => withPage(async (page) => {
  // Two things are true at once and both can regress silently. The button is in the markup from the first
  // paint, so a handler attached after the awaits below is invisible-but-dead and an early `n` does nothing.
  // And a handler attached twice to the same button turns one press into two conversations. Delay the thread
  // list so the early press is real, then count what one press produced.
  const reads = await page.evaluate(() => window.__calls.filter(c=>c.path==='/api/v1/assistants').length);
  await page.evaluate(() => { window.__delay = 700; });
  await page.keyboard.press('2');                                            // redraw; the chat reloads slowly
  await page.locator('[data-newthread]').waitFor();
  await page.keyboard.press('n');
  await page.waitForFunction(() => window.__calls.some((c) => c.method === 'POST' && c.path.endsWith('/threads')));
  // Longer than the injected delay so that anything this press caused second would have landed.
  // It does not prove a duplicate listener is impossible: both paths now go through createOneThread, which
  // joins the pending request, so a second listener sends one POST too. What it proves is the outcome.
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.includes('/threads/thr_asst_')));
  const created = await page.evaluate(() => window.__calls.filter((c) => c.method === 'POST' && c.path.endsWith('/threads')).length);
  assert.equal(created, 1, 'one press creates exactly one thread');
  const requests = await page.evaluate(() => window.__calls);
  assert.equal(requests.filter(c=>c.path==='/api/v1/assistants').length,reads,'creating a thread does not reload every assistant');
  assert.equal(requests.filter(c=>c.path.includes('/threads/thr_asst_')).length,1,'only the current chat loads the created thread');
}));

test('a thread created under one assistant is never loaded under another', () => withPage(async (page) => {
  // Each assistant needs a thread list of its own. With one shared list every id belongs to every
  // assistant, and "did assistant B load assistant A's thread?" has no answer at all. The message load
  // takes the currently selected thread, so a stale selection fetches another assistant's messages.
  await page.locator('#pa-threads [data-t]').first().waitFor();
  await page.keyboard.press('n');                                            // create a thread under asst_1
  await page.waitForFunction(() => window.__calls.some((c) => c.method === 'POST' && c.path.endsWith('/threads')));
  await page.waitForTimeout(300);
  await page.keyboard.press(']');                                            // switch to asst_2
  await page.waitForTimeout(500);
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.endsWith('/asst_2/threads/thr_b1')));
  const foreign = await page.evaluate(() => window.__calls
    .filter((c) => c.method === 'GET' && /\/threads\/thr_/.test(c.path))
    .map((c) => c.path)
    .filter((path) => path.startsWith('/api/v1/assistants/asst_2/') && !/^\/api\/v1\/assistants\/asst_2\/threads\/thr_b/.test(path)));
  assert.deepEqual(foreign, [], `assistant 2 loaded a thread that belongs to assistant 1: ${foreign.join(', ')}`);
}));


test('switching assistant while a thread is being created does not load a foreign thread', () => withPage(async (page) => {
  // The create is in flight across a redraw and an assistant switch. When it lands, the handler must not
  // leave assistant 1's thread selected under assistant 2.
  await page.evaluate(() => { window.__createDelay = 600; });
  await page.locator('#pa-threads [data-t]').first().waitFor();
  await page.keyboard.press('n');
  await page.waitForFunction(() => window.__calls.some((c) => c.method === 'POST' && c.path.endsWith('/threads')));
  await page.keyboard.press(']');                                            // switch while the POST is still pending
  await page.waitForTimeout(1200);
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.endsWith('/asst_2/threads/thr_b1')));
  const foreign = await page.evaluate(() => window.__calls
    .filter((c) => c.method === 'GET' && /\/assistants\/asst_2\/threads\/thr_/.test(c.path))
    .map((c) => c.path)
    .filter((path) => !/^\/api\/v1\/assistants\/asst_2\/threads\/thr_b/.test(path)));
  assert.deepEqual(foreign, [], `assistant 2 loaded assistant 1's thread mid-create: ${foreign.join(', ')}`);
}));

test('an assistant with no threads creates one conversation when New thread is pressed while loading', () => withPage(async (page) => {
  // bindChat creates a first conversation for an assistant that has none. If the user pressed New thread
  // while that list was loading, both paths would create one and one press would yield two threads.
  // The create must still be in flight when the thread list lands, or the auto-create branch is never
  // reached and the test passes without exercising the guard. So the create delay is clearly longer than
  // the list delay, and the wait after is longer than both.
  await page.evaluate(() => { window.__emptyAssistant = true; window.__delay = 300; window.__createDelay = 900; });
  await page.locator('[data-atab="asst_2"]').click();                         // assistant with an empty thread list
  await page.waitForTimeout(100);                                             // press well inside the list delay
  await page.keyboard.press('n');                                             // pressed while the list is still loading
  await page.waitForTimeout(2500);
  const created = await page.evaluate(() => window.__calls.filter((c) => c.method === 'POST' && /\/assistants\/asst_2\/threads$/.test(c.path)).length);
  assert.equal(created, 1, 'one press on an empty assistant creates exactly one thread');
}));

test('returning to an assistant whose create is still pending does not start a second one', () => withPage(async (page) => {
  // Start a slow create under asst_2, leave for asst_1, then come back to asst_2 while that request is
  // still in flight and press again. The in-flight request is tracked per assistant, so the second press
  // must join the first rather than start a new conversation.
  await page.evaluate(() => { window.__createDelay = 1200; });
  await page.locator('[data-atab="asst_2"]').click();
  await page.keyboard.press('n');                                             // slow create under asst_2
  await page.waitForFunction(() => window.__calls.some((c) => c.method === 'POST' && /asst_2\/threads$/.test(c.path)));
  await page.keyboard.press('[');                                            // leave for asst_1 while asst_2 is pending
  await page.keyboard.press('n');
  await page.waitForFunction(() => window.__calls.some(c=>c.method==='POST' && c.path.endsWith('/asst_1/threads')));
  await page.locator('[data-atab="asst_2"]').click();                        // return while it is still pending
  await page.keyboard.press('n');
  await page.waitForFunction(() => window.__calls.some(c=>c.path.includes('/asst_2/threads/thr_asst_2_')));
  const other = await page.evaluate(() => window.__calls.filter(c => c.method==='POST' && c.path.endsWith('/asst_1/threads')).length);
  assert.equal(other, 1);
  const created = await page.evaluate(() => window.__calls.filter((c) => c.method === 'POST' && /asst_2\/threads$/.test(c.path)).length);
  assert.equal(created, 1, 'returning to asst_2 and pressing again creates no second thread');
}));


test('switching assistant while the previous thread list is still loading does not load a foreign thread', () => withPage(async (page) => {
  // The list for the assistant the user has left can land after they have moved on. Binding that stale
  // chat would select its first thread and then request it under the new assistant. This is the guard in
  // bindChat that returns when the assistant is no longer the selected one.
  await page.evaluate(() => { window.__delay = 800; });
  await page.locator('[data-atab="asst_2"]').click();                        // asst_2 list is slow and in flight
  await page.waitForTimeout(100);
  await page.keyboard.press('[');                                            // leave before it lands
  await page.waitForTimeout(1800);
  // The user left asst_2 for asst_1, so the stale list belongs to asst_2. Without the guard, asst_1's
  // chat binds and requests that list's first thread -- thr_b1, which asst_1 does not own.
  const foreign = await page.evaluate(() => window.__calls
    .filter((c) => c.method === 'GET' && /\/assistants\/asst_1\/threads\/thr_/.test(c.path))
    .map((c) => c.path)
    .filter((path) => !/\/asst_1\/threads\/thr_(1|2|_)/.test(path)));
  assert.deepEqual(foreign, [], `asst_1 loaded a thread it does not own after switching away: ${foreign.join(', ')}`);
}));

test('a failed thread creation tells the user even if the page redraws while it runs', () => withPage(async (page) => {
  // The button can be pressed during a slow load, when a failure is likelier. The status element is
  // replaced by every redraw, so writing to the one captured when the chat was bound would put the message
  // in detached DOM and leave the user with nothing. This redraws mid-request on purpose.
  await page.evaluate(() => { window.__failCreate = true; window.__createDelay = 600; });
  await page.locator('[data-atab="asst_2"]').click();
  await page.waitForTimeout(400);
  await page.keyboard.press('n');                                            // slow failing create starts
  await page.waitForTimeout(150);
  await page.locator('[data-atab="asst_2"]').click();                        // redraw while the POST is pending
  await page.waitForTimeout(1200);
  const status = await page.evaluate(() => document.getElementById('pa-runstatus')?.textContent || '');
  assert.match(status, /Could not start a conversation/, `no error shown to the user: ${JSON.stringify(status)}`);
}));

test('a create that fails after switching assistant does not report under the wrong assistant', () => withPage(async (page) => {
  // The status line belongs to whichever assistant is on screen. Writing a failure there after the user has
  // moved on would tell them something about a conversation they did not ask for.
  await page.evaluate(() => { window.__failCreate = true; window.__createDelay = 500; });
  await page.locator('[data-atab="asst_2"]').click();
  await page.waitForTimeout(400);
  await page.keyboard.press('n');                                            // slow failing create starts
  await page.waitForTimeout(100);
  await page.locator('[data-atab="asst_1"]').click();                        // switch before it fails
  await page.waitForTimeout(900);
  const status = await page.evaluate(() => document.getElementById('pa-runstatus')?.textContent || '');
  assert.doesNotMatch(status, /Could not start a conversation/, `reported a create under the wrong assistant: ${JSON.stringify(status)}`);
}));

test('a create that lands after switching assistant does not redraw the new assistant', () => withPage(async (page) => {
  // render() rebuilds the whole view. For an assistant the create does not concern that discards unsaved
  // Configure edits and an unfocused draft, so the handler returns early instead of redrawing.
  await page.evaluate(() => { window.__createDelay = 500; });
  await page.locator('[data-atab="asst_2"]').click();
  await page.waitForTimeout(400);
  await page.keyboard.press('n');                                            // slow create starts
  await page.locator('[data-atab="asst_1"]').click();                        // switch while the create runs
  // The create lands __createDelay ms after the press. The marker must be set well before that or the test
  // measures nothing: the earlier version waited out the delay first and so could never fail.
  await page.evaluate(() => { document.querySelector('[data-pa-chat]').setAttribute('data-marker', 'live'); });
  await page.waitForTimeout(1200);
  const marker = await page.evaluate(() => document.querySelector('[data-pa-chat]')?.getAttribute('data-marker'));
  assert.equal(marker, 'live', 'the view was rebuilt for an assistant the create does not concern');
}));

test('Enter during a slow redraw still sends (the handler no longer waits for the network)', () => withPage(async (page) => {
  await page.evaluate(() => { window.__delay = 700; });
  await page.keyboard.press('2');                                           // redraws the view; the chat reloads slowly
  await page.keyboard.press('/');
  await page.keyboard.type('early words');
  await page.keyboard.press('Enter');
  await page.waitForFunction(() => window.__calls.some((c) => c.path.endsWith('/messages')));
  assert.equal((await mutations(page)).find((c) => c.path.endsWith('/messages')).body.content, 'early words');
}));

test('AltGr-produced brackets still switch assistant (AltGr reports ctrl+alt)', () => withPage(async (page) => {
  await page.evaluate(() => document.body.dispatchEvent(new KeyboardEvent('keydown', { key: ']', ctrlKey: true, altKey: true, modifierAltGraph: true, bubbles: true })));
  assert.equal(await selectedAssistant(page), 'asst_2');
}));

test('saving re-reads the list without flashing the loading skeleton over the page', () => withPage(async (page) => {
  await page.keyboard.press('1');
  await page.locator('[data-save]').waitFor();
  await page.evaluate(() => {
    window.__skeletonSeen = 0;
    new MutationObserver((records) => { for (const r of records) for (const n of r.addedNodes) if (n.nodeType === 1 && (n.matches('[aria-label="Loading Personal Assistant"]') || n.querySelector('[aria-label="Loading Personal Assistant"]'))) window.__skeletonSeen += 1; })
      .observe(document.getElementById('stage'), { childList: true, subtree: true });
  });
  const reads = () => page.evaluate(() => window.__calls.filter((c) => c.method === 'GET' && c.path === '/api/v1/assistants').length);
  const before = await reads();
  await page.locator('[data-save]').click();
  await page.waitForFunction((n) => window.__calls.filter((c) => c.method === 'GET' && c.path === '/api/v1/assistants').length > n, before);
  await page.locator('[data-save]').waitFor();
  assert.equal(await page.evaluate(() => window.__skeletonSeen), 0);
}));

test('a successful create preserves unsaved configuration on the current assistant',()=>withPage(async page=>{
  await page.keyboard.press('1');
  const name=page.locator('[data-f=name]');
  await name.fill('Unsaved local name');
  await page.locator('[data-newthread]').click();
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.includes('/threads/thr_asst_')));
  assert.equal(await name.inputValue(),'Unsaved local name');
}));

test('a delayed conversation creation preserves a focused draft and cursor',()=>withPage(async page=>{
  await page.evaluate(()=>{window.__createDelay=600;});
  await page.locator('[data-newthread]').click();
  const input=page.locator('[data-msg]');
  await input.fill('unfinished notes');
  await input.evaluate(el=>el.setSelectionRange(3,7));
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.includes('/threads/thr_asst_')));
  assert.deepEqual(await input.evaluate(el=>[el.value,el.selectionStart,el.selectionEnd,document.activeElement===el]),['unfinished notes',3,7,true]);
}));

test('a send while creating a thread keeps the message away from the old conversation',()=>withPage(async page=>{
  await page.evaluate(()=>{window.__createDelay=700;});
  await page.locator('[data-newthread]').click();
  const input=page.locator('[data-msg]');
  await input.fill('For the next thread');
  await input.press('Enter');
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.includes('/threads/thr_asst_')));
  assert.equal((await mutations(page)).filter(c=>c.path.endsWith('/messages')).length,0);
  assert.equal(await input.inputValue(),'For the next thread');
  await input.press('Enter');
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.endsWith('/messages')));
  const sends=(await mutations(page)).filter(c=>c.path.endsWith('/messages'));
  assert.equal(sends.length,1);
  assert.match(sends[0].path,/\/threads\/thr_asst_1_\d+\/messages$/);
}));

test('automatic first conversation clears its pending-send warning and preserves the draft',()=>withPage(async page=>{
  await page.evaluate(()=>{window.__emptyAssistant=true;window.__createDelay=600;});
  await page.locator('[data-atab="asst_2"]').click();
  await page.waitForFunction(()=>window.__calls.some(c=>c.method==='POST'&&c.path.endsWith('/asst_2/threads')));
  const input=page.locator('[data-msg]');
  await input.fill('Keep for later');
  await input.press('Enter');
  assert.match(await page.locator('#pa-runstatus').innerText(),/Creating a conversation/);
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.includes('/threads/thr_asst_2_')));
  assert.equal(await input.inputValue(),'Keep for later');
  assert.doesNotMatch(await page.locator('#pa-runstatus').innerText(),/Creating a conversation/);
  assert.equal((await mutations(page)).filter(c=>c.path.endsWith('/messages')).length,0);
}));

for (const fails of [false,true]) test('redrawing during automatic creation joins the request, list fails='+fails,()=>withPage(async page=>{
  await page.evaluate(()=>{window.__emptyAssistant=true;window.__createDelay=400;});
  const tab=page.locator('[data-atab="asst_2"]');
  await tab.click();
  await page.waitForFunction(()=>window.__calls.some(c=>c.method==='POST'&&c.path.endsWith('/asst_2/threads')));
  await page.evaluate(f=>{window.__delay=700;window.__failNextList=f;},fails);
  await tab.click();
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.includes('/threads/thr_asst_2_')),null,{timeout:4000});
  assert.equal((await mutations(page)).filter(c=>c.path.endsWith('/asst_2/threads')).length,1);
  assert.equal(await page.locator('#pa-threads [data-t]').count(),1);
}));

test('automatic recovery removes a failed manual creation warning',()=>withPage(async page=>{
  await page.evaluate(()=>{window.__emptyAssistant=true;window.__delay=900;window.__failCreate=true;});
  await page.locator('[data-atab="asst_2"]').click();
  await page.locator('[data-newthread]').click();
  await page.waitForFunction(()=>document.querySelector('#pa-runstatus').textContent.includes('Could not start'));
  await page.locator('[data-msg]').fill('Hold this until ready');
  await page.locator('[data-msg]').press('Enter');
  assert.match(await page.locator('#pa-runstatus').innerText(), /Choose a thread/);
  await page.evaluate(()=>{window.__failCreate=false;});
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.includes('/threads/thr_asst_2_')),null,{timeout:4000});
  assert.doesNotMatch(await page.locator('#pa-runstatus').innerText(),/Could not start|Choose a thread/);
}));

for (const fails of [false,true]) test('an older thread list cannot dismiss the pending-send notice, list fails='+fails,()=>withPage(async page=>{
  await page.evaluate(f=>{window.__delay=350;window.__createDelay=1100;window.__failNextList=f;},fails);
  await page.locator('[data-atab="asst_2"]').click();
  await page.locator('[data-newthread]').click();
  await page.locator('[data-msg]').fill('For the new thread');
  await page.locator('[data-msg]').press('Enter');
  await page.locator(fails?'#pa-threads herdr-error':'#pa-threads [data-t]').first().waitFor({state:'attached'});
  assert.match(await page.locator('#pa-runstatus').innerText(),/Creating a conversation/);
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.includes('/threads/thr_asst_2_')),null,{timeout:4000});
  assert.doesNotMatch(await page.locator('#pa-runstatus').innerText(),/Creating a conversation/);
}));

test('the list can select the new conversation before the manual response returns',()=>withPage(async page=>{
  await page.evaluate(()=>{window.__delay=400;window.__postResponseDelay=1100;});
  await page.locator('[data-atab="asst_2"]').click();
  await page.locator('[data-newthread]').click();
  const input=page.locator('[data-msg]');
  await input.fill('Keep this draft');
  await input.press('Enter');
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.includes('/threads/thr_asst_2_')),null,{timeout:3000});
  assert.match(await page.locator('#pa-runstatus').innerText(),/Creating a conversation/);
  await page.waitForFunction(()=>!document.querySelector('#pa-runstatus').textContent.includes('Creating a conversation'),null,{timeout:2500});
  assert.equal(await input.inputValue(),'Keep this draft');
  assert.equal((await mutations(page)).filter(c=>c.path.endsWith('/messages')).length,0);
}));

test('automatic creation clears a live redraw warning after the list already selected it',()=>withPage(async page=>{
  await page.evaluate(()=>{window.__emptyAssistant=true;window.__postResponseDelay=1400;});
  const tab=page.locator('[data-atab="asst_2"]');
  await tab.click();
  await page.waitForFunction(()=>window.__calls.some(c=>c.method==='POST'&&c.path.endsWith('/asst_2/threads')));
  await page.evaluate(()=>{window.__emptyAssistant=false;});
  await tab.click();
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.includes('/threads/thr_asst_2_')),null,{timeout:3000});
  const input=page.locator('[data-msg]');
  await input.fill('Waiting for confirmation');
  await input.press('Enter');
  assert.match(await page.locator('#pa-runstatus').innerText(),/Creating a conversation/);
  await page.waitForFunction(()=>!document.querySelector('#pa-runstatus').textContent.includes('Creating a conversation'),null,{timeout:3000});
  assert.equal(await input.inputValue(),'Waiting for confirmation');
}));

test('successful manual retry clears the earlier failure when the list selects its thread first',()=>withPage(async page=>{
  await page.evaluate(()=>{window.__delay=650;window.__failCreate=true;});
  await page.locator('[data-atab="asst_2"]').click();
  await page.locator('[data-newthread]').click();
  await page.waitForFunction(()=>document.querySelector('#pa-runstatus').textContent.includes('Could not start'));
  await page.evaluate(()=>{window.__failCreate=false;window.__postResponseDelay=1300;});
  await page.locator('[data-newthread]').click();
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.includes('/threads/thr_asst_2_')),null,{timeout:3000});
  await page.waitForFunction(()=>!document.querySelector('#pa-runstatus').textContent.includes('Could not start'),null,{timeout:3000});
  assert.equal((await mutations(page)).filter(c=>c.path.endsWith('/threads')).length,2);
}));

test('keyboard Send retry stays focused on Send across thread replacement',()=>withPage(async page=>{
  await page.evaluate(()=>{window.__createDelay=750;});
  await page.locator('[data-newthread]').click();
  await page.locator('[data-msg]').fill('Try again');
  const send=page.locator('[data-send]');
  await send.focus();
  await page.keyboard.press('Enter');
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.includes('/threads/thr_asst_1_')));
  assert.equal(await send.evaluate(el=>document.activeElement===el),true);
  await page.keyboard.press('Enter');
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.endsWith('/messages')));
  const sent=(await mutations(page)).filter(c=>c.path.endsWith('/messages'));
  assert.equal(sent.length,1);
  assert.match(sent[0].path,/\/threads\/thr_asst_1_\d+\/messages$/);
}));

test('a failed creation cannot redirect the next send to the previous thread',()=>withPage(async page=>{
  await page.locator('#pa-threads [data-t]').first().waitFor();
  await page.evaluate(()=>{window.__failCreate=true;});
  await page.locator('[data-newthread]').click();
  await page.waitForFunction(()=>document.querySelector('#pa-runstatus').textContent.includes('Could not start'));
  const input=page.locator('[data-msg]');
  await input.fill('Private to the new conversation');
  await input.press('Enter');
  assert.equal(await input.inputValue(),'Private to the new conversation');
  assert.equal((await mutations(page)).filter(c=>c.path.endsWith('/messages')).length,0);
  await page.locator('#pa-threads [data-t="thr_2"]').click();
  await input.press('Enter');
  await page.waitForFunction(()=>window.__calls.some(c=>c.path.endsWith('/thr_2/messages')),null,{timeout:3000});
}));
