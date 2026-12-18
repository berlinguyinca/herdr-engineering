"""``herdr-eng panes``: a searchable list of every Herdr pane on every attached host, with a read-only live preview.

Two processes share one tab:

* the **finder** (this module's ``run_finder``) lists panes from the local herdr server (socket API) and from every
  enabled saved SSH machine (``herdr --machine <label> ...``, which forwards the same API; the CLI never prompts for
  authentication here because stdin is /dev/null and the child has no controlling terminal);
* the **mirror** (``panes --mirror``) runs in a pane the finder splits off to its right. It polls ``pane.read`` of the
  selected target and redraws. It never sends input to the target. The finder retargets it by rewriting a small state
  file, so selecting another row never re-splits anything.

Rendering, filtering, sorting and key/mouse parsing are pure functions (unit-tested); the I/O sits at the bottom.
Wire facts (herdr 0.9.x): local socket methods ``pane.list``, ``tab.list``, ``workspace.list``, ``pane.read``,
``pane.split`` (``target_pane_id``, ``direction``, ``ratio`` = share kept by the target), ``pane.close``,
``workspace.focus``, ``tab.focus``, ``pane.send_text`` (into the pane the finder itself created). The socket API has no machine-routing
parameter, so remote hosts go through ``herdr --machine <label> <pane|tab|workspace> ...``, which answers with
``{"id", "result": {...}}`` JSON (``pane read`` answers with the raw screen text).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tomllib
import tty
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

from .agent_ops_tui import _STATE_COLOR, _STATE_DOT, cell_width, clean, pad, sgr
from .herdr_pane_client import HerdrError, HerdrPaneClient, _pane
from .md_render import RESET
from .pane_summary import box_lines, inside, overlay, popup_geom
from .pane_viewer import _ANSI, _fit

LOCAL = "local"
_MACHINE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._@:-]{0,63}$")
_MOUSE_ON, _MOUSE_OFF = "\x1b[?1000h\x1b[?1006h", "\x1b[?1006l\x1b[?1000l"
_ALT_ON, _ALT_OFF = "\x1b[?1049h", "\x1b[?1049l"
_HIDE, _SHOW = "\x1b[?25l", "\x1b[?25h"
LIST_HINT = " enter summary · g go · / search · x close preview · r refresh · q quit"
POPUP_HINT = "enter/g go · r refresh · ↑↓ scroll · esc close"
MENU = (("Summary", "summary_open"), ("Jump to pane", "jump"), ("Preview", "preview"),
        ("Copy pane id", "copy_id"), ("Copy host/pane", "copy_ref"))
HEADER_ROWS = 2          # title line + column heads; the body starts on screen row HEADER_ROWS + 1
DOUBLE_CLICK_S = 0.4
LOCAL_REFRESH_S, REMOTE_REFRESH_S = 2.0, 6.0
MIRROR_LOCAL_S, MIRROR_REMOTE_S = 0.4, 1.0
_RANK = {"attention": 0, "blocked": 0, "working": 1, "done": 2, "idle": 2}
# herdr also reports "done" (an agent that finished its turn); the shared TUI tables do not know it, so it showed "?"
# and sorted with the shells.
_DOT = {**_STATE_DOT, "done": "✓"}
_COLOR = {**_STATE_COLOR, "done": "green"}


# ------------------------------------------------------------------------------------------------ data model
@dataclass(frozen=True)
class Row:
    """One pane (``error`` empty) or one unreachable host (``error`` set, not selectable)."""
    machine: str
    pane_id: str = ""
    state: str = "unknown"
    agent: str = ""
    workspace: str = ""
    tab: str = ""
    task: str = ""          # the pane label and/or the agent's own one-line title
    cwd: str = ""
    branch: str = ""
    error: str = ""
    revision: int = 0
    order: tuple = (0, "", "")   # (host index, workspace number/id, pane id): stable tie-break

    @property
    def key(self) -> tuple[str, str]:
        return (self.machine, self.pane_id)

    @property
    def selectable(self) -> bool:
        return not self.error


def short_path(path: str, home: str | None = None) -> str:
    home = os.path.expanduser("~") if home is None else home
    if path and home and (path == home or path.startswith(home.rstrip("/") + "/")):
        return "~" + path[len(home.rstrip("/")):]
    return path


def build_rows(machine: str, host_index: int, panes: list[dict], workspaces: list[dict], tabs: list[dict], *,
               exclude: frozenset[str] = frozenset(), branch_of=lambda cwd: "", home: str | None = None) -> list[Row]:
    ws = {w.get("workspace_id"): (w.get("label") or "", w.get("number")) for w in workspaces}
    tb = {t.get("tab_id"): t.get("label") or "" for t in tabs}
    rows = []
    for p in panes:
        pid = p.get("pane_id")
        if not isinstance(pid, str) or pid in exclude:
            continue
        label = clean(p.get("label"), 80)
        title = clean(p.get("terminal_title_stripped") or p.get("terminal_title") or p.get("title"), 120)
        task = label if not title or title == label else (f"{label} · {title}" if label else title)
        cwd = p.get("foreground_cwd") or p.get("cwd") or ""
        wlabel, wnum = ws.get(p.get("workspace_id"), ("", None))
        rows.append(Row(
            machine=machine, pane_id=pid, state=clean(p.get("agent_status") or "unknown", 16),
            agent=clean(p.get("display_agent") or p.get("agent"), 16),
            workspace=clean(wlabel or p.get("workspace_id"), 40), tab=clean(tb.get(p.get("tab_id")) or p.get("tab_id"), 24),
            revision=p.get("revision") if isinstance(p.get("revision"), int) else 0,
            task=task, cwd=short_path(clean(cwd, 200), home), branch=clean(branch_of(cwd) if cwd else "", 40),
            order=(host_index, wnum if isinstance(wnum, int) else 9999, pid)))
    return rows


def unreachable_row(machine: str, host_index: int, reason: str) -> Row:
    return Row(machine=machine, error=clean(reason or "unreachable", 80), order=(host_index, 0, ""))


def sort_rows(rows: list[Row]) -> list[Row]:
    """Needs-attention and working first, then idle agents, then plain shells / unknown, then unreachable hosts."""
    def rank(r: Row) -> int:
        if r.error:
            return 9
        if r.state in _RANK and r.agent:
            return _RANK[r.state]
        return 3
    return sorted(rows, key=lambda r: (rank(r), r.order))


def search_text(row: Row) -> str:
    if row.error:
        return f"{row.machine} host unreachable {row.error}".lower()
    return " ".join((row.machine, row.state, row.agent or "shell", row.workspace, row.tab, row.task, row.cwd, row.branch,
                     row.pane_id)).lower()


def filter_rows(rows: list[Row], query: str) -> list[Row]:
    words = query.lower().split()
    texts = [(r, search_text(r)) for r in rows]
    return [r for r, t in texts if all(w in t for w in words)] if words else list(rows)


# ------------------------------------------------------------------------------------------------ rendering
@dataclass(frozen=True)
class UI:
    sel: tuple[str, str] | None = None     # row key, so a refresh never moves the selection
    top: int = 0
    query: str = ""
    searching: bool = False
    last_click: tuple[int, float] | None = None   # (row index, time) for double-click detection
    mode: str = "list"                             # list | summary | menu
    pscroll: int = 0                               # summary popup scroll
    menu_idx: int = 0
    menu_at: tuple[int, int] = (1, 1)


def selected_index(ui: UI, rows: list[Row]) -> int:
    for i, r in enumerate(rows):
        if r.key == ui.sel and r.selectable:
            return i
    return next((i for i, r in enumerate(rows) if r.selectable), 0)


def _paint(text: str, style: str | None, color: bool) -> str:
    return f"{sgr(style)}{text}{RESET}" if color and style else text


def _columns(width: int) -> tuple[int, int, int, int, int, int]:
    """(host, agent, where, task, cwd) widths; the two flexible columns share what the fixed ones leave."""
    host, agent, where = 11, 8, 24
    fixed = 2 + 2 + host + 1 + agent + 1 + where + 1        # mark, dot, host, agent, where, gaps
    rest = max(width - fixed, 10)
    if width < 80:
        return host, agent, where, rest, 0, fixed
    task = max(rest * 55 // 100, 12)
    return host, agent, where, task, max(rest - task - 1, 0), fixed


def render_list(rows: list[Row], ui: UI, width: int, height: int, *, total: int | None = None, color: bool = True,
                notice: str = "") -> list[str]:
    """The whole screen as ``height`` lines (header, column heads, body, footer), each at most ``width`` cells."""
    host_w, agent_w, where_w, task_w, cwd_w, _ = _columns(width)
    total = len(rows) if total is None else total
    search = f"/{ui.query}" + ("█" if ui.searching else "")
    title = f" herdr panes  {len(rows)}" + (f"/{total}" if len(rows) != total else "") + (f"   {search}" if ui.query or ui.searching else "")
    lines = [_paint(pad(title, width), "bold", color)]
    heads = "    " + pad("HOST", host_w) + " " + pad("AGENT", agent_w) + " " + pad("WORKSPACE / TAB", where_w) + " " + pad("TASK", task_w)
    lines.append(_paint(pad(heads + (" " + pad("DIR", cwd_w) if cwd_w else ""), width), "dim", color))
    body = max(height - HEADER_ROWS - 1, 1)
    sel = selected_index(ui, rows)
    for i in range(ui.top, ui.top + body):
        if i >= len(rows):
            lines.append("")
            continue
        r = rows[i]
        if r.error:
            lines.append(_paint(pad(f"  · {pad(r.machine, host_w)} host unreachable: {r.error}", width), "gray", color))
            continue
        dot = _DOT.get(r.state, "?")
        where = f"{r.workspace}/{r.tab}" if r.tab else r.workspace
        place = r.cwd + (f" ({r.branch})" if r.branch else "")
        # A pane with no agent is a plain shell (the popup header already says so); one with no title says that too.
        text = (pad(r.machine, host_w) + " " + pad(r.agent or "shell", agent_w) + " " + pad(where, where_w) + " "
                + pad(r.task or "(no title)", task_w) + (" " + pad(place, cwd_w) if cwd_w else ""))
        mark = "▸ " if i == sel else "  "
        line = _paint(mark, "bold", color) + _paint(dot, _COLOR.get(r.state, "gray"), color) + " " + text
        if i == sel and color:
            line = "\x1b[7m" + _ANSI.sub("", line) + RESET
        lines.append(fit_line(line, width))
    if not rows:
        lines[HEADER_ROWS] = pad("  no panes match" if total else "  no panes", width)
    foot = notice or LIST_HINT
    lines.append(_paint(pad(foot, width), "dim", color))
    return lines[:height]


def fit_line(line: str, width: int) -> str:
    return _fit(line, width)


def current_key(ui: UI, rows: list[Row]) -> tuple[str, str] | None:
    """Key of the row that is selected right now (the first selectable one until the reader picks another)."""
    i = selected_index(ui, rows)
    return rows[i].key if rows and rows[i].selectable else None


def visible_rows(ui: UI, height: int) -> int:
    return max(height - HEADER_ROWS - 1, 1)


def row_at(y: int, ui: UI, rows: list[Row]) -> int | None:
    """Row index for a 1-based screen row ``y`` (mouse), or None for header, footer or empty space."""
    i = ui.top + y - HEADER_ROWS - 1
    return i if y > HEADER_ROWS and 0 <= i < len(rows) else None


# ------------------------------------------------------------------------------------------------ input
_CSI_KEYS = {"A": "up", "B": "down", "H": "home", "F": "end", "5~": "pgup", "6~": "pgdn", "1~": "home", "4~": "end",
             "3~": "delete"}
_SEQ = re.compile(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])|\x1b[\[O]([0-9;]*[A-Za-z~])")


def _csi_key(seq: str) -> str:
    """The key of a CSI/SS3 tail with any modifier dropped: ``1;5A`` (ctrl-up) is ``A``, ``5;2~`` is ``5~``."""
    if seq.endswith("~"):
        return seq[:-1].split(";")[0] + "~"
    return seq[-1:]


def parse_input(data: bytes) -> list[tuple]:
    """Events: ('key', name), ('char', c), ('click', x, y), ('wheel', +1|-1). SGR mouse is ``ESC [ < b ; x ; y M``."""
    text, events, i = data.decode("utf-8", "ignore"), [], 0
    while i < len(text):
        ch = text[i]
        if ch == "\x1b":
            m = _SEQ.match(text, i)
            if m:
                i = m.end()
                if m.group(1) is not None:
                    b, x, y, final = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4)
                    if b & 64:
                        events.append(("wheel", 1 if b & 1 else -1))
                    elif final == "M" and b & 3 == 0 and not b & 32:      # left press (not motion / release)
                        events.append(("click", x, y))
                    elif final == "M" and b & 3 == 2 and not b & 32:      # right press
                        events.append(("rclick", x, y))
                else:
                    name = _CSI_KEYS.get(_csi_key(m.group(5)))
                    if name:
                        events.append(("key", name))
                continue
            if i + 1 < len(text):          # an unknown escape sequence: skip it whole rather than type its letters
                j = i + 1
                if text[j] in "[O":
                    j += 1
                    while j < len(text) and not (text[j].isalpha() or text[j] == "~"):
                        j += 1
                    i = j + 1
                    continue
            events.append(("key", "esc"))
            i += 1
            continue
        if ch in "\r\n":
            events.append(("key", "enter"))
        elif ch in "\x7f\x08":
            events.append(("key", "backspace"))
        elif ch == "\x03":
            events.append(("key", "ctrl-c"))
        elif ch >= " ":
            events.append(("char", ch))
        i += 1
    return events


# ------------------------------------------------------------------------------------------------ reducer
def _move(ui: UI, rows: list[Row], new: int, height: int) -> UI:
    sel_rows = [i for i, r in enumerate(rows) if r.selectable]
    if not sel_rows:
        return ui
    new = min(max(new, sel_rows[0]), sel_rows[-1])
    while not rows[new].selectable:
        new = new - 1 if new > sel_rows[0] else new + 1
    body = visible_rows(ui, height)
    top = ui.top
    if new < top:
        top = new
    elif new >= top + body:
        top = new - body + 1
    return replace(ui, sel=rows[new].key, top=max(top, 0))


def menu_geom(x: int, y: int, width: int, height: int) -> tuple[int, int, int, int]:
    """(top, left, w, h) of the context menu opened at (x, y), kept on screen."""
    w, h = 22, len(MENU) + 2
    return (max(min(y, height - h + 1), 1), max(min(x, width - w + 1), 1), w, h)


def menu_lines(idx: int, w: int) -> list[str]:
    body = [("▸ " if i == idx else "  ") + pad(name, w - 4) for i, (name, _) in enumerate(MENU)]
    return ["┌" + "─" * (w - 2) + "┐"] + [f"│{ln}│" for ln in body] + ["└" + "─" * (w - 2) + "┘"]


def _popup_event(ui: UI, ev: tuple, rows: list[Row], width: int, height: int, now: float) -> tuple[UI, str | None]:
    kind = ev[0]
    close = replace(ui, mode="list", pscroll=0)
    if kind == "wheel":
        return replace(ui, pscroll=max(ui.pscroll + 3 * ev[1], 0)), None
    if kind in ("click", "rclick"):
        recent = kind == "click" and ui.last_click is not None and now - ui.last_click[1] <= DOUBLE_CLICK_S
        if not inside(popup_geom(width, height), ev[1], ev[2]):
            # the second click of a double-click may land on the list beside the box: same row, in time = jump
            if recent and row_at(ev[2], ui, rows) == ui.last_click[0]:
                return replace(close, last_click=None), "jump"
            return close, None
        return (replace(close, last_click=None), "jump") if recent else (ui, None)
    if kind == "key":
        name = ev[1]
        step = {"up": -1, "down": 1, "pgup": -10, "pgdn": 10, "home": -10**6, "end": 10**6}.get(name)
        if name == "ctrl-c":
            return ui, "quit"
        if name == "esc":
            return close, None
        if name == "enter":
            return close, "jump"
        if step is not None:
            return replace(ui, pscroll=max(ui.pscroll + step, 0)), None
        return ui, None
    ch = ev[1]
    if ch in "qQ":
        return close, None
    if ch in "gG":
        return close, "jump"
    if ch in "rR":
        return ui, "summary_refresh"
    if ch in "jJ":
        return replace(ui, pscroll=ui.pscroll + 1), None
    if ch in "kK":
        return replace(ui, pscroll=max(ui.pscroll - 1, 0)), None
    return ui, None


def _menu_event(ui: UI, ev: tuple, width: int, height: int) -> tuple[UI, str | None]:
    kind, close = ev[0], replace(ui, mode="list")
    geom = menu_geom(*ui.menu_at, width, height)

    def choose(i: int) -> tuple[UI, str | None]:
        action = MENU[i][1]
        return (replace(ui, mode="summary", pscroll=0, menu_idx=i), action) if action == "summary_open" else (close, action)

    if kind in ("click", "rclick"):
        if not inside(geom, ev[1], ev[2]):
            return close, None
        i = ev[2] - geom[0] - 1
        return choose(i) if 0 <= i < len(MENU) else (ui, None)
    if kind == "key":
        name = ev[1]
        if name == "ctrl-c":
            return ui, "quit"
        if name == "esc":
            return close, None
        if name == "enter":
            return choose(ui.menu_idx)
        if name in ("up", "down"):
            return replace(ui, menu_idx=(ui.menu_idx + (1 if name == "down" else -1)) % len(MENU)), None
        return ui, None
    if kind == "char":
        if ev[1] in "qQ":
            return close, None
        if ev[1] in "jJ":
            return replace(ui, menu_idx=(ui.menu_idx + 1) % len(MENU)), None
        if ev[1] in "kK":
            return replace(ui, menu_idx=(ui.menu_idx - 1) % len(MENU)), None
    return ui, None


def apply_event(ui: UI, ev: tuple, rows: list[Row], width: int, height: int, now: float = 0.0,
                list_cols: int | None = None) -> tuple[UI, str | None]:
    """(new UI, action). ``rows`` are the filtered, sorted rows; ``list_cols`` is the width of the list region (clicks to
    its right, on an inline preview, are ignored). Actions: quit, jump, summary_open, summary_refresh, refresh,
    close_preview, preview, copy_id, copy_ref."""
    if ui.mode == "summary":
        return _popup_event(ui, ev, rows, width, height, now)
    if ui.mode == "menu":
        return _menu_event(ui, ev, width, height)
    cur = selected_index(ui, rows)
    body = visible_rows(ui, height)
    kind = ev[0]
    if ui.searching:
        if kind == "key" and ev[1] == "esc":
            return replace(ui, query="", searching=False), None
        if kind == "key" and ev[1] == "enter":
            return replace(ui, searching=False), None
        if kind == "key" and ev[1] == "backspace":
            return replace(ui, query=ui.query[:-1], top=0, sel=None), None
        if kind == "key" and ev[1] == "ctrl-c":
            return ui, "quit"
        if kind == "char":
            return replace(ui, query=ui.query + ev[1], top=0, sel=None), None
        if kind == "key" and ev[1] in ("up", "down"):
            return _move(ui, rows, cur + (1 if ev[1] == "down" else -1), height), None
        return ui, None
    if kind == "wheel":
        return _move(ui, rows, cur + 3 * ev[1], height), None
    if kind in ("click", "rclick"):
        i = row_at(ev[2], ui, rows)
        if i is None or not rows[i].selectable or (list_cols is not None and ev[1] > list_cols):
            return ui, None
        moved = _move(ui, rows, i, height)
        if kind == "rclick":
            return replace(moved, mode="menu", menu_idx=0, menu_at=(ev[1], ev[2])), None
        double = ui.last_click is not None and ui.last_click[0] == i and now - ui.last_click[1] <= DOUBLE_CLICK_S
        if double:
            return replace(moved, last_click=None), "jump"
        return replace(moved, last_click=(i, now), mode="summary", pscroll=0), "summary_open"
    if kind == "key":
        name = ev[1]
        if name == "ctrl-c":
            return ui, "quit"
        if name == "enter":
            return (replace(ui, mode="summary", pscroll=0, last_click=None), "summary_open") if rows and rows[cur].selectable else (ui, None)
        if name == "esc":
            return (replace(ui, query="", top=0), None) if ui.query else (ui, "close_preview")
        moves = {"up": cur - 1, "down": cur + 1, "pgup": cur - body, "pgdn": cur + body, "home": 0, "end": len(rows) - 1}
        if name in moves:
            return _move(ui, rows, moves[name], height), None
        return ui, None
    ch = ev[1]
    if ch == "/":
        return replace(ui, searching=True), None
    if ch in "qQ":
        return ui, "quit"
    if ch in "xX":
        return ui, "close_preview"
    if ch in "gG":
        return ui, "jump"
    if ch in "rR":
        return ui, "refresh"
    if ch in "jJ":
        return _move(ui, rows, cur + 1, height), None
    if ch in "kK":
        return _move(ui, rows, cur - 1, height), None
    return ui, None


# ------------------------------------------------------------------------------------------------ preview state file
def socket_tag() -> str:
    """Short hash of the herdr socket this process talks to: pane ids (``w1:p1``) repeat across herdr sessions on one host, so
    the state file name carries it."""
    sock = os.environ.get("HERDR_SOCKET_PATH") or os.path.join(os.path.expanduser("~"), ".config", "herdr", "herdr.sock")
    return hashlib.sha256(os.path.abspath(sock).encode()).hexdigest()[:8]


def state_path(finder_id: str, base: Path | None = None) -> Path:
    base = base or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "herdr-engineering" / "pane-finder"
    return base / f"{socket_tag()}-{_pane(finder_id).replace(':', '_')}.json"


def write_state(path: Path, state: dict) -> None:
    """Atomic: write a sibling temp file, then rename over the target, so the mirror never reads half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_state(path: Path) -> dict | None:
    """The validated state, or None when missing/garbled. Only well-formed machine and pane ids are ever returned."""
    try:
        data = json.loads(path.read_text())
        machine, pane = data.get("machine"), data.get("pane_id")
        if machine != LOCAL and not (isinstance(machine, str) and _MACHINE.fullmatch(machine)):
            return None
        _pane(pane)
        return {"machine": machine, "pane_id": pane, "header": clean(data.get("header"), 200),
                "ref": data.get("ref") if isinstance(data.get("ref"), str) else ""}
    except (OSError, ValueError, AttributeError):
        return None


# Any escape sequence: CSI, OSC / DCS / APC / PM / SOS strings (ended by BEL or ST), or an nF / Fp / Fe / Fs escape.
_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b[\]P^_X].*?(?:\x07|\x1b\\|$)|\x1b[ -/]*[0-~]?", re.S)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1a\x1c-\x1f\x7f-\x9f]")     # ESC stays (only SGR is left); C1 goes


