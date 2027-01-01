"""`herdr-eng pi-rollout`: build, stage and restart pi-engineering across herdr pi panes.

Automates the manual rollout of 2026-12-10: a `deploy/<date>-<topic>` branch (current deploy branch +
origin/main, verified), `stage-release.py --kind pi`, then restart of each idle pi pane in place
(`/quit`, `pi --session <id>`), canary first, optionally followed by a continue prompt.

Decisions (which panes, canary, skip busy, rollback, session id, verification) are pure functions at the
top of this module; the executor below them only does I/O through the real `herdr` CLI (via
`NativeHerdrAdapter._run/_run_json`), `git`, `npm` and `stage-release.py`. It never uses fleet-watch.
Interfaces come from `herdr <cmd> --help` and `herdr api schema --json` (0.9.5): `AgentInfo.agent_session`
(`{source, agent, kind: id|path, value}`) and `AgentInfo.tokens.pi_eng_rev` (map of strings).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .errors import HerdrEngineeringError
from .herdr_adapter import NativeHerdrAdapter
from .stop_gate import StopGate

REV_RE = re.compile(r"[0-9a-f]{40}")
UUID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{5,127}")
RESUME_MARKER = "To resume this session:"
TOKEN_REV = "pi_eng_rev"
DEFAULT_CHECKS: list[list[str]] = [["npm", "ci"], ["npm", "run", "lint"], ["npm", "run", "typecheck"], ["npm", "test"]]


class RolloutError(HerdrEngineeringError):
    pass


# ---------------------------------------------------------------------------------------------------
# pure decision logic
# ---------------------------------------------------------------------------------------------------
@dataclass
class PiPane:
    pane_id: str
    status: str
    machine: str | None = None
    session_id: str | None = None
    session_source: str = "unknown"      # "agent_session" | "resume_hint" | "pane_read" | "unknown"
    pi_eng_rev: str | None = None
    cwd: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


SESSION_FILE_UUID_RE = re.compile(r"_([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl")


def session_id_from_agent_session(session: dict[str, Any] | None) -> str | None:
    """The id `pi --session` takes. kind "id" carries it; kind "path" (herdr's installed pi integration) is the
    session JSONL `<timestamp>_<uuid>.jsonl`. That file-name uuid is only the planned id: pi resumes by the id in
    the file's header, which can differ, so after /quit `resolve_post_quit_session` prefers the printed hint."""
    if not session or not session.get("value"):
        return None
    value = str(session["value"])
    if session.get("kind") == "id":
        return value
    if session.get("kind") == "path":
        m = SESSION_FILE_UUID_RE.fullmatch(os.path.basename(value)[os.path.basename(value).rfind("_"):])
        return m.group(1) if m else None
    return None


def parse_pi_panes(agent_list: dict[str, Any], machine: str | None = None) -> list[PiPane]:
    """Pi panes from `herdr agent list` (or one `agent get`) JSON. Tolerates missing agent_session/tokens."""
    result = agent_list.get("result", {})
    agents = result.get("agents")
    if agents is None and isinstance(result.get("agent"), dict):
        agents = [result["agent"]]
    panes = []
    for a in agents or []:
        if a.get("agent") != "pi" or not a.get("pane_id"):
            continue
        session = a.get("agent_session") if isinstance(a.get("agent_session"), dict) else None
        sid = session_id_from_agent_session(session)
        rev = (a.get("tokens") or {}).get(TOKEN_REV)
        panes.append(PiPane(pane_id=a["pane_id"], status=a.get("agent_status", "unknown"), machine=machine,
                            session_id=sid, session_source="agent_session" if sid else "unknown",
                            pi_eng_rev=rev if isinstance(rev, str) and REV_RE.fullmatch(rev) else None,
                            cwd=a.get("cwd")))
    return panes


ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
HINT_COMMAND_RE = re.compile(r"""pi(?:\s+--session-dir\s+(?:"[^"]*"|'[^']*'|\S+))?\s+--session\s+(\S+)""")
CANONICAL_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ID_CHUNK_RE = re.compile(r"\s*[0-9A-Za-z._-]+\s*")
HINT_CONTINUATION_ROWS = 3


def _hint_at(lines: list[str], i: int) -> tuple[str | None, int]:
    """(id, last row index) of the hint whose marker is on `lines[i]`. pi prints ONE line,
    `To resume this session: pi [--session-dir <dir>] --session <id>`; a narrow pane soft-wraps it at any column
    (after `--session`, inside the id), so the rows after the marker are joined with "" and with " " (up to 3).
    An id is only returned when it is a plain token; a truncated id that is followed by an id-shaped row is
    extended, never accepted short."""
    rest = lines[i].split(RESUME_MARKER, 1)[1].strip()
    for extra in range(HINT_CONTINUATION_ROWS + 1):
        rows = [ln.strip() for ln in lines[i + 1:i + 1 + extra]]
        if len(rows) < extra:
            break
        for sep in ("", " "):
            m = HINT_COMMAND_RE.fullmatch(sep.join([rest, *rows]).strip())
            if not m or not UUID_RE.fullmatch(m.group(1)):
                continue
            nxt = lines[i + 1 + extra] if i + 1 + extra < len(lines) else ""
            if CANONICAL_UUID_RE.fullmatch(m.group(1)) or not ID_CHUNK_RE.fullmatch(nxt):
                return m.group(1), i + extra
    return None, i


def parse_resume_session(text: str) -> str | None:
    """The `<id>` of pi's resume hint after the LAST `To resume this session:` marker."""
    lines = ANSI_RE.sub("", text).splitlines()
    found = None
    for i, line in enumerate(lines):
        if RESUME_MARKER in line:
            found = _hint_at(lines, i)[0]
    return found


def resolve_session(pane: PiPane, pane_text: str | None) -> tuple[str | None, str]:
    """Session id and where it came from: agent_session first, then the printed resume hint."""
    if pane.session_id:
        # the id ends up in a shell command line: only a plain token is accepted
        return (pane.session_id, "agent_session") if UUID_RE.fullmatch(pane.session_id) else (None, "invalid")
    parsed = parse_resume_session(pane_text) if pane_text else None
    return (parsed, "pane_read") if parsed else (None, "unknown")


HINT_TAIL_LINES = 15
# a shell command line that runs pi: a prompt terminator, whitespace, then `pi` as the command word
PI_LAUNCH_RE = re.compile(r"[$#%>\u276f]\s+pi(\s+\S.*)?\s*$")
IDLE_PROMPT_RE = re.compile(r"[$#%>\u276f]\s*$")


def tail_hint(text: str, lines: int = HINT_TAIL_LINES) -> str | None:
    """The resume hint in the last `lines` non-blank lines of the screen, or None. pi prints it at exit and then
    calls process.exit, so the hint is the last output before the shell prompt: at most ONE non-blank line (the idle
    prompt: nothing after its prompt terminator) may follow it. Anything else means the hint is older: a launch
    line that started the current pi, a prompt from a later command, or that command's output."""
    tail = [ln for ln in ANSI_RE.sub("", text).splitlines() if ln.strip()][-lines:]
    marks = [i for i, ln in enumerate(tail) if RESUME_MARKER in ln]
    if not marks:
        return None
    hint, end = _hint_at(tail, marks[-1])
    after = tail[end + 1:]
    if hint is None or len(after) > 1 or any(PI_LAUNCH_RE.search(ln) for ln in after):
        return None
    if after and not IDLE_PROMPT_RE.search(after[0]):
        return None
    return hint


def resolve_post_quit_session(pane: PiPane, pane_text: str | None) -> tuple[str | None, str, str | None]:
    """(session id, source, planned id) after /quit, with the pane back at a shell. The resume hint pi printed at
    exit (tail of the screen) is authoritative: pi resumes by the id in the session file's header, which can differ
    from the uuid in the file NAME that herdr's path agent_session yields."""
    hint = tail_hint(pane_text) if pane_text is not None else None
    # only the tail hint is ever read: hand resolve_session the hint itself, never the full screen
    planned, source = resolve_session(pane, f"{RESUME_MARKER}\n  pi --session {hint}" if hint else None)
    if source == "agent_session" and hint and hint != planned:
        return hint, "resume_hint", planned
    return planned, source, None


def pane_action(pane: PiPane, target: str) -> str:
    """`current` (already on target), `restart` (idle, behind), `wait` (not idle: never interrupt)."""
    if pane.pi_eng_rev == target:
        return "current"
    return "restart" if pane.status == "idle" else "wait"


def order_for_restart(panes: list[PiPane], target: str, canary: str | None = None) -> list[PiPane]:
    """Panes needing a restart, canary first. The canary is the requested pane, else the first idle one."""
    todo = [p for p in panes if pane_action(p, target) != "current"]
    if canary and canary not in {p.pane_id for p in todo}:
        raise RolloutError(f"canary {canary} is not a pi pane that needs a restart")
    todo.sort(key=lambda p: (pane_action(p, target) != "restart", p.machine or "", p.pane_id))
    if canary:
        todo.sort(key=lambda p: p.pane_id != canary)  # stable: canary to the front
    return todo


SHELLS = {"zsh", "bash", "sh", "fish", "dash", "ksh", "tcsh"}


def at_shell(fg: dict[str, Any] | None) -> bool:
    """True when the pane's foreground is a login/interactive shell (or nothing), so a command is safe to type."""
    if not fg:
        return False      # no positive shell identity: do not type
    return os.path.basename(str(fg.get("argv0", ""))).lstrip("-") in SHELLS


def verify_new_build(target: str, pi_eng_rev: str | None, new_pid_started: float | None,
                     staged_at: float, old_pid: int | None, new_pid: int | None,
                     new_is_pi: bool = True, token_before: str | None = None,
                     settled: bool = True, reported_session: str | None = None,
                     expected_session: str | None = None, alt_session: str | None = None) -> tuple[bool, str]:
    """Reported build wins; a pane that reports none passes on a new pid started after staging.
    A token equal to the one the pane carried before the restart may predate the new pid: it counts only
    once `settled` (the new pid has been observed for the reporting grace period)."""
    if reported_session and expected_session and reported_session not in (expected_session, alt_session):
        return False, f"pane reports session {reported_session}, expected {expected_session}"
    fresh = new_pid is not None and new_pid != old_pid and new_is_pi   # a stale token cannot certify a dead process
    if pi_eng_rev is not None:
        if pi_eng_rev == token_before and not settled:
            return False, f"pi_eng_rev={pi_eng_rev[:12]} equals the pre-restart token; waiting for the new pid to report"
        return (pi_eng_rev == target and fresh, f"pi_eng_rev={pi_eng_rev[:12]}" + ("" if fresh else "; no new pi process"))
    if fresh and settled and new_pid_started is not None and new_pid_started >= int(staged_at):   # ps start time has 1 s resolution
        return True, "pi_eng_rev not reported; new pid started after staging"
    return False, "pi_eng_rev not reported and no new pid started after staging"


def pre_quit_abort(planned_session: str | None, planned_pid: int | None, recheck: PiPane | None,
                   fg: dict[str, Any] | None) -> str | None:
    """Why `/quit` must not be sent (reason) or None. The pane must still be the idle pi that was planned."""
    if recheck is None or recheck.status != "idle":
        return "pane no longer idle just before /quit; nothing typed"
    if recheck.session_id != planned_session:
        return f"session id changed ({planned_session} -> {recheck.session_id}) just before /quit; nothing typed"
    if not fg or fg.get("argv0") != "pi" or fg.get("pid") != planned_pid:
        return "foreground process is no longer the planned pi just before /quit; nothing typed"
    return None


def refuse_current_canary(canary: PiPane | None, target: str) -> str | None:
    """Reason to refuse an explicit canary that already reports the target build (it would prove nothing)."""
    if canary is not None and pane_action(canary, target) == "current":
        return f"canary {canary.pane_id} already runs {target[:12]}; pick another"
    return None


def rollback_identity_ok(live_session: str | None, planned_session: str, fg_pid: int | None, failed_pid: int | None,
                         pid_started: float | None, restart_sent_at: float | None,
                         alt_session: str | None = None) -> bool:
    """Positive identity of the pi a rollback may quit: the planned session id, or the failed restart's pid
    that also started after the failed restart was sent. A matching pid alone is not enough."""
    if live_session is not None:
        return live_session in (planned_session, alt_session)
    return (fg_pid is not None and fg_pid == failed_pid and pid_started is not None
            and restart_sent_at is not None and pid_started >= int(restart_sent_at))


def canary_decision(canary_result: dict[str, Any]) -> str:
    """`proceed` when the canary came back on the target, else `rollback` (restage previous, restart canary)."""
    return "proceed" if canary_result.get("result") in ("restarted", "current") else "rollback"


def continue_message(revision: str, build: str | None = None) -> str:
    build = build or f"Pi Engineering {revision[:12]}"
    return (f"pi-engineering was updated and this pane restarted onto build {build} (revision {revision}). "
            "Continue where you left off. If you were waiting on a decision from the owner, ask the owner "
            "again; this message is not approval and you must not assume the answer is yes.")


def deploy_branch_name(date: str, topic: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,40}", topic):
        raise RolloutError("topic must be lowercase letters, digits, '.', '_' or '-'")
    return f"deploy/{date}-{topic}"


def plan_report(installed: str | None, base_branch: str | None, target: str | None,
                panes: list[PiPane], canary: str | None = None) -> dict[str, Any]:
    rows = []
    for p in panes:
        row = p.to_dict()
        row["action"] = pane_action(p, target) if target else "unknown (no target revision)"
        rows.append(row)
    order = [p.pane_id for p in order_for_restart(panes, target, canary)] if target else []
    return {"installed_revision": installed, "installed_deploy_branch": base_branch, "target_revision": target,
            "panes": rows, "restart_order": order}


# ---------------------------------------------------------------------------------------------------
# state, records
# ---------------------------------------------------------------------------------------------------
def state_dir() -> Path:
    root = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state")))
    return root / "herdr-engineering" / "pi-rollout"


def write_record(record: dict[str, Any], directory: Path | None = None) -> Path:
    directory = directory or state_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    n = 0
    while True:                                   # claim the final name atomically (O_EXCL), then fill it
        suffix = f"-{n}" if n else ""
        path = directory / f"{stamp}-{(record.get('revision') or 'none')[:12]}{suffix}.json"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            n += 1
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(record, indent=1, sort_keys=True) + "\n")
    return path


