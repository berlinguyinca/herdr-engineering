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

import errno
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
# Policy rollout: the SSH timeout for enforcement and the envs to enforce per host (from fleet config or default).
POLICY_SSH_STARTUP_SECONDS = 30
POLICY_ROLLOUT_DEFAULT_ENVS = ["claude"]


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


def build_inventory(machines: list[dict], hosts: list[str] | None = None, *,
                    enforce_ai_sync: list[str] | None = None) -> dict:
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
    opted_in = set(enforce_ai_sync or ())
    if unselected := sorted(opted_in - entries.keys()):
        raise UpdateError(f"ai-sync enforcement hosts not selected: {', '.join(unselected)}")
    for name in opted_in:
        entries[name]["ai_sync_enforce"] = True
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
    # Policy rollout summary
    policy = report.get("policy") or {}
    if policy:
        enforced = [h for h, p in policy.items() if p.get("ok") and not p.get("skipped")]
        skipped = [h for h, p in policy.items() if p.get("skipped")]
        failed = [h for h, p in policy.items() if not p.get("ok")]
        if enforced:
            lines.append(f"  ai-sync policy enforced on: {', '.join(enforced)}")
        if skipped:
            reasons = sorted(set(policy[h]["skipped"] for h in skipped))
            lines.append(f"  ai-sync policy skipped ({'; '.join(reasons)}): {', '.join(skipped)}")
        if failed:
            lines.append(f"  ai-sync policy FAILED on: {', '.join(failed)}")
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


def _policy_environments(path: Path) -> list[str]:
    from .control_plane.ai_sync_config import parse_ai_sync
    from .fleet_config import CONTROL_PLANE_SECTION, load_fleet_config

    path = path.expanduser()
    try:
        if path.exists() or path.is_symlink():
            config = load_fleet_config(path)
            if CONTROL_PLANE_SECTION in config.section_names():
                section = config.section(CONTROL_PLANE_SECTION)
                if "ai_sync" in section:
                    return parse_ai_sync(section["ai_sync"])["envs"]
    except (OSError, ValueError) as exc:
        raise UpdateError(f"cannot load ai-sync environments: {exc}") from exc
    return list(POLICY_ROLLOUT_DEFAULT_ENVS)


def _policy_rollout(names: list[str], results: dict[str, dict], inventory: dict,
                    envs: list[str] | None = None) -> dict[str, dict]:
    """Enforce ai-sync policy on each non-publisher host after the ansible play. Returns ``{host: {ok, envs: {...}}}``.

    Skips: hosts that failed/unreachable in the play, and the publisher (marked by its own ai-sync-publisher file).
    Local host runs enforcement directly; remote hosts run it via SSH (the same pattern as the ai-sync status collector).
    Only counts and error strings leave the host — no file contents."""
    from .ai_sync_enforce import PUBLISHER_MARKER_REL

    target_envs = envs if envs is not None else list(POLICY_ROLLOUT_DEFAULT_ENVS)
    out: dict[str, dict] = {}
    for name in names:
        # Only force-pull after the live play reports a successful update.
        play_result = results.get(name)
        if play_result is None or play_result.get("outcome") != "updated":
            continue
        # Check if host has opted in to enforcement (ai_sync_enforce: true in inventory)
        host_vars = inventory.get("all", {}).get("children", {}).get("herdr_fleet", {}).get("hosts", {}).get(name, {})
        if not host_vars.get("ai_sync_enforce", False):
            out[name] = {"ok": True, "skipped": "ai_sync_enforce not enabled"}
            continue
        # Check publisher marker locally (defensive: the play may not have collected ai_sync state)
        # The marker is provisioned by fleet-sync (not fleet-update) and persists across runs.
        # Only the publisher host (beast, Linux) has it; other hosts never do.
        home = Path.home()
        if name == LOCAL and (home / PUBLISHER_MARKER_REL).exists():
            out[name] = {"ok": True, "skipped": "publisher"}
            continue
        # For remote hosts, check the play's collected state if available
        ai_sync_state = play_result.get("ai_sync") or {}
        if ai_sync_state.get("publisher"):
            out[name] = {"ok": True, "skipped": "publisher"}
            continue
        # Only enforce if ai-sync is installed on this host. A collector that did not run
        # (collected=False) or was not collected at all is not proof of absence — try enforcement
        # anyway (it handles missing ai-sync gracefully).
        if ai_sync_state.get("collected") and not ai_sync_state.get("installed"):
            out[name] = {"ok": True, "skipped": "ai-sync not installed"}
            continue
        # Determine how to run enforcement
        if name == LOCAL:
            entry = _enforce_local(target_envs)
        else:
            ssh_cmd = _ssh_cmd_for(name, host_vars)
            entry = _enforce_remote(ssh_cmd, target_envs)
        out[name] = entry
    return out


