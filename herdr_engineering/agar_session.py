"""`herdr-eng agar-session`: every interactive agent pane acts under its OWN AGAR session.

Why: pi, Claude Code and Codex read ONE static `Authorization` header from their MCP config, so every pane of an agent
is the same AGAR principal (`whoami` -> `agent_session_id: null`). AGAR `POST /mcp/attach` (`server/session_routes.py`,
agar#334) mints a lease-bound session token under the agent's permanent token; `whoami` then returns that session id
and `session:<label>`. This module attaches one session per pane, hands the token to the harness through its
environment, keeps the lease alive and revokes the session when the harness exits.

How each harness gets the per-pane token (all three read the config once at start, so the env is set BEFORE it starts):

* claude: `headers.Authorization = "Bearer ${AGAR_SESSION_TOKEN:-<parent>}"`. Claude Code expands `${VAR}` and
  `${VAR:-default}` in `headers` (docs: code.claude.com/docs/en/mcp, "Environment variable expansion"). Unset var =
  today's parent token, so a pane started without the wrapper behaves exactly as before.
* pi: `headers.Authorization = "!echo \\"Bearer ${AGAR_SESSION_TOKEN:-<parent>}\\""`. Pi's `${VAR}` has no default and an
  unset var drops the header, but a whole-value `!command` runs in a shell (pi docs/mcp.md, "Configuration rules"), so
  the shell supplies the default.
* codex: no config edit. The wrapper adds `-c mcp_servers.agar.env_http_headers={Authorization="AGAR_AUTHORIZATION"}`.
  Codex applies `http_headers` first, then `env_http_headers` over them when the variable is set and non-empty
  (openai/codex `rmcp-client/src/utils.rs::build_default_headers`), so the config's parent token stays the fallback.

Opt-in at three levels: nothing happens unless the `agar-session run` wrapper (usually via the `shims`) starts the
harness; `AGAR_SESSIONS=0` turns the wrapper into a plain exec; any failure to attach (old server, network, bad
credential) falls back to the parent token with one line on stderr. The wrapper only attaches inside a herdr pane
(`HERDR_PANE_ID`), never when `AGAR_SESSION_TOKEN` is already set (a harness started by a harness shares its pane's
session), and never prints a credential.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .agar_badge import Credential, config_credential

HARNESSES = ("claude", "pi", "codex")
DEFAULT_LEASE_S = 12 * 3600  # AGAR caps a lease at 86400; sessions of a killed wrapper expire on their own
RENEW_EVERY_S = 15 * 60
_LABEL_OK = re.compile(r"[^a-zA-Z0-9._/-]+")  # the character set `AttachRequest.label` accepts
_TOKEN_OK = re.compile(r"[A-Za-z0-9._~+/=-]+")  # a token we are willing to put inside a shell command
_MAX_REPLY = 1024 * 1024
_DEFAULT_ENV = "AGAR_SESSION_TOKEN"


class SessionError(Exception):
    """AGAR refused or did not answer. The message never contains a credential."""


@dataclass(frozen=True)
class Session:
    url: str
    token: str
    session_id: int
    label: str
    expires_at: str


def pane_label(pane_id: str, harness: str) -> str:
    """`herdr-<pane>` (what the badge shows); the harness is the agent's context already, so it is not repeated."""
    cleaned = _LABEL_OK.sub("-", pane_id).strip("-")
    return f"herdr-{cleaned}"[:128]