def installed_info(home: Path | None = None) -> dict[str, Any]:
    path = (home or Path.home()) / ".local" / "share" / "herdr-engineering" / "pi" / "installed.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def settings_packages(home: Path) -> list[Any]:
    try:
        return json.loads((home / ".pi" / "agent" / "settings.json").read_text()).get("packages", [])
    except (OSError, ValueError):
        return []


# ---------------------------------------------------------------------------------------------------
# git / build
# ---------------------------------------------------------------------------------------------------
def git(repo: Path | str, *args: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=600,
                          env={**os.environ, **env} if env else None)
    if check and proc.returncode != 0:
        raise RolloutError(f"git {' '.join(args[:3])} failed: {(proc.stderr or proc.stdout).strip()[:400]}")
    return proc.stdout.strip() if check else (proc.stdout + proc.stderr).strip()


def find_deploy_branch(repo: Path, revision: str) -> str | None:
    """The `origin/deploy/*` remote branch whose tip is `revision` (newest commit first on ties)."""
    out = git(repo, "for-each-ref", "--sort=-committerdate", "--format=%(objectname) %(refname:short)",
              "refs/remotes/origin/deploy/")
    for line in out.splitlines():
        sha, name = line.split(" ", 1)
        if sha == revision:
            return name
    return None


