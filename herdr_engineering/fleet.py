"""Fleet onboarding & status — the ONE-command way to join a machine into the
HerdR dev-fabric and keep every host version-synced.

`fleet join <ssh-target>` collapses the old multi-step procedure
(``herdr machine add`` + inventory edit + fabric-agent install + build-gate
install + playbook run + verification) into a single command: it attaches the
machine via the real ``herdr`` binary (``herdr machine add``), adds it to the
private ansible inventory, converges herdr-eng + the fabric auto-registration
agent + the pi build-gate extension on it, then verifies registration and
version parity.

Everything is idempotent and non-disruptive to running agents.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

from .fleet_inventory import add_host, write_host_vars
from .herdr_adapter import NativeHerdrAdapter

#: LaunchAgent installed by `scripts/fleet-auto-update-macos.sh`; a test holds the two together so
#: `fleet update` cannot look for a label the installer never writes.
LAUNCHD_LABEL = "com.herdr-engineering.fleet-auto-update"

class FleetError(Exception):
    pass


def devfabric_leases(timeout: int = 60) -> list[dict]:
    """Active fabric leases, read through `herdr-eng devfabric list --json` (never the native `herdr`).

    Runs this interpreter's own package so the installed copy answers for itself.
    """
    proc = subprocess.run([sys.executable, "-m", "herdr_engineering.cli", "devfabric", "list", "--json"],
                          capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise FleetError(f"devfabric list failed (rc={proc.returncode}): {proc.stderr.strip()[-300:]}")
    data = json.loads(proc.stdout)
    if isinstance(data, dict):
        data = data.get("leases") or []
    return data if isinstance(data, list) else []


def repo_root() -> Path:
    """Locate the herdr-engineering checkout that holds the ansible fleet.

    HERDR_ENGINEERING_REPO wins; otherwise walk up from the cwd for the private inventory
    (`ansible/inventory/hosts.yml`) or, failing that, the tracked playbooks of a checkout without one.
    Raises FleetError naming what was searched; the cwd is never assumed to be a checkout.
    """
    env = os.environ.get("HERDR_ENGINEERING_REPO")
    if env:
        return Path(env)
    cwd = Path.cwd()
    for marker in (Path("ansible/inventory/hosts.yml"), Path("ansible/playbooks/fleet-status.yml")):
        for p in [cwd, *cwd.parents]:
            if (p / marker).exists():
                return p
    raise FleetError(f"no inventory at {cwd / 'ansible' / 'inventory' / 'hosts.yml'} (searched {cwd} and its "
                     "parents for ansible/inventory/hosts.yml and ansible/playbooks/fleet-status.yml); "
                     "run from a herdr-engineering checkout or set HERDR_ENGINEERING_REPO")


def failed_ansible_tasks(out: str) -> list[str]:
    """`host: task: message` for every `fatal:` line in ansible stdout, from the whole output."""
    task, found = "", []
    for line in out.splitlines():
        if line.startswith("TASK ["):
            task = line[6:line.rfind("]")]
        elif line.startswith("fatal: ["):
            host = line[8:line.index("]")]
            match = re.search(r'"msg": "((?:[^"\\]|\\.)*)"', line)
            found.append(f"{host}: {task}: {match.group(1) if match else line[:200]}")
    return found


def _run(cmd: list[str], timeout: int = 600, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    """Run a command, optionally adding to the environment.

    `env` extends os.environ rather than replacing it, so a caller can pin one variable (the interpreter
    a dependency installs into) without stripping PATH out from under the command.
    """
    child_env = None
    if env:
        child_env = {**os.environ, **env}
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=child_env)
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def _expected_hosts(inventory: Path, host: str | None) -> list[str]:
    """Read the private static inventory; never infer coverage from responders."""
    import yaml
    try:
        data = yaml.safe_load(inventory.read_text())
    except yaml.YAMLError as exc:
        raise FleetError(f"Invalid fleet inventory: {exc}") from exc
    group = data.get("all", {}).get("children", {}).get("herdr_fleet", {})
    def walk(node: dict) -> set[str]:
        result = set((node.get("hosts") or {}).keys())
        for child in (node.get("children") or {}).values():
            result.update(walk(child or {}))
        return result
    hosts = walk(group)
    if not hosts or (host is not None and host not in hosts):
        raise FleetError("Inventory must contain the exact requested host(s) in herdr_fleet")
    return [host] if host else sorted(hosts)


def _optional_hosts(inventory: Path, hosts: list[str]) -> list[str]:
    """Hosts marked `herdr_fleet_optional: true`, inline in the inventory or in host_vars.

    An optional host (a laptop that comes and goes) may be unreachable without failing
    the fleet update; every other host is still required.
    """
    import yaml

    def flagged(vars_: object) -> bool:
        return isinstance(vars_, dict) and vars_.get("herdr_fleet_optional") is True

    try:
        data = yaml.safe_load(inventory.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return []
    inline: dict[str, object] = {}

    def walk(node: dict) -> None:
        inline.update(node.get("hosts") or {})
        for child in (node.get("children") or {}).values():
            walk(child or {})

    walk(data.get("all", {}).get("children", {}).get("herdr_fleet", {}) or {})
    result = []
    for name in hosts:
        marked = flagged(inline.get(name))
        try:
            marked = marked or flagged(yaml.safe_load(
                (inventory.parent / "host_vars" / f"{name}.yml").read_text()))
        except (OSError, yaml.YAMLError):
            pass
        if marked:
            result.append(name)
    return result


def _absent_optional(inventory: Path, optional: list[str]) -> list[str]:
    """Optional hosts that do not answer an Ansible ping right now."""
    absent = []
    for name in optional:
        rc, _, _ = _run(["ansible", "-i", str(inventory), name, "-m", "ping", "-T", "20"], timeout=90)
        if rc != 0:
            absent.append(name)
    return absent


def _is_revision(value: str) -> bool:
    return re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value) is not None


def _parity(status: dict, expected: list[str], revision: str,
            pi_revision: str | None = None, *, pi_only: bool = False,
            expected_build_gate: str | None = None) -> dict:
    entries = status.get("hosts", [])
    actual = [entry.get("host") for entry in entries]
    missing = sorted(set(expected) - set(actual))
    unexpected = sorted(set(actual) - set(expected))
    duplicates = sorted({name for name in actual if actual.count(name) > 1})
    invalid, mismatched = [], []
    for entry in entries:
        if not pi_only and entry.get("revision") != revision:
            mismatched.append(entry["host"])
        components_ok = pi_only or (
            re.fullmatch(r"herdr-eng\s+\S+", entry.get("herdr_eng", "")) is not None
            and re.fullmatch(r"[0-9a-f]{32}", entry.get("build_gate", "")) is not None
            and entry.get("agent") == "active"
            and (expected_build_gate is None or entry.get("build_gate") == expected_build_gate))
        if pi_revision and (entry.get("pi_revision") != pi_revision
                            or not entry.get("pi_path", "").startswith("/")):
            components_ok = False
        if not components_ok:
            invalid.append(entry["host"])
    return {"ok": status.get("rc") == 0 and bool(expected)
            and not (missing or unexpected or duplicates or mismatched or invalid),
            "expected_revision": revision, "expected_hosts": expected,
            "missing_hosts": missing, "unexpected_hosts": unexpected,
            "duplicate_hosts": duplicates, "mismatched_hosts": mismatched,
            "invalid_hosts": invalid}


DEFAULT_GATEWAY = "http://dev.lan:29999"
GATEWAY_IGNORED_MSG = (
    "--gateway is IGNORED for the fabric agent: it no longer reads a gateway from the "
    "command line or fabric.env. Set fabric.url in fleet-config.yaml (or "
    "fabric.gateway_url in config.yaml) instead."
)


def warn_gateway_ignored(gateway: str | None) -> bool:
    """Loudly tell the operator an explicit --gateway has no effect on the fabric agent."""
    if gateway is None:
        return False
    print(f"warning: {GATEWAY_IGNORED_MSG}", file=sys.stderr)
    return True


def fleet_join(*, ssh_target: str, label: str | None = None, os_name: str = "linux",
               user: str | None = None, ansible_host: str | None = None,
               gateway: str = DEFAULT_GATEWAY, herdr_bin: str = "herdr",
               attach: bool = True, provision: bool = True,
               inventory: Path | None = None, host_vars_dir: Path | None = None,
               fleet_config: Path | None = None, roles: list[str] | None = None,
               control_plane_url: str | None = None,
               agent_rules_config: Path | None = None) -> dict:
    """One command: attach via herdr + add to inventory + converge + verify.

    Returns a JSON-serializable report.
    """
    report: dict = {"target": ssh_target, "label": label or ssh_target,
                    "steps": {}, "registered": False, "ok": False}
    try:
        root = repo_root()
    except FleetError as exc:
        report["errors"] = [str(exc)]
        return report
    inv = inventory or (root / "ansible" / "inventory" / "hosts.yml")
    hv_dir = host_vars_dir or (root / "ansible" / "inventory" / "host_vars")
    host = label or ssh_target

    # 1) attach the machine via herdr (herdr machine add)
    if attach:
        adapter = NativeHerdrAdapter(herdr_bin=herdr_bin)
        try:
            adapter.add_machine(label=host, ssh_target=ssh_target)
            report["steps"]["herdr_attach"] = {"ok": True}
        except Exception as exc:
            report["steps"]["herdr_attach"] = {"ok": False, "error": str(exc)}
            report["errors"] = [f"herdr attach failed: {exc}"]
            # attach is the gateway step; stop if it failed and we require it
            report["ok"] = False
            return report

    # 2) add to the private inventory
    try:
        added = add_host(inv, host, os_name)
        report["steps"]["inventory"] = {"added": added, "path": str(inv)}
        if ansible_host and user:
            wrote = write_host_vars(hv_dir, host, ansible_host, user)
            report["steps"]["host_vars"] = {"written": wrote, "path": str(hv_dir / f"{host}.yml")}
        else:
            report["steps"]["host_vars"] = {"written": False,
                                            "note": "pass --ansible-host/--user so ansible can reach the host"}
    except Exception as exc:
        report["steps"]["inventory"] = {"ok": False, "error": str(exc)}
        report["errors"] = [f"inventory update failed: {exc}"]

    # 2b) fleet-config credentials (opt-in via ``fleet_config``): install the
    # token on the target FIRST, only then persist its hash, so a failed ssh
    # leaves the central file unchanged. The token is never reported.
    if fleet_config is not None:
        from . import fleet_config_cli as fcc
        if not Path(fleet_config).exists():
            report["steps"]["config"] = {"ok": True, "skipped": f"{fleet_config} does not exist"}
        else:
            try:
                fcc.issue_host_credentials(Path(fleet_config), host, ssh_target,
                                                 roles=roles,
                                                 control_plane_url=control_plane_url)
                report["steps"]["config"] = {"ok": True, "host": host, "token": fcc.TOKEN_PLACEHOLDER}
            except Exception as exc:
                report["steps"]["config"] = {"ok": False, "error": str(exc)}
                report.setdefault("errors", []).append(f"fleet config credentials failed: {exc}")

    # 3) converge herdr-eng + fabric agent + build-gate on the host
    if provision:
        from .control_plane.agent_rules_config import AgentRulesConfigError
        playbook = root / "ansible" / "playbooks" / "fleet-sync.yml"
        cmd = ["ansible-playbook", "-i", str(inv), str(playbook), "-l", host,
               "-e", f"fabric_agent_gateway_url={gateway}"]
        try:
            for key, value in _playbook_vars(agent_rules_config or fleet_config).items():
                cmd += ["-e", f"{key}={value}"]
        except AgentRulesConfigError as exc:
            report["steps"]["provision"] = {"ok": False, "rc": None, "error": str(exc)}
            report.setdefault("errors", []).append(f"agent_rules pin: {exc}")
            cmd = []
    if provision and cmd:
        rc, out, err = _run(cmd)
        report["steps"]["provision"] = {"ok": rc == 0, "rc": rc,
                                        "stderr": err.strip()[-500:] or None}
        if rc != 0:
            report.setdefault("errors", []).append(
                f"provisioning failed (rc={rc}): {err.strip()[-300:]}")

    # 4) verify registration with the fabric gateway
    try:
        leases = devfabric_leases()
        registered = any(
            (str(lease.get("machine_id", "")) == host
             or str(lease.get("target", {})).find(host) >= 0)
            for lease in leases)
        report["registered"] = bool(registered)
        report["steps"]["verify"] = {"registered": bool(registered), "leases": len(leases)}
    except Exception as exc:
        report["steps"]["verify"] = {"ok": False, "error": str(exc)}

    report["ok"] = bool(report.get("registered")) and not report.get("errors")
    return report


def _refresh_controller_handoff(root: Path, report: dict) -> None:
    """Run scripts/install-handoff.sh for the controller; a failure is a warning in `report`, never fatal."""
    handoff_installer = root / "scripts" / "install-handoff.sh"
    if not handoff_installer.exists():
        return
    env = {"HERDR_HANDOFF_PYTHON": sys.executable}
    rc, _, err = _run(["bash", str(handoff_installer)], timeout=600, env=env)
    # Say which interpreter the step ran under: "refreshed" without that is how install and update came
    # to disagree about what "installed" means.
    report["steps"]["controller_handoff_refresh"] = {
        "ok": rc == 0, "rc": rc, "stderr": err.strip()[-1000:] or None, "env": dict(env)}
    if rc != 0:
        report.setdefault("warnings", []).append(
            "herdr-handoff refresh failed on the controller (interpreter "
            f"{sys.executable}); the pinned dependency may be stale - run "
            "scripts/install-handoff.sh and check `herdr-eng doctor`; fleet hosts are not covered "
            "by this step (issue #799)")


def _cleanup_job_wanted(cleanup: object) -> bool:
    """Build-hygiene's rule for keeping the cleanup job: anything but an explicit ``enabled: false``."""
    return not isinstance(cleanup, dict) or bool(cleanup.get("enabled", True))


