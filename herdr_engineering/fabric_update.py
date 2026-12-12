"""``herdr-eng update``: update every herdr fabric system without interrupting a running session.

The fabric is this machine plus every enabled ``herdr machine list`` machine (its saved SSH target becomes
``ansible_host``); this machine runs with ``ansible_connection: local``, never over SSH to its own name. It runs the
busy-aware ``fleet-update.yml`` play in live mode (``fleet_update_live``): a busy host still gets every step that
cannot interrupt a session (herdr-eng staged as a new release, skills, gh shim, pi build-gate), while the
fabric-agent restart keeps its busy re-check and waits, and OS packages run only with ``--os`` and never on a busy
host. Nothing here or in that play restarts the herdr server, closes a pane or kills an agent (tests scan for it).
A herdr binary that differs from the pinned version is reported, never replaced or restarted.

The controller (this checkout) is pulled and reinstalled first, exactly as ``herdr-eng fleet update`` does.
pi-engineering's runtime is not touched: it ships through its own release branches and ``/pie update``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

LOCAL = "local"


def default_checkout() -> Path:
    """The fleet install's checkout. A function, not a module constant: the CLI imports this module at start-up, and a
    process without a resolvable home must still run every other command (and get an error here, not a traceback)."""
    return Path.home() / ".local" / "share" / "herdr-engineering" / "fleet-checkout"

RESULT_MARK = "HERDR_FLEET_UPDATE_RESULT "
_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# an ssh alias, user@host or user@host:port; never '-…', and at most one ':' (an IPv6 literal would be mis-split)
_TARGET = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._@-]{0,250}(?::[0-9]{1,5})?$")
STATUSES = ("updated", "staged", "planned", "deferred", "unreachable", "failed")
# fleet_update steps that end the run before anything is deployed (a failure is the run's error), and the ones it treats
# as non-fatal (reported as warnings; the hosts' results still decide the exit code).
FATAL_STEPS = ("controller_clean", "controller_branch", "controller_fetch", "controller_ancestry", "select_revision",
               "controller_pull", "controller_revision", "controller_reinstall", "controller_cleanup_disabled",
               "controller_update_timer")
NONFATAL_STEPS = ("controller_build_hygiene", "controller_handoff_refresh")


class UpdateError(RuntimeError):
    pass


def herdr_bin() -> str:
    return os.environ.get("HERDR_BIN_PATH") or shutil.which("herdr") or "herdr"


def fabric_machines(herdr: str | None = None, timeout: float = 20.0) -> list[dict]:
    """Enabled saved machines as ``[{"name", "target"}]`` from ``herdr machine list --json``. A label or target that
    could be read as an option or is not a plain host name is dropped (it goes into ansible's inventory and argv)."""
    try:
        done = subprocess.run([herdr or herdr_bin(), "machine", "list", "--json"], capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise UpdateError(f"cannot list herdr machines: {e}") from e
    if done.returncode != 0:
        raise UpdateError(f"herdr machine list failed: {(done.stderr or done.stdout).strip()[:300]}")
    try:
        data = json.loads(done.stdout or "[]")
    except ValueError as e:
        raise UpdateError(f"herdr machine list --json is not JSON: {e}") from e
    items = data if isinstance(data, list) else data.get("machines", []) if isinstance(data, dict) else []
    out, seen = [], {LOCAL}
    for m in items:
        if not isinstance(m, dict) or m.get("enabled") is False:
            continue
        name, target = str(m.get("label") or ""), str(m.get("target") or m.get("label") or "")
        if _LABEL.fullmatch(name) and _TARGET.fullmatch(target) and name not in seen:
            seen.add(name)
            out.append({"name": name, "target": target})
    return out


def ssh_vars(target: str) -> dict:
    """A saved herdr target (``alias``, ``user@host`` or ``user@host:port``) as ansible connection vars: ansible does not
    split ``ansible_host`` itself, so ``user@host:port`` there would be resolved as one host name."""
    user, _, rest = target.rpartition("@") if "@" in target else ("", "", target)
    host, _, port = rest.partition(":")
    out: dict = {"ansible_host": host}
    if user:
        out["ansible_user"] = user
    if port.isdigit():
        out["ansible_port"] = int(port)
    return out


def build_inventory(machines: list[dict], hosts: list[str] | None = None) -> dict:
    """The ansible inventory: ``local`` (connection local) plus each machine (``ansible_host`` = its SSH target),
    all in group ``herdr_fleet``. ``hosts`` narrows it; an unknown name raises."""
    entries: dict[str, dict] = {LOCAL: {"ansible_connection": "local", "ansible_python_interpreter": sys.executable}}
    self_pane = os.environ.get("HERDR_PANE_ID", "")
    if re.fullmatch(r"[A-Za-z0-9]{1,16}:[A-Za-z0-9]{1,16}", self_pane):   # the caller's own pane is not "busy"
        entries[LOCAL]["fleet_update_self_pane"] = self_pane
    for m in machines:
        entries[m["name"]] = ssh_vars(m["target"])
    if hosts:
        unknown = sorted(set(hosts) - set(entries))
        if unknown:
            raise UpdateError(f"not a fabric machine: {', '.join(unknown)} (known: {', '.join(entries)})")
        entries = {h: entries[h] for h in entries if h in hosts}
    return {"all": {"children": {"herdr_fleet": {"hosts": entries}}}}


def play_vars(*, os_packages: bool, become: bool) -> dict:
    """Extra vars for fleet-update.yml in live mode."""
    return {"fleet_update_live": True, "fleet_update_os_packages": os_packages, "herdr_platform_packages": os_packages,
            "herdr_engineering_become": become, "fleet_update_stop_on_failure": False}


def parse_results(stdout: str) -> dict[str, dict]:
    """Per-host results from the play's ``HERDR_FLEET_UPDATE_RESULT {json}`` lines (as printed by a debug task)."""
    found: dict[str, dict] = {}
    for line in stdout.splitlines():
        i = line.find(RESULT_MARK)
        if i < 0:
            continue
        item = None
        m = re.match(r'\s*"msg":\s*(".*")\s*,?\s*$', line)
        try:
            if m:   # the debug task's line: decode the msg string first, then the payload inside it
                msg = json.loads(m.group(1))
                item = json.loads(msg[msg.index(RESULT_MARK) + len(RESULT_MARK):])
            else:   # a plain line (another callback)
                item = json.loads(line[i + len(RESULT_MARK):].strip())
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("host"):
            found[str(item["host"])] = item
    return found


def unreachable_hosts(stdout: str) -> set[str]:
    return set(re.findall(r"^fatal: \[([^\]]+)\]: UNREACHABLE!", stdout, re.M)) | {
        m.group(1) for m in re.finditer(r"^(\S+)\s+:\s+ok=\d+.*\bunreachable=[1-9]", stdout, re.M)}


def ai_sync_summary(state: object) -> str:
    """One short phrase for a host's ai-sync state, from the play's collected counts ('' when not collected)."""
    if not isinstance(state, dict) or not state.get("collected"):
        return ""
    if not state.get("installed"):
        return "not installed"
    def n(key: str) -> int:
        v = state.get(key)
        return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0
    parts = ["publisher"] if state.get("publisher") else []
    parts += [f"{n(k)} {k}" for k in ("behind", "ahead", "drifted") if n(k)]
    if state.get("verify_ok") is False:
        parts.append(f"{n('verify_errors') or 'some'} load errors")
    if state.get("error"):
        parts.append("status error")
    if not any(p for p in parts if p != "publisher"):
        parts.append("in sync")
    return ", ".join(parts)


def host_row(name: str, result: dict | None, unreachable: bool) -> dict:
    """One report row. ``status``: updated / staged (new code in place, the agent restart waits) / planned (check mode) /
    deferred / unreachable / failed. ``busy`` from the play is ``yes`` (agents running) or ``unknown`` (the control
    plane could not be read, e.g. it needs an API key this run does not have): the detail says which."""
    if result is None:
        status = "unreachable" if unreachable else "failed"
        detail = "host not reachable over SSH" if unreachable else "no result from the play"
        return {"host": name, "status": status, "restart_pending": False, "herdr_restart_pending": False,
                "detail": detail, "ai_sync": ""}
    outcome, reason = str(result.get("outcome") or ""), str(result.get("reason") or "")
    pending = bool(result.get("restart_pending"))
    if outcome == "failed":
        status = "failed"
    elif result.get("check"):
        status = "planned"
    elif outcome == "updated":
        status = "staged" if pending else "updated"
    elif outcome in ("deferred", "skipped"):
        status = "deferred"
    else:
        status = "failed"
    drift = str(result.get("herdr_drift") or "")
    if status == "failed" and reason:
        reason = f"failed at: {reason}"
    source = str(result.get("busy_source") or "")
    why = {"yes": "agents running" + (" (herdr)" if source == "herdr" else ""),
           "unknown": "busy state unknown (neither the control plane nor herdr could be read)"}.get(
        str(result.get("busy") or ""), "busy")
    if status == "staged":
        detail = f"{why}: new code staged, agent restart waits until idle" if result.get("live_busy") else (
            reason or "new code staged, agent restart waits")
    elif status == "planned":
        detail = f"{why}: would stage new code, agent restart would wait" if result.get("live_busy") else "would update"
    else:
        detail = reason
    detail = (detail + ("; " if detail and drift else "") + drift.replace("DRIFT: ", "")).strip()
    sync = ai_sync_summary(result.get("ai_sync"))
    return {"host": name, "status": status, "restart_pending": pending, "herdr_restart_pending": bool(drift),
            "detail": (detail + (f" · ai-sync: {sync}" if sync else "")).strip(" ·"), "ai_sync": sync}


def render(report: dict) -> str:
    """The human table."""
    rows = report.get("hosts", [])
    width = max([len(r["host"]) for r in rows] + [4])
    head = f"herdr update{' (check: nothing changed)' if report.get('check') else ''}"
    if report.get("revision"):
        head += f" · herdr-engineering {report['revision'][:12]}"
    lines = [head, ""]
    for r in rows:
        marks = (" ⟳agent" if r["restart_pending"] else "") + (" ⟳herdr" if r["herdr_restart_pending"] else "")
        lines.append(f"  {r['host']:<{width}}  {r['status']:<11}{marks}  {r['detail']}".rstrip())
    if any(r["restart_pending"] for r in rows):
        lines.append("\n  ⟳agent: the fabric agent picks up the new release once the host is idle (next run).")
    if any(r["herdr_restart_pending"] for r in rows):
        lines.append("  ⟳herdr: herdr is not the pinned version; it is never restarted for you.")
    lines.append("  pi-engineering is updated separately: /pie update in pi.")
    if report.get("warnings"):
        lines.append(f"  warning (non-fatal, see herdr-eng doctor): {', '.join(report['warnings'])}")
    if report.get("error"):
        lines.append(f"\n  error: {report['error']}")
    return "\n".join(lines)


def _controller_root() -> Path:
    """The checkout that drives the fabric: ``HERDR_ENGINEERING_REPO``, else the fleet install's checkout, and only when
    there is none, a checkout around the working directory. A developer checkout must not drive the fleet just because
    the command was started inside it (/herdr in pi, a herdr popup): its playbooks may be a feature branch's."""
    from .fleet import FleetError, repo_root
    if os.environ.get("HERDR_ENGINEERING_REPO"):
        return repo_root()
    fallback = default_checkout()
    if (fallback / "ansible" / "playbooks" / "fleet-update.yml").exists():
        return fallback
    try:
        return repo_root()
    except FleetError as e:
        raise FleetError(f"{e}; or install the fleet checkout at {fallback}") from e


def run_update(*, hosts: list[str] | None = None, check: bool = False, os_packages: bool = False,
               herdr: str | None = None, progress=None) -> dict:
    """Update the fabric. Returns ``{"ok", "check", "revision", "error", "hosts": [rows], "steps"}``."""
    from .fleet import FleetError, fleet_update
    say = progress or (lambda _msg: None)
    report: dict = {"ok": False, "check": check, "revision": None, "error": None, "hosts": []}
    try:
        root = _controller_root()
        machines = fabric_machines(herdr)
        inventory = build_inventory(machines, hosts)
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "herdr-engineering"
    except (UpdateError, FleetError) as e:
        report["error"] = str(e)
        return report
    except (KeyError, RuntimeError) as e:    # Path.home() without a resolvable home
        report["error"] = f"cannot resolve the home directory ({e}); set HOME or HERDR_ENGINEERING_REPO"
        return report
    names = list(inventory["all"]["children"]["herdr_fleet"]["hosts"])
    say(f"{'checking' if check else 'updating'} {', '.join(names)} from {root}")
    state.mkdir(parents=True, exist_ok=True)
    fd, inv_path = tempfile.mkstemp(prefix="fabric-inventory-", suffix=".json", dir=state)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(inventory, f)
        env_before = os.environ.get("HERDR_ENGINEERING_REPO")
        os.environ["HERDR_ENGINEERING_REPO"] = str(root)
        try:
            raw = fleet_update(inventory=Path(inv_path), playbook="fleet-update.yml", check=check, status_pass=False,
                               extra_vars=play_vars(os_packages=os_packages, become=os_packages))
        finally:
            if env_before is None:
                os.environ.pop("HERDR_ENGINEERING_REPO", None)
            else:
                os.environ["HERDR_ENGINEERING_REPO"] = env_before
    finally:
        os.unlink(inv_path)
    out = raw.pop("ansible_stdout", "") or ""
    results, down = parse_results(out), unreachable_hosts(out)
    report["revision"] = raw.get("revision")
    report["steps"] = {k: {kk: vv for kk, vv in v.items() if kk in ("ok", "rc", "failed_tasks")}
                       for k, v in raw.get("steps", {}).items() if isinstance(v, dict)}
    report["hosts"] = [host_row(n, results.get(n), n in down) for n in names] if (results or down or out) else []
    failed_step = next((k for k, v in raw.get("steps", {}).items()
                        if isinstance(v, dict) and v.get("ok") is False and k in FATAL_STEPS), None)
    play = raw.get("steps", {}).get("fleet_sync") or {}
    play_error = None
    if play and not results and not down:   # the play never reported a host: say why instead of an empty table
        tail = (play.get("stderr") or play.get("stdout") or "").strip().splitlines()[-3:]
        play_error = f"ansible-playbook exited {play.get('rc')} without a host result" + (
            f": {' | '.join(t.strip() for t in tail)[:400]}" if tail else "")
    report["error"] = raw.get("error") or (f"controller step failed: {failed_step}" if failed_step else None) or play_error
    report["warnings"] = sorted(k for k, v in raw.get("steps", {}).items()
                                if isinstance(v, dict) and v.get("ok") is False and k in NONFATAL_STEPS)
    report["ok"] = (report["error"] is None and bool(report["hosts"])
                    and all(r["status"] in ("updated", "staged", "planned") for r in report["hosts"]))
    return report


def main(args) -> int:
    def progress(msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)
    report = run_update(hosts=args.host or None, check=args.check, os_packages=args.os, progress=progress)
    if args.json:
        print(json.dumps(report))
    else:
        print(render(report))
    if getattr(args, "wait", False):
        wait_for_key()
    return 0 if report["ok"] else 1


def wait_for_key() -> None:
    """Keep a herdr popup open on the result until a key is pressed (a popup closes when its command exits)."""
    if not sys.stdin.isatty():
        return
    import termios
    import tty
    print("\npress any key to close", flush=True)
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        os.read(fd, 16)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def register(sub) -> None:
    p = sub.add_parser("update", help="update every herdr fabric system without interrupting running sessions",
                       description="Update this machine and every enabled `herdr machine list` machine. Busy hosts get "
                                   "new code staged; nothing restarts herdr, closes a pane or kills an agent.")
    p.add_argument("--check", action="store_true",
                   help="show the plan per host; change nothing (only ai-sync's own git fetch runs)")
    p.add_argument("--os", action="store_true", help="also OS packages (apt security / brew), never on a busy host")
    p.add_argument("--host", action="append", default=None, help="only this fabric machine (repeatable; 'local' = here)")
    p.add_argument("--json", action="store_true", help="one JSON object on stdout")
    p.add_argument("--wait", action="store_true", help="wait for a key before exiting (for the herdr popup)")
    p.set_defaults(func=main)