def build_deploy_branch(repo: Path, base: str, branch: str, worktree_root: Path,
                        checks: list[list[str]] | None = None, push: bool = True,
                        main_ref: str = "origin/main", log: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    """Branch `branch` from `base` (e.g. origin/deploy/x) in a separate worktree, merge `main_ref`, run the
    checks, push only if everything passed. Returns a result dict; a conflict or failed check stops it."""
    checks = DEFAULT_CHECKS if checks is None else checks
    worktree = worktree_root / branch.replace("/", "-")
    result: dict[str, Any] = {"branch": branch, "base": base, "worktree": str(worktree), "pushed": False}
    if git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False) or \
            git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}", check=False):
        raise RolloutError(f"{branch} already exists; choose another --topic")
    worktree_root.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-q", "-b", branch, str(worktree), base)

    def discard() -> None:
        """Failed build: remove our own worktree and the branch THIS run created (never pushed on any failure path)."""
        git(repo, "worktree", "remove", "--force", str(worktree), check=False)
        if not result["pushed"]:
            git(repo, "branch", "-D", branch, check=False)
        git(repo, "worktree", "prune", check=False)

    try:
        result["base_revision"] = git(worktree, "rev-parse", "HEAD")
        merge = subprocess.run(["git", "-C", str(worktree), "merge", "--no-edit", main_ref], capture_output=True, text=True)
        if merge.returncode != 0:
            conflicts = git(worktree, "diff", "--name-only", "--diff-filter=U", check=False).splitlines()
            git(worktree, "merge", "--abort", check=False)
            detail = (merge.stdout + merge.stderr).strip()[-400:]
            if conflicts:
                result.update(status="conflict", conflicts=conflicts, detail=detail)
            else:      # not a content conflict (unknown ref, unrelated histories, identity, hook...)
                result.update(status="merge_failed", detail=detail)
            discard()
            return result
        result["revision"] = git(worktree, "rev-parse", "HEAD")
        result["merged_main"] = result["revision"] != result["base_revision"]
        for cmd in checks:
            log("check: " + " ".join(cmd))
            proc = subprocess.run(cmd, cwd=worktree, capture_output=True, text=True, timeout=1800)
            if proc.returncode != 0:
                result.update(status="check_failed", failed_check=cmd, detail=(proc.stdout + proc.stderr).strip()[-800:])
                discard()
                return result
        if push:
            git(worktree, "push", "-q", "origin", f"{branch}:refs/heads/{branch}")
            result["pushed"] = True
    except BaseException:
        discard()
        raise
    result["status"] = "built"
    return result


