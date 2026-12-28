// Live terminal of an agent's pane, in a full-screen dialog. The browser talks straight to the terminal gateway on the
// agent's host (docs/operations/terminal-gateway.md); the control plane is not in between and sees none of it.
//
// It opens watch-only. Typing is a separate step because it resizes the pane for everyone, and only devices the gateway
// lists may do it. The dialog lives outside the view, so a live refresh of the page never closes it; navigating away does.
const MODULE = '/vendor/xterm/xterm.mjs', FIT = '/vendor/xterm/addon-fit.mjs', STYLES = '/vendor/xterm/xterm.css';
const MAX_MESSAGE = 1024 * 1024;   // the gateway closes the stream above this
const FONT = 14, MIN_FONT = 9;   // below 9px a phone shows the whole pane but nobody can read it; scroll sideways instead
const KEYS = [['Esc', '\x1b'], ['Tab', '\t'], ['←', '\x1b[D', 'Left'], ['↑', '\x1b[A', 'Up'], ['↓', '\x1b[B', 'Down'], ['→', '\x1b[C', 'Right'], ['^C', '\x03', 'Control C']];

export const streamUrl = (gateway, terminalId, query = {}) => {
  const params = new URLSearchParams(query);
  return `${gateway.replace(/^http/, 'ws')}/v1/panes/${encodeURIComponent(terminalId)}/terminal${params.size ? `?${params}` : ''}`;
};

// Ctrl plus one typed character, as a terminal sends it; anything Ctrl does not change passes through.
export const withCtrl = (text) => (/^[a-z@[\\\]^_ ]$/i.test(text) ? String.fromCharCode(text.toUpperCase().charCodeAt(0) & 31) : text);

export function closedText(code, reason) {
  if (reason) return `Closed: ${reason}`;
  if (code === 4403) return 'Closed: access was revoked';
  return 'The connection was lost';
}

// The gateway's own answer when it refuses; a browser reports every network, certificate and origin failure the same way.
export async function askGateway(gateway, { fetchImpl = fetch, pageProtocol = location.protocol } = {}) {
  if (pageProtocol === 'https:' && gateway.startsWith('http:')) {
    throw new Error('this page uses https, so the gateway needs a certificate too (tls_cert and tls_key)');
  }
  let response;
  try {
    response = await fetchImpl(`${gateway}/v1/whoami`, { cache: 'no-store', credentials: 'omit', signal: AbortSignal.timeout(10000) });
  } catch {
    throw new Error(`no answer from ${gateway}. Check that this device is on the tailnet, that the gateway is running, and that this page's address is in its origins`);
  }
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.error || `the gateway answered ${response.status}`);
  return body;
}

async function loadTerminal() {
  if (!document.querySelector(`link[href="${STYLES}"]`)) {
    const link = Object.assign(document.createElement('link'), { rel: 'stylesheet', href: STYLES });
    const loaded = new Promise((resolve) => { link.onload = link.onerror = resolve; });
    document.head.append(link);
    await loaded;
  }
  const [{ Terminal }, { FitAddon }] = await Promise.all([import(MODULE), import(FIT)]);
  return { Terminal, FitAddon };
}

const element = (tag, props = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
};