def screen_safe(text: str) -> str:
    """``text`` with every escape sequence removed except colour (SGR) and every other control character dropped, so
    a pane's title, clipboard (OSC 52) or cursor sequences never reach the terminal showing the preview."""
    text = _ESCAPE.sub(lambda m: m.group(0) if _ANSI.fullmatch(m.group(0)) else "", text)
    return _CONTROL.sub("", text.replace("\t", "    "))


def mirror_frame(header: str, text: str, error: str, width: int, height: int) -> list[str]:
    """``height`` lines: a reverse-video header naming the target, then the tail of its screen (trailing blanks dropped).
    The screen is passed through ``screen_safe`` first: only colour survives."""
    text = screen_safe(text)
    head = "\x1b[7m" + pad(clean(header, width) or " (no target)", width) + RESET
    if error:
        body = [f"\x1b[90m{clean(error, width)}{RESET}"]
    else:
        lines = text.split("\n")
        while lines and not _ANSI.sub("", lines[-1]).strip():
            lines.pop()
        body = [_fit(ln.replace("\r", ""), width) + RESET for ln in lines[-max(height - 1, 0):]]
    return ([head] + body + [""] * max(height - 1 - len(body), 0))[:height]


# ------------------------------------------------------------------------------------------------ transport
def herdr_bin() -> str:
    return os.environ.get("HERDR_BIN_PATH") or shutil.which("herdr") or "herdr"