# ---------------------------------------------------------------------------------------------------
# staging
# ---------------------------------------------------------------------------------------------------
def default_stage_script() -> Path:
    here = Path(__file__).resolve().parent.parent / "ansible" / "files" / "stage-release.py"
    if here.is_file():
        return here
    return Path.home() / ".local" / "share" / "herdr-engineering" / "stage-release.py"


def stage(revision: str, home: Path | None = None, script: Path | None = None) -> dict[str, Any]:
    if not REV_RE.fullmatch(revision):
        raise RolloutError("a full 40-hex revision is required")
    home = home or Path.home()
    script = script or default_stage_script()
    cmd = [sys.executable if shutil.which("python3") is None else "python3", "-I", str(script),
           "--kind", "pi", "--revision", revision, "--home", str(home)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except (subprocess.SubprocessError, OSError) as e:
        raise RolloutError(f"stage-release.py could not run: {type(e).__name__}: {e}")
    if proc.returncode != 0:
        raise RolloutError(f"stage-release.py exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[-400:]}")
    try:
        out = json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise RolloutError(f"stage-release.py printed no JSON: {proc.stdout[-200:]}")
    verification = verify_staged(revision, home, out)
    return {**out, "verification": verification}


def verify_staged(revision: str, home: Path, out: dict[str, Any] | None = None) -> dict[str, Any]:
    info = installed_info(home)
    source = (out or {}).get("sourceRoot") or info.get("sourceRoot")
    pkgs = [p.get("source") if isinstance(p, dict) else p for p in settings_packages(home)]
    ok_installed = info.get("revision") == revision
    ok_settings = bool(source) and str(source) in [str(p) for p in pkgs]
    if not (ok_installed and ok_settings):
        raise RolloutError(f"staging not confirmed: installed.json revision={info.get('revision')}, "
                           f"settings packages contain release={ok_settings}")
    return {"installed_json_revision": info["revision"], "settings_package_matches": True, "sourceRoot": source}


# ---------------------------------------------------------------------------------------------------
# herdr access (real CLI through NativeHerdrAdapter)
# ---------------------------------------------------------------------------------------------------
def _with_argv0(proc: dict[str, Any]) -> dict[str, Any]:
    """Every caller compares `argv0` with "pi". herdr 0.9.5 sends `argv0` on macOS but `argv` (a list) and `name`
    on Linux; take the basename so a launcher path (`/usr/local/bin/pi`) still reads as pi. A leading `-` (login
    shell) is kept for `at_shell`."""
    raw = proc.get("argv0")
    if raw is None:
        argv = proc.get("argv") or []
        raw = argv[0] if argv else proc.get("name") or ""
    return {**proc, "argv0": os.path.basename(str(raw))}


def foreground_process(info: dict[str, Any]) -> dict[str, Any] | None:
    """The pane's foreground process from `herdr pane process-info`, with `argv0` always set.

    pi may have child processes in the foreground group (tools, shells): the pi process itself is the one whose
    argv0 is "pi"; otherwise the first process (a shell) is the foreground.
    """
    procs = [_with_argv0(p) for p in info.get("foreground_processes") or []]
    return next((p for p in procs if p["argv0"] == "pi"), procs[0] if procs else None)


class Herdr:
    def __init__(self, machine: str | None = None, adapter: NativeHerdrAdapter | None = None,
                 session: str | None = None):
        self.machine = machine
        self.session = session          # a named herdr session (`herdr --session NAME ...`); default: the live one
        self.adapter = adapter or NativeHerdrAdapter()

    def _args(self, args: list[str]) -> list[str]:
        return self.adapter._routing(self.machine or None, self.session) + args

    def json(self, args: list[str], timeout: int = 30) -> Any:
        return self.adapter._run_json(self._args(args), timeout=timeout)

    def run(self, args: list[str], timeout: int = 30) -> str:
        return self.adapter._run(self._args(args), timeout=timeout)

    def panes(self) -> list[PiPane]:
        return parse_pi_panes(self.json(["agent", "list"]), self.machine)

    def pane(self, pane_id: str) -> PiPane | None:
        """The pi agent in the pane, or None when herdr has no agent there (just quit, or not started yet)."""
        try:
            got = parse_pi_panes(self.json(["agent", "get", pane_id]), self.machine)
        except HerdrEngineeringError as e:
            if "agent_not_found" in str(e):
                return None
            raise
        return got[0] if got else None

    def foreground(self, pane_id: str) -> dict[str, Any] | None:
        return foreground_process(self.json(["pane", "process-info", "--pane", pane_id])["result"]["process_info"])

    def foreground_pid(self, pane_id: str) -> int | None:
        proc = self.foreground(pane_id)
        return proc["pid"] if proc else None

    def read(self, pane_id: str, lines: int = 200) -> str:
        return self.run(["pane", "read", pane_id, "--lines", str(lines)])

    def type_command(self, pane_id: str, command: str) -> None:
        self.run(["pane", "run", pane_id, command])

    def wait_idle(self, pane_id: str, timeout_s: float) -> bool:
        try:
            self.run(["agent", "wait", pane_id, "--until", "idle", "--timeout", str(int(timeout_s * 1000))],
                     timeout=int(timeout_s) + 30)
            return True
        except HerdrEngineeringError:
            return False

    def prompt(self, pane_id: str, text: str) -> None:
        self.run(["agent", "prompt", pane_id, text], timeout=60)

    def integration_status(self) -> str:
        return self.run(["integration", "status"])

    def integration_install_pi(self) -> str:
        return self.run(["integration", "install", "pi"], timeout=120)


def pid_start_time(pid: int) -> float | None:
    """Local process start as epoch seconds (`ps -o lstart=`), None when unreadable."""
    proc = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                          env={**os.environ, "LC_ALL": "C"})
    text = proc.stdout.strip()
    if proc.returncode != 0 or not text:
        return None
    try:
        return datetime.strptime(text, "%a %b %d %H:%M:%S %Y").timestamp()
    except ValueError:
        return None