def fleet_update(*, host: str | None = None, gateway: str = DEFAULT_GATEWAY,
                 inventory: Path | None = None, pull_controller: bool = True,
                 reinstall_local: bool = True, revision: str | None = None,
                 pi_revision: str | None = None, fleet_config: Path | None = None,
                 playbook: str = "fleet-sync.yml", extra_vars: dict | None = None,
                 check: bool = False, status_pass: bool = True) -> dict:
    """Self-update the whole fleet (controller + all reachable hosts) to the
    current version, then report parity. One command.

    ``playbook`` and ``extra_vars`` select the play (``herdr-eng update`` runs the busy-aware ``fleet-update.yml``
    with a generated inventory). ``check`` changes nothing anywhere: no controller pull, reinstall or local
    service refresh, ansible in ``--check`` mode, and no parity check (nothing was deployed to compare).

    Returns a JSON-serializable report; with ``playbook`` set, ``report["ansible_stdout"]`` holds the full output.
    """
    if check:
        pull_controller = reinstall_local = False
    report: dict = {"target": host or "all inventory hosts", "steps": {}, "ok": False}
    try:
        root = repo_root()
    except FleetError as exc:
        report["error"] = str(exc)
        return report
    inv = inventory or (root / "ansible" / "inventory" / "hosts.yml")
    from .control_plane.agent_rules_config import AgentRulesConfigError
    try:   # before anything is pulled or deployed: a broken pin must stop the run, not be skipped
        rules_vars = _playbook_vars(fleet_config)
    except AgentRulesConfigError as exc:
        report["error"] = f"agent_rules pin: {exc}"
        return report

    def step(name: str, cmd: list[str], timeout: int,
             env: dict[str, str] | None = None) -> tuple[bool, str]:
        rc, out, err = _run(cmd, timeout=timeout, env=env)
        entry: dict[str, object] = {"ok": rc == 0, "rc": rc,
                                    "stderr": err.strip()[-1000:] or None}
        if env:
            # Say which interpreter a dependency step ran under: "refreshed" without that is how install
            # and update came to disagree about what "installed" means.
            entry["env"] = dict(env)
        report["steps"][name] = entry
        return rc == 0, out.strip()

    try:
        expected_hosts = _expected_hosts(inv, host)
    except (OSError, ValueError, AttributeError, FleetError) as exc:
        report["error"] = str(exc)
        return report
    if (revision is not None and not _is_revision(revision)) or (
            pi_revision is not None and not _is_revision(pi_revision)):
        report["error"] = "Release revisions must be full immutable commit IDs"
        return report
    # A whole-fleet run tolerates an absent optional host (a laptop); a run that names
    # the host explicitly does not, and every non-optional host stays required.
    absent_optional: list[str] = []
    if host is None:
        absent_optional = _absent_optional(inv, _optional_hosts(inv, expected_hosts))
    report["absent_optional"] = absent_optional
    if absent_optional:
        expected_hosts = [name for name in expected_hosts if name not in absent_optional]
    limit = host or (",".join(expected_hosts) if absent_optional else None)

    # Even --no-pull must not label modified source with its clean commit ID.
    ok, dirty = step("controller_clean", ["git", "-C", str(root), "status",
                                           "--porcelain"], 30)
    if not ok or dirty:
        report["steps"]["controller_clean"]["ok"] = False
        report["error"] = "Controller checkout must be clean before updating"
        return report
    if pull_controller:
        ok, branch = step("controller_branch", ["git", "-C", str(root),
                                                "branch", "--show-current"], 30)
        if not ok or branch != "main":
            report["error"] = "Controller must be on main"
            return report
        ok, _ = step("controller_fetch", ["git", "-C", str(root),
                                           "fetch", "origin", "main"], 120)
        if not ok:
            return report
        ok, ahead = step("controller_ancestry", ["git", "-C", str(root),
                                                "rev-list", "--count", "origin/main..HEAD"], 30)
        if not ok or ahead != "0":
            report["error"] = "Controller has unpublished commits; refusing automatic update"
            return report
        if revision is None:
            ok, revision = step("select_revision", ["git", "-C", str(root),
                                                   "rev-parse", "origin/main^{commit}"], 30)
            if not ok or not _is_revision(revision):
                report["error"] = "Cannot resolve an immutable controller revision"
                return report
        ok, _ = step("controller_pull", ["git", "-C", str(root), "merge",
                                          "--ff-only", revision], 120)
        if not ok:
            return report
    ok, controller_revision = step("controller_revision", ["git", "-C", str(root),
                                                            "rev-parse", "HEAD"], 30)
    if not ok or not _is_revision(controller_revision):
        report["error"] = "Cannot attest controller revision"
        return report
    if revision is not None and controller_revision != revision:
        report["error"] = "Controller must match the selected release before deployment"
        return report
    revision = controller_revision
    report["revision"] = revision
    try:
        gate_checksum = hashlib.md5((root / "deploy/pi-build-gate/build-gate.ts").read_bytes()).hexdigest()
    except OSError as exc:
        report["error"] = f"Cannot attest selected build gate: {exc}"
        return report
    if reinstall_local:
        ok, _ = step("controller_reinstall", [sys.executable, "-m", "pip", "install",
                                               "--quiet", "--upgrade", str(root)], 300)
        if not ok:
            return report

    # herdr-handoff is a required operational dependency pinned in lock/upstreams.yaml: `herdr-eng`
    # hands sessions to its CLI and every `/herdr::*` command comes from its skill tree.  Refreshing it
    # with the controller means the controller's pin and its machine cannot drift apart the way
    # install.sh's own hardcoded default and the lock file did.
    #
    # It runs on the controller only.  Fleet hosts are installed by scripts/install.sh and the ansible
    # playbooks; nothing probes herdr-handoff on a remote host yet, and that gap is issue #799.  There is no
    # `herdr-eng fleet doctor` subcommand, so do not send an operator to one - saying what is and is not
    # covered here is the difference between a report they can trust and one that quietly covers one machine.
    #
    # The interpreter is pinned to this process's own, because the alternative is whatever `python3` the
    # transport's PATH happens to resolve - which installs the CLI somewhere the caller never intended and
    # leaves the entrypoint on PATH at the previous revision.  A failure here is reported, not fatal: a
    # host whose handoff install is broken still syncs, and `herdr-eng doctor` names the gap.
    if check:
        return _run_play(report, root, inv, playbook, revision, gateway, rules_vars, pi_revision, extra_vars,
                         limit, step, check=True)

    _refresh_controller_handoff(root, report)

    from .config import load_config
    cleanup = load_config().get("build_cleanup", {})
    # The same rule build-hygiene applies: only an explicit `enabled: false` removes the job (empty roots
    # still sweep the managed targets), so the disable below never fights the re-enable that follows.
    job_wanted = _cleanup_job_wanted(cleanup)
    if not job_wanted and sys.platform.startswith("linux"):
        loaded, value, _ = _run(["systemctl", "--user", "show",
                                 "herdr-eng-build-cleanup.service",
                                 "-p", "LoadState", "--value"], timeout=30)
        if loaded == 0 and value.strip() == "loaded":
            ok, _ = step("controller_cleanup_disabled", ["systemctl", "--user", "disable",
                         "--now", "herdr-eng-build-cleanup.service"], 120)
            if not ok:
                return report

    # Disk hygiene is on by default: the cleanup job (systemd on Linux, launchd on macOS) and the managed
    # cargo launcher, all written by build-hygiene (it resolves the herdr-eng executable and skips a stale
    # virtualenv's; the old systemd script did neither). Non-fatal - `herdr-eng doctor` reports a gap.
    step("controller_build_hygiene", [sys.executable, "-m", "herdr_engineering.cli", "build-hygiene", "install"], 120)

    # Refresh whichever unattended updater the controller actually has loaded - the installer
    # holds the unit/plist templates, so a schedule or working-directory change reaches a host
    # through this step and nothing else. The gate is the same on both platforms: refresh what is
    # already enabled, never install an unattended job the operator has not turned on.
    timer_linux = root / "scripts" / "fleet-auto-update.sh"
    timer_macos = root / "scripts" / "fleet-auto-update-macos.sh"
    if sys.platform.startswith("linux") and timer_linux.exists():
        enabled, _, _ = _run(["systemctl", "--user", "is-enabled", "--quiet",
                              "herdr-eng-fleet-update.timer"], timeout=30)
        if enabled == 0:
            ok, _ = step("controller_update_timer", ["bash", str(timer_linux)], 120)
            if not ok:
                return report
    elif sys.platform == "darwin" and timer_macos.exists():
        loaded, _, _ = _run(["launchctl", "print", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"], timeout=30)
        if loaded == 0:
            ok, _ = step("controller_update_timer", ["bash", str(timer_macos), "install"], 120)
            if not ok:
                return report

    ok = _run_play(report, root, inv, playbook, revision, gateway, rules_vars, pi_revision, extra_vars, limit, step)
    if not status_pass:   # the caller reads the play's own per-host results (herdr-eng update)
        report["ok"] = ok
        return report
    report["status"] = fleet_status(inventory=inv, host=limit)
    report["steps"]["revision_parity"] = _parity(
        report["status"], expected_hosts, revision, pi_revision, expected_build_gate=gate_checksum)
    rules_failed = sorted(h["host"] for h in report["status"].get("hosts", [])
                          if str(h.get("rules", "")).startswith("FAILED"))
    report["steps"]["agent_rules"] = {"ok": not rules_failed, "failed_hosts": rules_failed}
    report["ok"] = (ok and report["status"].get("rc") == 0
                    and report["steps"]["revision_parity"]["ok"] and not rules_failed)
    return report


def _run_play(report: dict, root: Path, inv: Path, playbook: str, revision: str, gateway: str, rules_vars: dict,
              pi_revision: str | None, extra_vars: dict | None, limit: str | None, step, *, check: bool = False):
    """Run the fleet play; records it as the ``fleet_sync`` step. Returns ok, or with ``check`` the finished report."""
    variables = {"fabric_agent_gateway_url": gateway, "herdr_engineering_revision": revision}
    variables.update(rules_vars)
    if pi_revision:
        variables["pi_engineering_revision"] = pi_revision
    variables.update(extra_vars or {})
    cmd = ["ansible-playbook", "-i", str(inv), str(root / "ansible" / "playbooks" / playbook), "-e", json.dumps(variables)]
    if limit:
        cmd += ["-l", limit]
    if check:
        cmd.append("--check")
    # A play that includes roles finds them through ansible/ansible.cfg's roles_path, which ansible only reads from the
    # working directory; name the roles directory so the play works from anywhere (fleet-sync.yml uses no roles).
    env = None if playbook == "fleet-sync.yml" else {"ANSIBLE_ROLES_PATH": str(root / "ansible" / "roles")}
    ok, out = step("fleet_sync", cmd, 1800, env=env)
    # Ansible usually puts host/task failures in stdout, not stderr.
    report["steps"]["fleet_sync"]["stdout"] = out[-4000:]
    # The tail above loses the failing task on a long run (every host's fingerprint prints after it).
    report["steps"]["fleet_sync"]["failed_tasks"] = failed_ansible_tasks(out)
    if playbook != "fleet-sync.yml":
        report["ansible_stdout"] = out
    if check:
        report["ok"] = ok
        return report
    return ok


def _status_error(message: str, kind: str) -> dict:
    """A status that never ran ansible: distinct from hosts that failed (rc set, hosts possibly empty)."""
    return {"rc": None, "hosts": [], "stderr": None, "error": message, "error_kind": kind}


def fleet_status(*, inventory: Path | None = None, host: str | None = None) -> dict:
    """Read-only per-host version/registration fingerprint."""
    try:
        root = repo_root()
    except FleetError as exc:
        return _status_error(str(exc), "no_inventory")
    inv = inventory or (root / "ansible" / "inventory" / "hosts.yml")
    playbook = root / "ansible" / "playbooks" / "fleet-status.yml"
    if not inv.is_file():
        return _status_error(f"no inventory at {inv}", "no_inventory")
    cmd = ["ansible-playbook", "-i", str(inv), str(playbook)]
    if host:
        cmd += ["-l", host]
    rc, out, err = _run(cmd, timeout=300)
    lines = [line for line in out.splitlines() if " | " in line and "herdr-eng=" in line]
    hosts = []
    for line in lines:
        # ansible emits the fingerprint as a debug msg, e.g.
        #   "msg": "beast | herdr-eng=herdr-eng 0.1.0 | build-gate=<md5> | agent=inactive"
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 4:
            def _clean(s: str) -> str:
                # drop ansible's leading '"msg": "...' wrapper and trailing quote
                if '"msg":' in s:
                    s = s.split('"msg":')[-1].strip().strip('"').strip()
                return s.strip().rstrip('"').strip()
            hosts.append({"host": _clean(parts[0]),
                          "herdr_eng": _clean(parts[1]).replace("herdr-eng=", ""),
                          "build_gate": _clean(parts[2]).replace("build-gate=", ""),
                          "agent": _clean(parts[3]).replace("agent=", ""),
                          "revision": _clean(parts[4]).removeprefix("revision=") if len(parts) > 4 else "unknown",
                          "cleanup": _clean(parts[5]).removeprefix("cleanup=") if len(parts) > 5 else "unknown",
                          "pi_revision": _clean(parts[6]).removeprefix("pi-revision=") if len(parts) > 6 else "unknown",
                          "pi_path": _clean(parts[7]).removeprefix("pi-path=") if len(parts) > 7 else "",
                          "summary": _summary_state(parts, root),
                          "handoff": _handoff_state(parts),
                          "rules": _rules_revision(line)})
    return {"rc": rc, "hosts": hosts, "stderr": err.strip()[-300:] or None}


_RULES_FIELD = re.compile(r"(?:^|\|)\s*rules=([^|\"\n]*?)\s*(?=\||\"|$)")


def _rules_revision(line: str) -> str:
    """The fingerprint's `rules=` field: short sha, 'MISSING', 'FAILED:<reason>', or 'unknown' on old fingerprints."""
    match = _RULES_FIELD.search(line)
    return match.group(1) if match and match.group(1) else "unknown"


def _playbook_vars(fleet_config: Path | None = None) -> dict[str, str]:
    """Extra vars for the fleet playbooks from the central fleet config (pinned shared agent rules).

    No file or no section is a legitimate 'no pin' (noted on stderr, rules are skipped); an unusable file or a bad
    section raises AgentRulesConfigError so the caller can stop instead of leaving hosts on stale rules."""
    from .control_plane.agent_rules_config import agent_rules_vars
    from .fleet_config_cli import DEFAULT_CONFIG_PATH
    path = Path(fleet_config or DEFAULT_CONFIG_PATH).expanduser()
    found = agent_rules_vars(path)
    if not found:
        print(f"note: no agent-rules pin (control_plane.agent_rules) in {path}; shared agent rules are not converged",
              file=sys.stderr)
    return found


def _handoff_state(parts: list[str]) -> str:
    for part in parts:
        if part.strip().startswith("handoff="):
            return part.strip().rstrip('"').removeprefix("handoff=") or "unknown"
    return "unknown"


def _summary_state(parts: list[str], root: Path) -> str:
    """Informational: is the host's /summary skill the controller's? Never gates parity,
    because a customized skill is deliberately preserved. Old fingerprints report 'unknown'."""
    raw = next((p.strip().rstrip('"').strip() for p in parts if p.strip().startswith("summary=")), None)
    if raw is None:
        return "unknown"
    sha = raw.removeprefix("summary=")
    if sha == "MISSING":
        return "MISSING"
    try:
        want = hashlib.sha256((root / "skills" / "summary" / "SKILL.md").read_bytes()).hexdigest()
    except OSError:
        return "unknown"
    return "current" if sha == want else "differs"


_STAGE_ERROR = re.compile(r"HERDR_STAGE_ERROR:([a-z_]+):([A-Za-z0-9_=-]*)")


def parse_stage_error(*streams: str) -> dict | None:
    """The typed error stage-release.py emits, found in its (possibly Ansible-wrapped) output.

    The marker is quote-free, so it survives Ansible's JSON escaping of captured stderr.
    """
    for text in streams:
        found = _STAGE_ERROR.search(text or "")
        if not found:
            continue
        try:
            detail = json.loads(base64.urlsafe_b64decode(found[2].encode()))
        except (ValueError, TypeError):
            continue
        if isinstance(detail, dict) and found[1] in _STAGE_ERROR_CODES:
            return _bounded_stage_error(found[1], detail)
    return None


_STAGE_ERROR_CODES = frozenset({"managed_release_dirty"})
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-_]")


def printable_text(value) -> str:
    """Remote-derived text made safe to store and print.

    ANSI escapes are removed and every other control or format character (newlines, NUL,
    bidi overrides, ...) becomes a space, so remote output cannot forge lines or recolour
    the operator's terminal.
    """
    text = _ANSI.sub("", str(value))
    text = "".join(
        " " if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") else c for c in text
    )
    return re.sub(r" {2,}", " ", text).strip()


def _bounded_stage_error(code: str, detail: dict) -> dict:
    """Only text fields, size-capped. Marker text comes from remote output, so it is untrusted:
    it must never be able to supply ok/sourceRoot/revision/host."""
    files = detail.get("files")
    error = detail.get("error")
    return {
        "code": code,
        "error": printable_text(error)[:500] if isinstance(error, str) else "",
        "files": [printable_text(f)[:200] for f in files[:20] if isinstance(f, str)]
        if isinstance(files, list)
        else [],
    }


def stage_pi_runtime(revision: str, *, host: str, inventory: Path | None = None) -> dict:
    """Install/register a pinned Pi package; never reload or restart live sessions."""
    report: dict = {"ok": False, "revision": revision, "host": host}
    try:
        root = repo_root()
    except FleetError as exc:
        return {**report, "error": str(exc)}
    inv = inventory or root / "ansible" / "inventory" / "hosts.yml"
    if not _is_revision(revision):
        return {**report, "error": "Pi revision must be a full immutable commit ID"}
    try:
        expected = _expected_hosts(inv, host)
    except (OSError, ValueError, AttributeError, FleetError) as exc:
        return {**report, "error": str(exc)}
    cmd = ["ansible-playbook", "-i", str(inv),
           str(root / "ansible" / "playbooks" / "pi-runtime-stage.yml"), "-l", host,
           "-e", json.dumps({"pi_engineering_revision": revision})]
    rc, out, err = _run(cmd, timeout=1800)
    typed = parse_stage_error(out, err) if rc != 0 else None
    if typed is not None:
        return {**typed, **report, "rc": rc, "stdout": out[-4000:], "stderr": err[-1000:]}
    status = fleet_status(inventory=inv, host=host)
    parity = _parity(status, expected, revision, revision, pi_only=True)
    ok = rc == 0 and parity["ok"]
    return {**report, "ok": ok, "rc": rc,
            "sourceRoot": status["hosts"][0]["pi_path"] if ok else None,
            "stdout": out[-4000:], "stderr": err[-1000:], "status": status,
            "hosts": status.get("hosts", []), "parity": parity}


# ---- version drift plan -----------------------------------------------------
# Hosts report tool and plugin versions to the control plane; this turns the
# resulting matrix into per-host actions. It only *describes* what to run: the
# updaters differ per machine (nvm, Homebrew, pinned releases) and a wrong
# global install is hard to undo, so nothing here executes remotely.
_UPDATERS = {
    "claude": "npm install -g @anthropic-ai/claude-code@{version}",
    "codex": "npm install -g @openai/codex@{version}",
    "pi": "pi-engineering-update   # moves pi-engineering; pi itself follows its own release channel",
    "herdr-eng": "herdr-eng fleet update --host {host}",
}


def plan_version_sync(matrix: dict) -> list[dict]:
    """One entry per (host, component) that differs from the fleet reference."""
    plan = []
    for component in matrix.get("components", []):
        reference = component.get("reference")
        if not reference or reference == "dev":  # dev checkouts have no version to sync to
            continue
        name = component["name"]
        for host, cell in sorted(component.get("hosts", {}).items()):
            state = cell.get("state")
            if state == "ok":
                continue
            entry = {"host": host, "component": name, "group": component.get("group"),
                     "state": state, "current": cell.get("version"), "target": reference}
            if component.get("group") == "plugins" and name.startswith("claude:"):
                plugin = name.split(":", 1)[1]
                entry["command"] = (f"claude plugin update {plugin}" if state == "drifted"
                                    else f"claude plugin install {plugin}")
            elif name in _UPDATERS and state in {"drifted", "missing"}:
                entry["command"] = _UPDATERS[name].format(version=reference, host=host)
            elif name == "node":
                entry["command"] = None
                entry["note"] = "node differs per service manager; align it only if a tool needs it"
            else:
                entry["command"] = None
            plan.append(entry)
    return plan
