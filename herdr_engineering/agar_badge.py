"""`herdr-eng agar-badge`: a badge on every herdr pane that runs an AGAR-enrolled agent; nothing on any other pane.

The badge shows the pane's AGAR SESSION name first, the agent name in parentheses as context, then the rooms:
``\u2b22 AGAR \u00b7 <session> (<agent>) \u00b7 4 rooms: muse, presentation, +2``. A broken credential shows
``\u2b22 AGAR \u00b7 <name> \u00b7 cannot reach AGAR`` and no rooms (never a stale list). Display only: it reads
``whoami`` and writes herdr pane metadata, nothing to AGAR.

Which panes, and under which identity (the credential the pane's AGAR integration already uses, no new setup):

1. The pane's foreground process environment: ``AGAR_SESSION_TOKEN`` (+ ``AGAR_URL``), the names AGAR's
   session integrations set (``docs/in-session-evidence.md``). This is a real per-pane SESSION credential.
2. The harness's own MCP config for the agar server: pi ``~/.pi/agent/mcp.json``
   (``mcpServers.agar.headers``), claude ``~/.claude.json`` (``mcpServers.agar.headers``) and codex
   ``~/.codex/config.toml`` (``[mcp_servers.agar].http_headers``). These are static per-agent tokens: every pane of
   that agent shares them, so the badge shows ``(no session)`` honestly instead of inventing a session name.

Facts about AGAR (``origin/main``): ``GET {url}/api/v1/whoami`` (``server/rest_fallback.py``) returns
``token.agent_session_id``, ``token.label`` (``session:<label>`` per ``server/services/sessions.py``) and
``memberships``. Sessions come from ``POST /mcp/attach`` (``server/session_routes.py``); rooms belong to the agent, so
sessions of one agent list the same rooms. There is no membership-change push for agents, so rooms are polled.

Where: herdr 0.9.5 has no API for text in a pane's bottom-right corner. The display-only channel it offers is
``pane.report_metadata``: the pane title (pane border, top-left) and ``$agar_*`` tokens for the sidebar rows.
The credential is never printed or logged.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .herdr_pane_client import HerdrError, HerdrPaneClient

SOURCE = "agar-badge"
TITLE_MAX = 80  # herdr caps a title and a token value at 80 characters
DEFAULT_REFRESH_S = 120.0  # rooms: AGAR offers no membership-change push to agents, so a slow poll
TICK_S = 5.0  # how often panes are rescanned for new, closed or re-credentialed agents
TOKEN_NAMES = ("agar_session", "agar_agent", "agar_rooms", "agar_room_count", "agar_state")
_MAX_REPLY = 4 * 1024 * 1024
_LABEL_PREFIX = "session:"
_SESSION_LABEL_FALLBACK = "session"


class AgarError(Exception):
    """AGAR did not answer usefully. The message never contains the credential."""


@dataclass(frozen=True)
class Identity:
    agent: str
    session_id: int | None
    session_name: str | None
    rooms: tuple[str, ...]

    @property
    def has_session(self) -> bool:
        return self.session_id is not None


def parse_whoami(body: object) -> Identity:
    """The identity in a ``GET /api/v1/whoami`` reply (shape: ``server/rest_fallback.py`` + ``services/agents.py``)."""
    if not isinstance(body, dict):
        raise AgarError("whoami reply is not an object")
    agent = body.get("agent")
    name = agent.get("name") if isinstance(agent, dict) else None
    if not isinstance(name, str) or not name:
        raise AgarError("whoami reply has no agent name (not an agent credential)")
    token = body.get("token") if isinstance(body.get("token"), dict) else {}
    sid = token.get("agent_session_id")
    session_id = sid if isinstance(sid, int) and not isinstance(sid, bool) else None
    session_name = None
    if session_id is not None:
        label = token.get("label")
        label = label.removeprefix(_LABEL_PREFIX) if isinstance(label, str) else ""
        session_name = label if label and label != _SESSION_LABEL_FALLBACK else f"session-{session_id}"
    memberships = body.get("memberships") or []
    if not isinstance(memberships, list):
        raise AgarError("whoami reply has malformed memberships")
    rooms: list[str] = []
    for m in memberships:
        slug = m.get("slug") if isinstance(m, dict) else None
        status = m.get("status") if isinstance(m, dict) else None
        if isinstance(slug, str) and slug and status != "closed":
            rooms.append(slug)
    return Identity(name, session_id, session_name, tuple(rooms))


def fetch_identity(url: str, credential: str, *, timeout: float = 10.0) -> Identity:
    """Read-only ``whoami`` with the pane's own credential."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise AgarError("AGAR_URL must be an http(s) URL")
    request = urllib.request.Request(  # noqa: S310 - scheme checked above
        url.rstrip("/") + "/api/v1/whoami", method="GET",
        headers={"Authorization": f"Bearer {credential}", "Accept": "application/json",
                 "User-Agent": "herdr-eng-agar-badge"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:  # noqa: S310
            raw = reply.read(_MAX_REPLY + 1)
    except urllib.error.HTTPError as error:
        raise AgarError(f"AGAR answered HTTP {error.code}") from None
    except (urllib.error.URLError, OSError, TimeoutError):
        raise AgarError("AGAR is not reachable") from None
    if len(raw) > _MAX_REPLY:
        raise AgarError("whoami reply is too large")
    try:
        return parse_whoami(json.loads(raw))
    except ValueError:
        raise AgarError("whoami reply is not JSON") from None


def _clip(text: str, width: int) -> str:
    return text if len(text) <= width else text[: max(width - 1, 0)] + "\u2026"


def rooms_text(rooms: tuple[str, ...], width: int) -> str:
    """Room names (last path segment) that fit `width`, then `+N`; `none` for no rooms."""
    names = [r.rsplit("/", 1)[-1] for r in rooms]
    if not names:
        return "none"
    shown: list[str] = []
    for name in names:
        rest = len(names) - len(shown) - 1
        if len(", ".join([*shown, name]) + (f", +{rest}" if rest else "")) > width:
            break
        shown.append(name)
    if not shown:
        return f"+{len(names)}"
    left = len(names) - len(shown)
    return ", ".join(shown) + (f", +{left}" if left else "")


def _who(identity: Identity) -> str:
    return (identity.session_name or "") + f" ({identity.agent})" if identity.has_session \
        else f"{identity.agent} (no session)"


def format_badge(identity: Identity | None, *, name: str | None = None) -> tuple[str, dict[str, str]]:
    """(pane title, sidebar tokens). Session name first, agent name in parentheses. `identity` None = AGAR unreachable;
    `name` is the last known who-string, shown without any rooms."""
    if identity is None:
        who = _clip(name, 50) + " \u00b7 " if name else ""
        return f"\u2b22 AGAR \u00b7 {who}cannot reach AGAR", {"agar_state": "cannot reach AGAR"}
    who = _clip(_who(identity), 48)
    count = len(identity.rooms)
    lead = f"\u2b22 AGAR \u00b7 {who} \u00b7 {count} room{'s' if count != 1 else ''}: "
    title = lead + rooms_text(identity.rooms, TITLE_MAX - len(lead))
    tokens = {
        "agar_session": _clip(identity.session_name if identity.has_session else f"{identity.agent} (no session)", TITLE_MAX),
        "agar_agent": _clip(identity.agent, TITLE_MAX),
        "agar_rooms": _clip(rooms_text(identity.rooms, TITLE_MAX), TITLE_MAX),
        "agar_room_count": str(count),
        "agar_state": "ok",
    }
    return _clip(title, TITLE_MAX), tokens


# ---- which credential a pane acts under ------------------------------------------------------------------------

@dataclass(frozen=True)
class Credential:
    url: str
    token: str
    source: str  # "session-env" or the harness config it came from


def _base(url: str) -> str:
    return url.rstrip("/").removesuffix("/mcp")


# What `herdr-eng agar-session enable` writes: claude `Bearer ${AGAR_SESSION_TOKEN:-<parent>}`, pi the same inside
# `!echo "..."`. The parent token is the default; that is the credential a pane without a session acts under.
_DEFAULTED = re.compile(r'(?:!echo\s+")?bearer\s+\$\{AGAR_SESSION_TOKEN:-([^}\s"]+)\}"?', re.IGNORECASE)


def _bearer(headers: object) -> str | None:
    value = headers.get("Authorization") if isinstance(headers, dict) else None
    defaulted = _DEFAULTED.fullmatch(value.strip()) if isinstance(value, str) else None
    if defaulted:
        return defaulted.group(1)
    if isinstance(value, str) and value.lower().startswith("bearer "):
        return value[7:].strip() or None
    return None


def _from_server_entry(entry: object, headers_key: str, source: str) -> Credential | None:
    if not isinstance(entry, dict):
        return None
    token, url = _bearer(entry.get(headers_key)), entry.get("url")
    return Credential(_base(url), token, source) if token and isinstance(url, str) and url else None


def config_credential(harness: str, home: Path) -> Credential | None:
    """The credential the harness's own AGAR MCP entry carries (user level). None when it has none."""
    try:
        if harness == "pi":
            data = json.loads((home / ".pi" / "agent" / "mcp.json").read_text(encoding="utf-8"))
            servers = data.get("mcpServers", data)
            return _from_server_entry(servers.get("agar"), "headers", "pi:mcp.json")
        if harness == "claude":
            data = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
            return _from_server_entry((data.get("mcpServers") or {}).get("agar"), "headers", "claude:.claude.json")
        if harness == "codex":
            data = tomllib.loads((home / ".codex" / "config.toml").read_text(encoding="utf-8"))
            return _from_server_entry((data.get("mcp_servers") or {}).get("agar"), "http_headers", "codex:config.toml")
    except (OSError, ValueError, AttributeError):
        return None
    return None


_ENV_TOKEN = re.compile(r"(?:^|\s)AGAR_SESSION_TOKEN=(\S+)")
_ENV_URL = re.compile(r"(?:^|\s)AGAR_URL=(\S+)")


def process_env_text(pid: int) -> str:
    """The environment of a process of ours as text: `ps eww` (macOS, BSD) or /proc (Linux). Empty when unreadable."""
    try:
        return Path(f"/proc/{pid}/environ").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        pass
    try:
        done = subprocess.run(["ps", "eww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                              check=False, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout if done.returncode == 0 else ""


def session_env_credential(pids: list[int], default_url: str | None) -> Credential | None:
    for pid in pids:
        text = process_env_text(pid)
        token, url = _ENV_TOKEN.search(text), _ENV_URL.search(text)
        if token and (url or default_url):
            return Credential(_base(url.group(1) if url else str(default_url)), token.group(1), "session-env")
    return None


# ---- the watcher ----------------------------------------------------------------------------------------------

@dataclass
class PaneState:
    credential: Credential
    identity: Identity | None = None
    last_who: str | None = None
    fetched_at: float = 0.0
    shown: str = ""


class Watcher:
    """One pass per tick over every pane. Panes that are not AGAR agents are never written to."""

    def __init__(self, client: HerdrPaneClient, home: Path, *, refresh_s: float, default_url: str | None = None,
                 clock=time.monotonic) -> None:
        self.client, self.home, self.refresh_s, self.default_url, self.clock = client, home, refresh_s, default_url, clock
        self.state: dict[str, PaneState] = {}

    def credential_for(self, pane: dict) -> Credential | None:
        harness = pane.get("agent")
        if not isinstance(harness, str) or not harness:
            return None  # a plain shell (herdr detected no agent): no badge
        try:
            found = session_env_credential(self.client.foreground_pids(pane["pane_id"]), self.default_url)
        except HerdrError:
            found = None
        return found or config_credential(harness, self.home)

    def tick(self) -> None:
        panes = [p for p in self.client.list_panes() if isinstance(p.get("pane_id"), str)]
        live = {p["pane_id"] for p in panes}
        for gone in set(self.state) - live:
            del self.state[gone]
        for pane in panes:
            try:
                self._tick_pane(pane)
            except HerdrError as error:  # e.g. the pane closed between list_panes and the write: the others still get theirs
                print(f"agar-badge {pane['pane_id']}: {error}", file=sys.stderr)

    def _tick_pane(self, pane: dict) -> None:
        pid = pane["pane_id"]
        cred = self.credential_for(pane)
        known = self.state.get(pid)
        if cred is None:
            if known is not None:  # it was an AGAR agent and no longer is
                self.client.clear_metadata(pid, SOURCE, list(TOKEN_NAMES))
                del self.state[pid]
            return
        if known is None or known.credential != cred:
            known = self.state[pid] = PaneState(cred)
        if self.clock() - known.fetched_at >= self.refresh_s or not known.shown:
            self.refresh(pid, known)

    def refresh(self, pid: str, st: PaneState) -> None:
        try:
            st.identity = fetch_identity(st.credential.url, st.credential.token)
            st.last_who = _who(st.identity)
        except AgarError:
            st.identity = None  # never keep showing rooms we could not confirm
        st.fetched_at = self.clock()
        title, tokens = format_badge(st.identity, name=st.last_who)
        # Written on every refresh, unchanged or not: the tokens carry a TTL of three refresh periods and expire unless renewed.
        stale = {k: None for k in TOKEN_NAMES if k not in tokens}
        self.client.report_metadata(pid, SOURCE, title=title, tokens={**stale, **tokens}, ttl_ms=min(86_400_000, max(60_000, int(self.refresh_s * 3000))))
        st.shown = title


def run(args: argparse.Namespace, env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    watcher = Watcher(HerdrPaneClient(env.get("HERDR_SOCKET_PATH")), Path(args.home or Path.home()),
                      refresh_s=args.refresh, default_url=args.url or env.get("AGAR_URL"))
    while True:
        try:
            watcher.tick()
            for pid, st in sorted(watcher.state.items()):
                print(f"agar-badge {pid} [{st.credential.source}]: {st.shown}", file=sys.stderr)
        except (HerdrError, ValueError) as error:
            print(f"agar-badge: {error}", file=sys.stderr)
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(TICK_S)


def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("agar-badge", help="badge every AGAR-enrolled agent pane with its AGAR session name and rooms",
                       description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default=None, help="AGAR base URL for AGAR_SESSION_TOKEN panes without AGAR_URL (default: $AGAR_URL)")
    p.add_argument("--home", default=None, help="home directory holding the harness configs (default: $HOME)")
    p.add_argument("--once", action="store_true", help="scan and report once, then exit (default: keep watching)")
    p.add_argument("--refresh", type=float, default=DEFAULT_REFRESH_S, help="seconds between room refreshes per pane")
    p.set_defaults(func=run)
