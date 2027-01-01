"""Commit, push and open a draft pull request for one session's checkout, only on an explicit request (#1238).

What is committed is everything ``git add -A`` would take: staged, unstaged and untracked files that are not ignored.
The review shows exactly that, together with the commits the branch already has over the default branch, and the
request is bound to it by its revision. Nothing here merges, arms auto-merge, forces a push, skips a hook, or touches
the default or a protected branch. A request that stopped half way is continued by sending it again.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import web

from .native_review_records import enrich
from .ship.ghapi import GhApi, GhError
from .ship.pipeline_config import PIPELINE_FILE, Mode, PipelineConfigError, parse_pipeline_config
from .terminal_gateway_sessions import _session_key

GIT_SECONDS = 20
HOOK_SECONDS = 600  # a commit or a push, with the repository's hooks
GH_READ_SECONDS = 8  # the app waits 10 s for a review
GH_WRITE_SECONDS = 60
MAX_DIFF_BYTES = 1_000_000
MAX_DIRTY_FILES = 500
MAX_DIRTY_BYTES = 10_000_000
MAX_COMMIT_MESSAGE = 8_000
MAX_TITLE = 256
MAX_DESCRIPTION = 60_000
MAX_KEPT_REQUESTS = 50
MAX_BODY_BYTES = 128 * 1024
_PANE = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_-]{0,63}")

_FIELDS = {
    "branch", "revision", "commit_message", "title", "description", "mode",
    "project_id", "milestone_id", "session_id", "request_id", "confirmed",
}  # fmt: skip
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{7,63}")
_GITHUB_URL = re.compile(
    r"^(?:https://(?:[^/@]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
_PROTECTED_NAME = re.compile(r"(?i)^(?:main|master|trunk|develop|production|prod|release(?:[/-].*)?|gh-pages|head)$")
# Branch rules that stop a push or show that the branch is not one to work on.
_PROTECTING_RULES = {"pull_request", "update", "required_status_checks", "merge_queue", "required_deployments", "workflows"}

_SECRET_NAME = re.compile(
    r"(?i)^(?:\.env(?!\.(?:example|sample|template|dist)$)(?:\..+)?|.+\.env|.+\.(?:pem|key|p12|p8|pfx|jks|keystore|ppk|kdbx|tfstate)|"
    r"id_(?:rsa|dsa|ecdsa|ed25519)|\.netrc|\.npmrc|\.pypirc|\.git-credentials|\.htpasswd|kubeconfig|"
    r"(?:credentials|secrets?)(?:\.(?:json|ya?ml|toml|ini|env|txt))?|.*service[-_]?account.*\.json)$"
)
_SECRET_TEXT = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{36,}\b|"
    r"\bgithub_pat_[A-Za-z0-9_]{50,}|\bsk-ant-[A-Za-z0-9_-]{20,}|\bxox[abprs]-[A-Za-z0-9-]{20,}|\bAIza[0-9A-Za-z_-]{35}\b"
)

# The repository's written rules. A sentence that forbids publishing refuses it; one that only protects some other
# target (the default branch, force pushes, secrets) does not. When in doubt this refuses and quotes the sentence.
_FORBIDS = re.compile(
    r"(?i)\b(?:never|do not|don't|must not|should not|shall not|may not|cannot|not allowed to|forbidden to)\b"
    r"(?:(?P<gap>[^,:]{0,30}?)\b(?:push(?:es|ing)?|publish(?:ing)?(?= (?:any |the |a |your |this )?(?:work |feature )?branch))"
    r"|\s+(?:ever |also |automatically |directly )?(?:open|creat|submit)\w*\s+(?:a |any |the )?(?:draft )?(?:prs?|pull[ -]requests?))\b"
    r"(?P<rest>[^,]*)"
)
_FORBIDS_PLAINLY = re.compile(
    r"(?i)\bno push(?:ing|es)\b(?! notif)|\bpush(?:es|ing)?\b[^,]{0,20}\b(?:is|are) (?:forbidden|not allowed|prohibited|disabled)"
)
_OTHER_TARGET = re.compile(
    r"(?i)^\s*(?:(?:[\w -]{0,40}?\s)??(?:directly )?(?:to|into|onto|on)\s+(?:the\s+|a\s+|an\s+)?[`*'\"]*(?:origin/)?"
    r"(?:main|master|trunk|default|protected|production|release|someone|other|another|upstream)"
    r"|(?:with )?[`*]*(?:--force|-f\b)"
    r"|(?:any |the )?[`*'\"]*(?:secret|credential|token|key|password|\.env|large|binar)"
    r"|(?:without (?:being asked|asking|explicit|approval|permission)|unless (?:asked|the user|you are asked)|until (?:asked|the user)))"
)


class Refused(Exception):
    """Why nothing (more) was published, safe to show to the person."""

    def __init__(self, reason: str, status: int = 422) -> None:
        super().__init__(reason)
        self.reason, self.status = reason, status


@dataclass(frozen=True)
class Snapshot:
    """The checkout as a pull request would have it. Computed without network and without touching the index."""

    root: Path
    branch: str
    head: str
    tree: str  # what `git add -A && git commit` would record
    default: str  # the default branch, as origin/HEAD names it
    base: str  # merge base of HEAD and the default branch
    slug: str | None  # owner/name of origin on GitHub
    changes: str  # base..tree, without secret files
    files: tuple[tuple[str, str], ...]  # path, how it stands now
    subjects: tuple[str, ...]  # commits the branch already has
    secrets: tuple[str, ...]
    gitlinks: tuple[str, ...]
    dirty_submodules: tuple[str, ...]
    unmerged: bool

    @property
    def revision(self) -> str:
        parts = [self.branch, self.head, self.tree, self.default, self.base, self.slug]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()

    @property
    def target(self) -> list[str | None]:
        """What the changes are compared with and where they go; a continuation needs it unchanged."""
        return [self.default, self.base, self.slug]


@dataclass(frozen=True)
class _Request:
    request_id: str
    fingerprint: str
    branch: str
    revision: str
    message: str
    title: str
    description: str


def _printable(text: str, limit: int) -> str:
    return "".join(c if c.isprintable() or c == "\n" else " " for c in text).strip()[-limit:]


def _parse(body: object, session: str) -> _Request:
    """The request as the app sends it. `mode: draft` is the confirmed action; `confirmed`, when sent, must be true."""
    if not isinstance(body, dict) or set(body) - _FIELDS:
        raise Refused("the request has fields this gateway does not know", 400)
    if body.get("mode") != "draft" or body.get("confirmed", True) is not True:
        raise Refused("only a confirmed draft publication is accepted", 400)
    values = []
    for key, limit in (("branch", 255), ("revision", 128), ("commit_message", MAX_COMMIT_MESSAGE),
                       ("title", MAX_TITLE), ("description", MAX_DESCRIPTION)):  # fmt: skip
        value = body.get(key)
        if not isinstance(value, str) or not value.strip() or "\x00" in value or len(value.encode("utf-8", "replace")) > limit:
            raise Refused(f"{key} is missing or too long", 400)
        values.append(value)
    branch, revision, message, title, description = values
    if _SECRET_TEXT.search("\n".join((message, title, description))):
        raise Refused("the text of the commit or the pull request contains what looks like a secret", 422)
    if not title.isprintable():
        raise Refused("title must be one line", 400)
    fingerprint = hashlib.sha256(json.dumps([session, *values]).encode()).hexdigest()
    request_id = body.get("request_id", fingerprint)
    if not isinstance(request_id, str) or not (request_id == fingerprint or _REQUEST_ID.fullmatch(request_id)):
        raise Refused("request_id must be 8 to 64 letters, digits and dashes", 400)
    return _Request(request_id, fingerprint, branch, revision, message, title, description)


class Publisher:
    """One per gateway. Every method blocks: call it from a thread."""

    def __init__(self, roots: tuple[Path, ...], state: Path, *, gh: Sequence[str] = ("gh",), env: Mapping[str, str] | None = None) -> None:
        self.roots, self.state, self.gh, self.env = roots, state, tuple(gh), env

    def features(self) -> list[str]:
        """What the overview may offer: only where the programs it takes are there."""
        path = self._environment().get("PATH")
        able = self.roots and shutil.which(self.gh[0], path=path) and shutil.which("git", path=path)
        return ["draft_pr_v1"] if able else []

    def busy(self, panes: list, pane_id: str, cwd: str) -> bool:
        """Whether another agent is at work in the same checkout; its changes would go along."""
        mine = Path(cwd).resolve()
        root = max((r for r in self.roots if mine.is_relative_to(r)), key=lambda r: len(r.parts), default=None)
        return root is not None and any(
            isinstance(p, dict) and p.get("pane_id") != pane_id and p.get("agent") and p.get("agent_status") == "working"
            and isinstance(p.get("cwd"), str) and Path(p["cwd"]).resolve().is_relative_to(root)
            for p in panes
        )  # fmt: skip

    # -- git -----------------------------------------------------------------------------------------------------------
    def _environment(self, **extra: str) -> dict[str, str]:
        """The user's own, so that identity, credentials and hooks work; nothing that points git elsewhere or waits."""
        keep = ("GIT_SSH", "GIT_SSH_COMMAND", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")
        source = os.environ if self.env is None else self.env
        env = {k: v for k, v in source.items() if (not k.startswith("GIT_") or k in keep) and k != "HERDR_SHIP_WIP"}
        return {**env, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "GIT_EDITOR": "true", **extra}

    def _run(self, root: Path, *args: str, data: bytes | None = None, seconds: float = GIT_SECONDS,
             env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:  # fmt: skip
        argv = ["git", "-C", str(root), "-c", "core.fsmonitor=false", *args]
        try:
            return subprocess.run(
                argv, input=data, stdin=subprocess.DEVNULL if data is None else None, capture_output=True,
                timeout=seconds, env=env or self._environment(), check=False,
            )  # fmt: skip
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Refused(f"git {args[0]} did not finish", 502) from exc

    def _git(self, root: Path, *args: str, env: dict[str, str] | None = None) -> str:
        done = self._run(root, *args, env=env)
        if done.returncode:
            raise Refused(f"git {args[0]} failed: {_printable(done.stderr.decode(errors='replace'), 300)}")
        return done.stdout.decode(errors="surrogateescape")

    def _ok(self, root: Path, *args: str) -> str | None:
        done = self._run(root, *args)
        return done.stdout.decode(errors="replace").strip() if done.returncode == 0 else None

    def _root(self, cwd: Path) -> Path:
        top = self._ok(cwd, "rev-parse", "--show-toplevel") if cwd.is_dir() else None
        root = Path(top).resolve() if top else None
        if root is None or root not in {r.resolve() for r in self.roots}:
            raise Refused("publication is not enabled for this checkout (terminal_gateway.publish_roots)", 404)
        return root

    # -- the snapshot --------------------------------------------------------------------------------------------------
    def _status(self, root: Path) -> tuple[dict[str, str], list[str], bool]:
        """How every changed path stands, the submodules with their own changes, and whether a conflict is open."""
        out = self._git(root, "-c", "status.renames=false", "status", "--porcelain=v2", "-z", "--untracked-files=all")
        states: dict[str, str] = {}
        submodules: list[str] = []
        unmerged = False
        for entry in filter(None, out.split("\0")):
            kind = entry[0]
            if kind == "?":
                states[entry[2:]] = "untracked"
                continue
            fields = entry.split(" ", 10 if kind == "u" else 8)
            path, xy, sub = fields[-1], fields[1], fields[2]
            unmerged = unmerged or kind == "u"
            if sub.startswith("S") and sub[1:] != "...":
                submodules.append(path)
            staged, unstaged = xy[0] != ".", xy[1] != "."
            states[path] = "staged and unstaged" if staged and unstaged else "staged" if staged else "unstaged"
        return states, submodules, unmerged

    def _tree(self, root: Path) -> str:
        """The tree of everything in the checkout, built in a copy of the index so that the real one is not touched."""
        index = Path(self._git(root, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=self.state) as folder:
            copy = Path(folder) / "index"
            if index.exists():
                shutil.copy2(index, copy)
            env = self._environment(GIT_INDEX_FILE=str(copy))
            done = self._run(root, "add", "-A", env=env)
            if done.returncode:
                raise Refused(f"the changes cannot be collected (a submodule or an unreadable file?): "
                              f"{_printable(done.stderr.decode(errors='replace'), 200)}")  # fmt: skip
            return self._git(root, "write-tree", env=env).strip()

    def _diff(self, root: Path, *args: str) -> str:
        done = self._run(
            root, "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "diff", "--no-color", "--no-ext-diff",
            "--no-textconv", "--no-renames", "--src-prefix=a/", "--dst-prefix=b/", *args,
        )  # fmt: skip
        if done.returncode or len(done.stdout) > MAX_DIFF_BYTES:
            raise Refused("the changes are too large to review")
        return done.stdout.decode(errors="replace")

    def _secrets(self, root: Path, base: str, tree: str) -> tuple[str, ...]:
        """Files that look like secrets, by name or by what was added, in the changes or in any commit to be pushed."""
        names = [n for n in self._git(root, "diff", "--no-renames", "--diff-filter=AMT", "--name-only", "-z", base, tree).split("\0") if n]
        history = self._git(root, "log", "--no-renames", "--diff-merges=first-parent", "--diff-filter=AMT", "--format=",
                            "--name-only", "-z", f"{base}..HEAD")  # fmt: skip
        found = {n for n in [*names, *(n.lstrip("\n") for n in history.split("\0"))]
                 if n and (_SECRET_NAME.match(n.rsplit("/", 1)[-1]) or {".ssh", ".aws"} & set(n.split("/")[:-1]))}  # fmt: skip
        patches = self._diff(root, "-U0", base, tree) + self._git(
            root, "log", "--no-renames", "--diff-merges=first-parent", "--no-ext-diff", "--no-textconv", "--no-color",
            "--src-prefix=a/", "--dst-prefix=b/", "-p", "-U0", "--format=", f"{base}..HEAD")  # fmt: skip
        current = ""
        for line in patches.splitlines():
            if line.startswith("+++ "):
                current = line[6:] if line.startswith("+++ b/") else line[4:]
            elif line.startswith("+") and _SECRET_TEXT.search(line):
                found.add(current)
        return tuple(sorted(found))

    def snapshot(self, cwd: Path) -> Snapshot:
        root = self._root(cwd)
        ref = self._ok(root, "symbolic-ref", "-q", "HEAD")
        if not ref or not ref.startswith("refs/heads/"):
            raise Refused("HEAD is detached; check out a work branch first")
        branch = ref.removeprefix("refs/heads/")
        head = self._ok(root, "rev-parse", "--verify", "-q", "HEAD")
        if not head:
            raise Refused("the branch has no commit yet")
        remote_head = self._ok(root, "symbolic-ref", "-q", "refs/remotes/origin/HEAD")
        names = [remote_head.removeprefix("refs/remotes/origin/")] if remote_head else ["main", "master"]
        default = next((n for n in names if self._ok(root, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{n}")), None)
        base = self._ok(root, "merge-base", f"refs/remotes/origin/{default}", head) if default else None
        if not default or not base:
            raise Refused("the default branch of origin is not known here; run: git fetch origin && git remote set-head origin -a")
        url = self._ok(root, "config", "--get", "remote.origin.url") or ""
        match = _GITHUB_URL.match(url)

        states, submodules, unmerged = self._status(root)
        if len(states) > MAX_DIRTY_FILES or sum(_size(root / p) for p in states) > MAX_DIRTY_BYTES:
            raise Refused("too many or too large uncommitted files to review; is something missing from .gitignore?")
        tree = self._tree(root)
        raw = self._git(root, "diff", "--raw", "--no-renames", "-z", base, tree).split("\0")
        gitlinks = tuple(path for meta, path in zip(raw[0::2], raw[1::2]) if "160000" in meta.lstrip(":").split()[:2])
        changed = raw[1::2]
        secrets = self._secrets(root, base, tree)
        shown = ["--", ".", *(f":(exclude,literal){p}" for p in secrets)] if secrets else []
        hidden = any(p.startswith('"') for p in secrets)  # git quoted its name, so it cannot be left out by it
        return Snapshot(
            root=root, branch=branch, head=head, tree=tree, default=default, base=base,
            slug=match.group(1) if match else None, changes="" if hidden else self._diff(root, base, tree, *shown),
            files=tuple((p, states.get(p, "committed")) for p in changed),
            subjects=tuple(self._git(root, "log", "--reverse", "--format=%s", "-n", "50", f"{base}..HEAD").splitlines()),
            secrets=secrets, gitlinks=gitlinks, dirty_submodules=tuple(submodules), unmerged=unmerged,
        )  # fmt: skip

    # -- what may refuse -----------------------------------------------------------------------------------------------
    def _policy(self, snap: Snapshot) -> None:
        """The repository's own rules, as they are in the checkout and on the default branch."""
        base_ref = f"refs/remotes/origin/{snap.default}"
        folders = {""} | {p.rsplit("/", i)[0] for p, _ in snap.files for i in range(1, p.count("/") + 1)}
        names = [f"{d}/{n}" if d else n for d in sorted(folders) for n in ("AGENTS.md", "CLAUDE.md", "CLAUDE.local.md")]
        for name in [PIPELINE_FILE, ".claude/CLAUDE.md", ".agents/AGENTS.md", *names]:
            texts = []
            local = snap.root / name
            if local.is_file():
                texts.append(local.read_bytes()[:400_000].decode(errors="replace"))
            if (there := self._run(snap.root, "show", f"{base_ref}:{name}")).returncode == 0:
                texts.append(there.stdout[:400_000].decode(errors="replace"))
            for text in texts:
                if name == PIPELINE_FILE:
                    _pipeline(text)
                else:
                    _written_rules(name, text)

    def _local_checks(self, snap: Snapshot) -> None:
        if _PROTECTED_NAME.match(snap.branch) or snap.branch == snap.default:
            raise Refused(f"{snap.branch} is a default or protected branch name; work on a feature branch")
        if snap.branch.startswith(("-", "refs/", "origin/", "remotes/")) or self._run(
            snap.root, "check-ref-format", "--branch", snap.branch
        ).returncode:
            raise Refused("this branch name is not safe to publish")
        for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "BISECT_LOG"):
            path = self._git(snap.root, "rev-parse", "--path-format=absolute", "--git-path", marker).strip()
            if os.path.exists(path):
                raise Refused("a merge, rebase, cherry-pick or bisect is unfinished in this checkout")
        if snap.unmerged:
            raise Refused("there are unresolved merge conflicts")
        if snap.gitlinks or snap.dirty_submodules:
            raise Refused(f"a submodule or nested repository has changes ({', '.join({*snap.gitlinks, *snap.dirty_submodules})}); "
                          "publish those yourself")  # fmt: skip
        if snap.secrets:
            raise Refused(f"these files look like secrets: {', '.join(snap.secrets)}; remove them from the changes and the commits")
        if snap.slug is None:
            raise Refused("origin is not a GitHub repository")
        url = self._ok(snap.root, "config", "--get-all", "remote.origin.url")
        pushurl = self._ok(snap.root, "config", "--get-all", "remote.origin.pushurl")
        for other in (pushurl or url or "").splitlines():
            match = _GITHUB_URL.match(other)
            if not match or match.group(1).lower() != snap.slug.lower() or len((pushurl or url or "").splitlines()) != 1:
                raise Refused("origin has a different or more than one push address")
        for key in (f"branch.{snap.branch}.remote", f"branch.{snap.branch}.pushRemote", "remote.pushDefault"):
            if (self._ok(snap.root, "config", "--get", key) or "origin") != "origin":
                raise Refused("this branch is set up to push to another remote than origin (a fork or upstream set-up)")
        if not snap.changes:
            raise Refused("there is nothing to publish: no change against the default branch")
        self._policy(snap)

    def _api(self, seconds: float = GH_READ_SECONDS) -> GhApi:
        return GhApi(self.gh, GhError, timeout=seconds)

    def _remote_tip(self, snap: Snapshot) -> str:
        done = self._run(snap.root, "ls-remote", "origin", f"refs/heads/{snap.branch}", seconds=GH_READ_SECONDS)
        if done.returncode:
            raise Refused("origin could not be read; check the network and the permission for this remote", 502)
        return done.stdout.decode().split("\t")[0].strip()

    def _pulls(self, snap: Snapshot) -> list[dict]:
        """This branch's pull requests, the newest first."""
        owner = str(snap.slug).split("/")[0]
        found = self._api().json(["api", f"repos/{snap.slug}/pulls?state=all&head={quote(f'{owner}:{snap.branch}', safe='/:')}"])
        return sorted((p for p in found if isinstance(p, dict)), key=lambda p: int(p.get("number") or 0), reverse=True)

    def _open_pull(self, pulls: list[dict]) -> dict | None:
        pull = next((p for p in pulls if p.get("state") == "open"), None)
        if pull and (pull.get("draft") is not True or pull.get("auto_merge")):
            raise Refused(f"pull request #{pull['number']} of this branch is ready for review or set to merge by itself; "
                          "a push there is not a draft publication")  # fmt: skip
        return pull

    def _protected(self, snap: Snapshot, branch_path: str) -> bool:
        try:
            return self._api().json(["api", f"repos/{snap.slug}/branches/{branch_path}"]).get("protected") is not False
        except GhError as exc:
            if "HTTP 404" in str(exc):
                return False  # not on GitHub yet; the rules below still apply to its name
            raise

    def _remote_checks(self, snap: Snapshot) -> list[dict]:
        """Ask origin and GitHub. Whatever cannot be answered refuses. Returns the branch's pull requests."""
        if not shutil.which(self.gh[0], path=self._environment().get("PATH")):
            raise Refused("GitHub cannot be asked: the gh command is not installed where the gateway runs")
        branch_path = quote(snap.branch, safe="/")
        try:
            with ThreadPoolExecutor(5) as pool:
                repo_f = pool.submit(self._api().json, ["api", f"repos/{snap.slug}"])
                protected_f = pool.submit(self._protected, snap, branch_path)
                rules_f = pool.submit(self._api().json, ["api", f"repos/{snap.slug}/rules/branches/{branch_path}"])
                pulls_f = pool.submit(self._pulls, snap)
                tip_f = pool.submit(self._remote_tip, snap)
                repo, protected, rules, pulls, tip = (f.result() for f in (repo_f, protected_f, rules_f, pulls_f, tip_f))
            if repo.get("fork") is not False:
                raise Refused("origin is a fork; open this pull request yourself")
            if repo.get("archived") or repo.get("disabled") or (repo.get("permissions") or {}).get("push") is not True:
                raise Refused("the GitHub login of this computer has no permission to push to this repository")
            if repo.get("default_branch") != snap.default:
                raise Refused("the default branch on GitHub differs from origin/HEAD here; run: git remote set-head origin -a")
            if protected or any(r.get("type") in _PROTECTING_RULES for r in rules):
                raise Refused(f"{snap.branch} is protected on GitHub")
        except (GhError, subprocess.TimeoutExpired, OSError, AttributeError, TypeError) as exc:
            raise Refused("GitHub could not be asked whether this may be published (is gh signed in?)", 502) from exc
        if tip and self._run(snap.root, "merge-base", "--is-ancestor", tip, snap.head).returncode:
            raise Refused("origin has commits on this branch that this checkout lacks; fetch and merge them first")
        return pulls

    def _pull_view(self, snap: Snapshot, pulls: list[dict]) -> dict[str, Any] | None:
        if not pulls:
            return None
        pull = next((p for p in pulls if p.get("state") == "open"), pulls[0])
        number = int(pull["number"])
        state = "merged" if pull.get("merged_at") else "draft" if pull.get("state") == "open" and pull.get("draft") else str(pull.get("state"))
        changes, comments = "", []
        with contextlib.suppress(GhError, subprocess.TimeoutExpired, OSError, AttributeError, TypeError, KeyError):
            paths = [f"repos/{snap.slug}/pulls/{number}/files", f"repos/{snap.slug}/issues/{number}/comments",
                     f"repos/{snap.slug}/pulls/{number}/comments"]  # fmt: skip
            with ThreadPoolExecutor(3) as pool:
                files, talk, inline = pool.map(lambda p: self._api().json(["api", f"{p}?per_page=100"]), paths)
            changes = "\n".join(f"{f['status']} {f['filename']} +{f['additions']} -{f['deletions']}" for f in files)
            for item in [*talk, *inline]:
                where = f" on {item['path']}" if item.get("path") else ""
                comments.append(_printable(f"{(item.get('user') or {}).get('login', '?')}{where}: {item.get('body') or ''}", 4000))
        status = _printable(f"{state} #{number} {pull.get('html_url') or ''}", 256)
        return {"status": status, "changes": changes[:200_000], "comments": comments[:200]}

    # -- what was asked before -----------------------------------------------------------------------------------------
    def _file(self, root: Path) -> Path:
        return self.state / f"{hashlib.sha256(str(root).encode()).hexdigest()[:32]}.json"

    def _records(self, root: Path) -> dict[str, dict]:
        try:
            found = json.loads(self._file(root).read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:  # without them a repeat could publish twice
            raise Refused("the record of earlier publications cannot be read", 503) from exc
        return found

    def _save(self, root: Path, records: dict[str, dict], request_id: str, record: dict) -> None:
        records[request_id] = {**record, "at": time.time()}
        kept = dict(sorted(records.items(), key=lambda kv: kv[1].get("at", 0))[-MAX_KEPT_REQUESTS:])
        try:
            fd, temporary = tempfile.mkstemp(dir=self.state)
            with os.fdopen(fd, "w") as stream:
                json.dump(kept, stream)
            os.replace(temporary, self._file(root))
        except OSError as exc:
            raise Refused("the publication cannot be recorded, so it is not done", 503) from exc

    @contextlib.contextmanager
    def _only_one(self, root: Path) -> Iterator[None]:
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self._file(root).with_suffix(".lock"), "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused("this checkout is being published right now; look again in a moment", 409) from None
            yield

    def _unfinished(self, snap: Snapshot, session: str, records: dict[str, dict]) -> dict | None:
        """The latest publication of this session and branch that stopped, if the checkout is still as it left it."""
        record = max(records.values(), key=lambda r: r.get("at", 0), default=None)
        if not record or record.get("stage") not in ("started", "committed", "pushed"):
            return None
        mine = (record.get("session"), record.get("branch"), record.get("tree"), record.get("target"))
        if mine != (session, snap.branch, snap.tree, snap.target):
            return None
        if self._ok(snap.root, "rev-parse", "HEAD^{tree}") != snap.tree and snap.head != record.get("head"):
            return None
        same = snap.head in (record.get("commit"), record.get("head"))
        crashed = not record.get("commit") and self._ok(snap.root, "rev-parse", "--verify", "-q", "HEAD^") == record.get("head")
        return record if same or crashed else None

    # -- the two things the gateway asks ---------------------------------------------------------------------------------
    def review(self, cwd: Path, session: str, result: dict, annotate: Callable[[dict], dict] = dict, *, busy: bool = False) -> dict:
        """``result`` of the read-only review, with what publishing would take and whether it can."""
        try:
            snap = self.snapshot(cwd)
            records = self._records(snap.root)
            unfinished = self._unfinished(snap, session, records)
        except (Refused, OSError) as exc:
            reason = exc.reason if isinstance(exc, Refused) else "the checkout cannot be read"
            return _unavailable(annotate(result), reason)
        revision = unfinished["revision"] if unfinished else snap.revision
        out = annotate({**result, "branch": snap.branch, "changes": snap.changes, "revision": revision})
        reason, pulls = "", []
        try:
            self._local_checks(snap)
            pulls = self._remote_checks(snap)
            self._open_pull(pulls)
            if busy:
                raise Refused("another agent is working in this checkout; its changes would be published with yours", 409)
        except Refused as exc:
            reason = exc.reason
            if not pulls and snap.slug and exc.status != 502:  # not again when nothing answered: the app waits 10 s
                with contextlib.suppress(GhError, subprocess.TimeoutExpired, OSError):
                    pulls = self._pulls(snap)
        if view := self._pull_view(snap, pulls):
            out["pull_request"] = view
        if reason:
            out = _unavailable(out, reason)
        else:
            existing = next((p for p in pulls if p.get("state") == "open"), None)
            out.update(_texts(snap, existing), publication={"available": True, "reason": ""})
        out["publication"].update(base=snap.default, files=[{"path": p, "state": s} for p, s in snap.files],
                                  commits=list(snap.subjects))  # fmt: skip
        return out

    def revision(self, cwd: Path, session: str) -> str | None:
        """The revision ``review`` gives this checkout now; None where it keeps that of the read-only review."""
        try:
            snap = self.snapshot(cwd)
            unfinished = self._unfinished(snap, session, self._records(snap.root))
        except (Refused, OSError):
            return None
        return unfinished["revision"] if unfinished else snap.revision

    def publish(self, cwd: Path, session: str, body: object, *, busy: bool = False) -> tuple[int, dict[str, Any]]:
        asked = _parse(body, session)
        root = self._root(cwd)
        with self._only_one(root):
            records = self._records(root)
            known = records.get(asked.request_id)
            if known:
                if known.get("fingerprint") != asked.fingerprint or known.get("session") != session:
                    raise Refused("this request_id was already used for another request", 409)
                if known.get("stage") == "done":
                    return 200, {**known["result"], "repeated": True}
            snap = self.snapshot(root)
            unfinished = self._unfinished(snap, session, records)
            if asked.revision != (unfinished["revision"] if unfinished else snap.revision):
                raise Refused("the checkout changed since this review; look at it again", 409)
            if asked.branch != snap.branch:
                raise Refused("the checkout is on another branch than the reviewed one", 409)
            self._local_checks(snap)
            if busy:
                raise Refused("another agent is working in this checkout; wait until it is done", 409)
            self._open_pull(self._remote_checks(snap))
            record = {"fingerprint": asked.fingerprint, "session": session, "branch": snap.branch, "revision": asked.revision,
                      "head": snap.head, "tree": snap.tree, "target": snap.target, "stage": "started", "commit": None}  # fmt: skip
            if unfinished:
                record.update(head=unfinished["head"], commit=unfinished.get("commit"))
            self._save(root, records, asked.request_id, record)

            commit = self._commit(snap, asked, records, record)
            record.update(stage="committed", commit=commit)
            self._save(root, records, asked.request_id, record)

            self._push(snap, commit)
            record.update(stage="pushed")
            self._save(root, records, asked.request_id, record)

            number, url = self._draft(snap, asked)
            done = {"status": "draft", "number": number, "url": url, "branch": snap.branch, "commit": commit,
                    "request_id": asked.request_id}  # fmt: skip
            self._save(root, records, asked.request_id, {**record, "stage": "done", "result": done})
            return 201, {**done, "repeated": False}

    def _commit(self, snap: Snapshot, asked: _Request, records: dict[str, dict], record: dict) -> str:
        if self._git(snap.root, "rev-parse", "HEAD^{tree}").strip() == snap.tree:
            return snap.head  # nothing left to commit
        index = Path(self._git(snap.root, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        before = index.read_bytes() if index.exists() else None
        committed = False
        try:
            self._git(snap.root, "add", "-A")
            if self._git(snap.root, "write-tree").strip() != snap.tree:
                raise Refused("the checkout changed while it was being committed; look at it again", 409)
            done = self._run(snap.root, "commit", "-q", "--cleanup=whitespace", "-F", "-", data=asked.message.encode(),
                             seconds=HOOK_SECONDS)  # fmt: skip
            if done.returncode:
                said = _printable((done.stdout + done.stderr).decode(errors="replace"), 500)
                raise Refused(f"the commit was refused (a git hook?): {said}")
            committed = True
        finally:
            if not committed and before is not None:  # leave what was staged as it was
                index.write_bytes(before)
        commit = self._git(snap.root, "rev-parse", "HEAD").strip()
        made = (self._ok(snap.root, "rev-parse", "HEAD^{tree}"), self._ok(snap.root, "rev-parse", "--verify", "-q", "HEAD^"),
                self._ok(snap.root, "symbolic-ref", "-q", "HEAD"))  # fmt: skip
        if made != (snap.tree, snap.head, f"refs/heads/{snap.branch}"):
            self._save(snap.root, records, asked.request_id, {**record, "stage": "abandoned", "commit": commit})
            raise Refused("a git hook or another program changed what was committed. It is committed here but was not "
                          "pushed; review it again", 409)  # fmt: skip
        return commit

    def _push(self, snap: Snapshot, commit: str) -> None:
        """Exactly this commit to the branch of the same name. Never forced, and the hooks run."""
        done = self._run(snap.root, "push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no", "origin",
                         f"{commit}:refs/heads/{snap.branch}", seconds=HOOK_SECONDS)  # fmt: skip
        if done.returncode:
            said = _printable(done.stderr.decode(errors="replace"), 400)
            said = re.sub(r"(?:https?|ssh)://\S+|\S+@\S+:\S+", "<remote>", said)
            raise Refused(f"committed locally, but the push failed: {said}. Send the request again to continue", 502)
        if self._remote_tip(snap) != commit:
            raise Refused("committed, but origin does not show the pushed commit. Send the request again to continue", 502)

    def _draft(self, snap: Snapshot, asked: _Request) -> tuple[int, str]:
        """Open the draft, or bring the branch's open draft up to what was confirmed."""
        try:
            pull = self._open_pull(self._pulls(snap))
            text = {"title": asked.title, "body": asked.description}
            if pull:
                made = self._api(GH_WRITE_SECONDS).write("PATCH", f"repos/{snap.slug}/pulls/{int(pull['number'])}", text)
            else:
                made = self._api(GH_WRITE_SECONDS).write(
                    "POST", f"repos/{snap.slug}/pulls", {**text, "head": snap.branch, "base": snap.default, "draft": True}
                )
            if made.get("draft") is not True:
                raise Refused("pushed, but GitHub did not answer with a draft pull request; look at GitHub", 502)
            return int(made["number"]), str(made.get("html_url") or "")
        except (GhError, subprocess.TimeoutExpired, OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
            said = _printable(str(exc), 200)
            raise Refused(f"pushed, but the draft pull request was not made: {said}. Send the request again to continue", 502) from exc


async def handle(gateway: Any, request: web.Request) -> web.Response:
    """``POST /v1/panes/{pane}/review/publish``. The only way anything is published: no message or agent does it."""
    if request["level"] != "control" or gateway.cfg.ssh_host or "Origin" in request.headers:
        return web.json_response({"error": "only an app on a device that may type can publish"}, status=403)
    if not gateway.cfg.publish_roots:
        return web.json_response({"error": "publication is not enabled here (terminal_gateway.publish_roots)"}, status=404)
    if request.content_type != "application/json":
        return web.json_response({"error": "send Content-Type: application/json"}, status=415)
    pane = request.match_info["pane"]
    try:
        raw = await request.read()
        body = json.loads(raw) if len(raw) <= MAX_BODY_BYTES else None
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict) or not _PANE.fullmatch(pane):
        return web.json_response({"error": "the request is not a JSON object of a sane size"}, status=400)

    from .terminal_gateway import HerdrError  # it imports this module

    async def work() -> tuple[int, dict[str, Any]]:
        publisher: Publisher = gateway.publication
        try:
            panes = (await gateway._snapshot()).get("panes", [])
            current = next((p for p in panes if isinstance(p, dict) and p.get("pane_id") == pane), {})
            key, cwd = _session_key(current), current.get("cwd")
            if not key or not cwd or request.headers.get("X-Herdr-Session") != key:
                raise Refused("the agent session changed; nothing was published", 409)
            busy = publisher.busy(panes, pane, cwd)
            ids = ("project_id", "milestone_id", "session_id")
            if any(k in body for k in ids):

                def current_review() -> dict:
                    root = publisher.snapshot(Path(cwd)).root
                    return publisher.review(Path(cwd), key, {"session_key": key},
                                            lambda r: enrich(r, gateway.cfg.review_records, request["ident"].user, root))  # fmt: skip

                fresh = await asyncio.to_thread(current_review)
                if any(body.get(k) != fresh.get(k) for k in ids):
                    raise Refused("the project of this session changed; look at the review again", 409)
            return await asyncio.to_thread(publisher.publish, Path(cwd), key, body, busy=busy)
        except Refused as exc:
            return exc.status, {"error": exc.reason}
        except HerdrError:
            return 502, {"error": "herdr did not answer on this host; nothing was published"}
        except OSError:
            return 502, {"error": "the checkout could not be read or written"}

    facts = {"pane": pane, **{k: str(body.get(k))[:255] for k in ("branch", "revision", "request_id") if body.get(k)}}
    return await gateway._recorded(request, "session.publish", facts, work)


def _size(path: Path) -> int:
    try:
        return 0 if path.is_symlink() or not path.is_file() else path.stat().st_size
    except OSError:
        return 0


def _pipeline(text: str) -> None:
    try:
        mode = parse_pipeline_config(text).mode
    except PipelineConfigError:
        raise Refused(f"{PIPELINE_FILE} cannot be read, so how this repository publishes is not known") from None
    if mode is Mode.ON:
        raise Refused(f"{PIPELINE_FILE} is at mode on: this repository publishes through `herdr-eng ship` only. "
                      "Ask the agent in the session to run it")  # fmt: skip


def _written_rules(name: str, text: str) -> None:
    joined = re.sub(r"\n(?!\s*(?:[-*#]|\d+\.)\s|\s*\n)", " ", text)  # a sentence may be wrapped over lines
    for sentence in re.split(r"\n|;|(?<=[.!?])\s+", joined):
        quoted = _printable(sentence, 160).strip("-*# ")
        if re.search(r"(?i)herdr-eng ship|merge-it", sentence) and "pipeline.yaml" not in sentence:
            raise Refused(f"{name} asks for another way to publish: “{quoted}”")
        forbidding = _FORBIDS_PLAINLY.search(sentence) is not None
        for match in _FORBIDS.finditer(sentence):
            other = "force" in (match.group("gap") or "").lower()  # "never force-push": nothing here forces
            forbidding = forbidding or not (other or _OTHER_TARGET.match(match.group("rest")))
        if forbidding:
            raise Refused(f"{name} forbids publishing: “{quoted}”")


def _unavailable(result: dict, reason: str) -> dict:
    """The app shows its publish fields whenever there are changes: left empty, the button stays off, and the
    description says why."""
    return {**result, "commit_message": "", "title": "", "description": f"Cannot publish: {reason}",
            "publication": {"available": False, "reason": reason}}  # fmt: skip


def _texts(snap: Snapshot, existing: dict | None) -> dict[str, str]:
    """Suggestions from names alone: no code is sent anywhere to write them."""
    words = re.sub(r"[-_/]+", " ", snap.branch.split("/", 1)[-1]).strip() or snap.branch
    heading = words[:1].upper() + words[1:]
    pending = [p for p, state in snap.files if state != "committed"]
    subject = f"Update {pending[0].rsplit('/', 1)[-1]}" if len(pending) == 1 else heading
    listed = "\n".join(f"- {_printable(p, 200)}" for p, _ in snap.files[:100])
    if len(snap.files) > 100:
        listed += f"\n- and {len(snap.files) - 100} more"
    description = f"Changes on `{snap.branch}` against `{snap.default}`:\n\n{listed}\n"
    if snap.subjects:
        description += "\nCommits already on the branch:\n\n" + "\n".join(f"- {_printable(s, 200)}" for s in snap.subjects) + "\n"
    description += "\nTesting and expected behaviour are not documented yet."
    return {
        "commit_message": subject[:200],
        "title": str(existing.get("title") or heading)[:MAX_TITLE] if existing else heading[:MAX_TITLE],
        "description": str(existing.get("body") or description)[:20_000] if existing else description,
    }