def _ssh_cmd_for(name: str, host_vars: dict) -> list[str]:
    """Build the SSH command prefix from inventory vars. Handles user and port as separate flags."""
    host = host_vars.get("ansible_host", name)
    user = host_vars.get("ansible_user", "")
    port = host_vars.get("ansible_port")
    target = f"{user}@{host}" if user else host
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    if port:
        cmd += ["-p", str(port)]
    cmd += ["--", target]
    return cmd


def _enforce_local(envs: list[str]) -> dict:
    """Run ai-sync enforcement locally, respecting the same per-user lock as the CLI entry point."""
    import fcntl

    from .ai_sync_enforce import LOCK_REL, PUBLISHER_MARKER_REL, enforce
    from .ai_sync_feed import resolve_binary
    home = Path.home()
    # Double-check publisher marker locally (defensive)
    if (home / PUBLISHER_MARKER_REL).exists():
        return {"ok": True, "skipped": "publisher"}
    # Augment PATH to match what the Ansible collector sees (system dirs + user dirs)
    augmented_path = os.environ.get("PATH", "")
    system_dirs = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
    user_dirs = [str(home / ".local/bin"), str(home / ".npm-global/bin"), str(home / ".volta/bin"), str(home / "bin")]
    augmented_path = ":".join(system_dirs + user_dirs + [augmented_path] if augmented_path else system_dirs + user_dirs)
    old_path = os.environ.get("PATH")
    try:
        os.environ["PATH"] = augmented_path
        binary = resolve_binary()
    finally:
        if old_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = old_path
    if binary is None:
        return {"ok": True, "skipped": "ai-sync not installed"}
    lock_path = home / LOCK_REL
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = lock_path.open("w")
    except OSError:
        # Cannot create or open the lock file (e.g. read-only fs): report as error rather than
        # silently skipping enforcement.
        return {"ok": False, "error": f"cannot create lock file: {lock_path}"}
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno == errno.EAGAIN:
                return {"ok": True, "skipped": "another enforcement run is in progress"}
            return {"ok": False, "error": f"flock failed: {exc}"}
        try:
            return enforce(envs, binary=binary, home=home)
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}