@dataclass
class Timing:
    quit_timeout: float = 60.0
    start_timeout: float = 120.0
    idle_timeout: float = 600.0
    poll: float = 1.0


def restart_pane(h: Herdr, pane: PiPane, target: str, staged_at: float, timing: Timing,
                 log: Callable[[str], None] = lambda s: None, gate: StopGate | None = None) -> dict[str, Any]:
    """Restart one pi pane in place. Never interrupts: a non-idle pane is waited for, then re-checked.
    ``gate`` (Emergency STOP) is asked right before /quit; refused, the result is ``stop_refused``.
    A herdr error mid-way is returned as `failed` with everything learned so far (pids, session id)."""
    rec: dict[str, Any] = {"pane": pane.pane_id, "machine": h.machine, "from_rev": pane.pi_eng_rev}
    try:
        return _restart_pane(h, pane, target, staged_at, timing, rec, log, gate)
    except (HerdrEngineeringError, subprocess.SubprocessError, OSError) as e:
        return {**rec, "result": "failed", "reason": f"herdr error: {e}" if isinstance(e, HerdrEngineeringError)
                else f"{type(e).__name__}: {e}"}


def _restart_pane(h: Herdr, pane: PiPane, target: str, staged_at: float, timing: Timing,
                  rec: dict[str, Any], log: Callable[[str], None], gate: StopGate | None) -> dict[str, Any]:
    current = h.pane(pane.pane_id)
    if current is None:
        return {**rec, "result": "skipped", "reason": "pane no longer reports a pi agent"}
    if current.status != "idle":
        log(f"{pane.pane_id}: {current.status}, waiting up to {timing.idle_timeout:.0f}s for idle")
        if not h.wait_idle(pane.pane_id, timing.idle_timeout):
            return {**rec, "result": "skipped", "reason": f"not idle within {timing.idle_timeout:.0f}s"}
        current = h.pane(pane.pane_id)
        if current is None:
            return {**rec, "result": "skipped", "reason": "pane no longer reports a pi agent"}
        if current.status != "idle":
            return {**rec, "result": "skipped", "reason": f"status {current.status} after wait"}
    if current.pi_eng_rev == target:
        return {**rec, "result": "current"}
    fg = h.foreground(pane.pane_id)
    if not fg or fg.get("argv0") != "pi":
        return {**rec, "result": "skipped", "reason": "foreground process is not pi; nothing typed"}
    old_pid = fg["pid"]
    rec["old_pid"] = old_pid
    if current.session_id and not UUID_RE.fullmatch(current.session_id):
        return {**rec, "result": "skipped", "reason": "reported session id is not a plain token; nothing typed"}
    if current.session_id and UUID_RE.fullmatch(current.session_id):
        rec.update(session_id=current.session_id, session_source="agent_session")   # kept even if a later call fails
    why_not = pre_quit_abort(current.session_id, old_pid, h.pane(pane.pane_id), h.foreground(pane.pane_id))
    if why_not:
        return {**rec, "result": "skipped", "reason": why_not}
    # Last, after any wait for idle: once /quit is typed the pane is seen through to its resume.
    if gate is not None and (held := gate.refusal()) is not None:
        return {**rec, "result": "stop_refused", "reason": held}
    h.type_command(pane.pane_id, "/quit")
    deadline = time.monotonic() + timing.quit_timeout
    while True:
        fg_q = h.foreground(pane.pane_id)
        if (fg_q["pid"] if fg_q else None) != old_pid and at_shell(fg_q):
            break
        if time.monotonic() > deadline:
            return {**rec, "result": "failed", "reason": f"old pid {old_pid} still running after /quit"}
        time.sleep(timing.poll)
    # the pane is back at a shell: the hint pi just printed is at the tail of the screen
    session, source, planned = resolve_post_quit_session(current, h.read(pane.pane_id, 400))
    rec.update(session_id=session, session_source=source)
    if planned:
        rec["planned_session_id"] = planned
    if not session:
        return {**rec, "result": "failed", "reason": "pi quit but no session id (agent_session or resume hint); "
                "pane is at a shell, resume by hand"}
    if not at_shell(h.foreground(pane.pane_id)):
        return {**rec, "result": "failed", "reason": "pane foreground is not a shell before the resume command; "
                "nothing typed"}
    rec["started_sent_at"] = time.time()
    h.type_command(pane.pane_id, f"pi --session {shlex.quote(session)}")
    deadline = time.monotonic() + timing.start_timeout
    ok, why, new_pid = False, "timed out waiting for the new pi", None
    settle_at = time.monotonic() + min(15.0, timing.start_timeout / 4)   # give a token-capable pi time to report
    while time.monotonic() < deadline:
        time.sleep(timing.poll)
        fg = h.foreground(pane.pane_id)
        new_pid = fg["pid"] if fg else None
        if new_pid is None or new_pid == old_pid:
            continue
        if rec.get("new_pid") != new_pid:
            rec["new_pid"] = new_pid
            settle_at = time.monotonic() + min(15.0, timing.start_timeout / 4)   # settle from first sight of this pid
        now = h.pane(pane.pane_id)
        started = pid_start_time(new_pid) if h.machine is None else None
        ok, why = verify_new_build(target, now.pi_eng_rev if now else None, started, staged_at, old_pid, new_pid,
                                   new_is_pi=(fg.get("argv0") == "pi" and now is not None),
                                   token_before=pane.pi_eng_rev, settled=time.monotonic() >= settle_at,
                                   reported_session=now.session_id if now else None, expected_session=session,
                                   alt_session=planned)
        if ok:
            break
    rec.update(new_pid=new_pid, verify=why)
    rec["result"] = "restarted" if ok else "failed"
    if not ok:
        rec["reason"] = why
    return rec