def _check_machine(machine: str) -> str:
    if not _MACHINE.fullmatch(machine):
        raise ValueError("invalid machine")
    return machine


def cli(machine: str, args: list[str], timeout: float) -> str:
    """Run ``herdr --machine <m> <args>``; stdin is /dev/null and the child has no controlling tty, so nothing prompts."""
    cmd = [herdr_bin(), "--machine", _check_machine(machine), *args]
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                              start_new_session=True, check=False)
    except subprocess.TimeoutExpired:
        raise HerdrError("timeout", f"{machine} did not answer in {timeout:g}s") from None
    except OSError as e:
        raise HerdrError("unavailable", f"herdr not runnable ({e.__class__.__name__})") from None
    if proc.returncode != 0:
        raise HerdrError("unavailable", (proc.stderr or proc.stdout).decode("utf-8", "replace").strip().splitlines()[-1:][0]
                         if (proc.stderr or proc.stdout).strip() else f"exit {proc.returncode}")
    return proc.stdout.decode("utf-8", "replace")


def _result(raw: str) -> dict:
    try:
        msg = json.loads(raw)
    except ValueError:
        raise HerdrError("bad_reply", "reply is not JSON") from None
    if isinstance(msg, dict) and isinstance(msg.get("error"), dict):
        raise HerdrError(msg["error"].get("code", "error"), msg["error"].get("message", ""))
    if not (isinstance(msg, dict) and isinstance(msg.get("result"), dict)):
        raise HerdrError("bad_reply", "reply has no result")
    return msg["result"]