def _enforce_remote(ssh_cmd: list[str], envs: list[str]) -> dict:
    """Run ai-sync enforcement on a remote host via SSH. Only the summary JSON leaves the host.

    Passes the script via stdin to the fleet venv python on the remote host (resolves $HOME remotely).
    The script respects the enforcement lock, same as the CLI entry point."""
    import shlex

    from .ai_sync_enforce import PULL_TIMEOUT, VERIFY_TIMEOUT
    # The remote script: imports enforce, takes the lock, runs it, prints JSON.
    # pathlib.Path.home() resolves to the remote user's home (script runs remotely).
    script = (
        "import json, sys, pathlib, fcntl, errno, os\n"
        "home = pathlib.Path.home()\n"
        "# Ensure the same PATH the ansible collector uses (homebrew + system dirs)\n"
        "os.environ['PATH'] = os.pathsep.join(filter(None, [os.environ.get('PATH'),\n"
        "    '/opt/homebrew/bin', '/usr/local/bin',\n"
        "    str(home / '.local/bin'), str(home / '.npm-global/bin'),\n"
        "    str(home / '.volta/bin'), str(home / 'bin')]))\n"
        "from herdr_engineering.ai_sync_enforce import enforce, PUBLISHER_MARKER_REL, LOCK_REL\n"
        "from herdr_engineering.ai_sync_feed import resolve_binary\n"
        "if (home / PUBLISHER_MARKER_REL).exists():\n"
        "    print(json.dumps({'ok': True, 'skipped': 'publisher'})); sys.exit(0)\n"
        "binary = resolve_binary()\n"
        "if binary is None:\n"
        "    print(json.dumps({'ok': True, 'skipped': 'ai-sync not installed'})); sys.exit(0)\n"
        "lock_path = home / LOCK_REL\n"
        "try:\n"
        "    lock_path.parent.mkdir(parents=True, exist_ok=True)\n"
        "    lock = lock_path.open('w')\n"
        "    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "except OSError as e:\n"
        "    if e.errno == errno.EAGAIN:\n"
        "        print(json.dumps({'ok': True, 'skipped': 'another enforcement run is in progress'})); sys.exit(0)\n"
        "    print(json.dumps({'ok': False, 'error': f'cannot create lock file: {lock_path}'})); sys.exit(1)\n"
        f"print(json.dumps(enforce({json.dumps(envs)}, binary=binary, home=home)))\n"
    )
    # Use the fleet venv python on the remote host (resolved remotely via $HOME).
    # The script is shlex.quoted so the remote shell cannot mangle the Python source.
    remote_cmd = f'"$HOME"/.venvs/herdr-engineering/bin/python -c {shlex.quote(script)}'
    cmd = ssh_cmd + [remote_cmd]
    timeout = POLICY_SSH_STARTUP_SECONDS + len(envs) * (PULL_TIMEOUT + VERIFY_TIMEOUT)
    try:
        proc = subprocess.run(cmd, capture_output=True, encoding="utf-8", timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except UnicodeDecodeError:
        return {"ok": False, "error": "remote enforcement result is not valid UTF-8"}
    except (subprocess.TimeoutExpired, OSError) as e:
        return {"ok": False, "error": str(e)[:200]}
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        result = None
    if (
        not isinstance(result, dict)
        or type(result.get("ok")) is not bool
        or any(not isinstance(result.get(key, ""), str) for key in ("error", "skipped"))
        or not isinstance(result.get("envs", {}), dict)
        or any(not isinstance(entry, dict) for entry in result.get("envs", {}).values())
    ):
        return {"ok": False, "error": f"invalid remote enforcement result (exit {proc.returncode})"}
    if proc.returncode and result["ok"]:
        return {"ok": False, "error": f"remote enforcement exited {proc.returncode}"}
    skip = result.get("skipped")
    if skip and skip not in {"publisher", "ai-sync not installed", "another enforcement run is in progress"}:
        return {"ok": False, "error": "unrecognized remote enforcement skip reason"}
    if result["ok"] and not skip:
        outcomes = result.get("envs", {})
        for environment in envs:
            outcome = outcomes.get(environment, {})
            if outcome.get("pull_ok") is not True or outcome.get("verify_ok") is not True:
                return {"ok": False, "error": f"remote enforcement did not confirm {environment}"}
    return result


def _policy_summary(envs_results: dict) -> str:
    """One short phrase for a host's policy rollout result (shown in the host row detail)."""
    if not envs_results:
        return ""
    if envs_results.get("skipped"):
        return f"policy: {envs_results['skipped']}"
    if envs_results.get("ok"):
        return "policy: enforced"
    # Partial failure
    env_details = envs_results.get("envs", {})
    failed = [e for e, r in env_details.items() if not (r.get("pull_ok") and r.get("verify_ok"))]
    if failed:
        return f"policy: failed ({', '.join(failed)})"
    return f"policy: error ({envs_results.get('error', 'unknown')[:60]})"


def run_update(*, hosts: list[str] | None = None, check: bool = False, os_packages: bool = False,
               herdr: str | None = None, progress=None, enforce_ai_sync: list[str] | None = None) -> dict:
    """Update the fabric. Returns ``{"ok", "check", "revision", "error", "hosts": [rows], "steps"}``."""
    from .fleet import FleetError, fleet_update
    from .fleet_config_cli import DEFAULT_CONFIG_PATH
    say = progress or (lambda _msg: None)
    report: dict = {"ok": False, "check": check, "revision": None, "error": None, "hosts": []}
    try:
        root = _controller_root()
        machines = fabric_machines(herdr)
        inventory = build_inventory(machines, hosts, enforce_ai_sync=enforce_ai_sync)
        policy_envs = _policy_environments(DEFAULT_CONFIG_PATH) if enforce_ai_sync and not check else None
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
    # Policy rollout: enforce ai-sync on non-publisher hosts (skipped in check mode)
    policy_results: dict[str, dict] = {}
    if enforce_ai_sync and not check and report["error"] is None:
        say("enforcing ai-sync policy on selected hosts")
        policy_results = _policy_rollout(names, results, inventory, policy_envs)
        report["policy"] = policy_results
    report["ok"] = (report["error"] is None and bool(report["hosts"])
                    and all(r["status"] in ("updated", "staged", "planned") for r in report["hosts"])
                    and all(p.get("ok") for p in policy_results.values()))
    return report


def main(args) -> int:
    def progress(msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)
    report = run_update(hosts=args.host or None, check=args.check, os_packages=args.os, progress=progress,
                        enforce_ai_sync=args.enforce_ai_sync)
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
    p.add_argument("--enforce-ai-sync", action="append", metavar="HOST",
                   help="force and verify ai-sync policy on a selected host (repeatable; publishers are skipped)")
    p.add_argument("--json", action="store_true", help="one JSON object on stdout")
    p.add_argument("--wait", action="store_true", help="wait for a key before exiting (for the herdr popup)")
    p.set_defaults(func=main)
