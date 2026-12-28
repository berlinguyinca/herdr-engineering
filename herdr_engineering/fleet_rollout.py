"""Durable, bounded fleet maintenance reconciliation over Pi's typed control socket.

One apply performs a bounded pass. Repeating it polls or replays durable operation
IDs; it never starts a new mission or sends an instruction to the model.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import stat
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import fleet

CAPABILITIES = {
    "runtime.describe",
    "runtime.prepare",
    "runtime.reload",
}
#: Only a session that still reports a mission needs this one: Pi Engineering no longer has missions.
MISSION_RESUME = "mission.resumeAfterMaintenance"
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,255}\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")
#: Everything the stable Pi Host loads once at extension load (import closure of
#: ``src/runtime/host/entry.ts`` + ``extension.ts``, including its lazy diagnose imports,
#: excluding runtime generations and the legacy fallback). Directories are listed whole on
#: purpose: a Host import added later still lands in a covered directory, and an
#: over-broad match only costs a bootstrap, never a false "current".
HOST_CODE_PATHS = (
    "scripts/diagnose-errors.ts",
    "src/aps/fingerprint.ts",
    "src/aps/types.ts",
    "src/git",
    "src/incidents",
    "src/platform/eventstore",
    "src/platform/processIncarnation.ts",
    "src/platform/redact.ts",
    "src/platform/runtimeDir.ts",
    "src/runtime/host",
    "src/runtime/isolation",
    "src/runtime/migrations",
    "src/runtime/rotateFile.ts",
    "src/telemetry",
    "src/update",
)
#: ``package.json`` is compared parsed, minus these keys only. The Host never reads them;
#: everything else (``pi.extensions``, ``dependencies``, ``type``, ...) must be equal.
PACKAGE_JSON_IGNORED_KEYS = ("devDependencies", "scripts")
#: Git reads these before the working directory; a probe must not inherit them.
GIT_ENV_UNSET = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)
REMOTE_EXEC_PREFIX = 'PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" exec '


def _identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("invalid target identity")
    return value


class MissingInstanceIdentity(ValueError):
    """A registration is reachable and unique, but nothing in it names a live Pi instance.

    This is not an *ambiguous* identity -- there is exactly one candidate, and it simply has
    no instance identity to act on, so no pass can ever make progress on it. Fail-closed is
    right; being un-recoverable is not. `retire_identityless` is the operator's supported way
    to settle such a registration, and the rollout report keeps the evidence.
    """


def _target(target):
    _identifier(target["host"])
    _identifier(target["sshTarget"])
    if type(target["port"]) is not int or not 1 <= target["port"] <= 65535:
        raise ValueError("invalid SSH port")
    if type(target["local"]) is not bool:
        raise ValueError("invalid local target")
    if target.get("session") is not None:
        _identifier(target["session"])


def _default_rollout_root() -> Path:
    """Rollout state lives under XDG_STATE_HOME, like the fleet-auto-update state.

    Honouring the same env var the unattended driver already uses (fleet_autoupdate)
    keeps the two in one place and lets a test redirect both with one setenv instead
    of silently writing to the operator's real ~/.local/state (#844).
    """
    base = os.environ.get("XDG_STATE_HOME", "").strip()
    root = Path(base) if base else Path.home() / ".local" / "state"
    return root / "herdr-engineering" / "rollouts"


class RolloutStore:
    def __init__(self, root: Path | None = None):
        self.root = root or _default_rollout_root()

    def _directory(self, *, tighten=False):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.root.lstat()
        if (
            self.root.is_symlink()
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o022
        ):
            # Group/world WRITE is never repaired: another user may already have planted a
            # plan whose inventory ansible-inventory would execute.
            raise ValueError("rollout state must be a private, owned directory")
        if tighten and info.st_mode & 0o077:
            # Ours, not a link, not writable by others: only read bits remain (an older
            # release or a umask may have left it 0755), so tighten rather than refuse.
            # Only write paths do; status/latest only look.
            self.root.chmod(0o700)

    def _path(self, rollout_id):
        if not re.fullmatch(r"[0-9a-f]{32}", rollout_id):
            raise ValueError("invalid rollout ID")
        return self.root / (rollout_id + ".json")

    @contextmanager
    def lock(self, *, runner_id=None):
        self._directory(tighten=True)
        name = ".lock" if runner_id is None else ".run-" + self._path(runner_id).stem + ".lock"
        fd = os.open(self.root / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def read(self, rollout_id):
        path = self._path(rollout_id)
        if path.is_symlink():
            raise ValueError("rollout state must not be a symlink")
        if path.stat().st_uid != os.getuid():
            raise ValueError("rollout state file is not owned by this user")
        data = json.loads(path.read_text())
        if data.get("id") != rollout_id or not SHA.fullmatch(data.get("revision", "")):
            raise ValueError("invalid rollout state")
        if not data.get("hosts"):
            raise ValueError("empty rollout inventory")
        for host, state in data["hosts"].items():
            _target(state["target"])
            if state["target"]["host"] != host:
                raise ValueError("host identity mismatch")
        return data

    def write(self, data):
        self._directory(tighten=True)
        path = self._path(data["id"])
        if path.exists():
            old = self.read(data["id"])
            if (
                old["revision"] != data["revision"]
                or old["inventory"] != data["inventory"]
                or {h: s["target"] for h, s in old["hosts"].items()}
                != {h: s["target"] for h, s in data["hosts"].items()}
            ):
                raise ValueError("release and inventory are immutable")
        fd, temporary = tempfile.mkstemp(dir=self.root, prefix=".rollout-")
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(data, stream, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory = os.open(self.root, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def create_rollout(store, revision, targets, *, inventory):
    if not SHA.fullmatch(revision):
        raise ValueError("pi-revision must be a full lowercase 40-character commit SHA")
    if not targets or len({t["host"] for t in targets}) != len(targets):
        raise ValueError("expected hosts must be nonempty and unique")
    for target in targets:
        _target(target)
    plan = {
        "id": uuid.uuid4().hex,
        "schema": 1,
        "revision": revision,
        "inventory": str(Path(inventory).resolve()),
        "createdAt": datetime.now(UTC).isoformat(),
        "status": "planned",
        "hosts": {t["host"]: {"target": t, "status": "pending", "sessions": {}} for t in targets},
    }
    with store.lock():
        store.write(plan)
    return plan


# --- #844: one pinned target, one resumable rollout, bounded state ------------

PI_ROLLOUT_PIN_ENV = "HERDR_PI_ROLLOUT_REVISION"


def default_pin_path() -> Path:
    """Where the pinned Pi revision lives: one 40-hex line, next to the deployment pointer."""
    return Path.home() / ".config" / "herdr-engineering" / "pi-rollout-revision"


def read_pin(path: Path | None = None) -> str | None:
    """The pinned Pi revision: the env override, then the pin file; None when unpinned.

    An invalid pin fails closed: rolling out a mangled revision is worse than no rollout.
    """
    env = os.environ.get(PI_ROLLOUT_PIN_ENV, "").strip()
    if env:
        if not SHA.fullmatch(env):
            raise ValueError(
                f"{PI_ROLLOUT_PIN_ENV} must be a full lowercase 40-character commit SHA"
            )
        return env
    pin_file = Path(path) if path else default_pin_path()
    try:
        revision = pin_file.read_text().strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"cannot read pi rollout pin {pin_file}: {exc.strerror or exc}") from exc
    if not SHA.fullmatch(revision):
        raise ValueError(
            f"pi rollout pin {pin_file} must hold a full lowercase 40-character commit SHA"
        )
    return revision


def write_pin(revision: str, path: Path | None = None) -> Path:
    if not SHA.fullmatch(revision):
        raise ValueError("pi rollout pin must be a full lowercase 40-character commit SHA")
    pin_file = Path(path) if path else default_pin_path()
    pin_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=pin_file.parent, prefix=".pin-")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(revision + "\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, pin_file)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return pin_file


def resolve_plan_revision(explicit: str | None = None, pin: Path | None = None) -> str:
    """The plan's target: an explicit SHA wins, then the pin, else fail closed."""
    if explicit:
        if not SHA.fullmatch(explicit):
            raise ValueError("pi-revision must be a full lowercase 40-character commit SHA")
        return explicit
    pinned = read_pin(pin)
    if pinned is None:
        raise ValueError(
            "no --pi-revision given and no pinned pi revision "
            f"(write {default_pin_path()} to pin one)"
        )
    return pinned