export async function openLiveTerminal({ gateway, terminalId, host, title }) {
  document.querySelector('dialog.lt')?.close();
  const button = (text, onclick, label) => {
    const node = element('button', { type: 'button', className: 'lt__btn', textContent: text, onclick });
    if (label) node.setAttribute('aria-label', label);
    return node;
  };
  const heading = element('h2', { className: 'lt__title', id: 'lt-title', textContent: `${title} on ${host}` });
  const status = element('p', { className: 'lt__status', textContent: 'Connecting…' });
  status.setAttribute('role', 'status');
  const typeButton = button('Type', () => (typing ? watch() : type()));
  const takeOver = button('Take over', () => type(true)), reconnect = button('Reconnect', () => watch());
  const ctrl = button('Ctrl', () => armCtrl(!ctrlArmed), 'Control, applies to the next key');
  const mount = element('div', { className: 'lt__mount' }), screen = element('div', { className: 'lt__screen' }, mount);   // the fit addon counts its parent's padding as usable
  const keys = element('div', { className: 'lt__keys' }, ctrl,
    ...KEYS.map(([text, bytes, label]) => button(text, () => { send(bytes); term.focus(); }, label)),
    element('p', { className: 'lt__hint', textContent: 'Tab and Esc go to the terminal. Ctrl+Alt+Q stops typing.' }));
  keys.setAttribute('role', 'group');
  keys.setAttribute('aria-label', 'Terminal keys');
  const dialog = element('dialog', { className: 'lt' },
    element('div', { className: 'lt__bar' }, heading, status, takeOver, reconnect, typeButton, button('Close', () => dialog.close())), screen, keys);
  dialog.setAttribute('aria-labelledby', 'lt-title');
  typeButton.setAttribute('aria-pressed', 'false');
  ctrl.setAttribute('aria-pressed', 'false');
  typeButton.hidden = takeOver.hidden = reconnect.hidden = keys.hidden = true;
  keys.addEventListener('pointerdown', (event) => { if (event.target.closest('button')) event.preventDefault(); });   // keep the touch keyboard open

  let term, fit, socket = null, typing = false, ctrlArmed = false, access = null, resizeTimer = 0;
  const say = (text) => { status.textContent = text; };
  const armCtrl = (on) => { ctrlArmed = on; ctrl.setAttribute('aria-pressed', String(on)); if (on) term.focus(); };
  const command = (message) => { if (typing && socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(message)); };
  function send(text) {
    if (!typing || socket?.readyState !== WebSocket.OPEN) return;
    const bytes = new TextEncoder().encode(ctrlArmed ? withCtrl(text) : text);
    if (ctrlArmed) armCtrl(false);
    if (bytes.length > MAX_MESSAGE) { say('That paste is over 1 MiB and was not sent. Paste it in parts.'); return; }
    socket.send(bytes);
  }

  // Watching: the pane keeps its size, so the font shrinks until its width fits. Typing: the pane takes the size of this screen.
  function layout() {
    if (!term) return;
    if (typing) {
      term.options.fontSize = FONT;
      const size = fit.proposeDimensions();
      if (size?.cols >= 10 && size?.rows >= 3) command({ type: 'resize', cols: Math.min(size.cols, 500), rows: Math.min(size.rows, 300) });
      return;
    }
    term.options.fontSize = FONT;
    const size = fit.proposeDimensions();
    if (size?.cols) term.options.fontSize = Math.max(MIN_FONT, Math.min(FONT, Math.floor(FONT * size.cols / term.cols * 2) / 2));
  }

  function connect(query, isTyping) {
    const previous = socket;
    socket = null;             // its late messages are ignored
    previous?.close();
    typing = false;
    reconnect.hidden = takeOver.hidden = true;
    say('Connecting…');
    const mine = socket = new WebSocket(streamUrl(gateway, terminalId, query));
    let reason = '';
    mine.binaryType = 'arraybuffer';
    mine.onmessage = ({ data }) => {
      if (mine !== socket) return;
      if (typeof data !== 'string') { term.write(new Uint8Array(data)); return; }
      const message = JSON.parse(data);
      if (message.type === 'ready') {
        setTyping(isTyping);
        say(isTyping ? 'Typing. The pane has this screen’s size until you stop.' : access === 'control' ? 'Watching' : 'Watching. This device may not type.');
      } else if (message.type === 'size') {
        term.write('', () => { term.resize(message.cols, message.rows); if (!typing) layout(); });   // in order with the frames
      } else if (message.type === 'closed') reason = message.reason;
    };
    mine.onclose = ({ code }) => {
      if (mine !== socket) return;
      socket = null;
      setTyping(false);
      say(closedText(code, reason));
      takeOver.hidden = !(isTyping && reason.includes('--takeover'));
      if (!takeOver.hidden) say('Someone else is typing in this pane.');
      reconnect.hidden = false;
      typeButton.hidden = true;
      (takeOver.hidden ? reconnect : takeOver).focus();
    };
  }

  function setTyping(on) {
    typing = on;
    dialog.classList.toggle('lt--typing', on);
    typeButton.hidden = access !== 'control';
    typeButton.setAttribute('aria-pressed', String(on));
    typeButton.textContent = on ? 'Stop typing' : 'Type';
    keys.hidden = !on;
    term.options.disableStdin = !on;
    term.options.cursorBlink = on;
    if (on) term.focus();
  }

  const watch = () => { connect({}, false); typeButton.focus(); };
  function type(takeover = false) {
    keys.hidden = false;       // measured with the key bar in place
    term.options.fontSize = FONT;
    const size = fit.proposeDimensions() || {};
    connect({ mode: 'control', cols: Math.min(Math.max(size.cols || 80, 10), 500), rows: Math.min(Math.max(size.rows || 24, 3), 300), ...(takeover ? { takeover: 1 } : {}) }, true);
  }

  const observer = new ResizeObserver(() => { clearTimeout(resizeTimer); resizeTimer = setTimeout(layout, 150); });
  const leave = () => dialog.close();
  document.body.append(dialog);
  dialog.addEventListener('close', () => {
    window.removeEventListener('hashchange', leave);
    observer.disconnect();
    clearTimeout(resizeTimer);
    const last = socket;
    socket = null;
    last?.close();
    term?.dispose();
    dialog.remove();
  });
  window.addEventListener('hashchange', leave);
  dialog.showModal();

  try {
    const [{ Terminal, FitAddon }, who] = await Promise.all([loadTerminal(), askGateway(gateway)]);
    if (!dialog.isConnected) return;
    access = who.access;
    const css = getComputedStyle(dialog);
    term = new Terminal({ fontSize: FONT, fontFamily: css.getPropertyValue('--font-mono') || 'monospace', scrollback: 0, disableStdin: true,
      theme: { background: css.getPropertyValue('--lt-bg').trim(), foreground: css.getPropertyValue('--lt-text').trim(), cursor: css.getPropertyValue('--lt-typing').trim() } });
    fit = new FitAddon();
    term.loadAddon(fit);
    term.open(mount);
    term.write('\x1b[?2004h');   // always mark a paste as one: Herdr removes the marks for programs that did not ask for them
    term.onData(send);
    term.attachCustomKeyEventHandler((event) => {
      if (event.ctrlKey && event.altKey && event.code === 'KeyQ') { if (event.type === 'keydown') { event.preventDefault(); watch(); } return false; }
      return typing;             // while watching, keys keep their browser meaning (Tab moves on, Esc closes)
    });
    const cell = () => screen.querySelector('.xterm-screen').clientHeight / term.rows || 16;
    let moved = 0;
    const scroll = (pixels) => {
      moved += pixels;
      const lines = Math.trunc(moved / cell());
      if (!lines) return;
      moved -= lines * cell();
      command({ type: 'scroll', direction: lines < 0 ? 'up' : 'down', lines: Math.min(Math.abs(lines), 1000) });
    };
    term.attachCustomWheelEventHandler((event) => { if (typing) scroll(event.deltaMode === 1 ? event.deltaY * cell() : event.deltaY); return false; });
    let touchY = null;
    screen.addEventListener('touchstart', (event) => { touchY = event.touches[0].clientY; moved = 0; }, { passive: true });
    screen.addEventListener('touchmove', (event) => { const y = event.touches[0].clientY; if (typing) scroll(touchY - y); touchY = y; }, { passive: true });
    observer.observe(screen);
    connect({}, false);
  } catch (err) {
    say(`Could not open the terminal: ${err.message}.`);
  }
}