_LIST_ARGS = {"pane.list": ["pane", "list"], "tab.list": ["tab", "list"], "workspace.list": ["workspace", "list"]}


def call(machine: str, method: str, params: dict | None = None, *, timeout: float | None = None) -> dict:
    """One API call on ``machine`` ('local' = the socket). Remote reads and focus go through the machine CLI."""
    params = params or {}
    if machine == LOCAL:
        return HerdrPaneClient(timeout=timeout or 2.0)._call(method, params)
    t = timeout or 5.0
    if method in _LIST_ARGS:
        return _result(cli(machine, _LIST_ARGS[method], t))
    if method in ("workspace.focus", "tab.focus"):
        return _result(cli(machine, method.split(".") + [params[method.split(".")[0] + "_id"]], t))
    raise ValueError(f"{method} is not allowed on a remote host")      # remote hosts are read-only apart from focus


def read_screen(machine: str, pane_id: str, *, timeout: float | None = None) -> str:
    pane_id = _pane(pane_id)
    if machine == LOCAL:
        return HerdrPaneClient(timeout=timeout or 2.0).read_visible(pane_id)
    return cli(machine, ["pane", "read", pane_id, "--source", "visible", "--ansi"], timeout or 5.0)


def list_machines(timeout: float = 5.0) -> list[dict]:
    """Enabled saved machines: [{id, label, target, session}]. A broken ``machine list`` means no remote hosts."""
    try:
        out = json.loads(subprocess.run([herdr_bin(), "machine", "list", "--json"], stdin=subprocess.DEVNULL,
                                        capture_output=True, timeout=timeout, start_new_session=True, check=False).stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    return [m for m in out if isinstance(m, dict) and m.get("enabled") and isinstance(m.get("label"), str)
            and _MACHINE.fullmatch(m["label"])] if isinstance(out, list) else []


_branch_cache: dict[str, tuple[float, str]] = {}


def git_branch(cwd: str, *, ttl: float = 30.0, now: float | None = None) -> str:
    """Branch of the repo containing local ``cwd`` (read from .git/HEAD, no subprocess), cached ``ttl`` seconds."""
    now = time.monotonic() if now is None else now
    hit = _branch_cache.get(cwd)
    if hit and now - hit[0] < ttl:
        return hit[1]
    branch, path = "", Path(cwd)
    for d in [path, *list(path.parents)[:12]]:
        git = d / ".git"
        try:
            if git.is_file():
                m = re.match(r"gitdir:\s*(.+)", git.read_text().strip())
                git = (d / m.group(1)).resolve() if m else git
            head = (git / "HEAD").read_text().strip() if git.is_dir() else ""
        except OSError:
            head = ""
        if head:
            branch = head[len("ref: refs/heads/"):] if head.startswith("ref: refs/heads/") else head[:7]
            break
    _branch_cache[cwd] = (now, branch)
    return branch


def fetch_host(machine: str, host_index: int, *, exclude: frozenset[str] = frozenset(), timeout: float) -> list[Row]:
    """Rows for one host; any failure becomes a single unreachable row. The three list calls run concurrently."""
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = [pool.submit(call, machine, m, None, timeout=timeout) for m in ("pane.list", "tab.list", "workspace.list")]
            panes, tabs, wss = (f.result() for f in futs)
        return build_rows(machine, host_index, panes.get("panes") or [], wss.get("workspaces") or [], tabs.get("tabs") or [],
                          exclude=exclude, branch_of=git_branch if machine == LOCAL else (lambda c: ""))
    except Exception as e:  # noqa: BLE001 - a bad reply (wrong shapes, odd JSON) is this host's problem, never the list's
        return [unreachable_row(machine, host_index, getattr(e, "message", None) or f"unexpected reply ({e.__class__.__name__})")]


def fetch_all(machines: list[dict], *, exclude: frozenset[str] = frozenset(), due: set[str] | None = None,
              timeout_remote: float = 5.0) -> dict[str, list[Row]]:
    """Rows per host, hosts polled in parallel. ``due`` limits which hosts are polled (None = all)."""
    names = [LOCAL] + [m["label"] for m in machines]
    todo = [(i, n) for i, n in enumerate(names) if due is None or n in due]
    with ThreadPoolExecutor(max_workers=max(len(todo), 1)) as pool:
        futs = {n: pool.submit(fetch_host, n, i, exclude=exclude if n == LOCAL else frozenset(),
                               timeout=2.0 if n == LOCAL else timeout_remote) for i, n in todo}
        out = {}
        for n, f in futs.items():
            try:
                out[n] = f.result()
            except Exception as e:  # noqa: BLE001 - fetch_host already catches; this is the last line of defence
                out[n] = [unreachable_row(n, names.index(n), f"unexpected failure ({e.__class__.__name__})")]
        return out


# ------------------------------------------------------------------------------------------------ preview controller
class Preview:
    """Owns the single preview pane to the right of the finder (local socket calls only, on the finder's own tab)."""

    def __init__(self, finder_id: str, path: Path | None = None, launcher: str | None = None):
        self.finder_id, self.path, self.pane_id = finder_id, path or state_path(finder_id), None
        self.launcher = launcher or f"{shlex.quote(sys.executable)} -m herdr_engineering.cli"

    def alive(self, live_ids: set[str]) -> bool:
        """Is the preview pane still there? ``live_ids`` can be a refresh behind (a pane created a moment ago is not in it
        yet), so a pane missing from it is asked about directly."""
        if self.pane_id is None:
            return False
        if self.pane_id in live_ids:
            return True
        try:
            HerdrPaneClient(timeout=3.0)._call("pane.get", {"pane_id": self.pane_id})
            return True
        except HerdrError:
            return False

    def show(self, row: Row, live_ids: set[str]) -> None:
        write_state(self.path, {"machine": row.machine, "pane_id": row.pane_id, "ref": f"{row.machine}/{row.pane_id}",
                                "header": f"{_DOT.get(row.state, '?')} {row.machine}  {row.agent or 'shell'}  "
                                          f"{row.workspace}/{row.tab}  {row.task or row.pane_id}"})
        if self.alive(live_ids):
            return
        # ratio is the share the TARGET (the finder) keeps; focus stays on the finder.
        res = HerdrPaneClient(timeout=3.0)._call("pane.split", {"target_pane_id": self.finder_id, "direction": "right",
                                                                 "ratio": 0.4, "focus": False})
        self.pane_id = (res.get("pane") or {}).get("pane_id")
        if self.pane_id:
            try:
                HerdrPaneClient(timeout=3.0).send_text(
                    self.pane_id, f"exec {self.launcher} panes --mirror --state-file {shlex.quote(str(self.path))}\n")
            except BaseException:
                self.close()          # a blank pane that no mirror will ever fill must not be mistaken for a live preview
                raise

    def close(self) -> None:
        pid, self.pane_id = self.pane_id, None
        if pid:
            try:
                HerdrPaneClient(timeout=3.0)._call("pane.close", {"pane_id": pid})
            except HerdrError:
                pass                      # the user already closed it

    def cleanup(self) -> None:
        self.close()
        try:
            self.path.unlink()
        except OSError:
            pass


def attach_command(machine: dict) -> str:
    """The command that attaches a local terminal to a saved machine's herdr session."""
    return f"herdr --remote {shlex.quote(str(machine['target']))}" + (
        f" --session {shlex.quote(str(machine['session']))}" if machine.get("session") not in (None, "", "default") else "")


def jump(row: Row, machines: list[dict]) -> tuple[str, str]:
    """Focus the pane's workspace and tab on its own host. Returns (message, text to copy to the clipboard or '').

    herdr has no "focus this pane id" call (``pane.focus_direction`` only moves to a neighbour), so the tab is focused and its
    own focused pane is what the user lands on. A remote pane is focused on the remote server; attaching a local terminal to it
    (``herdr --remote``) is refused by herdr inside a herdr pane unless ``[experimental] allow_nested`` is set, so the finder
    does not try: it copies the attach command instead."""
    info = next((p for p in call(row.machine, "pane.list").get("panes", []) if p.get("pane_id") == row.pane_id), None)
    if info is None:
        return "pane is gone", ""
    call(row.machine, "workspace.focus", {"workspace_id": info["workspace_id"]})
    call(row.machine, "tab.focus", {"tab_id": info["tab_id"]})
    if row.machine == LOCAL:
        return f"focused {row.pane_id}'s tab", ""
    m = next((x for x in machines if x["label"] == row.machine), None)
    if m is None:
        return f"focused on {row.machine}", ""
    cmd = attach_command(m)
    return f"focused on {row.machine}; attach with: {cmd} (copied)", cmd


# ------------------------------------------------------------------------------------------------ screen composition
def pad_ansi(line: str, width: int) -> str:
    line = _fit(line, width)
    return line + " " * (width - cell_width(_ANSI.sub("", line)))


def render_screen(rows: list[Row], ui: UI, width: int, height: int, *, total: int, notice: str = "",
                  preview: tuple[str, str, str] | None = None, popup_title: str = "", popup_body: list[str] | None = None,
                  color: bool = True) -> tuple[list[str], int]:
    """The whole frame and the (clamped) summary scroll. ``preview`` = (header, screen text, error) draws the mirror inside
    the frame (popup mode) when the width allows. A popup or menu is drawn over the plain-text frame."""
    split = preview is not None and width >= 100
    lw = width * 45 // 100 if split else width
    left = render_list(rows, ui, lw, height, total=total, color=color and ui.mode == "list", notice=notice)
    if split:
        right = mirror_frame(*preview, width - lw - 1, height)
        frame = [pad_ansi(a, lw) + "│" + b for a, b in zip(left + [""] * height, right)][:height]
    else:
        frame = left
    scroll = ui.pscroll
    if ui.mode == "list":
        return frame, scroll
    plain = [_ANSI.sub("", ln) for ln in frame]
    if ui.mode == "summary":
        top, left_x, w, h = popup_geom(width, height)
        box, scroll = box_lines(popup_title, popup_body or [], ui.pscroll, w, h, POPUP_HINT)
        return overlay(plain, box, top, left_x, width), scroll
    top, left_x, w, _ = menu_geom(*ui.menu_at, width, height)
    return overlay(plain, menu_lines(ui.menu_idx, w), top, left_x, width), scroll


def osc52(text: str) -> str:
    import base64
    return "\x1b]52;c;" + base64.b64encode(text.encode()).decode() + "\x07"


def fetch_history(machine: str, pane_id: str) -> str:
    """Scrollback (``recent`` source) of one pane, bounded to HISTORY_LINES; remote hosts go through the machine CLI."""
    from .pane_summary import HISTORY_LINES
    pane_id = _pane(pane_id)
    if machine == LOCAL:
        # A 400-line read takes ~1 s and more while the server is busy; 4 s failed a real summary ("herdr did not
        # answer in time"). The summary is a one-off request, so allow 10 s and one retry of a timeout.
        params = {"pane_id": pane_id, "source": "recent", "lines": HISTORY_LINES, "format": "text", "strip_ansi": True}
        try:
            res = HerdrPaneClient(timeout=10.0)._call("pane.read", params)
        except HerdrError as e:
            if e.code != "timeout":
                raise
            res = HerdrPaneClient(timeout=10.0)._call("pane.read", params)
        text = (res.get("read") or {}).get("text")
        if not isinstance(text, str):
            raise HerdrError("bad_reply", "pane.read has no text")
        return text
    return cli(machine, ["pane", "read", pane_id, "--source", "recent", "--lines", str(HISTORY_LINES)], 10.0)


# ------------------------------------------------------------------------------------------------ finder loop
class Shared:
    def __init__(self):
        self.lock = threading.Lock()
        self.per_host: dict[str, list[Row]] = {}
        self.machines: list[dict] = []
        self.live_local: set[str] = set()         # EVERY local pane id the server reports, the finder's own and its preview included
        self.exclude = lambda: frozenset()        # panes never listed (the finder's own and its preview); applied when listing
        self.target: Row | None = None            # popup mode: the row the inline preview mirrors
        self.target_text, self.target_err = "", ""
        self.poke = threading.Event()             # refresh everything now


def refresh_hosts(sh: Shared, machines: list[dict], due: set[str]) -> None:
    """Poll ``due`` hosts (in parallel) and store the rows. No I/O happens under ``sh.lock``."""
    got = fetch_all(machines, due=due)
    names = [LOCAL] + [m["label"] for m in machines]
    with sh.lock:
        sh.per_host.update(got)
        sh.per_host = {n: r for n, r in sh.per_host.items() if n in names}
        if LOCAL in got:
            sh.live_local = {r.pane_id for r in got[LOCAL] if r.selectable}


def _refresher(sh: Shared, wake_w: int, stop: threading.Event) -> None:
    last: dict[str, float] = {}
    last_machines = 0.0
    while not stop.is_set():
        try:
            now = time.monotonic()
            forced = sh.poke.is_set()
            sh.poke.clear()
            if now - last_machines > 60 or not last_machines:
                found = list_machines()           # a subprocess: never run it holding the lock the UI needs
                with sh.lock:
                    sh.machines = found
                last_machines = now
            with sh.lock:
                machines = list(sh.machines)
            names = [LOCAL] + [m["label"] for m in machines]
            due = {n for n in names if forced or now - last.get(n, -1e9) >= (LOCAL_REFRESH_S if n == LOCAL else REMOTE_REFRESH_S)}
            if due:
                refresh_hosts(sh, machines, due)
                for n in due:
                    last[n] = time.monotonic()
                _wake(wake_w)
        except Exception:  # noqa: BLE001 - the refresher is the list's heartbeat: whatever went wrong, try again next round
            stop.wait(1.0)
        sh.poke.wait(0.5)


def _wake(fd: int) -> None:
    try:
        os.write(fd, b"r")
    except OSError:
        pass


def _inline_preview(sh: Shared, wake_w: int, stop: threading.Event) -> None:
    """Popup mode: read-only polling of the selected pane for the preview drawn inside the popup."""
    while not stop.is_set():
        with sh.lock:
            row = sh.target
        interval = MIRROR_LOCAL_S
        if row is not None:
            interval = MIRROR_LOCAL_S if row.machine == LOCAL else MIRROR_REMOTE_S
            try:
                text, err = read_screen(row.machine, row.pane_id, timeout=4.0), ""
            except (HerdrError, ValueError) as e:
                text, err = "", f"cannot read {row.machine}/{row.pane_id}: {getattr(e, 'message', e)}"
            with sh.lock:
                if sh.target is row:
                    changed = (text, err) != (sh.target_text, sh.target_err)
                    sh.target_text, sh.target_err = text, err
                else:
                    changed = False
            if changed:
                _wake(wake_w)
        stop.wait(interval)


def _all_rows(sh: Shared) -> list[Row]:
    skip = sh.exclude()
    with sh.lock:
        return sort_rows([r for rows in sh.per_host.values() for r in rows if not (r.machine == LOCAL and r.pane_id in skip)])


def terminal_size(fd: int = 1) -> tuple[int, int]:
    try:
        c, r = os.get_terminal_size(fd)
        return max(c, 20), max(r, 5)
    except OSError:
        return 100, 30


def row_header(row: Row) -> str:
    return f"{_DOT.get(row.state, '?')} {row.machine}  {row.agent or 'shell'}  {row.workspace}/{row.tab}  {row.task or row.pane_id}"


def _print_summary(rows, args, width: int) -> int:
    """``--once --summarize``: the popup's summary for one pane (``--target-pane``/``--target-machine``, else the first match)."""
    from .pane_summary import SummaryService, config_from_env, result_lines
    pick = [r for r in rows if (not args.target_pane or r.pane_id == args.target_pane)
            and (not args.target_machine or r.machine == args.target_machine) and r.pane_id]
    if not pick:
        print("no matching pane", file=sys.stderr)
        return 1
    row, done = pick[0], threading.Event()
    cfg, reason = config_from_env()
    svc = SummaryService(cfg, reason, fetch_history, done.set)
    svc.request(row)
    done.wait(timeout=180)
    print(f"{row.machine} {row.pane_id}  {row.agent or 'shell'}  {row.workspace}/{row.tab}  {row.task}")
    print("\n".join(_ANSI.sub("", ln) for ln in result_lines(svc.get(row), width)))
    return 0


def run_finder(args) -> int:
    popup = bool(args.popup)
    finder_id = None if popup else (os.environ.get("HERDR_PANE_ID") or None)
    if finder_id is not None:
        try:
            _pane(finder_id)
        except ValueError:
            finder_id = None
    preview = Preview(finder_id) if finder_id else None
    sh, stop = Shared(), threading.Event()
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)

    def exclude() -> frozenset[str]:
        # the finder's own pane and its preview pane never appear in the list (a popup has no pane of its own)
        return frozenset(x for x in (os.environ.get("HERDR_PANE_ID") if not popup else None,
                                     preview.pane_id if preview else None) if x)

    sh.exclude = exclude
    if args.once:
        sh.machines = list_machines()
        sh.per_host = fetch_all(sh.machines)
        rows = filter_rows(_all_rows(sh), args.filter or "")
        width = args.width or terminal_size()[0]
        if args.summarize:
            return _print_summary(rows, args, width)
        print("\n".join(_ANSI.sub("", ln) for ln in render_list(rows, UI(query=args.filter or ""), width, len(rows) + 4,
                                                                total=len(_all_rows(sh)), color=False)))
        return 0

    from .pane_summary import SummaryService, config_from_env, result_lines
    cfg, reason = config_from_env()
    svc = SummaryService(cfg, reason, fetch_history, lambda: _wake(wake_w))
    attrs = termios.tcgetattr(0)
    out = sys.stdout
    ui, notice, notice_until = UI(), "", 0.0
    prev_handler = signal.signal(signal.SIGWINCH, lambda *_: _wake(wake_w))
    threads = [threading.Thread(target=_refresher, args=(sh, wake_w, stop), daemon=True)]
    if popup:
        threads.append(threading.Thread(target=_inline_preview, args=(sh, wake_w, stop), daemon=True))

    def flash(msg: str) -> None:
        nonlocal notice, notice_until
        notice, notice_until = " " + msg, time.monotonic() + 4

    def show_preview(row: Row) -> None:
        if popup:
            with sh.lock:
                sh.target, sh.target_text, sh.target_err = row, "", ""
            sh.poke.set()
        elif preview:
            with sh.lock:
                live = set(sh.live_local)
            preview.show(row, live)

    def close_preview() -> None:
        if popup:
            with sh.lock:
                sh.target = None
        elif preview:
            preview.cleanup()

    try:
        tty.setcbreak(0)
        out.write(_ALT_ON + _HIDE + _MOUSE_ON)
        out.flush()
        for t in threads:
            t.start()
        dirty = True
        while True:
            all_rows = _all_rows(sh)
            rows = filter_rows(all_rows, ui.query)
            if dirty:
                cols, height = terminal_size()
                shown = notice if time.monotonic() < notice_until else ("" if (finder_id or popup) else " not inside a herdr pane: no preview pane")
                ui = replace(ui, top=min(ui.top, max(len(rows) - visible_rows(ui, height), 0)))
                with sh.lock:
                    pv = (row_header(sh.target), sh.target_text, sh.target_err) if (popup and sh.target) else (
                        ("", "", "select a row to preview it") if popup else None)
                row = next((r for r in all_rows if r.key == ui.sel and r.selectable), None)
                if ui.mode == "summary" and row is None:
                    ui = replace(ui, mode="list")
                body = result_lines(svc.get(row), popup_geom(cols, height)[2] - 4, svc.is_stale(row)) if (ui.mode == "summary" and row) else []
                title = f"{row.machine} · {row.agent or 'shell'} · {row.workspace}/{row.tab}" if row else ""
                frame, scroll = render_screen(rows, ui, cols, height, total=len(all_rows), notice=shown, preview=pv,
                                              popup_title=title, popup_body=body)
                ui = replace(ui, pscroll=scroll)
                out.write("".join(f"\x1b[{i + 1};1H{ln}\x1b[K" for i, ln in enumerate(frame)))
                out.flush()
                dirty = False
            ready, _, _ = select.select([0, wake_r], [], [], 1.0)
            if not ready:
                if notice_until and time.monotonic() >= notice_until:      # redraw once, to take an expired notice away
                    notice_until, dirty = 0.0, True
                continue
            dirty = True
            if wake_r in ready:
                try:
                    os.read(wake_r, 4096)
                except BlockingIOError:
                    pass
            if 0 in ready:
                data = os.read(0, 4096)
                if not data:
                    return 0
                cols, height = terminal_size()
                for ev in parse_input(data):
                    all_rows = _all_rows(sh)
                    rows = filter_rows(all_rows, ui.query)
                    before = current_key(ui, rows)
                    ui, action = apply_event(ui, ev, rows, cols, height, time.monotonic(),
                                             list_cols=(cols * 45 // 100 if popup and cols >= 100 else None))
                    rows = filter_rows(all_rows, ui.query)
                    ui = replace(ui, sel=current_key(ui, rows))     # an untouched list still has a first row selected
                    row = next((r for r in all_rows if r.key == ui.sel and r.selectable), None)
                    if action == "quit":
                        return 0
                    if action == "refresh":
                        sh.poke.set()
                    if action == "close_preview":
                        close_preview()
                    try:
                        if action in ("summary_open", "summary_refresh") and row:
                            svc.request(row, force=action == "summary_refresh")
                        if action == "jump" and row:
                            with sh.lock:
                                machines = list(sh.machines)
                            message, to_copy = jump(row, machines)
                            if to_copy:
                                out.write(osc52(to_copy))
                            flash(message)
                            if popup:
                                return 0
                        if action in ("copy_id", "copy_ref") and row:
                            out.write(osc52(row.pane_id if action == "copy_id" else f"{row.machine}/{row.pane_id}"))
                            flash(f"copied {row.pane_id if action == 'copy_id' else row.machine + '/' + row.pane_id}")
                        if row and action != "close_preview" and (action in ("preview", "summary_open") or ui.sel != before):
                            show_preview(row)
                    except (HerdrError, ValueError, OSError) as e:
                        flash("failed: " + clean(getattr(e, "message", e), 60))
    except KeyboardInterrupt:
        return 0
    finally:
        stop.set()
        try:
            out.write(_MOUSE_OFF + _SHOW + _ALT_OFF)
            out.flush()
        except (OSError, ValueError):
            pass
        try:
            termios.tcsetattr(0, termios.TCSADRAIN, attrs)
        except termios.error:
            pass
        signal.signal(signal.SIGWINCH, prev_handler)
        if preview:
            preview.cleanup()
        os.close(wake_r)
        os.close(wake_w)


# ------------------------------------------------------------------------------------------------ mirror loop
def run_mirror(args) -> int:
    """Read-only: polls ``pane.read`` of the target named in the finder's state file. Never writes to any pane."""
    path = Path(args.state_file) if args.state_file else (state_path(args.finder) if args.finder else None)
    if args.once:
        machine, pane = args.target_machine or LOCAL, args.target_pane
        cols, rows = (args.width or terminal_size()[0]), (args.height or 20)
        try:
            text, err = read_screen(machine, pane, timeout=5.0), ""
        except (HerdrError, ValueError) as e:
            text, err = "", f"cannot read {machine}/{pane}: {getattr(e, 'message', e)}"
        print("\n".join(_ANSI.sub("", ln) for ln in mirror_frame(f"{machine}/{pane}", text, err, cols, rows)))
        return 0
    attrs = termios.tcgetattr(0)
    out = sys.stdout
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_w, False)
    prev = signal.signal(signal.SIGWINCH, lambda *_: _wake(wake_w))
    try:
        new = termios.tcgetattr(0)
        new[3] &= ~(termios.ECHO | termios.ICANON)
        termios.tcsetattr(0, termios.TCSADRAIN, new)
        out.write(_ALT_ON + _HIDE)
        last_frame: list[str] | None = None
        while True:
            st = read_state(path) if path else None
            err, text, header, interval = "", "", "", MIRROR_LOCAL_S
            if st is None:
                err, header = "waiting for the pane finder to pick a pane", ""
            else:
                header = st["header"]
                interval = MIRROR_LOCAL_S if st["machine"] == LOCAL else MIRROR_REMOTE_S
                try:
                    text = read_screen(st["machine"], st["pane_id"], timeout=4.0)
                except (HerdrError, ValueError) as e:
                    err = f"cannot read {st['machine']}/{st['pane_id']}: {getattr(e, 'message', e)}"
            cols, rows = terminal_size()
            frame = mirror_frame(header, text, err, cols, rows)
            if frame != last_frame:
                out.write("".join(f"\x1b[{i + 1};1H{ln}\x1b[K" for i, ln in enumerate(frame)))
                out.flush()
                last_frame = frame
            ready, _, _ = select.select([0, wake_r], [], [], interval)
            if wake_r in ready:
                try:
                    os.read(wake_r, 4096)
                except BlockingIOError:
                    pass
                last_frame = None
            if 0 in ready:
                data = os.read(0, 4096)      # input is swallowed, never forwarded; only q / ctrl-c close the mirror
                if not data or data in (b"q", b"\x03"):
                    return 0
    except KeyboardInterrupt:
        return 0
    finally:
        try:
            out.write(_SHOW + _ALT_OFF)
            out.flush()
        except (OSError, ValueError):
            pass
        try:
            termios.tcsetattr(0, termios.TCSADRAIN, attrs)
        except termios.error:
            pass
        signal.signal(signal.SIGWINCH, prev)
        os.close(wake_r)
        os.close(wake_w)


def run(args) -> int:
    if args.install_keys:
        from . import pane_finder_keys as keys
        path = Path(args.config).expanduser() if args.config else keys.default_config_path()
        try:
            diff, chosen = keys.install(path, dry_run=args.dry_run, reload=not args.no_reload and not args.config)
        except keys.ConfigError as e:
            print(f"herdr-eng panes --install-keys: {e}", file=sys.stderr)
            return 1
        except tomllib.TOMLDecodeError as e:
            print(f"herdr-eng panes --install-keys: {path} is not valid TOML ({e}); fix it first (nothing was changed)", file=sys.stderr)
            return 1
        print(diff or "no changes (the bindings are already current)")
        print(f"overview popup: {chosen['popup'] or 'none free'}   docked pane: {chosen['pane'] or 'none free'}"
              f"   fabric update: {chosen.get('update') or 'none free'}"
              + ("   (dry run)" if args.dry_run else ""))
        if chosen.get("moved"):
            action, frm, to = chosen["moved"]
            print(f"herdr's {action} moved from {frm} to {to} to free {frm} for the overview")
        return 0
    if args.mirror:
        return run_mirror(args)
    if not args.once and not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("herdr-eng panes needs a terminal (use --once to print the list)", file=sys.stderr)
        return 2
    return run_finder(args)


def register(sub) -> None:
    p = sub.add_parser("panes", help="searchable list of every Herdr pane on every host, with a live read-only preview")
    p.add_argument("--once", action="store_true", help="print the list (or one mirror frame) and exit")
    p.add_argument("--filter", help="with --once: only rows matching these words")
    p.add_argument("--width", type=int, default=0, help="frame width for --once (default: the terminal)")
    p.add_argument("--height", type=int, default=0, help="mirror --once: frame height")
    p.add_argument("--summarize", action="store_true", help="with --once: print the local-model summary of one pane "
                   "(--target-pane/--target-machine, or the first --filter match)")
    p.add_argument("--popup", action="store_true", help="running inside a herdr popup: draw the preview inside it, no pane split")
    p.add_argument("--install-keys", action="store_true", help="add the herdr key bindings (popup and docked pane) to config.toml")
    p.add_argument("--config", help="--install-keys: config.toml to edit (default the herdr config; no server reload for a custom path)")
    p.add_argument("--dry-run", action="store_true", help="--install-keys: print the diff only")
    p.add_argument("--no-reload", action="store_true", help="--install-keys: do not run 'herdr server reload-config'")
    p.add_argument("--mirror", action="store_true", help="preview mode (started by the finder in the pane it splits off)")
    p.add_argument("--state-file", help="mirror: the finder's state file (exact path; the finder passes it)")
    p.add_argument("--finder", help="mirror: pane id of the finder whose state file names the target")
    p.add_argument("--target-machine", help="mirror --once: host of the pane to read (default local)")
    p.add_argument("--target-pane", help="mirror --once: pane id to read")
    p.set_defaults(func=run)