def delta_targets(store, revision, targets, *, abandoned_covers=False, inventory=None) -> list:
    """Targets not covered by any settled plan for `revision`.

    A host added to the inventory after a plan settled is in none of that plan's hosts, so
    the settled plan alone would never roll the new host out. By default an abandoned plan
    covers nothing; with `abandoned_covers` the operator's decision to stop rolling its hosts
    is respected, so only hosts no settled plan ever named count as uncovered.
    """
    settled = ("complete", "abandoned") if abandoned_covers else ("complete",)
    covered = {
        host
        for plan in list_rollouts(store)
        if plan["revision"] == revision and plan.get("status") in settled
        if inventory is None or (plan.get("inventory") and Path(plan["inventory"]).resolve() == Path(inventory).resolve())
        for host in plan["hosts"]
    }
    return [t for t in targets if t["host"] not in covered]


def list_rollouts(store) -> list:
    """Every stored plan, validated. A corrupt record fails closed: the directory is the record."""
    store._directory()  # the same privacy/ownership check the write paths demand
    return [
        store.read(entry.stem)
        for entry in sorted(store.root.iterdir())
        if entry.is_file() and re.fullmatch(r"[0-9a-f]{32}\.json", entry.name)
    ]


def latest_unfinished(store):
    """The newest plan that has not settled (complete/abandoned), or None.

    The selector the unattended driver uses to resume instead of minting: a rollout is
    durable state, so the next attempt must continue it rather than start a parallel one (#844).
    """
    unfinished = [
        plan for plan in list_rollouts(store) if plan.get("status") not in ("complete", "abandoned")
    ]
    if not unfinished:
        return None
    return max(unfinished, key=lambda plan: (plan.get("createdAt", ""), plan["id"]))


def abandon_rollout(store, rollout_id, *, reason: str = "abandoned by operator"):
    """Settle a rollout the operator no longer wants; settled plans are prunable and invisible."""
    with store.lock():
        plan = store.read(rollout_id)
        if plan.get("status") == "complete":
            raise ValueError("a complete rollout cannot be abandoned")
        if plan.get("status") == "abandoned":
            raise ValueError("rollout is already abandoned")
        plan["status"] = "abandoned"
        plan["abandonedAt"] = datetime.now(UTC).isoformat()
        plan["abandonReason"] = reason[:500]
        store.write(plan)
    return plan


def _coverage_keepers(plans, revisions) -> set:
    """IDs of the fewest newest-first settled plans whose hosts cover everything the settled
    plans of `revisions` cover: the record `delta_targets` infers coverage from."""
    keep = set()
    for revision in revisions:
        ordered = sorted(
            (
                p
                for p in plans
                if p["revision"] == revision and p.get("status") in ("complete", "abandoned")
            ),
            key=lambda p: (p.get("createdAt", ""), p["id"]),
            reverse=True,
        )
        chosen, covered = [], set()
        for plan in ordered:  # newest first: prefer the freshest record that adds a host
            if not set(plan["hosts"]) <= covered:
                chosen.append(plan)
                covered |= set(plan["hosts"])
        for plan in list(chosen):  # drop what later picks made redundant
            others = set().union(*(set(o["hosts"]) for o in chosen if o is not plan))
            if set(plan["hosts"]) <= others:
                chosen.remove(plan)
        keep |= {plan["id"] for plan in chosen}
    return keep


def prune_settled(store, *, older_than_days: int = 30, now=None, keep_revisions=()) -> list:
    """Delete settled (complete/abandoned) plans older than the horizon; return what left.

    Unsettled plans are never touched: a blocked rollout may be the operator's next action,
    and only a deliberate abandon marks it done. A settled record whose settle time is
    unreadable is kept, never guessed. For each revision in `keep_revisions` (the pin), the
    settled plans that together record which hosts were covered are kept however old: pruning
    them would make a later small delta plan look like the whole fleet and re-roll it. The
    horizon is bounded: a negative one would delete
    every settled record (losing the abandon audit trail), and an absurd one overflows.
    """
    if not 0 <= older_than_days <= 3650:
        raise ValueError("prune horizon must be between 0 and 3650 days")
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=older_than_days)
    pruned = []
    with store.lock():
        plans = list_rollouts(store)
        protected = _coverage_keepers(plans, set(keep_revisions))
        for plan in plans:
            if plan.get("status") not in ("complete", "abandoned") or plan["id"] in protected:
                continue
            # An abandoned plan's audit window starts when it was abandoned, not when it
            # was created: judging it by createdAt would delete a freshly-abandoned old
            # plan on the very next prune and lose its abandonReason.
            settled = (
                plan.get("abandonedAt")
                or (plan.get("runner") or {}).get("lastPassAt")
                or plan.get("createdAt")
            )
            try:
                when = datetime.fromisoformat(settled)
            except (TypeError, ValueError):
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            if when < cutoff:
                (store.root / (plan["id"] + ".json")).unlink(missing_ok=True)
                pruned.append({"id": plan["id"], "status": plan["status"], "settledAt": settled})
    return pruned


def _stderr_diagnostic(stderr):
    # Extract only known diagnostic categories, never echo arbitrary remote logs.
    # Even unexpected secret-bearing stderr therefore stays out of durable state.
    text = str(stderr or "")[:8192].lower()
    if not text:
        return ""
    for command in ("herdr", "node"):
        if re.search(r"\b" + command + r": (?:command )?not found\b", text):
            return f"; stderr: {command}: not found"
    for diagnostic in (
        "command not found",
        "permission denied",
        "no such file or directory",
        "connection refused",
        "could not resolve hostname",
        "no route to host",
        "connection timed out",
        "operation timed out",
        "host key verification failed",
        "connection closed",
        "connection reset",
    ):
        if diagnostic in text:
            return "; stderr: " + diagnostic
    return "; stderr: unrecognized output withheld"