def _post(url: str, path: str, token: str, body: Mapping[str, object] | None, timeout: float = 15.0) -> dict:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise SessionError("AGAR url must be http(s)")
    request = urllib.request.Request(  # noqa: S310 - scheme checked above
        url.rstrip("/") + path, method="POST", data=json.dumps(body or {}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": "herdr-eng-agar-session"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:  # noqa: S310
            raw = reply.read(_MAX_REPLY + 1)
    except urllib.error.HTTPError as error:
        raise SessionError(f"AGAR answered HTTP {error.code} for {path}") from None
    except (urllib.error.URLError, OSError, TimeoutError):
        raise SessionError("AGAR is not reachable") from None
    try:
        data = json.loads(raw)
    except ValueError:
        raise SessionError(f"AGAR answered {path} with something that is not JSON") from None
    if not isinstance(data, dict):
        raise SessionError(f"AGAR answered {path} with an unexpected shape")
    return data


def attach(url: str, parent_token: str, label: str, lease_s: int = DEFAULT_LEASE_S) -> Session:
    data = _post(url, "/mcp/attach", parent_token, {"label": label, "lease_seconds": lease_s})
    token, sid, expires = data.get("token"), data.get("session_id"), data.get("expires_at")
    if not isinstance(token, str) or not token or not isinstance(sid, int) or isinstance(sid, bool):
        raise SessionError("attach reply has no session token")
    return Session(url.rstrip("/"), token, sid, label, expires if isinstance(expires, str) else "")


def renew(session: Session, lease_s: int = DEFAULT_LEASE_S) -> None:
    _post(session.url, "/mcp/renew", session.token, {"lease_seconds": lease_s})


def revoke(session: Session) -> None:
    _post(session.url, "/mcp/revoke", session.token, None)


# ---- the wrapper -----------------------------------------------------------------------------------------------

def harness_of(command: Sequence[str], override: str | None = None) -> str | None:
    name = override or (Path(command[0]).name if command else "")
    return name if name in HARNESSES else None


def session_env(session: Session) -> dict[str, str]:
    """The variables the three harness configs read. `AGAR_SESSION_TOKEN`/`AGAR_URL` are also what the badge reads."""
    return {
        "AGAR_SESSION_TOKEN": session.token,
        "AGAR_AUTHORIZATION": f"Bearer {session.token}",
        "AGAR_URL": session.url,
        "AGAR_SESSION_ID": str(session.session_id),
        "AGAR_SESSION_LABEL": session.label,
    }


CODEX_OVERRIDE = 'mcp_servers.agar.env_http_headers={Authorization="AGAR_AUTHORIZATION"}'


def harness_argv(harness: str, command: Sequence[str]) -> list[str]:
    """Codex has no env substitution in `http_headers`; a `-c` override (before any subcommand) adds the env header."""
    if harness == "codex":
        return [command[0], "-c", CODEX_OVERRIDE, *command[1:]]
    return list(command)


def should_attach(env: Mapping[str, str]) -> str | None:
    """None to attach, else why not (one word, for `--explain`)."""
    if env.get("AGAR_SESSIONS", "1").strip().lower() in ("0", "off", "false", "no"):
        return "disabled"
    if env.get("AGAR_SESSION_TOKEN"):
        return "inherited"
    if not env.get("HERDR_PANE_ID"):
        return "no-pane"
    return None


def parent_credential(harness: str, home: Path, env: Mapping[str, str]) -> Credential | None:
    token, url = env.get("AGAR_PARENT_TOKEN"), env.get("AGAR_URL")
    if token and url:
        return Credential(url.rstrip("/").removesuffix("/mcp"), token, "env")
    return config_credential(harness, home)


class Renewer(threading.Thread):
    """Renews the lease until stopped. A failed renewal is retried on the next beat; it never ends the harness."""

    def __init__(self, session: Session, lease_s: int, every_s: float) -> None:
        super().__init__(daemon=True)
        self.session, self.lease_s, self.every_s = session, lease_s, every_s
        self.stop_event = threading.Event()

    def run(self) -> None:
        while not self.stop_event.wait(self.every_s):
            try:
                renew(self.session, self.lease_s)
            except SessionError as error:
                print(f"agar-session: lease renewal failed: {error}", file=sys.stderr)


def _exit_code(returncode: int) -> int:
    return 128 - returncode if returncode < 0 else returncode


def run_wrapped(command: Sequence[str], *, harness: str | None, home: Path, env: Mapping[str, str], lease_s: int,
                renew_every_s: float) -> int:
    """Attach, run the harness with the session in its environment, then revoke. Always runs the harness."""
    kind = harness_of(command, harness)
    why_not = should_attach(env)
    session: Session | None = None
    if kind is None:
        why_not = "not-a-harness"
    if why_not is None and kind is not None:
        cred = parent_credential(kind, home, env)
        if cred is None:
            print(f"agar-session: no AGAR credential in the {kind} config; starting {kind} unchanged", file=sys.stderr)
        else:
            try:
                session = attach(cred.url, cred.token, pane_label(env["HERDR_PANE_ID"], kind), lease_s)
            except SessionError as error:
                print(f"agar-session: {error}; starting {kind} on its configured token", file=sys.stderr)
    child_env = dict(env)
    argv = list(command)
    renewer: Renewer | None = None
    if session is not None and kind is not None:
        child_env.update(session_env(session))
        argv = harness_argv(kind, command)
        renewer = Renewer(session, lease_s, renew_every_s)
        renewer.start()
        os.environ.update(session_env(session))  # the wrapper is in the pane's foreground group too: same answer for a scan
    try:
        proc = subprocess.Popen(argv, env=child_env)  # noqa: S603 - the user's own harness command
    except OSError as error:
        print(f"agar-session: cannot start {argv[0]}: {error.strerror}", file=sys.stderr)
        code = 127
    else:
        def forward(signum: int, _frame: object) -> None:
            if signum != signal.SIGINT:  # a terminal ^C reaches the harness itself (same foreground group)
                try:
                    proc.send_signal(signum)
                except OSError:
                    pass
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
            signal.signal(sig, forward)
        code = _exit_code(proc.wait())
    finally:
        if renewer is not None:
            renewer.stop_event.set()
        if session is not None:
            try:
                revoke(session)
            except SessionError as error:
                print(f"agar-session: could not revoke the session (it expires on its own): {error}", file=sys.stderr)
    return code


# ---- shims: make `claude`, `pi`, `codex` typed in a pane go through the wrapper ------------------------------------

SHIM = """#!/bin/sh
# herdr-eng agar-session shim: {name} under its own AGAR session. Remove this directory from PATH to turn it off.
self_dir=$(cd "$(dirname "$0")" && pwd)
real=
old_ifs=$IFS; IFS=:
for d in $PATH; do
  [ "$d" = "$self_dir" ] && continue
  if [ -x "$d/{name}" ] && [ -f "$d/{name}" ]; then real="$d/{name}"; break; fi
done
IFS=$old_ifs
[ -n "$real" ] || {{ echo "{name}: not found on PATH" >&2; exit 127; }}
case "$AGAR_SESSIONS" in 0|[Oo][Ff][Ff]|[Ff][Aa][Ll][Ss][Ee]|[Nn][Oo]) exec "$real" "$@";; esac
if [ -z "$HERDR_PANE_ID" ] || [ -n "$AGAR_SESSION_TOKEN" ]; then exec "$real" "$@"; fi
exec {eng} agar-session run --harness {name} -- "$real" "$@"
"""


def write_shims(directory: Path, eng: str) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for name in HARNESSES:
        path = directory / name
        path.write_text(SHIM.format(name=name, eng=shlex.quote(eng)), encoding="utf-8")
        path.chmod(0o755)
        written.append(path)
    return written


# ---- enable: point the pi and claude AGAR entries at the per-pane token, keeping the parent as the fallback --------

def _rewrite(headers: dict, harness: str) -> str:
    """'changed' | 'unchanged' | 'no-token'; edits `headers` in place."""
    value = headers.get("Authorization")
    if not isinstance(value, str):
        return "no-token"
    if "AGAR_SESSION_TOKEN" in value:
        return "unchanged"
    if not value.lower().startswith("bearer "):
        return "no-token"
    parent = value[7:].strip()
    if not _TOKEN_OK.fullmatch(parent):
        return "no-token"
    headers["Authorization"] = (f'!echo "Bearer ${{{_DEFAULT_ENV}:-{parent}}}"' if harness == "pi"
                                else f"Bearer ${{{_DEFAULT_ENV}:-{parent}}}")
    return "changed"


def enable(home: Path, harnesses: Sequence[str], *, write: bool) -> dict[str, str]:
    """Per harness: 'changed', 'unchanged', 'no-token', 'no-config' or 'codex: wrapper adds -c, no edit'."""
    out: dict[str, str] = {}
    for harness in harnesses:
        if harness == "codex":
            out[harness] = "wrapper-only (no config edit)"
            continue
        path = home / ".pi" / "agent" / "mcp.json" if harness == "pi" else home / ".claude.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            servers = data.get("mcpServers", data) if harness == "pi" else data["mcpServers"]
            headers = servers["agar"]["headers"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            out[harness] = "no-config"
            continue
        state = _rewrite(headers, harness)
        out[harness] = state
        if state == "changed" and write:
            backup = path.with_name(path.name + ".bak-agar-sessions")
            if not backup.exists():
                shutil.copy2(path, backup)
                backup.chmod(0o600)
            tmp = path.with_name(path.name + ".agar-sessions.tmp")
            tmp.unlink(missing_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # it holds the parent token: never world-readable
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(data, indent=2) + "\n")
            tmp.chmod(path.stat().st_mode & 0o777)
            tmp.replace(path)
    return out


# ---- CLI --------------------------------------------------------------------------------------------------------

def _cmd_run(args: argparse.Namespace) -> int:
    command = list(args.command)
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        print("agar-session run: no command", file=sys.stderr)
        return 2
    return run_wrapped(command, harness=args.harness, home=Path(args.home or Path.home()), env=os.environ,
                       lease_s=args.lease, renew_every_s=args.renew_every)


def _cmd_shims(args: argparse.Namespace) -> int:
    eng = args.eng or shutil.which("herdr-eng") or "herdr-eng"
    for path in write_shims(Path(args.dir).expanduser(), eng):
        print(path)
    print(f"put {Path(args.dir).expanduser()} first on PATH (zsh: export PATH=\"{args.dir}:$PATH\"); "
          "AGAR_SESSIONS=0 turns it off for one command", file=sys.stderr)
    return 0


def _cmd_enable(args: argparse.Namespace) -> int:
    result = enable(Path(args.home or Path.home()), args.harness or HARNESSES, write=args.write)
    for harness, state in result.items():
        print(f"{harness}: {state}")
    if not args.write and "changed" in result.values():
        print("dry run: nothing written; add --write (a .bak-agar-sessions copy is kept)", file=sys.stderr)
    return 0


def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("agar-session", help="run an agent harness under its own AGAR session (one per pane)",
                       description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cmds = p.add_subparsers(dest="agar_session_command", required=True)
    r = cmds.add_parser("run", help="attach a session, run the harness with it, revoke on exit: run -- claude [args]")
    r.add_argument("--harness", choices=HARNESSES, default=None, help="harness kind (default: basename of the command)")
    r.add_argument("--home", default=None)
    r.add_argument("--lease", type=int, default=DEFAULT_LEASE_S, help="session lease in seconds (AGAR maximum 86400)")
    r.add_argument("--renew-every", type=float, default=RENEW_EVERY_S)
    r.add_argument("command", nargs=argparse.REMAINDER)
    r.set_defaults(func=_cmd_run)
    s = cmds.add_parser("shims", help="write claude/pi/codex shims that go through `run` inside herdr panes")
    s.add_argument("dir", help="directory for the shims, e.g. ~/.local/share/herdr-engineering/agar-shims")
    s.add_argument("--eng", default=None, help="path of herdr-eng the shims call (default: from PATH)")
    s.set_defaults(func=_cmd_shims)
    e = cmds.add_parser("enable", help="make the pi and claude AGAR entries use the per-pane token (parent stays the fallback)")
    e.add_argument("--harness", action="append", choices=HARNESSES, default=None)
    e.add_argument("--home", default=None)
    e.add_argument("--write", action="store_true", help="write the change (default: show what would change)")
    e.set_defaults(func=_cmd_enable)
