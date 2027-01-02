"""Commit, push and open a draft pull request for one session's checkout, only on an explicit request (#1238).

What is committed is everything ``git add -A`` would take: staged, unstaged and untracked files that are not ignored.
The review shows exactly that, together with the commits the branch already has over the default branch, and the
request is bound to it by its revision. Nothing here merges, arms auto-merge, forces a push, skips a hook, or touches
the default or a protected branch. After an interruption, check the receipt and remote before reviewing and
confirming a new request with a fresh UUID.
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
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import web

from .native_review_records import enrich
from .ship.ghapi import GhApi, GhError
from .ship.pipeline_config import PIPELINE_FILE, Mode, PipelineConfigError, parse_pipeline_config

GIT_SECONDS = 20
HOOK_SECONDS = 600  # a commit or a push, with the repository's hooks
GH_READ_SECONDS = 8  # per call; a review makes two rounds of calls, and the app waits 180 s for it
GH_WRITE_SECONDS = 60
MAX_DIFF_BYTES = 1_000_000
MAX_DIRTY_FILES = 500
MAX_DIRTY_BYTES = 10_000_000
MAX_SCAN_BYTES = 3 * MAX_DIRTY_BYTES  # of file and commit contents read to look for secrets
MAX_COMMITS = 200
MAX_COMMIT_MESSAGE = 8_000
MAX_TITLE = 256
MAX_DESCRIPTION = 60_000
MAX_KEPT_REQUESTS = 50
MAX_BODY_BYTES = 128 * 1024
_RECOVERY = (
    "Check the receipt, local branch, remote and draft first. "
    "To continue, review again and confirm with a new request ID."
)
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
_PROTECTED_NAME = re.compile(
    r"(?i)^(?:main|master|trunk|develop|production|prod|release(?:[/-].*)?|gh-pages|head)$"
)
# Branch rules that stop a push or show that the branch is not one to work on.
_PROTECTING_RULES = {
    "pull_request",
    "update",
    "required_status_checks",
    "merge_queue",
    "required_deployments",
    "workflows",
}

_SECRET_NAME = re.compile(
    r"(?is)(?:\.env(?!\.(?:example|sample|template|dist)$)(?:\..+)?|.+\.env|.+\.(?:pem|key|p12|p8|pfx|jks|keystore|ppk|kdbx|tfstate)|"
    r"id_(?:rsa|dsa|ecdsa|ed25519)|\.envrc|\.netrc|\.npmrc|\.pypirc|\.git-credentials|\.htpasswd|kubeconfig|"
    r"(?:credentials|secrets?)(?:\.(?:json|ya?ml|toml|ini|env|txt))?)"
)
# In a folder named secrets only data counts: code about secrets lives in such folders too, and examples are meant to be seen.
_DATA_FILE = re.compile(r"(?is)(?!.*\.(?:example|sample|template|dist)(?:\.|$))"
                        r"(?:[^.]*|\.?.*\.(?:ya?ml|json|toml|ini|env|txt|conf|cfg|properties|xml|csv|tfvars|enc))")  # fmt: skip
_SERVICE_ACCOUNT = re.compile(
    r"(?i)service[-_]?account"
)  # searched apart, so that the name pattern stays linear
# A private key is its header with the lines of key material after it, so that another key under the same header is new.
_SECRET_TEXT = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
    r"(?:(?:Proc-Type|DEK-Info|Comment|Version):[^\n]*|\s|\\[rn]|[A-Za-z0-9+/=]+(?=\s|\\|-|$))*|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{36,}\b|"
    r"\bgithub_pat_[A-Za-z0-9_]{50,}|\bsk-ant-[A-Za-z0-9_-]{20,}|\bxox[abprs]-[A-Za-z0-9-]{20,}|\bAIza[0-9A-Za-z_-]{35}\b"
)
_SECRET_BYTES = re.compile(_SECRET_TEXT.pattern.encode())
# A pointer as Git LFS writes it, the whole of a small file. Its hook also reads looser ones, so any object id a small
# file with a version line names is searched too.
_LFS = re.compile(rb"version https://git-lfs\.github\.com/spec/v1\n(?:ext-[0-9]-\w+ sha256:[0-9a-f]{64}\n)*"
                  rb"oid sha256:[0-9a-f]{64}\nsize [0-9]+\n")  # fmt: skip
_LFS_OID = re.compile(rb"oid sha256:([0-9a-f]{64})")
_LFS_POINTER_BYTES = 1024
_FILE_MODES = ("100644", "100755", "120000")
_COMMIT_HEADERS = {
    b"tree",
    b"parent",
    b"author",
    b"committer",
    b"encoding",
    b"gpgsig",
    b"gpgsig-sha256",
    b"mergetag",
}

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
_OTHER_TARGET = re.compile(  # against what follows "push", without its leading blanks
    r"(?i)(?:(?:[\w -]{0,40}?\s)??(?:directly )?(?:to|into|onto|on)\s+(?:the\s+|a\s+|an\s+)?[`*'\"]*(?:origin/)?"
    r"(?:main|master|trunk|default|protected|production|release|someone|other|another|upstream)"
    r"|(?:with )?[`*]*(?:--force|-f\b)"
    r"|(?:any |the )?[`*'\"]*(?:secret|credential|token|key|password|\.env|large|binar)"
    r"|-?notif"
    r"|(?:any |the |a |an )?(?:broken|red|failing|untested|unformatted|unlinted|unreviewed|unfinished|incomplete|"
    r"half[- ]?(?:done|finished)|dirty|wip|debug|temporary|generated)\b"
    # Only exempt a complete quality condition. A second condition can require someone else's approval.
    r"|(?:without|before|if|when|while|until|with)\s+(?:(?:running|passing|failing)\s+)?"
    r"(?:(?:the|all|local)\s+){0,2}(?:tests?|ci|checks?|build|lint(?:ing)?|pipeline)"
    r"(?:\s+(?:first|pass(?:es)?|fail(?:s)?|(?:is|are) (?:green|red|passing|failing)))?[.!?]?\s*$"
    r"|(?:unless (?:asked|the user|you are asked)|until (?:asked|the user)))"
)
# A line that does not continue the one before: blank, or the start of a list item or heading.
_NEW_LINE = re.compile(r"\s*(?:$|(?:[-*#]|\d+\.)(?:\s|$))")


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
    changes: str  # base..tree, without what must not or cannot be shown
    differs: bool  # whether base and tree differ at all
    files: tuple[tuple[str, str], ...]  # path, how it stands now and what of it is not shown
    subjects: tuple[str, ...]  # of the commits the branch already has
    messages: tuple[str, ...]  # the whole of them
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
class _Content:
    """What would be pushed, read from the objects themselves: names from ``-z`` listings, content without attributes."""

    paths: tuple[str, ...]  # that differ between base and tree
    earlier: frozenset[str]  # with content in a commit that is not what the tree has
    unshown: Mapping[
        str, str
    ]  # why the review cannot show a path's content: "key", "binary" or "lfs"
    gitlinks: tuple[str, ...]
    secrets: tuple[str, ...]  # paths
    secret_commits: tuple[str, ...]
    messages: tuple[str, ...]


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
    return "".join(c if c.isprintable() or c == "\n" else " " for c in _redact(text)).strip()[
        -limit:
    ]


def _redact(text: str) -> str:
    return _SECRET_TEXT.sub("<secret>", text.encode("utf-8", "replace").decode())


def _found(data: bytes) -> Counter[bytes]:
    return Counter(match[0].strip() for match in _SECRET_BYTES.finditer(data))


def _secret_path(path: str) -> bool:
    *folders, name = path.split("/")
    return bool(
        _SECRET_NAME.fullmatch(name)
        or ({"secrets", ".secrets"} & {f.lower() for f in folders} and _DATA_FILE.fullmatch(name))
        or (name.lower().endswith(".json") and _SERVICE_ACCOUNT.search(name))
        or {".ssh", ".aws"} & set(folders)
    )


def _entries(raw: str) -> Iterator[tuple[str, str, str, str, str]]:
    """``--raw -z --no-abbrev`` as old mode, new mode, old object, new object, path."""
    fields = iter(raw.split("\0"))
    for field in fields:
        if (meta := field.lstrip("\n")).startswith(":"):
            old_mode, new_mode, old, new, _ = meta[1:].split(" ")
            yield old_mode, new_mode, old, new, next(fields)


def _commit_parts(raw: bytes) -> tuple[list[str], str, bool]:
    """A commit object's parents, its message, and whether all of it is something git shows."""
    header, _, message = raw.partition(b"\n\n")
    lines = [line.partition(b" ") for line in header.split(b"\n") if not line.startswith(b" ")]
    plain = b"\0" not in raw and all(key in _COMMIT_HEADERS for key, _, _ in lines)
    return (
        [v.decode() for k, _, v in lines if k == b"parent"],
        message.decode(errors="replace").rstrip(),
        plain,
    )