class PiTransport:
    """Explicit argv locally; one shell-quoted argv through SSH remotely."""

    def __init__(self, runner=None):
        self.runner = runner or subprocess.run

    def native(self, target):
        # Inventory and Pi control must address the same frozen physical host.
        # Controller-side saved machine aliases are not a fleet identity registry.
        argv = ["herdr"]
        if target.get("session") is not None:
            argv.extend(["--session", target["session"]])
        reply = self._json(target, argv + ["api", "snapshot"])
        result = reply.get("result") if isinstance(reply, dict) else None
        snapshot = result.get("snapshot") if isinstance(result, dict) else None
        agents = snapshot.get("agents") if isinstance(snapshot, dict) else None
        if (
            not isinstance(reply, dict)
            or reply.get("ok") is False
            or not isinstance(agents, list)
            or any(not isinstance(agent, dict) for agent in agents)
        ):
            raise ValueError("native host snapshot unavailable or missing agent inventory")
        return [
            {**agent, "machine": target["host"], "session": target.get("session")}
            for agent in agents
        ]

    def process_info(self, target, pane_id):
        _identifier(pane_id)
        argv = ["herdr"]
        if target.get("session") is not None:
            argv.extend(["--session", target["session"]])
        reply = self._json(target, argv + ["pane", "process-info", "--pane", pane_id])
        result = reply.get("result") if isinstance(reply, dict) else None
        info = result.get("process_info") if isinstance(result, dict) else None
        if (
            not isinstance(reply, dict)
            or reply.get("ok") is False
            or not isinstance(info, dict)
            or info.get("pane_id") != pane_id
            or not isinstance(info.get("foreground_processes"), list)
        ):
            raise ValueError("native pane process identity unavailable or mismatched")
        return info

    def _command(self, target, argv):
        _target(target)
        return (
            argv
            if target["local"]
            else [
                "ssh",
                "-oBatchMode=yes",
                "-oConnectTimeout=10",
                "-p",
                str(target["port"]),
                "--",
                target["sshTarget"],
                REMOTE_EXEC_PREFIX + shlex.join(argv),
            ]
        )

    def _git(self, target, root, *args):
        argv = ["env"]
        for name in GIT_ENV_UNSET:
            argv.extend(["-u", name])
        argv.extend(["git", "-C", root, *args])
        return self.runner(self._command(target, argv), capture_output=True, text=True, timeout=45)

    def _package_json(self, target, root, commit):
        shown = self._git(target, root, "show", commit + ":package.json")
        if shown.returncode:
            return None
        try:
            value = json.loads(shown.stdout)
        except (ValueError, TypeError):
            return None
        if not isinstance(value, dict):
            return None
        return {k: v for k, v in value.items() if k not in PACKAGE_JSON_IGNORED_KEYS}

    def host_code_unchanged(self, target, root, host_commit, revision):
        """True/False when the staged release can compare Host code; None when it cannot.

        Runs on the target host through the same transport as ``sessions list``. Any
        failure to compare (missing objects, no ``.git``, git or transport error) is None.
        """
        if not SHA.fullmatch(str(host_commit)) or not SHA.fullmatch(str(revision)):
            return None
        try:
            if self._git(target, root, "cat-file", "-e", revision + "^{commit}").returncode:
                return None
            if self._git(target, root, "cat-file", "-e", host_commit + "^{commit}").returncode:
                # Releases are depth-1 clones; the old Host's own staged release, if still
                # on this machine, supplies its commit without any network access.
                sibling = root.rsplit("/", 1)[0] + "/" + host_commit
                if (
                    self._git(
                        target,
                        root,
                        "fetch",
                        "--quiet",
                        "--no-tags",
                        "--depth=1",
                        sibling,
                        host_commit,
                    ).returncode
                    or self._git(
                        target, root, "cat-file", "-e", host_commit + "^{commit}"
                    ).returncode
                ):
                    return None
            code = self._git(
                target, root, "diff", "--quiet", host_commit, revision, "--", *HOST_CODE_PATHS
            ).returncode
            if code != 0:
                return {1: False}.get(code)
            old = self._package_json(target, root, host_commit)
            new = self._package_json(target, root, revision)
        except (OSError, subprocess.SubprocessError):
            return None
        if old is None or new is None:
            return None
        return old == new

    def _json(self, target, argv, *, allow_failed_receipt=False):
        command = self._command(target, argv)
        result = self.runner(command, capture_output=True, text=True, timeout=45)
        try:
            reply = json.loads(result.stdout)
        except (ValueError, TypeError) as exc:
            if result.returncode:
                raise ConnectionError(
                    f"control transport failed (exit {result.returncode}){_stderr_diagnostic(result.stderr)}"
                ) from exc
            raise ValueError("invalid control JSON") from exc
        if result.returncode:
            data = (
                reply.get("data") if isinstance(reply, dict) and reply.get("ok") is True else reply
            )
            receipt = data.get("maintenance") if isinstance(data, dict) else None
            if not (
                allow_failed_receipt
                and result.returncode == 1
                and isinstance(receipt, dict)
                and receipt.get("status") == "failed"
            ):
                raise ConnectionError(
                    f"control transport failed (exit {result.returncode}){_stderr_diagnostic(result.stderr)}"
                )
        return reply

    def sessions(self, target, root):
        return self._json(
            target, ["node", root + "/scripts/pi-engineering.ts", "sessions", "list", "--json"]
        )

    def maintenance(self, target, root, instance, request):
        _identifier(instance)
        reply = self._json(
            target,
            [
                "node",
                root + "/scripts/pi-engineering.ts",
                "sessions",
                "maintenance",
                instance,
                "--request-json",
                json.dumps(request, separators=(",", ":")),
            ],
            allow_failed_receipt=True,
        )
        # CLI may return the wire envelope; accept only a successful typed reply.
        if isinstance(reply, dict) and "ok" in reply:
            if reply["ok"] is not True:
                raise ValueError(
                    "Pi rejected maintenance request: " + str(reply.get("error", "unknown"))[:300]
                )
            reply = reply.get("data")
        return reply