def run_restart(machines: list[str | None], target: str, previous: str | None, staged_at: float,
                timing: Timing, canary: str | None = None, only: list[str] | None = None,
                send_continue: bool = False, restage: Callable[[str], Any] | None = None,
                herdrs: dict[str | None, Herdr] | None = None,
                log: Callable[[str], None] = lambda s: None,
                out: dict[str, Any] | None = None, gate: StopGate | None = None) -> dict[str, Any]:
    """Canary first, then the rest. Returns {panes, rollback, stopped}. Failure of the canary stops the run.
    `out`, if given, is filled in place as the run goes, so a caller still holds every pane result recorded so far
    when an unexpected error escapes."""
    herdrs = herdrs or {m: Herdr(m) for m in machines}
    gate = gate or StopGate("pi-rollout")        # one rollout is one unit of work: STOP ends it for good
    if canary and len(machines) > 1:
        raise RolloutError("an explicit canary is a pane id: use one --machine")
    panes = [p for m in machines for p in herdrs[m].panes() if not only or p.pane_id in only]
    queue = order_for_restart(panes, target, canary)
    results: list[dict[str, Any]] = [{"pane": p.pane_id, "machine": p.machine, "result": "current"}
                                     for p in panes if pane_action(p, target) == "current"]
    if out is None:
        out = {}
    out.clear()
    out.update({"panes": results, "rollback": None, "stopped": None})   # results is appended to in place below
    canary_pending = True
    for pane in queue:
        h = herdrs[pane.machine]
        res = restart_pane(h, pane, target, staged_at, timing, log, gate)
        results.append(res)
        log(f"{pane.pane_id}: {res['result']}" + (f" ({res.get('reason')})" if res.get("reason") else ""))
        if res["result"] == "stop_refused":
            out["stopped"] = res["reason"]
            results.extend({"pane": r.pane_id, "machine": r.machine, "result": "not_started"}
                           for r in queue[queue.index(pane) + 1:])
            break
        if res["result"] == "restarted" and send_continue and (held := gate.refusal()) is not None:
            res["continue_sent"] = False          # the prompt would set the agent working again
            res["continue_error"] = out["stopped"] = held
            results.extend({"pane": r.pane_id, "machine": r.machine, "result": "not_started"}
                           for r in queue[queue.index(pane) + 1:])
            break
        if res["result"] == "restarted" and send_continue:
            try:
                h.prompt(pane.pane_id, continue_message(target))
                res["continue_sent"] = True
            except HerdrEngineeringError as e:
                res["continue_sent"] = False
                res["continue_error"] = str(e)
        if res["result"] == "skipped" and canary and pane.pane_id == canary:
            out["stopped"] = f"requested canary {canary} skipped: {res.get('reason')}"
            results.extend({"pane": r.pane_id, "machine": r.machine, "result": "not_started"}
                           for r in queue[queue.index(pane) + 1:])
            break
        if res["result"] == "current" and canary and pane.pane_id == canary:
            canary_pending = False        # the requested canary is already on the target: nothing to prove, nothing replaces it
        if res["result"] in ("skipped", "current"):
            continue                      # such a pane never tested the release: the next one is the canary
        first, canary_pending = canary_pending, False
        if first and canary_decision(res) == "rollback":
            out["stopped"] = f"canary {pane.pane_id} failed: {res.get('reason')}"
            if previous and restage and h.machine is not None:
                out["rollback"] = {"result": "not_attempted", "reason": "remote machine: restage there, then restart"}
            elif previous and restage:
                try:
                    out["rollback"] = rollback_canary(h, pane, res, previous, restage, timing, log, gate)
                except (HerdrEngineeringError, subprocess.SubprocessError, OSError) as e:
                    out["rollback"] = {"result": "failed", "reason": f"{type(e).__name__}: {e}"}
            else:
                missing = "no previous revision (--previous)" if not previous else "no restage step"
                out["rollback"] = {"result": "not_attempted", "reason": f"{missing}: nothing to roll back to"}
            for rest in queue[queue.index(pane) + 1:]:
                results.append({"pane": rest.pane_id, "machine": rest.machine, "result": "not_started"})
            break
    return out