def _digest(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").strip().encode("utf-8", "replace")).hexdigest()


def _offered(text: str, limit: int) -> str:
    """A draft's own text as the review offers it; where it cannot be sent back whole, a note that keeps it."""
    if len(text.encode("utf-8", "replace")) > limit:
        why = f"is {len(text)} characters, too long to edit here"
    elif _SECRET_TEXT.search(text):
        why = "holds what looks like a secret"
    else:
        return text
    return f"(The draft's own text {why}. Leave this as it is to keep it.)"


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
        # A lone surrogate is no text: nothing could write it down.
        if (not isinstance(value, str) or not value.strip() or "\x00" in value
                or any("\ud800" <= c <= "\udfff" for c in value) or len(value.encode()) > limit):  # fmt: skip
            raise Refused(f"{key} is missing or too long", 400)
        values.append(value)
    branch, revision, message, title, description = values
    if _SECRET_TEXT.search("\n".join((message, title, description))):
        raise Refused(
            "the text of the commit or the pull request contains what looks like a secret", 422
        )
    if not title.isprintable():
        raise Refused("title must be one line", 400)
    fingerprint = hashlib.sha256(json.dumps([session, *values]).encode()).hexdigest()
    request_id = body.get("request_id", fingerprint)
    if not isinstance(request_id, str) or not (
        request_id == fingerprint or _REQUEST_ID.fullmatch(request_id)
    ):
        raise Refused("request_id must be 8 to 64 letters, digits and dashes", 400)
    return _Request(request_id, fingerprint, branch, revision, message, title, description)


class Publisher:
    """One per gateway. Every method blocks: call it from a thread."""

    def __init__(
        self,
        roots: tuple[Path, ...],
        state: Path,
        *,
        gh: Sequence[str] = ("gh",),
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.roots, self.state, self.gh, self.env = roots, state, tuple(gh), env

    def features(self) -> list[str]:
        """What the overview may offer: only where the programs it takes are there."""
        path = self._environment().get("PATH")
        able = self.roots and shutil.which(self.gh[0], path=path) and shutil.which("git", path=path)
        return ["draft_pr_v1"] if able else []

    def busy(self, panes: list, pane_id: str, cwd: str) -> bool:
        """Whether another agent is at work in the same checkout; its changes would go along."""
        mine = Path(cwd).resolve()
        roots = (r.resolve() for r in self.roots)
        root = max(
            (r for r in roots if mine.is_relative_to(r)), key=lambda r: len(r.parts), default=None
        )
        return root is not None and any(
            isinstance(p, dict) and p.get("pane_id") != pane_id and p.get("agent") and p.get("agent_status") == "working"
            and isinstance(p.get("cwd"), str) and Path(p["cwd"]).resolve().is_relative_to(root)
            for p in panes
        )  # fmt: skip

    # -- git -----------------------------------------------------------------------------------------------------------
    def _environment(self, **extra: str) -> dict[str, str]:
        """The user's own, so that identity, credentials and hooks work; nothing that points git elsewhere or waits."""
        keep = (
            "GIT_SSH",
            "GIT_SSH_COMMAND",
            "GIT_CONFIG_GLOBAL",
            "GIT_CONFIG_SYSTEM",
            "GIT_CONFIG_NOSYSTEM",
        )
        source = os.environ if self.env is None else self.env
        env = {
            k: v
            for k, v in source.items()
            if (not k.startswith("GIT_") or k in keep) and k != "HERDR_SHIP_WIP"
        }
        # A replace ref would show one commit where push sends another.
        return {
            **env,
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GCM_INTERACTIVE": "never",
            "GIT_EDITOR": "true",
            **extra,
        }

    def _run(self, root: Path, *args: str, data: bytes | None = None, seconds: float = GIT_SECONDS,
             env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:  # fmt: skip
        # A commit graph or a bitmap written into the checkout could give other history than the objects themselves.
        argv = ["git", "-C", str(root), "-c", "core.fsmonitor=false", "-c", "core.commitGraph=false",
                "-c", "pack.useBitmaps=false", "-c", "push.useBitmaps=false", *args]  # fmt: skip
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
            raise Refused(
                f"git {args[0]} failed: {_printable(done.stderr.decode(errors='replace'), 300)}"
            )
        return done.stdout.decode(errors="surrogateescape")

    def _ok(self, root: Path, *args: str) -> str | None:
        done = self._run(root, *args)
        return done.stdout.decode(errors="replace").strip() if done.returncode == 0 else None

    def _root(self, cwd: Path) -> Path:
        top = self._ok(cwd, "rev-parse", "--show-toplevel") if cwd.is_dir() else None
        root = Path(top).resolve() if top else None
        if root is None or root not in {r.resolve() for r in self.roots}:
            raise Refused(
                "publication is not enabled for this checkout (terminal_gateway.publish_roots)", 404
            )
        return root

    def checkout(self, cwd: Path) -> Path | None:
        """The checkout of ``cwd`` when it may be published."""
        try:
            return self._root(cwd)
        except Refused:
            return None

    # -- the snapshot --------------------------------------------------------------------------------------------------
    def _status(self, root: Path) -> tuple[dict[str, str], list[str], bool]:
        """How every changed path stands, the submodules with their own changes, and whether a conflict is open."""
        out = self._git(
            root,
            "-c",
            "status.renames=false",
            "status",
            "--porcelain=v2",
            "-z",
            "--untracked-files=all",
            "--ignore-submodules=none",
        )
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
            states[path] = (
                "staged and unstaged" if staged and unstaged else "staged" if staged else "unstaged"
            )
        return states, submodules, unmerged

    def _index(self, root: Path) -> Path:
        return Path(
            self._git(root, "rev-parse", "--path-format=absolute", "--git-path", "index").strip()
        )

    @contextlib.contextmanager
    def _index_copy(self, root: Path) -> Iterator[tuple[Path, dict[str, str]]]:
        """A copy of the index and the environment that makes git use it, so that the real one is not touched."""
        index = self._index(root)
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=self.state) as folder:
            copy = Path(folder) / "index"
            if index.exists():
                shutil.copy2(index, copy)
            yield copy, self._environment(GIT_INDEX_FILE=str(copy))

    def _add_all(self, root: Path, env: dict[str, str]) -> str:
        """The tree of everything in the checkout, staged in ``env``'s index."""
        done = self._run(root, "add", "-A", env=env)
        if done.returncode:
            raise Refused(f"the changes cannot be collected (a submodule or an unreadable file?): "
                          f"{_printable(done.stderr.decode(errors='replace'), 200)}")  # fmt: skip
        return self._git(root, "write-tree", env=env).strip()

    def _tree(self, root: Path) -> str:
        with self._index_copy(root) as (_, env):
            return self._add_all(root, env)

    def _diff(self, root: Path, *args: str) -> str:
        done = self._run(
            root, "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "diff", "--no-color", "--no-ext-diff",
            "--no-textconv", "--no-renames", "--ignore-submodules=none", "--src-prefix=a/", "--dst-prefix=b/", *args,
        )  # fmt: skip
        if done.returncode or len(done.stdout) > MAX_DIFF_BYTES:
            raise Refused("the changes are too large to review")
        return done.stdout.decode(errors="replace")

    def _complete(self, root: Path) -> None:
        """Refuse where git would not see all the history that push sends."""
        if self._ok(root, "rev-parse", "--is-shallow-repository") != "false":
            raise Refused(
                "this is a shallow clone, whose history cannot be seen completely; run: git fetch --unshallow"
            )
        grafts = Path(
            self._git(
                root, "rev-parse", "--path-format=absolute", "--git-path", "info/grafts"
            ).strip()
        )
        if grafts.is_file() and grafts.read_bytes().strip():
            raise Refused(
                "this checkout has grafts (.git/info/grafts), which hide history; remove them first"
            )

    # -- what would be pushed ------------------------------------------------------------------------------------------
    def _kinds(self, root: Path, oids: Sequence[str]) -> dict[str, tuple[str, int]]:
        done = self._run(
            root, "cat-file", "--batch-check", data="".join(f"{o}\n" for o in oids).encode()
        )
        lines = [line.split() for line in done.stdout.decode().splitlines()]
        if done.returncode or len(lines) != len(oids) or any(len(line) != 3 for line in lines):
            raise Refused("an object that would be pushed cannot be read")
        return {oid: (kind, int(size)) for oid, kind, size in lines}

    def _contents(self, root: Path, oids: Sequence[str]) -> dict[str, bytes]:
        """The objects as they are, which is what push sends: no attribute, filter or conversion applies."""
        if not oids:
            return {}
        if sum(size for _, size in self._kinds(root, oids).values()) > MAX_SCAN_BYTES:
            raise Refused("the changes are too large to check for secrets")
        out = self._run(
            root, "cat-file", "--batch", data="".join(f"{o}\n" for o in oids).encode()
        ).stdout
        found, at = {}, 0
        for oid in oids:
            end = out.index(b"\n", at)
            size = int(out[at:end].split()[2])
            found[oid] = out[end + 1 : end + 1 + size]
            at = end + size + 2
        return found

    def _large_file(self, root: Path, path: str, oid: str, *, needed: bool) -> bytes | None:
        """The file a Git LFS pointer stands for; its hook uploads it, so it is searched like the rest."""
        common = self._git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
        stored = Path(common, "lfs", "objects", oid[:2], oid[2:4], oid)
        if not stored.is_file() and not needed:
            return None
        if not stored.is_file() or stored.stat().st_size > MAX_SCAN_BYTES:
            raise Refused(
                f"{_redact(path)} is stored with Git LFS and cannot be checked for secrets here"
            )
        return stored.read_bytes()

    def _listing(self, root: Path, tree: str) -> dict[str, str]:
        out = self._git(root, "ls-tree", "-r", "-z", "--full-tree", tree)
        return {
            path: meta.split()[2]
            for meta, _, path in (e.partition("\t") for e in out.split("\0") if e)
        }

    def _published(self, root: Path, base: str, parents: set[str]) -> tuple[set[str], set[str]]:
        """The content and the paths GitHub has already: of the base, and of what was merged from the default branch."""
        trees = {base} | {
            p
            for p in parents
            if not self._run(root, "merge-base", "--is-ancestor", p, base).returncode
        }
        listings = [self._listing(root, t) for t in trees]
        return {o for listing in listings for o in listing.values()}, {
            p for listing in listings for p in listing
        }

    def _content(self, root: Path, base: str, head: str, tree: str) -> _Content:
        graph = [
            line.split()
            for line in self._git(
                root, "rev-list", "--reverse", "--parents", f"{base}..{head}"
            ).splitlines()
        ]
        commits = [line[0] for line in graph]
        if len(commits) > MAX_COMMITS:
            raise Refused(
                f"too many commits to review ({len(commits)}); open this pull request yourself"
            )
        raw = ("--no-renames", "--ignore-submodules=none", "--raw", "-z", "--no-abbrev")
        net = list(_entries(self._git(root, "diff", *raw, base, tree)))
        history = list(_entries(self._git(root, "log", "--root", "--diff-merges=first-parent", "--no-show-signature", "--format=", *raw,
                                          f"{base}..{head}")))  # fmt: skip
        # What the base has is on GitHub already (the review and the publication confirm that), so it is not pushed.
        published, public = self._published(
            root, base, {p for line in graph for p in line[1:]} - set(commits)
        )
        final = self._listing(root, tree)
        added = [e for e in [*net, *history] if e[1] in _FILE_MODES and e[3] not in published]

        listed = self._git(
            root, "rev-list", "--objects", "--no-object-names", f"{base}..{head}"
        ).split()
        kinds = self._kinds(root, listed) if listed else {}
        if (
            {o for o, (kind, _) in kinds.items() if kind == "blob"}
            - published
            - {e[3] for e in added}
        ):
            raise Refused(
                "a commit holds content that no comparison shows; open this pull request yourself"
            )

        wanted = {e[3] for e in added} | {e[2] for e in added if e[0] in _FILE_MODES}
        wanted |= {
            o for e in net for mode, o in ((e[0], e[2]), (e[1], e[3])) if mode in _FILE_MODES
        }
        blobs = self._contents(root, sorted(wanted | set(commits)))

        secrets: set[str] = set()
        for _, new_mode, _, new, path in [*net, *history]:
            # A name counts where the branch pushes content under it; a token in a name also where only the name is new.
            if new_mode != "000000" and ((new not in published and _secret_path(path))
                                         or (path not in public and _SECRET_TEXT.search(path))):  # fmt: skip
                secrets.add(path)
        unshown: dict[str, str] = {}
        for old_mode, _, old, new, path in added:
            data = blobs[new]
            if _found(data) - _found(blobs[old] if old_mode in _FILE_MODES else b""):
                secrets.add(path)
            if len(data) < _LFS_POINTER_BYTES and b"version " in data:
                needed = _LFS.fullmatch(data) is not None
                for oid in _LFS_OID.findall(data):
                    if (
                        stored := self._large_file(root, path, oid.decode(), needed=needed)
                    ) is not None:
                        unshown[path] = "lfs"
                        if _found(stored):
                            secrets.add(path)
        paths = tuple(e[4] for e in net)
        for old_mode, new_mode, old, new, path in net:
            sides = [
                blobs[o] for mode, o in ((old_mode, old), (new_mode, new)) if mode in _FILE_MODES
            ]
            if any(found.startswith(b"-----BEGIN") for side in sides for found in _found(side)):
                unshown[path] = "key"
            elif any(b"\0" in side for side in sides):
                unshown[path] = "binary"

        messages, secret_commits = [], []
        for sha in commits:
            _, message, plain = _commit_parts(blobs[sha])
            if not plain:
                raise Refused(
                    f"commit {sha[:12]} holds text git does not show; open this pull request yourself"
                )
            if _found(blobs[sha]):
                secret_commits.append(f"the message of commit {sha[:12]}")
            messages.append(message)
        if sum(map(len, messages)) > MAX_DIFF_BYTES:
            raise Refused("the messages of the commits are too large to review")
        return _Content(
            paths=paths, earlier=frozenset(e[4] for e in history if e[1] in _FILE_MODES and e[3] not in published
                                           and final.get(e[4]) != e[3]),
            unshown=unshown, gitlinks=tuple(e[4] for e in net if "160000" in e[:2]),
            secrets=tuple(sorted(secrets)), secret_commits=tuple(secret_commits), messages=tuple(messages),
        )  # fmt: skip

    def _without(self, root: Path, tree: str, paths: Sequence[str]) -> str:
        """``tree`` without exactly these files. A pathspec would leave out what is under a directory of that name too."""
        with tempfile.TemporaryDirectory(dir=self.state) as folder:
            env = self._environment(GIT_INDEX_FILE=str(Path(folder) / "index"))
            self._git(root, "read-tree", tree, env=env)
            names = b"".join(os.fsencode(p) + b"\0" for p in paths)
            if self._run(
                root, "update-index", "--force-remove", "-z", "--stdin", data=names, env=env
            ).returncode:
                raise Refused("the changes cannot be shown")
            return self._git(root, "write-tree", env=env).strip()

    def _shown(self, root: Path, base: str, tree: str, content: _Content) -> str:
        """base..tree as text. ``--text``, so that no attribute hides a file; what is left out is named instead."""
        why = {"binary": "it is binary", "key": "the file holds a private key"}
        left_out = {p: why[kind] for p, kind in content.unshown.items() if kind in why}
        left_out.update(
            {p: "it looks like a secret" for p in content.secrets if p in content.paths}
        )
        if left_out:
            base, tree = (self._without(root, t, list(left_out)) for t in (base, tree))
        changes = self._diff(root, "--text", base, tree)
        for path, reason in left_out.items():
            name = " ".join(
                _printable(path, 500).split("\n")
            )  # no line of a name can pass for one of the diff
            changes += f"diff --git a/{name} b/{name}\nContent not shown: {reason}.\n"
        if len(changes) > MAX_DIFF_BYTES:
            raise Refused("the changes are too large to review")
        return _redact(changes)

    def snapshot(self, cwd: Path) -> Snapshot:
        root = self._root(cwd)
        ref = self._ok(root, "symbolic-ref", "-q", "HEAD")
        if not ref or not ref.startswith("refs/heads/"):
            raise Refused("HEAD is detached; check out a work branch first")
        branch = ref.removeprefix("refs/heads/")
        head = self._ok(root, "rev-parse", "--verify", "-q", "HEAD")
        if not head:
            raise Refused("the branch has no commit yet")
        self._complete(root)
        remote_head = self._ok(root, "symbolic-ref", "-q", "refs/remotes/origin/HEAD")
        names = (
            [remote_head.removeprefix("refs/remotes/origin/")]
            if remote_head
            else ["main", "master"]
        )
        default = next(
            (
                n
                for n in names
                if self._ok(root, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{n}")
            ),
            None,
        )
        base = (
            self._ok(root, "merge-base", f"refs/remotes/origin/{default}", head)
            if default
            else None
        )
        if not default or not base:
            raise Refused(
                "the default branch of origin is not known here; run: git fetch origin && git remote set-head origin -a"
            )
        url = self._ok(root, "config", "--get", "remote.origin.url") or ""
        match = _GITHUB_URL.match(url)

        states, submodules, unmerged = self._status(root)
        if len(states) > MAX_DIRTY_FILES or sum(_size(root / p) for p in states) > MAX_DIRTY_BYTES:
            raise Refused(
                "too many or too large uncommitted files to review; is something missing from .gitignore?"
            )
        tree = self._tree(root)
        content = self._content(root, base, head, tree)
        files = []
        for path in content.paths:
            state = states.get(path, "committed")
            state += ", content not shown" if path in content.unshown else ""
            state += ", and earlier versions" if path in content.earlier else ""
            files.append((path, state))
        files += [
            (p, "only in earlier commits") for p in sorted(content.earlier - set(content.paths))
        ]
        named = ("the branch name",) if _SECRET_TEXT.search(branch) else ()
        return Snapshot(
            root=root, branch=branch, head=head, tree=tree, default=default, base=base,
            slug=match.group(1) if match else None, changes=self._shown(root, base, tree, content),
            differs=bool(content.paths), files=tuple(files),
            subjects=tuple(" ".join(m.split("\n\n", 1)[0].split("\n")) for m in content.messages), messages=content.messages,
            secrets=(*content.secrets, *content.secret_commits, *named), gitlinks=content.gitlinks,
            dirty_submodules=tuple(submodules), unmerged=unmerged,
        )  # fmt: skip

    # -- what may refuse -----------------------------------------------------------------------------------------------
    def _policy(self, snap: Snapshot) -> None:
        """The repository's own rules, as they are in the checkout and on the default branch."""
        base_ref = f"refs/remotes/origin/{snap.default}"
        folders = {""} | {
            p.rsplit("/", i)[0] for p, _ in snap.files for i in range(1, p.count("/") + 1)
        }
        names = [
            f"{d}/{n}" if d else n
            for d in sorted(folders)
            for n in ("AGENTS.md", "CLAUDE.md", "CLAUDE.local.md")
        ]
        for name in [PIPELINE_FILE, ".claude/CLAUDE.md", ".agents/AGENTS.md", *names]:
            texts = []
            local = snap.root / name
            # A link out of the checkout is not followed: a refusal would quote a file that is none of its business.
            if local.is_file() and local.resolve().is_relative_to(snap.root):
                with local.open("rb") as stream:
                    texts.append(stream.read(400_000).decode(errors="replace"))
            if (there := self._run(snap.root, "show", f"{base_ref}:{name}")).returncode == 0:
                texts.append(there.stdout[:400_000].decode(errors="replace"))
            for text in texts:
                if name == PIPELINE_FILE:
                    _pipeline(text)
                else:
                    _written_rules(name, text)

    def _local_checks(self, snap: Snapshot) -> None:
        if _PROTECTED_NAME.match(snap.branch) or snap.branch == snap.default:
            raise Refused(
                f"{snap.branch} is a default or protected branch name; work on a feature branch"
            )
        if (
            snap.branch.startswith(("-", "refs/", "origin/", "remotes/"))
            or self._run(snap.root, "check-ref-format", "--branch", snap.branch).returncode
        ):
            raise Refused("this branch name is not safe to publish")
        for marker in (
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "rebase-merge",
            "rebase-apply",
            "BISECT_LOG",
        ):
            path = self._git(
                snap.root, "rev-parse", "--path-format=absolute", "--git-path", marker
            ).strip()
            if os.path.exists(path):
                raise Refused(
                    "a merge, rebase, cherry-pick or bisect is unfinished in this checkout"
                )
        if snap.unmerged:
            raise Refused("there are unresolved merge conflicts")
        if snap.gitlinks or snap.dirty_submodules:
            raise Refused(f"a submodule or nested repository has changes ({', '.join({*snap.gitlinks, *snap.dirty_submodules})}); "
                          "publish those yourself")  # fmt: skip
        if snap.secrets:
            raise Refused(
                f"these look like secrets: {_redact(', '.join(snap.secrets))}; remove them from the changes and the commits"
            )
        if snap.slug is None:
            raise Refused("origin is not a GitHub repository")
        url = self._ok(snap.root, "config", "--get-all", "remote.origin.url")
        pushurl = self._ok(snap.root, "config", "--get-all", "remote.origin.pushurl")
        for other in (pushurl or url or "").splitlines():
            match = _GITHUB_URL.match(other)
            if (
                not match
                or match.group(1).lower() != snap.slug.lower()
                or len((pushurl or url or "").splitlines()) != 1
            ):
                raise Refused("origin has a different or more than one push address")
        for key in (
            f"branch.{snap.branch}.remote",
            f"branch.{snap.branch}.pushRemote",
            "remote.pushDefault",
        ):
            if (self._ok(snap.root, "config", "--get", key) or "origin") != "origin":
                raise Refused(
                    "this branch is set up to push to another remote than origin (a fork or upstream set-up)"
                )
        if not snap.differs:
            raise Refused("there is nothing to publish: no change against the default branch")
        self._policy(snap)

    def _api(self, seconds: float = GH_READ_SECONDS) -> GhApi:
        return GhApi(self.gh, GhError, timeout=seconds)

    def _remote_tip(self, snap: Snapshot) -> str:
        done = self._run(
            snap.root, "ls-remote", "origin", f"refs/heads/{snap.branch}", seconds=GH_READ_SECONDS
        )
        if done.returncode:
            raise Refused(
                "origin could not be read; check the network and the permission for this remote",
                502,
            )
        return done.stdout.decode().split("\t")[0].strip()

    def _pulls(self, snap: Snapshot) -> list[dict]:
        """This branch's pull requests, the newest first."""
        owner = str(snap.slug).split("/")[0]
        found = self._api().json(
            [
                "api",
                f"repos/{snap.slug}/pulls?state=all&head={quote(f'{owner}:{snap.branch}', safe='/:')}",
            ]
        )
        return sorted(
            (p for p in found if isinstance(p, dict)),
            key=lambda p: int(p.get("number") or 0),
            reverse=True,
        )

    def _open_pull(self, pulls: list[dict], default: str) -> dict | None:
        """The open draft a push would go into. A push updates every open pull request of the branch, so each must be one."""
        found = [p for p in pulls if p.get("state") == "open"]
        for pull in found:
            if pull.get("draft") is not True or pull.get("auto_merge"):
                raise Refused(f"pull request #{pull['number']} of this branch is ready for review or set to merge by itself; "
                              "a push there is not a draft publication")  # fmt: skip
            if (pull.get("base") or {}).get("ref") != default:
                raise Refused(f"pull request #{pull['number']} of this branch does not go into {default}; "
                              "a push there is not this publication")  # fmt: skip
        return found[0] if found else None

    def _on_default(self, snap: Snapshot) -> bool:
        """Whether GitHub has the base on its default branch. The local origin ref can be moved to hide commits."""
        path = f"repos/{snap.slug}/compare/{quote(snap.default, safe='/')}...{snap.base}?per_page=1"
        try:
            return self._api().json(["api", path]).get("status") in ("behind", "identical")
        except GhError as exc:
            if "HTTP 404" in str(exc):
                return False
            raise

    def _protected(self, snap: Snapshot, branch_path: str) -> bool:
        try:
            return (
                self._api()
                .json(["api", f"repos/{snap.slug}/branches/{branch_path}"])
                .get("protected")
                is not False
            )
        except GhError as exc:
            if "HTTP 404" in str(exc):
                return False  # not on GitHub yet; the rules below still apply to its name
            raise

    def _remote_checks(self, snap: Snapshot, found: list[dict] | None = None) -> list[dict]:
        """Ask origin and GitHub. Whatever cannot be answered refuses. Returns the branch's pull requests, and puts them
        in ``found`` also where it refuses."""
        if not shutil.which(self.gh[0], path=self._environment().get("PATH")):
            raise Refused(
                "GitHub cannot be asked: the gh command is not installed where the gateway runs"
            )
        branch_path = quote(snap.branch, safe="/")
        try:
            with ThreadPoolExecutor(6) as pool:
                repo_f = pool.submit(self._api().json, ["api", f"repos/{snap.slug}"])
                protected_f = pool.submit(self._protected, snap, branch_path)
                rules_f = pool.submit(
                    self._api().json, ["api", f"repos/{snap.slug}/rules/branches/{branch_path}"]
                )
                pulls_f = pool.submit(self._pulls, snap)
                tip_f = pool.submit(self._remote_tip, snap)
                based_f = pool.submit(self._on_default, snap)
                repo = repo_f.result()
                protected = protected_f.result()
                rules = rules_f.result()
                pulls = pulls_f.result()
                tip = tip_f.result()
                based = based_f.result()
            if found is not None:
                found.extend(pulls)
            if repo.get("fork") is not False:
                raise Refused("origin is a fork; open this pull request yourself")
            if (
                repo.get("archived")
                or repo.get("disabled")
                or (repo.get("permissions") or {}).get("push") is not True
            ):
                raise Refused(
                    "the GitHub login of this computer has no permission to push to this repository"
                )
            if repo.get("default_branch") != snap.default:
                raise Refused(
                    "the default branch on GitHub differs from origin/HEAD here; run: git remote set-head origin -a"
                )
            if not based:
                raise Refused(
                    f"what this is compared with is not on the default branch ({snap.default}) on GitHub; run: git fetch origin"
                )
            if protected or any(r.get("type") in _PROTECTING_RULES for r in rules):
                raise Refused(f"{snap.branch} is protected on GitHub")
        except (GhError, subprocess.TimeoutExpired, OSError, AttributeError, TypeError) as exc:
            raise Refused(
                "GitHub could not be asked whether this may be published (is gh signed in?)", 502
            ) from exc
        if tip and self._run(snap.root, "merge-base", "--is-ancestor", tip, snap.head).returncode:
            raise Refused(
                "origin has commits on this branch that this checkout lacks; fetch and merge them first"
            )
        return pulls

    def _pull_view(self, snap: Snapshot, pulls: list[dict]) -> dict[str, Any] | None:
        if not pulls:
            return None
        pull = next((p for p in pulls if p.get("state") == "open"), pulls[0])
        number = int(pull["number"])
        state = (
            "merged"
            if pull.get("merged_at")
            else "draft"
            if pull.get("state") == "open" and pull.get("draft")
            else str(pull.get("state"))
        )
        changes, comments = "", []
        with contextlib.suppress(
            GhError, subprocess.TimeoutExpired, OSError, AttributeError, TypeError, KeyError
        ):
            paths = [f"repos/{snap.slug}/pulls/{number}/files", f"repos/{snap.slug}/issues/{number}/comments",
                     f"repos/{snap.slug}/pulls/{number}/comments"]  # fmt: skip
            with ThreadPoolExecutor(3) as pool:
                files, talk, inline = pool.map(
                    lambda p: self._api().json(["api", f"{p}?per_page=100"]), paths
                )
            changes = "\n".join(
                f"{f['status']} {f['filename']} +{f['additions']} -{f['deletions']}" for f in files
            )
            for item in [*talk, *inline]:
                where = f" on {item['path']}" if item.get("path") else ""
                comments.append(
                    _printable(
                        f"{(item.get('user') or {}).get('login', '?')}{where}: {item.get('body') or ''}",
                        4000,
                    )
                )
        status = _printable(f"{state} #{number} {pull.get('html_url') or ''}", 256)
        return {
            "status": _redact(status),
            "changes": _redact(changes)[:200_000],
            "comments": [_redact(c) for c in comments[:200]],
        }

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
    def alone(self, root: Path) -> Iterator[None]:
        """Nothing else publishes or restores this checkout meanwhile."""
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self._file(root).with_suffix(".lock"), "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused(
                    "this checkout is being published or restored right now; look again in a moment",
                    409,
                ) from None
            yield

    def _seen(self, root: Path) -> dict[str, dict]:
        try:
            return json.loads(self._file(root).with_suffix(".seen").read_text())
        except (OSError, ValueError):
            return {}

    def _remember(self, root: Path, key: str, pull: dict | None, *, forget: bool = False) -> None:
        """The draft's text as the first review of a revision showed it, as digests. Later reviews of the same revision keep
        it: the app reads the review again before it sends what was typed over the first one."""
        seen = self._seen(root)
        if (key in seen) != forget:
            return
        if forget:
            del seen[key]
        else:
            seen[key] = (
                {}
                if pull is None
                else {
                    field: [
                        _digest(str(pull.get(field) or "")),
                        _digest(_offered(str(pull.get(field) or ""), limit)),
                    ]
                    for field, limit in (("title", MAX_TITLE), ("body", MAX_DESCRIPTION))
                }
            )
        with contextlib.suppress(OSError):
            fd, temporary = tempfile.mkstemp(dir=self.state)
            with os.fdopen(fd, "w") as stream:
                json.dump(dict(list(seen.items())[-MAX_KEPT_REQUESTS:]), stream)
            os.replace(temporary, self._file(root).with_suffix(".seen"))

    def _edits(self, root: Path, key: str, asked: _Request, pull: dict) -> dict[str, str]:
        """What to change on an open draft: only text the person changed, and only over the text the review showed."""
        seen = self._seen(root).get(key) or {}
        edits = {}
        for field, mine, limit in (
            ("title", asked.title, MAX_TITLE),
            ("body", asked.description, MAX_DESCRIPTION),
        ):
            theirs = str(pull.get(field) or "")
            kept = [*seen.get(field, []), _digest(theirs), _digest(_offered(theirs, limit))]
            if _digest(mine) in kept:
                continue
            if not seen or seen[field][0] != _digest(theirs):
                self._remember(
                    root, key, None, forget=True
                )  # the next review shows the text as it is now
                raise Refused(f"the title or description of pull request #{pull['number']} changed on GitHub since this "
                              "review; look at it again", 409)  # fmt: skip
            edits[field] = mine
        return edits

    def _unfinished(self, snap: Snapshot, session: str, records: dict[str, dict]) -> dict | None:
        """The latest publication of this session and branch that stopped, if the checkout is still as it left it."""
        record = max(records.values(), key=lambda r: r.get("at", 0), default=None)
        if not record or record.get("stage") not in ("started", "committed", "pushed"):
            return None
        mine = (
            record.get("session"),
            record.get("branch"),
            record.get("tree"),
            record.get("target"),
        )
        if mine != (session, snap.branch, snap.tree, snap.target):
            return None
        if self._ok(snap.root, "rev-parse", "HEAD^{tree}") != snap.tree and snap.head != record.get(
            "head"
        ):
            return None
        same = snap.head in (record.get("commit"), record.get("head"))
        if same:
            return record
        if record.get("commit"):
            return None
        # A crash between the commit and its record: one commit on the reviewed one, with the message that was asked.
        parents, message, _ = _commit_parts(
            self._run(snap.root, "cat-file", "commit", snap.head).stdout
        )
        return (
            record
            if parents == [record.get("head")]
            and self._cleaned(snap.root, message) == record.get("message")
            else None
        )

    def _cleaned(self, root: Path, message: str) -> str:
        """``message`` as ``git commit --cleanup=whitespace`` records it."""
        return self._run(root, "stripspace", data=message.encode("utf-8", "replace")).stdout.decode(
            errors="replace"
        )

    # -- the two things the gateway asks ---------------------------------------------------------------------------------
    def review(
        self,
        cwd: Path,
        session: str,
        result: dict,
        annotate: Callable[[dict], dict] = dict,
        *,
        busy: bool = False,
    ) -> dict:
        """``result`` of the read-only review, with what publishing would take and whether it can."""
        try:
            snap = self.snapshot(cwd)
            records = self._records(snap.root)
            unfinished = self._unfinished(snap, session, records)
        except (Refused, OSError) as exc:
            reason = exc.reason if isinstance(exc, Refused) else "the checkout cannot be read"
            return _unavailable(annotate(result), reason)
        revision = unfinished["revision"] if unfinished else snap.revision
        out = annotate(
            {**result, "branch": snap.branch, "changes": snap.changes, "revision": revision}
        )
        reason = ""
        pulls: list[dict] = []
        try:
            self._local_checks(snap)
            self._remote_checks(snap, pulls)
            self._open_pull(pulls, snap.default)
            if busy:
                raise Refused(
                    "another agent is working in this checkout; its changes would be published with yours",
                    409,
                )
        except Refused as exc:
            reason = exc.reason
            if (
                not pulls and snap.slug and exc.status != 502
            ):  # not again when nothing answered: the app waits 10 s
                with contextlib.suppress(GhError, subprocess.TimeoutExpired, OSError):
                    pulls = self._pulls(snap)
        if view := self._pull_view(snap, pulls):
            out["pull_request"] = view
        if reason:
            out = _unavailable(out, reason)
        else:
            existing = next((p for p in pulls if p.get("state") == "open"), None)
            self._remember(snap.root, f"{session}:{revision}", existing)
            out.update(_texts(snap, existing), publication={"available": True, "reason": ""})
        out["publication"].update(base=snap.default, files=[{"path": _redact(p), "state": s} for p, s in snap.files],
                                  commits=[_redact("".join(c if c.isprintable() or c == "\n" else " " for c in m))
                                           for m in snap.messages])  # fmt: skip
        return out

    def revision(self, cwd: Path, session: str) -> str | None:
        """The revision ``review`` gives this checkout now; None where it keeps that of the read-only review."""
        try:
            snap = self.snapshot(cwd)
            unfinished = self._unfinished(snap, session, self._records(snap.root))
        except (Refused, OSError):
            return None
        return unfinished["revision"] if unfinished else snap.revision

    def publish(
        self,
        cwd: Path,
        session: str,
        body: object,
        *,
        busy: bool = False,
        actor: tuple[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        asked = _parse(body, session)
        principal = hashlib.sha256(json.dumps(actor).encode()).hexdigest() if actor else None
        root = self._root(cwd)
        with self.alone(root):
            records = self._records(root)
            known = records.get(asked.request_id)
            if known:
                if (
                    known.get("principal") != principal
                    or known.get("fingerprint") != asked.fingerprint
                    or known.get("session") != session
                ):
                    raise Refused("this request_id was already used for another request", 409)
                if known.get("stage") == "done":
                    return 200, {**known["result"], "repeated": True}
            snap = self.snapshot(root)
            unfinished = self._unfinished(snap, session, records)
            if unfinished and unfinished.get("principal") != principal:
                raise Refused(
                    "An earlier publication needs its owner in the original pane. "
                    "If that pane is unavailable, reconcile the branch and draft manually.",
                    409,
                )
            if asked.revision != (unfinished["revision"] if unfinished else snap.revision):
                raise Refused("the checkout changed since this review; look at it again", 409)
            if asked.branch != snap.branch:
                raise Refused("the checkout is on another branch than the reviewed one", 409)
            pushed = bool(unfinished and unfinished.get("pushed"))
            uncertain = bool(unfinished and unfinished.get("push_uncertain"))
            if uncertain and unfinished and unfinished.get("commit"):
                try:
                    pushed = self._remote_tip(snap) == unfinished["commit"]
                    uncertain = not pushed
                except Refused:
                    pass  # Keep the uncertainty until origin confirms it.
            try:
                self._local_checks(snap)
                if busy:
                    raise Refused(
                        "another agent is working in this checkout; wait until it is done", 409
                    )
                key = f"{session}:{asked.revision}"
                self._github_allows(snap, key, asked)  # refuses before anything is committed
                record = {"principal": principal, "fingerprint": asked.fingerprint, "session": session, "branch": snap.branch,
                          "revision": asked.revision, "head": snap.head, "tree": snap.tree, "target": snap.target,
                          "stage": "started", "commit": None, "pushed": pushed, "push_uncertain": uncertain,
                          "message": self._cleaned(root, asked.message),
                          "staged": hashlib.sha256(self._staged(root)).hexdigest()}  # fmt: skip
                if unfinished:
                    record.update({k: unfinished.get(k) for k in ("head", "commit", "staged")})
                self._save(root, records, asked.request_id, record)

                commit = self._commit(snap, asked, records, record)
                record.update(stage="committed", commit=commit)
                self._save(root, records, asked.request_id, record)

                try:  # again: the commit hooks may have run for minutes, and GitHub may say something else by now
                    current = replace(snap, head=commit)
                    self._still_there(current)
                    if self._tree(snap.root) != snap.tree:
                        raise Refused("the checkout changed during commit hooks. Review again", 409)
                    self._local_checks(current)
                    self._github_allows(current, key, asked)
                except Refused as exc:
                    said = (
                        exc.reason
                        if pushed or uncertain
                        else f"committed locally, but not pushed: {exc.reason}"
                    )
                    raise Refused(said, exc.status) from exc
                self._push(snap, commit, records, asked.request_id, record)
                pushed = True

                number, url = self._draft(snap, asked, key)
                done = {"status": "draft", "number": number, "url": url, "branch": snap.branch, "commit": commit,
                        "request_id": asked.request_id}  # fmt: skip
                self._save(
                    root, records, asked.request_id, {**record, "stage": "done", "result": done}
                )
            except (Refused, OSError) as exc:
                if not (pushed or uncertain):
                    raise
                said, status = (
                    (exc.reason, exc.status)
                    if isinstance(exc, Refused)
                    else ("the checkout could not be read", 502)
                )
                prior = (
                    "The branch was pushed."
                    if pushed
                    else "The earlier push could not be confirmed."
                )
                raise Refused(f"{prior} {said}", status) from exc
            return 201, {**done, "repeated": False}

    def _github_allows(self, snap: Snapshot, key: str, asked: _Request) -> None:
        if pull := self._open_pull(self._remote_checks(snap), snap.default):
            self._edits(snap.root, key, asked, pull)

    def _still_there(self, snap: Snapshot) -> None:
        here = (
            self._ok(snap.root, "symbolic-ref", "-q", "HEAD"),
            self._ok(snap.root, "rev-parse", "HEAD"),
        )
        if here != (f"refs/heads/{snap.branch}", snap.head):
            raise Refused("the checkout moved to another branch or commit while it was being checked; nothing was "
                          "committed", 409)  # fmt: skip

    def _staged(self, root: Path) -> bytes:
        """What the real index holds, which a mere ``git status`` elsewhere does not change."""
        done = self._run(root, "ls-files", "--stage", "-v", "-z")
        if done.returncode:
            raise Refused("the index of this checkout cannot be read")
        return done.stdout

    def _adopt_index(self, root: Path, made: Path, before: bytes) -> None:
        """Put the index the commit was made with in place of the real one, under git's lock, and only if the real one still
        holds what it held. Otherwise it is somebody else's now and stays."""
        index = self._index(root)
        lock = index.with_name(index.name + ".lock")
        try:
            handle = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        except OSError:
            return
        installed = False
        try:
            with os.fdopen(handle, "wb") as stream:
                if self._staged(root) != before:
                    return
                stream.write(made.read_bytes())
            os.replace(lock, index)
            installed = True
        finally:
            if not installed:
                lock.unlink(missing_ok=True)

    def _commit(
        self, snap: Snapshot, asked: _Request, records: dict[str, dict], record: dict
    ) -> str:
        """Commit with an index of its own, so that a commit that fails or is refused leaves nothing to put back."""
        self._still_there(snap)
        before = self._staged(snap.root)
        if self._git(snap.root, "rev-parse", "HEAD^{tree}").strip() == snap.tree:
            # Nothing left to commit. A gateway stopped between the commit and the index leaves the index as it was.
            if snap.head != record["head"] and hashlib.sha256(before).hexdigest() == record.get(
                "staged"
            ):
                with self._index_copy(snap.root) as (copy, env):
                    if self._add_all(snap.root, env) == snap.tree:
                        self._adopt_index(snap.root, copy, before)
            return snap.head
        with self._index_copy(snap.root) as (copy, env):
            if self._add_all(snap.root, env) != snap.tree:
                raise Refused(
                    "the checkout changed while it was being committed; look at it again", 409
                )
            self._still_there(snap)  # last thing before git writes to whatever HEAD is
            try:
                done = self._run(snap.root, "commit", "-q", "--cleanup=whitespace", "-F", "-", data=asked.message.encode(),
                                 seconds=HOOK_SECONDS, env=env)  # fmt: skip
            except Refused:
                if self._git(snap.root, "rev-parse", "HEAD").strip() == snap.head:
                    raise
                done = None  # a hook ran out of time after the commit was made
            commit = self._git(snap.root, "rev-parse", "HEAD").strip()
            if done is not None and done.returncode and commit == snap.head:
                said = _printable((done.stdout + done.stderr).decode(errors="replace"), 500)
                raise Refused(f"the commit was refused (a git hook?): {said}")
            holds = self._ok(snap.root, "rev-parse", f"{commit}^{{tree}}")
            if holds == self._git(snap.root, "write-tree", env=env).strip():
                self._adopt_index(snap.root, copy, before)
        raw = self._run(snap.root, "cat-file", "commit", commit).stdout
        parents, committed_message, plain = _commit_parts(raw)
        made = (holds, parents, self._ok(snap.root, "symbolic-ref", "-q", "HEAD"))
        if (
            made != (snap.tree, [snap.head], f"refs/heads/{snap.branch}")
            or self._cleaned(snap.root, committed_message) != record["message"]
            or not plain
            or _found(raw)
        ):
            self._save(
                snap.root,
                records,
                asked.request_id,
                {**record, "stage": "abandoned", "commit": commit},
            )
            raise Refused("a git hook or another program changed what was committed. It is committed here but was not "
                          "pushed; review it again", 409)  # fmt: skip
        return commit

    def _push(
        self, snap: Snapshot, commit: str, records: dict[str, dict], request_id: str, record: dict
    ) -> None:
        """Exactly this commit to the branch of the same name. Never forced, and the hooks run."""
        try:
            done = self._run(snap.root, "push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no", "origin",
                             f"{commit}:refs/heads/{snap.branch}", seconds=HOOK_SECONDS)  # fmt: skip
        except Refused:
            done = None  # ran out of time: origin may have taken it all the same
        try:
            tip = self._remote_tip(snap)
        except Refused:
            tip = None
        if tip == commit or (done is not None and done.returncode == 0):
            record.update(stage="pushed", pushed=True, push_uncertain=False)
            self._save(snap.root, records, request_id, record)
            if tip != commit:
                raise Refused(
                    "The branch was pushed, but origin does not show the pushed commit. "
                    + _RECOVERY,
                    502,
                )
            return
        if tip is None:
            record["push_uncertain"] = True
            self._save(snap.root, records, request_id, record)
            raise Refused(
                "Committed locally. Origin could not be read, so it may have been pushed. "
                + _RECOVERY,
                502,
            )
        if done is None:
            raise Refused(
                "committed locally, but the push did not finish and origin does not have it. "
                + _RECOVERY,
                502,
            )
        said = _printable(done.stderr.decode(errors="replace"), 400)
        said = re.sub(r"(?:https?|ssh)://\S+|\S+@\S+:\S+", "<remote>", said)
        raise Refused(
            f"committed locally, but the push failed: {said}. {_RECOVERY}",
            502,
        )

    def _draft(self, snap: Snapshot, asked: _Request, key: str) -> tuple[int, str]:
        """Open the draft, or bring the branch's open draft up to what was confirmed."""
        try:
            pull = self._open_pull(self._pulls(snap), snap.default)
            text = {"title": asked.title, "body": asked.description}
            if pull:
                made, edits = pull, self._edits(snap.root, key, asked, pull)
                if edits:
                    made = self._api(GH_WRITE_SECONDS).write(
                        "PATCH", f"repos/{snap.slug}/pulls/{int(pull['number'])}", edits
                    )
            else:
                made = self._api(GH_WRITE_SECONDS).write(
                    "POST",
                    f"repos/{snap.slug}/pulls",
                    {**text, "head": snap.branch, "base": snap.default, "draft": True},
                )
            if made.get("draft") is not True:
                raise Refused("GitHub did not confirm a draft pull request. " + _RECOVERY, 502)
            return int(made["number"]), str(made.get("html_url") or "")
        except (
            GhError,
            subprocess.TimeoutExpired,
            OSError,
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
        ) as exc:
            said = _printable(str(exc), 200)
            raise Refused(
                f"the draft pull request could not be confirmed: {said}. {_RECOVERY}",
                502,
            ) from exc


async def handle(gateway: Any, request: web.Request) -> web.Response:
    """``POST /v1/panes/{pane}/review/publish``. The only way anything is published: no message or agent does it."""
    if request["level"] != "control" or gateway.cfg.ssh_host or "Origin" in request.headers:
        return web.json_response(
            {"error": "only an app on a device that may type can publish"}, status=403
        )
    if not gateway.cfg.publish_roots:
        return web.json_response(
            {"error": "publication is not enabled here (terminal_gateway.publish_roots)"},
            status=404,
        )
    if request.content_type != "application/json":
        return web.json_response({"error": "send Content-Type: application/json"}, status=415)
    pane = request.match_info["pane"]
    try:
        raw = await request.read()
        body = json.loads(raw) if len(raw) <= MAX_BODY_BYTES else None
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict) or not _PANE.fullmatch(pane):
        return web.json_response(
            {"error": "the request is not a JSON object of a sane size"}, status=400
        )

    from .session_checkpoints import Refused as ScopeRefused
    from .terminal_gateway import HerdrError  # it imports this module

    async def work() -> tuple[int, dict[str, Any]]:
        publisher: Publisher = gateway.publication
        try:
            scope = await gateway.checkpoints._scope(request)
            key, cwd = scope.key, Path(scope.pane["cwd"])
            if not scope.owner or request.headers.get("X-Herdr-Session") != key:
                raise Refused("the agent session changed; nothing was published", 409)
            if await asyncio.to_thread(publisher.checkout, cwd) != scope.root:
                raise Refused("publication is not enabled for this checkout", 404)
            if gateway._changes.locked():
                raise Refused(
                    "another change is being made on this computer; nothing was published. Try again",
                    409,
                )

            async def submit() -> tuple[int, dict[str, Any]]:
                # Only a new write needs the current project record. A completed request
                # already binds the exact original body (including all project IDs) and scope.
                ids = ("project_id", "milestone_id", "session_id")
                if any(k in body for k in ids):

                    def current_review() -> dict:
                        return publisher.review(
                            cwd,
                            key,
                            {"session_key": key},
                            lambda r: enrich(
                                r, gateway.cfg.review_records, scope.owner, scope.root
                            ),
                        )

                    fresh = await asyncio.to_thread(current_review)
                    if any(body.get(k) != fresh.get(k) for k in ids):
                        raise Refused(
                            "the project of this session changed; look at the review again", 409
                        )
                # Project checks may have waited on GitHub. Rebind the pane before committing.
                current = await gateway.checkpoints._scope(request)
                if (
                    current.key != key
                    or current.root != scope.root
                    or current.owner != scope.owner
                    or current.pane["cwd"] != scope.pane["cwd"]
                ):
                    raise Refused("the agent session changed; nothing was published", 409)
                return await asyncio.to_thread(
                    publisher.publish,
                    cwd,
                    key,
                    body,
                    busy=scope.others_working or current.others_working,
                    actor=(scope.owner, pane),
                )

            async with gateway._changes:
                return await gateway.checkpoints.tracked(
                    scope, "publish", body.get("request_id"), body, submit
                )
        except Refused as exc:
            return exc.status, {"error": exc.reason}
        except ScopeRefused as exc:
            return exc.status, exc.body
        except HerdrError:
            return 502, {"error": "herdr did not answer on this host; nothing was published"}
        except OSError:
            return 502, {"error": "the checkout could not be read or written"}

    facts = {
        "pane": pane,
        **{
            k: str(body.get(k))[:255].encode("utf-8", "replace").decode()
            for k in ("branch", "revision", "request_id")
            if body.get(k)
        },
    }
    return await gateway._recorded(request, "session.publish", facts, work)


def _size(path: Path) -> int:
    try:
        return 0 if path.is_symlink() or not path.is_file() else path.stat().st_size
    except OSError:
        return 0


def _pipeline(text: str) -> None:
    try:
        mode = parse_pipeline_config(text).mode
    except (PipelineConfigError, RecursionError):
        raise Refused(
            f"{PIPELINE_FILE} cannot be read, so how this repository publishes is not known"
        ) from None
    if mode is Mode.ON:
        raise Refused(f"{PIPELINE_FILE} is at mode on: this repository publishes through `herdr-eng ship` only. "
                      "Ask the agent in the session to run it")  # fmt: skip


def _written_rules(name: str, text: str) -> None:
    first, *rest = text.split("\n")  # a sentence may be wrapped over lines
    joined = first + "".join(("\n" if _NEW_LINE.match(line) else " ") + line for line in rest)
    for sentence in filter(None, re.split(r"\n|;|(?<=[.!?])\s+", joined)):
        if re.search(
            r"(?i)\b(push(?:es|ing)?|publish(?:ing)?|prs?|pull[ -]requests?)\b", sentence
        ) and re.search(
            r"(?i)\b(approv\w*|permission|sign[ -]?off|ask|authorization|consent)\b", sentence
        ):
            raise Refused(f"{name} may require approval. Verify the rule and publish manually.")
        if re.search(r"(?i)herdr-eng ship|merge-it", sentence) and "pipeline.yaml" not in sentence:
            raise Refused(f"{name} asks for another way to publish: “{_quoted(sentence)}”")
        forbidding = _FORBIDS_PLAINLY.search(sentence) is not None
        for match in _FORBIDS.finditer(sentence):
            other = (
                "force" in (match.group("gap") or "").lower()
            )  # "never force-push": nothing here forces
            forbidding = forbidding or not (
                other or _OTHER_TARGET.match(match.group("rest").lstrip())
            )
        if forbidding:
            raise Refused(f"{name} forbids publishing: “{_quoted(sentence)}”")


def _quoted(sentence: str) -> str:
    return _printable(sentence, 160).strip("-*# ")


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
    listed = "\n".join(f"- {_printable(_redact(p), 200)}" for p, _ in snap.files[:100])
    if len(snap.files) > 100:
        listed += f"\n- and {len(snap.files) - 100} more"
    description = f"Changes on `{snap.branch}` against `{snap.default}`:\n\n{listed}\n"
    if snap.subjects:
        description += (
            "\nCommits already on the branch:\n\n"
            + "\n".join(f"- {_printable(_redact(s), 200)}" for s in snap.subjects)
            + "\n"
        )
    description += "\nTesting and expected behaviour are not documented yet."
    return {
        "commit_message": _redact(subject)[:200],
        "title": _offered(str(existing["title"]), MAX_TITLE)
        if existing and existing.get("title")
        else heading[:MAX_TITLE],
        "description": _offered(str(existing["body"]), MAX_DESCRIPTION)
        if existing and existing.get("body")
        else description,
    }