def inventory_targets(inventory, host=None):
    # Use Ansible's resolved fleet group closure, including direct and nested hosts.
    # Resolve connection variables once, then freeze the transport destination.
    result = subprocess.run(
        ["ansible-inventory", "-i", str(inventory), "--list"],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    resolved = json.loads(result.stdout)
    visited = set()

    def hosts_in(group):
        if group in visited:
            return set()
        visited.add(group)
        node = resolved.get(group)
        if not isinstance(node, dict):
            raise ValueError("missing resolved fleet inventory group: " + str(group))
        found = set(node.get("hosts") or [])
        for child in node.get("children") or []:
            found.update(hosts_in(child))
        return found

    expected = sorted(hosts_in("herdr_fleet"))
    if host is not None:
        wanted = [host] if isinstance(host, str) else list(host)
        if len(set(wanted)) != len(wanted):
            raise ValueError("duplicate --host: each host may be named once")
        if not wanted or any(name not in expected for name in wanted):
            raise ValueError("host is not in expected inventory")
        expected = wanted
    variables = resolved.get("_meta", {}).get("hostvars", {})
    targets = []
    for name in expected:
        _identifier(name)
        var = variables.get(name, {})
        address = var.get("ansible_host", name)
        user = var.get("ansible_user")
        target = {
            "host": name,
            "sshTarget": f"{user}@{address}" if user else address,
            "port": int(var.get("ansible_port", 22)),
            "local": var.get("ansible_connection") == "local",
        }
        if var.get("herdr_session") is not None:
            target["session"] = var["herdr_session"]
        _target(target)
        targets.append(target)
    return targets


def _conversation(agent):
    reference = agent.get("agent_session")
    value = reference.get("value") if isinstance(reference, dict) else None
    if (
        isinstance(value, str)
        and reference.get("kind") != "path"
        and not value.endswith(".jsonl")
        and IDENTIFIER.fullmatch(value)
    ):
        return value
    # Native Pi file references contain timestamp_UUID.jsonl; never use cwd/title heuristics.
    if isinstance(value, str):
        match = re.search(
            r"(?:^|[/_])([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$",
            value,
        )
        if match:
            return match[1]
    raise ValueError("native Pi session lacks an exact conversation reference; bootstrap required")


def _has_reachable_row(rows, session_id):
    return any(
        r.get("reachable") is True and r["descriptor"].get("sessionId") == session_id for r in rows
    )


def _foreground_identity(transport, target, agent, rows):
    try:
        pane = _identifier(agent.get("pane_id"))
        terminal = _identifier(agent.get("terminal_id"))
    except ValueError as exc:
        raise NoForegroundProof(str(exc)) from exc
    tokens = ("revision", "state_change_seq")
    if not any(type(agent.get(key)) is int and agent[key] >= 0 for key in tokens):
        raise NoForegroundProof("native pane has no revision token for identity verification")
    info = transport.process_info(target, pane)
    pids = {
        process["pid"]
        for process in info["foreground_processes"]
        if isinstance(process, dict) and type(process.get("pid")) is int and process["pid"] > 0
    }
    candidates = [
        row for row in rows if row.get("reachable") is True and row["descriptor"].get("pid") in pids
    ]
    if not candidates:
        if any(row["descriptor"].get("pid") in pids for row in rows):
            # A Pi control row owns the foreground process but did not answer: a live Pi we
            # could not attribute, which is not the same as nothing running there.
            raise NoForegroundProof("foreground Pi control instance did not answer the list")
        raise NoProcessInPane("no Pi process runs in the pane")
    if len(candidates) != 1:
        raise ValueError("foreground PID does not identify exactly one live Pi control instance")
    descriptor = candidates[0]["descriptor"]
    session_id = _identifier(descriptor.get("sessionId"))
    descriptor, data = _live(candidates, session_id, descriptor.get("pid"))
    if any(data.get(key) != descriptor[key] for key in ("pid", "instanceId", "sessionId")):
        raise ValueError("foreground control identity attestation is stale or mismatched")
    fresh = [row for row in transport.native(target) if row.get("pane_id") == pane]
    if (
        len(fresh) != 1
        or fresh[0].get("agent") != agent.get("agent")
        or any(fresh[0].get(key) != agent.get(key) for key in ("terminal_id", *tokens))
    ):
        raise ValueError("native pane identity changed during foreground verification")
    if fresh[0].get("agent_session") != agent.get("agent_session"):
        raise ValueError("native conversation reference changed during foreground verification")
    try:
        native_session_id = _conversation(fresh[0])
    except ValueError:
        # Stable custom transcript references carry no parseable conversation ID.
        # Only the already-verified process/control identity establishes the target.
        native_session_id = None
    if (
        native_session_id is not None
        and native_session_id != session_id
        and _has_reachable_row(rows, native_session_id)
    ):
        # A native reference naming a dead predecessor is the stale registration the foreground
        # proof exists to see past; one naming another live conversation is a real conflict.
        raise ValueError("fresh native conversation disagrees with foreground identity")
    return session_id, {
        "source": "verified_foreground_pid",
        "pid": descriptor["pid"],
        "instanceId": descriptor["instanceId"],
        "paneId": pane,
        "terminalId": terminal,
        "revision": agent.get("revision"),
        "stateChangeSeq": agent.get("state_change_seq"),
    }


class NoForegroundProof(ValueError):
    """The foreground process could not be attributed: unproven, so never grounds for "ended"."""


class NoProcessInPane(ValueError):
    """The pane runs no Pi process at all (empty, or only a shell): a registration for it is a husk."""


class TransientlyUnreachable(ValueError):
    """No registration for the session answered, but none reported a terminal failure.

    Pi's `sessions list` waits a bounded time per session, so on a loaded host every live session
    can miss its reply in the same pass. That says nothing about the session itself, so the
    rollout keeps the session's previous status instead of blocking it.
    """


class SessionGone(ValueError):
    """Every registration for the session reports its process exited (`session_process_gone`)."""


#: Error the Pi control socket reports when a registration's process no longer exists.
_PROCESS_GONE = "session_process_gone"
#: Pause before each in-pass re-list when a session is transiently unreachable. The number of
#: entries is the number of retries.
_UNREACHABLE_BACKOFF_SECONDS = (0.5, 1.0)


def _unreachable_kind(rows, session_id):
    """Classify a session with no reachable row: "gone", "transient" or "none" (no rows)."""
    mine = [r for r in rows if r["descriptor"].get("sessionId") == session_id]
    if not mine:
        return "none"
    if all(r.get("error") == _PROCESS_GONE for r in mine):
        return "gone"
    return "transient"


def _rows(transport, target, root):
    rows = transport.sessions(target, root)
    if not isinstance(rows, list) or any(
        not isinstance(r, dict) or not isinstance(r.get("descriptor"), dict) for r in rows
    ):
        raise ValueError("invalid Pi session inventory")
    return rows


def _live(rows, session_id, pid=None):
    matches = [
        r
        for r in rows
        if r["descriptor"].get("sessionId") == session_id and r.get("reachable") is True
    ]
    if not matches:
        kind = _unreachable_kind(rows, session_id)
        if kind == "gone":
            raise SessionGone(f"session {session_id} process exited ({_PROCESS_GONE})")
        if kind == "transient":
            errors = sorted(
                {
                    str(r.get("error"))
                    for r in rows
                    if r["descriptor"].get("sessionId") == session_id
                }
            )
            raise TransientlyUnreachable(
                f"session {session_id} did not answer the list ({', '.join(errors)[:200]})"
            )
        # Nothing reachable reports this conversation, so there is no instance to act on. That is
        # a stale husk an operator can settle, which is a different thing from two live
        # registrations disagreeing, and it must not be reported as one: the untyped refusal is
        # deliberately un-settle-able, so collapsing the two left dead registrations blocking
        # their host with no supported way past it in any later plan either (#779's rule:
        # refusing to act is right, being un-recoverable by design is not).
        raise MissingInstanceIdentity(
            f"session identity missing: registration {session_id} has no live instance to act "
            "on (no reachable registration reports this conversation)"
        )
    if len(matches) > 1:
        raise ValueError("session identity missing or ambiguous")
    row = matches[0]
    descriptor = row["descriptor"]
    try:
        _identifier(descriptor.get("instanceId"))
    except ValueError as exc:
        raise MissingInstanceIdentity(
            "session identity missing or ambiguous: registration "
            f"{session_id} has no instanceId to act on (instanceId={descriptor.get('instanceId')!r})"
        ) from exc
    if (
        type(descriptor.get("pid")) is not int
        or descriptor["pid"] <= 0
        or (pid is not None and descriptor["pid"] != pid)
    ):
        raise ValueError("process identity changed; controlled bootstrap required")
    reply = row.get("reply", {})
    if reply.get("ok") is not True or not isinstance(reply.get("data"), dict):
        raise ValueError("invalid session status reply")
    return descriptor, reply["data"]


def _live_with_retry(transport, target, root, session_id, pid=None, rows=None):
    """`_live`, re-listing with a short backoff while the session is only transiently unreachable."""
    attempts = len(_UNREACHABLE_BACKOFF_SECONDS)
    for attempt in range(attempts + 1):
        current = rows if attempt == 0 and rows is not None else _rows(transport, target, root)
        try:
            return _live(current, session_id, pid)
        except TransientlyUnreachable:
            if attempt == attempts:
                raise
            time.sleep(_UNREACHABLE_BACKOFF_SECONDS[attempt])


def _operation(plan, state, key, action, fields, transport, target, root, save):
    operations = state.setdefault("operations", {})
    operation = operations.get(key)
    if operation is None:
        operation = {
            "request": {
                "operationId": uuid.uuid4().hex,
                "action": action,
                "expectedInstanceId": state["instanceId"],
                **fields,
            },
            "attempts": 0,
        }
        operations[key] = operation
    receipt = operation.get("receipt")
    if receipt and receipt["status"] == "succeeded":
        return receipt
    if receipt and receipt["status"] in ("failed", "skipped"):
        return receipt
    request = operation["request"]
    # After an uncertain write, replay the same payload on the same instance.
    # A generation handover may only poll its durable receipt on the new instance.
    if (receipt and receipt["status"] == "running") or request["expectedInstanceId"] != state[
        "instanceId"
    ]:
        request = {
            "operationId": request["operationId"],
            "action": "status",
            "expectedInstanceId": state["instanceId"],
        }
    operation["attempts"] += 1
    save()
    result = transport.maintenance(target, root, state["instanceId"], request)
    receipt = result.get("maintenance") if isinstance(result, dict) else None
    if (
        not isinstance(receipt, dict)
        or receipt.get("operationId") != operation["request"]["operationId"]
        or receipt.get("action") != action
        or receipt.get("status") not in ("running", "succeeded", "failed", "skipped")
    ):
        raise ValueError("invalid maintenance receipt identity or status")
    operation["receipt"] = receipt
    save()
    return receipt


def _retryable_skip(receipt):
    """A skip the next pass can retry instead of an operator-level block.

    The Pi runtime reports not-yet as `status: busy` (runtime_not_ready, mission planning
    or recovering, custody changed, no local resumable controller - orchestrator.ts /
    runtimeMaintenance.ts) and the interactive session being busy as the
    `INTERACTIVE_BUSY` code. Both are time, not attention: retrying with a fresh
    operation is the only thing that can converge them (#844).
    """
    result = receipt.get("result") or {}
    return receipt["status"] == "skipped" and (
        result.get("status") == "busy"
        or result.get("code") in ("STALE_MISSION_FENCE", "INTERACTIVE_BUSY")
    )


def _update_lock_busy(receipt):
    """A failed reload that never started because another runtime update held the lock."""
    result = receipt.get("result") or {}
    text = str(receipt.get("error") or result.get("error") or "")
    return receipt["status"] == "failed" and "runtime update already in progress" in text


def _safe_point_timeout(receipt):
    """A failed reload whose candidate was discarded because the agent stayed mid-turn.

    The Host waits a bounded time for a safe handover point (host.ts waitForSafePoint);
    a working agent simply has not ended its turn yet. That is time, not attention: the
    next pass retries and the safe point arrives when the agent goes idle (#844).
    """
    result = receipt.get("result") or {}
    text = str(receipt.get("error") or result.get("error") or result.get("failure") or "")
    if receipt["status"] != "failed":
        return False
    return "timed out waiting for a safe point" in text or (
        result.get("failedStage") == "waiting_safe_point"
    )


def _archive_operation(state, key):
    state.setdefault("retryReceipts", []).append(state["operations"].pop(key))


def _receipt_reason(receipt):
    if receipt["status"] == "running":
        return None
    result = receipt.get("result") or {}
    return str(
        receipt.get("error")
        or result.get("reason")
        or result.get("code")
        or "maintenance skipped without a retryable outcome"
    )[:500]


def _owned_missions(data, capabilities, when=""):
    """The missions a session reports; only a runtime without missions may send no list at all."""
    if "missions" not in data and MISSION_RESUME in capabilities:
        raise ValueError("missing owned mission inventory" + when)
    missions = data.get("missions", [])
    if not isinstance(missions, list) or any(
        not isinstance(m, dict) or not m.get("id") for m in missions
    ):
        raise ValueError("invalid owned mission inventory" + when)
    return missions


def _session(plan, state, transport, target, root, save):
    descriptor, data = _live_with_retry(transport, target, root, state["sessionId"], state["pid"])
    state["instanceId"] = descriptor["instanceId"]
    runtime = data.get("runtime") or {}
    capabilities = set(runtime.get("capabilities") or [])
    if not CAPABILITIES.issubset(capabilities):
        state["status"] = "bootstrap_required"
        return
    missions = _owned_missions(data, capabilities)
    if missions and MISSION_RESUME not in capabilities:
        state["status"] = "bootstrap_required"
        return
    if runtime.get("commit") != plan["revision"] and MISSION_RESUME in capabilities:
        # The old runtime's latest inventory, saved before the reload because later passes only see
        # the new runtime's. Replaced, not merged: a mission that ended here was not lost.
        state["reportedMissions"] = sorted(_identifier(m["id"]) for m in missions)
    activation_needed = (
        runtime.get("commit") != plan["revision"] or runtime.get("pending") is not False
    )
    if activation_needed and not state.get("prepared"):
        receipt = _operation(plan, state, "prepare", "prepare", {}, transport, target, root, save)
        if receipt["status"] == "skipped" and (receipt.get("result") or {}).get("status") == "busy":
            state["status"] = "pending"
            state.setdefault("busyReceipts", []).append(state["operations"].pop("prepare"))
            return
        if (
            receipt["status"] != "succeeded"
            or (receipt.get("result") or {}).get("status") != "ready"
        ):
            state["status"] = "pending" if receipt["status"] == "running" else "blocked"
            return
        state["prepared"] = True
    if activation_needed:
        receipt = _operation(
            plan,
            state,
            "reload",
            "reload",
            {"expectedCommit": plan["revision"], "sourceRoot": root, "timeoutMs": 30000},
            transport,
            target,
            root,
            save,
        )
        if receipt["status"] != "succeeded":
            if (
                _retryable_skip(receipt)
                or _update_lock_busy(receipt)
                or _safe_point_timeout(receipt)
            ):
                # The install-root update lock and a mid-turn agent are transient; retry.
                _archive_operation(state, "reload")
                state["status"] = "pending"
            else:
                state["status"] = "pending" if receipt["status"] == "running" else "blocked"
                if reason := _receipt_reason(receipt):
                    state["error"] = reason
            return
        descriptor, data = _live_with_retry(
            transport, target, root, state["sessionId"], state["pid"]
        )
        state["instanceId"] = descriptor["instanceId"]
        runtime = data.get("runtime") or {}
        if runtime.get("commit") != plan["revision"] or runtime.get("pending") is not False:
            state["status"] = "activation_unverified"
            return
        capabilities = set(runtime.get("capabilities") or [])
        missions = _owned_missions(data, capabilities, " after activation")
    present = {m["id"] for m in missions}
    owned = {*state.get("reportedMissions", []), *state.get("missions", {})}
    if not missions and MISSION_RESUME not in capabilities and owned:
        # The release has no missions, so these are retired by it rather than lost.
        state["retiredMissions"] = sorted({*state.get("retiredMissions", []), *owned})
        state.pop("reportedMissions", None)
        state.pop("missions", None)
        owned = set()
    state["loaded"] = {k: runtime.get(k) for k in ("commit", "hostCommit", "generation")}
    if runtime.get("hostCommit") != plan["revision"]:
        # A hot reload never changes hostCommit; unchanged Host code is as good as the commit.
        if transport.host_code_unchanged(target, root, runtime.get("hostCommit"), plan["revision"]):
            state["hostAcceptance"] = {
                "mode": "code-equivalence",
                "hostCommit": runtime["hostCommit"],
                "revision": plan["revision"],
                "paths": list(HOST_CODE_PATHS),
                "packageJsonIgnoredKeys": list(PACKAGE_JSON_IGNORED_KEYS),
            }
        else:
            state["status"] = "bootstrap_required"
            state["error"] = "Runtime activated, but stable Host still needs the selected release"
            # A hot reload never changes hostCommit, so no pass can fix this: record the
            # operator-facing step in durable state, not just the report (#844).
            state["nextStep"] = (
                f"restart the stable Pi Host on {target['host']} so it loads release "
                f"{plan['revision']} (e.g. `herdr` restart / new terminal on that host), "
                "then resume this rollout"
            )
            return
    outcomes = state.setdefault("missions", {})
    for mission in missions:
        mission_id = _identifier(mission["id"])
        outcome = outcomes.setdefault(
            mission_id, {"baselineProgress": mission.get("lastMeaningfulProgressAt")}
        )
        if mission.get("operatorPaused") is True or mission["status"] in (
            "DONE",
            "COMPLETE",
            "COMPLETED",
            "CANCELED",
            "CANCELLED",
        ):
            outcome["status"] = "preserved"
            continue
        if mission.get("resumeEligible") is True or "resume:" + mission_id in state.get(
            "operations", {}
        ):
            if (
                type(mission.get("revision")) is not int
                or type(mission.get("resumptionGeneration")) is not int
            ):
                raise ValueError("missing mission ownership revision")
            receipt = _operation(
                plan,
                state,
                "resume:" + mission_id,
                "resume",
                {
                    "expectedCommit": plan["revision"],
                    "missionId": mission_id,
                    "expectedRevision": mission["revision"],
                    "expectedResumptionGeneration": mission["resumptionGeneration"],
                },
                transport,
                target,
                root,
                save,
            )
            outcome["receipt"] = receipt
            if receipt["status"] == "skipped":
                if _retryable_skip(receipt):
                    _archive_operation(state, "resume:" + mission_id)
                    outcome["status"] = "pending"
                else:
                    outcome["status"] = "blocked"
                    outcome["error"] = _receipt_reason(receipt)
                continue
            if receipt["status"] != "succeeded":
                outcome["status"] = "pending" if receipt["status"] == "running" else "blocked"
                continue
        progress = mission.get("lastMeaningfulProgressAt")
        waiting = mission.get("namedWait") or {}
        valid_wait = False
        try:
            next_action = datetime.fromisoformat(waiting["nextActionAt"].replace("Z", "+00:00"))
            deadline = waiting.get("deadline")
            deadline_at = (
                datetime.fromisoformat(deadline.replace("Z", "+00:00"))
                if deadline is not None
                else None
            )
            now = datetime.now(UTC)
            valid_wait = bool(
                waiting.get("action")
                and next_action > now
                and (deadline_at is None or now < deadline_at and next_action <= deadline_at)
            )
        except (KeyError, ValueError, TypeError, AttributeError):
            pass
        advanced = False
        try:
            current_progress = datetime.fromisoformat(progress.replace("Z", "+00:00"))
            baseline = outcome["baselineProgress"]
            advanced = current_progress.tzinfo is not None and (
                baseline is None
                or current_progress > datetime.fromisoformat(baseline.replace("Z", "+00:00"))
            )
        except (ValueError, TypeError, AttributeError):
            pass
        if advanced:
            outcome.update(status="progress_verified", evidence=progress)
        elif valid_wait:
            outcome.update(status="wait_verified", evidence=waiting)
        elif outcome.get("status") != "progress_verified":
            outcome["status"] = "awaiting_progress"
    if owned - present:
        state["status"] = "owned_mission_missing"
    elif any(m.get("status") == "blocked" for m in outcomes.values()):
        state["status"] = "blocked"
        state["error"] = "; ".join(
            m.get("error", "mission maintenance failed")
            for m in outcomes.values()
            if m.get("status") == "blocked"
        )
    else:
        state["status"] = (
            "complete"
            if all(
                m.get("status") in ("preserved", "progress_verified", "wait_verified")
                for m in outcomes.values()
            )
            else "awaiting_progress"
        )


_printable = fleet.printable_text


def _note_unreachable(state, note):
    state["lastUnreachableAt"] = datetime.now(UTC).isoformat()
    state["note"] = note[:500]


def _mark_ended(state, note):
    """The process exited: terminal and non-failing, but never a success."""
    state.pop("error", None)
    if state.get("status") == "ended":
        # Later passes keep the status it exited from and when it exited.
        state["note"] = note[:500]
        return
    state["lastStatus"] = state.get("status")
    state.update(status="ended", endedAt=datetime.now(UTC).isoformat(), note=note[:500])


def apply_rollout(store, rollout_id, *, transport=None, stage=None):
    transport = transport or PiTransport()
    stage = stage or fleet.stage_pi_runtime
    with store.lock():
        plan = store.read(rollout_id)
        if plan.get("status") == "abandoned":
            # Abandon is the operator's settle decision; acting anyway would reopen the
            # rollout without the selector ever seeing it (#844).
            raise ValueError("rollout is abandoned; plan a fresh one for the pinned revision")

        def save():
            store.write(plan)

        for host, host_state in plan["hosts"].items():
            target = host_state["target"]
            host_state.pop("error", None)
            host_state.pop("hostLevelError", None)
            host_state.pop("nextStep", None)
            host_state.pop("blockCode", None)
            try:
                if not host_state.get("sourceRoot"):
                    if inventory_targets(Path(plan["inventory"]), host) != [target]:
                        raise ValueError(
                            "inventory destination changed since planning; refusing staging"
                        )
                    report = stage(plan["revision"], host=host, inventory=Path(plan["inventory"]))
                    host_state["staging"] = report
                    save()
                    if report.get("ok") is not True and report.get("code") == DIRTY_RELEASE:
                        host_state.update(
                            status="blocked",
                            blockCode=DIRTY_RELEASE,
                            error=_printable(report.get("error") or "managed release is dirty")[:500],
                            nextStep=(
                                "inspect and commit or move the local changes in "
                                f"~/.local/share/herdr-engineering/pi/releases/{plan['revision']} "
                                "on the host, then re-run `herdr-eng fleet rollout apply`"
                            ),
                        )
                        continue
                    if report.get("ok") is not True:
                        host_state.update(
                            status="pending", error=report.get("error", "staging unavailable")
                        )
                        continue
                    root = report.get("sourceRoot", "")
                    if (
                        not isinstance(root, str)
                        or not root.startswith("/")
                        or not root.endswith(
                            "/.local/share/herdr-engineering/pi/releases/" + plan["revision"]
                        )
                        or ".." in Path(root).parts
                    ):
                        raise ValueError("invalid staged release path")
                    if report.get("revision") != plan["revision"] or report.get("host") != host:
                        raise ValueError("staging attestation mismatch")
                    host_state["sourceRoot"] = root
                    save()
                root = host_state["sourceRoot"]
                native = transport.native(target)
                if not isinstance(native, list):
                    raise ValueError("invalid native inventory")
                agents = [a for a in native if str(a.get("agent", "")).lower() == "pi"]
                rows = _rows(transport, target, root)
                identified = []
                coverage_errors = []
                unproven = {}
                for agent in agents:
                    try:
                        try:
                            session_id, proof = _conversation(agent), None
                        except ValueError:
                            session_id, proof = _foreground_identity(transport, target, agent, rows)
                        else:
                            if (
                                not _has_reachable_row(rows, session_id)
                                and _unreachable_kind(rows, session_id) != "transient"
                            ):
                                # The native reference may name a dead predecessor while a live
                                # Pi runs in this pane; settling it as ended would skip the reload.
                                # A transient miss keeps its previous status instead, so the
                                # remote proof is not even attempted for it. The proof is best
                                # effort here: only "no Pi process in the pane" lets the
                                # registration be treated as a husk; anything else leaves it
                                # unproven, so it is retried and never settles as ended.
                                try:
                                    session_id, proof = _foreground_identity(
                                        transport, target, agent, rows
                                    )
                                except NoProcessInPane:
                                    pass
                                except (
                                    ValueError,
                                    KeyError,
                                    TypeError,
                                    ConnectionError,
                                    OSError,
                                    subprocess.SubprocessError,
                                ) as exc:
                                    unproven[session_id] = _printable(str(exc))[:500]
                        identified.append((agent, session_id, proof))
                    except (
                        ValueError,
                        ConnectionError,
                        OSError,
                        subprocess.SubprocessError,
                    ) as exc:
                        coverage_errors.append(
                            {
                                "terminalId": agent.get("terminal_id"),
                                "error": "native conversation identity unverified: "
                                + str(exc)[:500],
                            }
                        )
                host_state["coverageErrors"] = coverage_errors
                identities = [session_id for _, session_id, _ in identified]
                if len(identities) != len(set(identities)):
                    raise ValueError("ambiguous native conversation identity")
                # A retired husk is expected to leave the native inventory; its absence is the
                # settled end state, not a fresh blocker no later pass could ever clear (#798 review).
                # An ended session (process exited) is likewise settled.
                settled_ids = {
                    session_id
                    for session_id, state in host_state["sessions"].items()
                    if state.get("status") in ("retired", "ended")
                }
                missing_ids = sorted(set(host_state["sessions"]) - set(identities) - settled_ids)
                lost = False
                for session_id in missing_ids:
                    state = host_state["sessions"][session_id]
                    if any(
                        r.get("reachable") is True
                        and r["descriptor"].get("sessionId") == session_id
                        for r in rows
                    ):
                        lost = True
                    elif _unreachable_kind(rows, session_id) == "transient":
                        _note_unreachable(state, f"session {session_id} did not answer the list")
                    else:
                        _mark_ended(state, "gone from the native inventory and the session list")
                if lost:
                    coverage_errors.append(
                        {"error": "previously discovered session is missing from native inventory"}
                    )
                session_errors = [error["error"] for error in coverage_errors]
                # Host-level reasons (coverage, ambiguity, a missing session) are recorded apart from
                # per-session ones, so settling a session can never be mistaken for settling them.
                host_level_errors = list(session_errors)
                for agent, session_id, identity_proof in identified:
                    state = host_state["sessions"].setdefault(
                        session_id,
                        {"sessionId": session_id, "native": agent, "status": "discovered"},
                    )
                    if session_id in unproven:
                        # A dead registration whose pane we could not inspect: keep the status,
                        # note why, and retry next pass. Never end it, never complete the host.
                        _note_unreachable(
                            state,
                            "native registration has no live row and the pane's foreground "
                            "could not be proved: " + unproven[session_id],
                        )
                        if state.get("status") == "discovered":
                            state["status"] = "pending"
                        save()
                        continue
                    previous_error = state.get("error")
                    if state.get("status") != "retired":
                        # A retired session keeps the refusal that justified retiring it.
                        state.pop("error", None)
                        state.pop("blockReason", None)
                        state.pop("note", None)
                    if identity_proof is not None:
                        state["identityProof"] = identity_proof
                    try:
                        descriptor, _ = _live_with_retry(
                            transport, target, root, session_id, rows=rows
                        )
                        if state.get("status") == "ended":
                            # The conversation answers again, possibly in a new process on an
                            # old runtime. Nothing per-process carries over (receipts, prepared,
                            # loaded, missions, hostAcceptance); only the history does, including
                            # the missions a release retired.
                            history = [
                                *state.get("previousIncarnations", []),
                                {
                                    key: state.get(key)
                                    for key in ("pid", "instanceId", "endedAt", "lastStatus")
                                },
                            ]
                            keep = ("sessionId", "native", "identityProof", "retiredMissions")
                            for key in [k for k in state if k not in keep]:
                                del state[key]
                            state.update(
                                status="discovered",
                                pid=descriptor["pid"],
                                instanceId=descriptor["instanceId"],
                                previousIncarnations=history,
                            )
                        if "pid" not in state or state.get("status") == "retired":
                            # `_live` only returns a descriptor with a real identity, so for a
                            # retired husk these replace the stale values.
                            state.update(pid=descriptor["pid"], instanceId=descriptor["instanceId"])
                        if state.get("status") == "retired":
                            state.pop("error", None)
                            state.pop("blockReason", None)
                            # The identity resolved after the operator retired the registration,
                            # so the retirement was wrong: pick the session back up and say so.
                            state["unretiredAt"] = datetime.now(UTC).isoformat()
                            state["status"] = "discovered"
                            host_state["retiredSessions"] = [
                                entry
                                for entry in host_state.get("retiredSessions", [])
                                if entry.get("sessionId") != session_id
                            ]
                        save()
                        _session(plan, state, transport, target, root, save)
                    except (ConnectionError, OSError, subprocess.SubprocessError) as exc:
                        state.pop("blockReason", None)
                        state.update(status="pending", error=str(exc)[:500])
                    except SessionGone as exc:
                        state.pop("blockReason", None)
                        _mark_ended(state, str(exc))
                    except TransientlyUnreachable as exc:
                        # Never block on a missed reply: keep the previous status and error.
                        if previous_error is not None and state.get("status") != "retired":
                            state["error"] = previous_error
                        if state.get("status") == "discovered":
                            state["status"] = "pending"
                        _note_unreachable(state, str(exc))
                    except MissingInstanceIdentity as exc:
                        # A retired registration stays retired and stays out of the blocking set:
                        # the operator settled it, and the evidence stays in the report.
                        if state.get("status") == "retired":
                            coverage_errors.append(
                                {
                                    "error": f"retired identity-less registration {session_id} "
                                    "is still present and still has no instance identity"
                                }
                            )
                        else:
                            state.update(
                                status="blocked",
                                error=str(exc)[:500],
                                blockReason=_BLOCK_IDENTITY_MISSING,
                            )
                            session_errors.append(str(exc)[:500])
                    except (ValueError, TypeError, KeyError) as exc:
                        # Any other block replaces the reason too: a stale identity_missing here
                        # would let retire_identityless settle a real disagreement as a husk.
                        state.pop("blockReason", None)
                        state.update(status="blocked", error=str(exc)[:500])
                        session_errors.append(str(exc)[:500])
                    finally:
                        save()
                host_state["retiredSessions"] = [
                    {
                        "sessionId": s.get("sessionId"),
                        "pid": s.get("pid"),
                        "terminalId": (s.get("native") or {}).get("terminal_id"),
                        "error": s.get("error"),
                        "retiredAt": s.get("retiredAt"),
                        "settledBy": s.get("settledBy"),
                    }
                    for s in host_state["sessions"].values()
                    if s.get("status") == "retired"
                ]
                nothing_to_do = not agents and not host_state["sessions"] and not session_errors
                if nothing_to_do and any(
                    r.get("reachable") is True or r.get("error") != _PROCESS_GONE for r in rows
                ):
                    # A Pi outside a herdr pane, or one herdr never tagged 'pi', answers on its
                    # control socket yet is absent from the native inventory: it may still be
                    # on the old revision, so "nothing to reload" cannot be claimed. A row counts as absent
                    # only when its process is provably gone; an unresponsive one may be alive.
                    raise ValueError("no native Pi sessions; expected coverage unverified")
                if nothing_to_do:
                    host_state["statusReason"] = (
                        "no Pi sessions on host; release staged, nothing to reload"
                    )
                else:
                    host_state.pop("statusReason", None)
                host_state["status"] = (
                    "blocked"
                    if session_errors
                    or any(s["status"] == "blocked" for s in host_state["sessions"].values())
                    else "complete"
                    if nothing_to_do
                    or host_state["sessions"]
                    and all(
                        s["status"] in ("complete", "retired", "ended")
                        for s in host_state["sessions"].values()
                    )
                    else "pending"
                )
                host_state["endedSessions"] = sorted(
                    sid for sid, s in host_state["sessions"].items() if s.get("status") == "ended"
                )
                if host_level_errors:
                    host_state["hostLevelError"] = "; ".join(host_level_errors)[:1000]
                else:
                    host_state.pop("hostLevelError", None)
                if session_errors:
                    host_state["error"] = "; ".join(session_errors)[:1000]
            except (ConnectionError, OSError, subprocess.SubprocessError) as exc:
                host_state.update(status="pending", error=str(exc)[:500])
            except (ValueError, TypeError, KeyError) as exc:
                host_state.update(
                    status="blocked", error=str(exc)[:500], hostLevelError=str(exc)[:500]
                )
            finally:
                save()
        plan["status"] = (
            "complete"
            if all(h["status"] == "complete" for h in plan["hosts"].values())
            else "pending"
        )
        save()
        return plan


# The typed refusal names this marker; it is what makes a blocked session settle-able, so the
# settlement and the refusal must agree on the text rather than each carrying its own copy.
_IDENTITY_MISSING_MARKER = "no instanceId to act on"
# Typed reason recorded on the session when the identity refusal is raised, so settling does not
# depend on a message surviving truncation or being joined into a longer string.
_BLOCK_IDENTITY_MISSING = "identity_missing"


def retire_identityless(store, rollout_id, *, settled_by="operator"):
    """Settle registrations a rollout can never act on, keeping the evidence in the report (#779).

    A session whose registration carries no instance identity blocks its host permanently:
    no pass can manufacture an identity for it, and `--max-passes` only repeats the same
    refusal. Refusing to act is correct; being un-recoverable by design is not, so this is the
    supported way for an operator to say "that registration is dead, stop waiting on it".

    Only sessions blocked on a *missing* identity are retired. An ambiguous or conflicting one
    stays blocked -- that is a real disagreement, not a stale husk. A retired session is picked
    back up automatically by the next pass if its identity ever resolves.

    A settled rollout is settled: like apply and run, retiring refuses an abandoned plan
    rather than silently reopening it and handing it back to the nightly driver.
    """
    with store.lock():
        plan = store.read(rollout_id)
        if plan.get("status") == "abandoned":
            raise ValueError("an abandoned rollout is settled; it cannot be retired")
        retired, still_blocked = [], []
        for host, host_state in (plan.get("hosts") or {}).items():
            sessions = host_state.get("sessions") or {}
            for session_id, state in sessions.items():
                error = str(state.get("error") or "")
                # Only the typed refusal is settle-able. A plain "identity missing or ambiguous"
                # may be a genuine disagreement between two live registrations, which is never a
                # stale husk and must stay blocked.
                # Plans written before blockReason existed fall back to the refusal text.
                identity_missing = (
                    state.get("blockReason") == _BLOCK_IDENTITY_MISSING
                    or _IDENTITY_MISSING_MARKER in error
                )
                if state.get("status") != "blocked" or not identity_missing:
                    if state.get("status") == "blocked":
                        still_blocked.append(f"{host}/{session_id}")
                    continue
                state["status"] = "retired"
                state["retiredAt"] = datetime.now(UTC).isoformat()
                state["settledBy"] = settled_by
                retired.append(
                    {
                        "host": host,
                        "sessionId": session_id,
                        "pid": state.get("pid"),
                        "terminalId": (state.get("native") or {}).get("terminal_id"),
                        "error": error[:500],
                        "retiredAt": state["retiredAt"],
                    }
                )
            blocking = [s for s in sessions.values() if s.get("status") == "blocked"]
            host_state["retiredSessions"] = [
                {
                    "sessionId": s.get("sessionId"),
                    "pid": s.get("pid"),
                    "terminalId": (s.get("native") or {}).get("terminal_id"),
                    "error": s.get("error"),
                    "retiredAt": s.get("retiredAt"),
                    "settledBy": s.get("settledBy"),
                }
                for s in sessions.values()
                if s.get("status") == "retired"
            ]
            # Only hosts this command actually settled something on are recomputed. Their
            # host-level reasons (unverified native coverage, ambiguous native identity, a
            # missing discovered session) were recorded separately by apply_rollout and are never
            # this command's to clear (#798 review).
            if any(entry["host"] == host for entry in retired):
                host_level = str(host_state.get("hostLevelError") or "")
                if host_level:
                    host_state["error"] = host_level
                else:
                    host_state.pop("error", None)
                host_state["status"] = (
                    "blocked"
                    if blocking or host_level
                    else "complete"
                    if sessions
                    and all(
                        s.get("status") in ("complete", "retired", "ended")
                        for s in sessions.values()
                    )
                    else "pending"
                )
        plan["status"] = (
            "complete"
            if plan.get("hosts")
            and all(h.get("status") == "complete" for h in plan["hosts"].values())
            else "pending"
        )
        store.write(plan)
        return {
            "ok": True,
            "rolloutId": rollout_id,
            "retired": retired,
            "stillBlocked": still_blocked,
            "blockedHosts": [
                h for h, hs in (plan.get("hosts") or {}).items() if hs.get("status") == "blocked"
            ],
            "status": plan["status"],
            "note": "retired sessions are recorded in each host's retiredSessions and are "
            "picked back up if their identity resolves",
        }


#: Typed staging error code for a modified managed release (see ansible/files/stage-release.py).
DIRTY_RELEASE = "managed_release_dirty"


def _offline_failure(state):
    """Offline is decided from the return code and error text the controller itself recorded.

    Playbook stdout/stderr is never searched: every Ansible recap contains `unreachable=0`,
    so a substring match made every Ansible-staged host look offline. The phrases below are
    whole ssh transport messages, none of which is a substring of that recap. A dirty-release
    block is excluded outright: its text carries remote file names.
    """
    if state.get("blockCode") == DIRTY_RELEASE:
        # Its error text embeds file names from the remote host: untrusted, never evidence.
        return False
    staging = state.get("staging") or {}
    evidence = " ".join(
        str(value) for value in (state.get("error", ""), staging.get("error", ""))
    ).lower()
    return staging.get("rc") in (4, 124, 255) or any(
        marker in evidence
        for marker in (
            "offline",
            "timed out",
            "connection refused",
            "no route to host",
            "network is unreachable",
            "host is unreachable",
            "connection timed out",
            "could not resolve hostname",
            "control transport failed (exit 255)",
        )
    )


def _automatic_blocker(plan):
    for host, host_state in plan["hosts"].items():
        if host_state["status"] == "blocked":
            return f"{host}: {host_state.get('error', 'host requires operator attention')}"
        if host_state.get("error") and not _offline_failure(host_state):
            return f"{host}: {host_state['error']}"
        for session_id, session in host_state["sessions"].items():
            if session["status"] in ("retired", "ended"):
                # Settled (by the operator, or the process exited): terminal for the runner,
                # evidence kept in the report.
                continue
            if session["status"] not in ("complete", "pending", "awaiting_progress", "discovered"):
                return f"{host}/{session_id}: {session['status']}: {session.get('error', 'operator attention required')}"
            if session.get("error") and not _offline_failure(session):
                return f"{host}/{session_id}: {session['error']}"
    return None


def _progress_signature(plan):
    # Attempts, archived busy receipts and fresh operation IDs are not progress.
    evidence = {}
    for host, state in plan["hosts"].items():
        evidence[host] = {
            "status": state["status"],
            "error": state.get("error"),
            "coverage": state.get("coverageErrors"),
            "sessions": {
                session_id: {
                    "status": session["status"],
                    "error": session.get("error"),
                    "loaded": session.get("loaded"),
                    "missions": {
                        mission_id: {
                            key: mission.get(key) for key in ("status", "error", "evidence")
                        }
                        for mission_id, mission in session.get("missions", {}).items()
                    },
                }
                for session_id, session in state["sessions"].items()
            },
        }
    return hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()


def _online_stall_budget(plan, previous, limit):
    budgets = dict(previous.get("onlineProgress", {}))
    stalled = None
    for host, host_state in plan["hosts"].items():
        if _offline_failure(host_state):
            continue
        for session_id, session in host_state["sessions"].items():
            key = host + "/" + session_id
            if session["status"] in ("complete", "retired", "ended"):
                budgets.pop(key, None)
                continue
            if _offline_failure(session):
                continue
            # Isolate this session so sibling progress cannot conceal its stall.
            signature = _progress_signature(
                {
                    "hosts": {
                        host: {
                            "status": "online",
                            "sessions": {session_id: session},
                        }
                    }
                }
            )
            prior = budgets.get(key, {})
            unchanged = (
                prior.get("unchangedPasses", 0) + 1 if prior.get("signature") == signature else 0
            )
            budgets[key] = {"signature": signature, "unchangedPasses": unchanged}
            if unchanged >= limit and stalled is None:
                stalled = f"{key}: no meaningful progress for {unchanged} unchanged online passes; review required"
    return budgets, stalled


def run_rollout(
    store,
    rollout_id,
    *,
    interval_seconds=30,
    max_passes=None,
    max_unchanged_online_passes=8,
    reconcile=None,
    sleep=None,
    now=None,
):
    """Reconcile one pinned rollout unattended; never select or create a release.

    The runner lock spans sleeps, while each pass retains apply's short state lock.
    Durable evidence/backoff survives controller restart. Terminal attention stops
    are explicit; unreachable hosts keep retrying with a capped delay.
    """
    if (
        type(interval_seconds) not in (int, float)
        or not math.isfinite(interval_seconds)
        or not 1 <= interval_seconds <= 3600
    ):
        raise ValueError("interval-seconds must be between 1 and 3600")
    if max_passes is not None and (type(max_passes) is not int or max_passes < 1):
        raise ValueError("max-passes must be a positive integer")
    if type(max_unchanged_online_passes) is not int or not 1 <= max_unchanged_online_passes <= 1000:
        raise ValueError("max-unchanged-online-passes must be an integer between 1 and 1000")
    reconcile = reconcile or apply_rollout
    sleep = sleep or time.sleep
    now = now or (lambda: datetime.now(UTC))
    cap = max(300, interval_seconds)

    def record(**fields):
        with store.lock():
            latest = store.read(rollout_id)
            latest.setdefault("runner", {}).update(fields)
            store.write(latest)
            return latest

    with store.lock(runner_id=rollout_id):
        plan = store.read(rollout_id)
        if plan.get("status") == "abandoned":
            raise ValueError("rollout is abandoned; plan a fresh one for the pinned revision")
        passes = 0
        try:
            previous = plan.get("runner", {})
            if previous.get("nextAttemptAt"):
                remaining = (
                    datetime.fromisoformat(previous["nextAttemptAt"]) - now()
                ).total_seconds()
                if remaining > 0:
                    sleep(min(remaining, cap))
            record(
                status="running",
                reason=None,
                startedAt=now().isoformat(),
                intervalSeconds=interval_seconds,
                maxUnchangedOnlinePasses=max_unchanged_online_passes,
            )
            while True:
                plan = reconcile(store, rollout_id)
                passes += 1
                previous = plan.get("runner", {})
                signature = _progress_signature(plan)
                unchanged = (
                    previous.get("unchangedPasses", 0) + 1
                    if signature == previous.get("signature")
                    else 0
                )
                delay = min(cap, interval_seconds * 2 ** min(unchanged, 12))
                blocker = _automatic_blocker(plan)
                online_budgets, stall = _online_stall_budget(
                    plan, previous, max_unchanged_online_passes
                )
                status = (
                    "complete"
                    if plan["status"] == "complete"
                    else "blocked"
                    if blocker
                    else "stalled"
                    if stall
                    else "max_passes"
                    if max_passes is not None and passes >= max_passes
                    else "running"
                )
                plan = record(
                    status=status,
                    reason=blocker or stall,
                    onlineProgress=online_budgets,
                    passes=previous.get("passes", 0) + 1,
                    signature=signature,
                    unchangedPasses=unchanged,
                    lastPassAt=now().isoformat(),
                    nextAttemptAt=(now() + timedelta(seconds=delay)).isoformat()
                    if status in ("running", "max_passes")
                    else None,
                )
                if status != "running":
                    return plan
                sleep(delay)
        except KeyboardInterrupt:
            return record(
                status="interrupted",
                reason="interrupted; existing release and operation IDs retained",
            )
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            return record(status="blocked", reason=str(exc)[:1000], nextAttemptAt=None)