def rollback_canary(h: Herdr, pane: PiPane, failed: dict[str, Any], previous: str,
                    restage: Callable[[str], Any], timing: Timing, log: Callable[[str], None],
                    gate: StopGate | None = None) -> dict[str, Any]:
    """Restage the previous revision and bring the canary back on it (its pane is at a shell or on a bad pi)."""
    restage(previous)            # needs no session id: the previous release is back even if the canary cannot be
    staged_at = time.time()
    session = failed.get("session_id")
    planned = failed.get("planned_session_id")    # a path agent_session keeps reporting the file-name uuid
    if not session:
        return {"result": "restaged_only", "revision": previous, "reason": "canary has no session id; restart it by hand"}
    live = h.pane(pane.pane_id)
    if live is not None and live.session_id and live.session_id not in (session, planned):
        return {"result": "skipped", "reason": f"pane now runs session {live.session_id}, not {session}; not touched; "
                f"restaged {previous[:12]}"}
    fg_first = h.foreground(pane.pane_id)
    if fg_first and fg_first.get("argv0") == "pi":
        started = pid_start_time(fg_first["pid"]) if h.machine is None else None
        if not rollback_identity_ok(live.session_id if live else None, session, fg_first["pid"],
                                    failed.get("new_pid"), started, failed.get("started_sent_at"), planned):
            return {"result": "skipped", "reason": "cannot positively identify the running pi as the failed restart "
                    f"(no matching session id, or pid not started after the restart); not touched; restaged {previous[:12]}"}
    if at_shell(fg_first):
        live = None if live is None else live      # at a shell: nothing to interrupt
    elif live is None or live.status != "idle":
        return {"result": "skipped", "reason": f"canary status {live.status if live else 'unknown'}; not interrupted; restaged {previous[:12]}"}
    if gate is not None and (held := gate.refusal()) is not None:      # restaged, but nothing is typed
        return {"result": "restaged_only", "revision": previous, "reason": held}
    fg_pi = fg_first
    if fg_pi and fg_pi.get("argv0") == "pi" and fg_pi["pid"] != failed.get("new_pid"):
        return {"result": "skipped", "reason": f"foreground pi pid {fg_pi['pid']} is not the failed restart; "
                f"not touched; restaged {previous[:12]}"}
    if fg_pi and fg_pi.get("argv0") == "pi":
        # fresh agent get + process-info immediately before sending, then identity again on the fresh values
        fresh_pane, fresh_fg = h.pane(pane.pane_id), h.foreground(pane.pane_id)
        why_not = pre_quit_abort(live.session_id if live else None, fg_pi["pid"], fresh_pane, fresh_fg)
        if why_not is None and not rollback_identity_ok(
                fresh_pane.session_id if fresh_pane else None, session, fresh_fg["pid"] if fresh_fg else None,
                failed.get("new_pid"), pid_start_time(fresh_fg["pid"]) if fresh_fg and h.machine is None else None,
                failed.get("started_sent_at"), planned):
            why_not = "identity of the running pi not confirmed just before /quit; nothing typed"
        if why_not:
            return {"result": "skipped", "reason": f"{why_not}; restaged {previous[:12]}"}
        h.type_command(pane.pane_id, "/quit")
        deadline = time.monotonic() + timing.quit_timeout
        while (cur := h.foreground(pane.pane_id)) and cur.get("pid") == fg_pi["pid"]:
            if time.monotonic() > deadline:
                return {"result": "failed", "revision": previous,
                        "reason": f"pi pid {fg_pi['pid']} did not exit; restaged but not restarted"}
            time.sleep(timing.poll)
        deadline = time.monotonic() + timing.quit_timeout
        while not at_shell(h.foreground(pane.pane_id)) and time.monotonic() < deadline:
            time.sleep(timing.poll)
    before = h.pane(pane.pane_id)
    token_before = before.pi_eng_rev if before else None    # grace baseline captured right before the resume
    if not at_shell(h.foreground(pane.pane_id)):            # re-checked after the token read, right before typing
        return {"result": "failed", "revision": previous, "reason": "pane is not at a shell; nothing typed"}
    h.type_command(pane.pane_id, f"pi --session {shlex.quote(session)}")
    deadline = time.monotonic() + timing.start_timeout
    settle_until, settle_pid = None, None
    while time.monotonic() < deadline:
        time.sleep(timing.poll)
        now = h.pane(pane.pane_id)
        fg = h.foreground(pane.pane_id)
        pid = fg["pid"] if fg else None
        if fg is not None and fg.get("argv0") == "pi" and settle_pid != fg["pid"]:
            settle_pid = fg["pid"]
            settle_until = time.monotonic() + min(15.0, timing.start_timeout / 4)   # from first sight of a process
        if settle_until is None:
            continue                                    # no pi observed yet
        ok, why = verify_new_build(previous, now.pi_eng_rev if now else None,
                                   pid_start_time(pid) if pid and h.machine is None else None, staged_at,
                                   failed.get("new_pid"), pid,
                                   new_is_pi=bool(fg and fg.get("argv0") == "pi" and now is not None),
                                   token_before=token_before, settled=time.monotonic() >= settle_until,
                                   reported_session=now.session_id if now else None, expected_session=session,
                                   alt_session=planned)
        if ok:
            return {"result": "restarted", "revision": previous, "verify": why}
    return {"result": "failed", "revision": previous, "reason": "canary did not come back on the previous build"}


def doctor(h: Herdr) -> dict[str, Any]:
    status = h.integration_status()
    line = next((ln for ln in status.splitlines() if ln.startswith("pi")), "pi: unknown")
    installed = line.startswith("pi:") and "not installed" not in line and not line.startswith("pi: unknown")
    return {"machine": h.machine, "pi_integration_installed": installed, "line": line.strip()}
