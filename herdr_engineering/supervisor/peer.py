"""Peer approvals: another session of the owner answers an escalated prompt, so the owner is not the bottleneck.

When policy escalates a pane prompt that is marked peer-approvable, the supervisor files a REQUEST in a durable inbox
instead of waiting for the human. Another of the owner's own sessions answers with a RESPONSE (`supervisor approvals
approve <id> --by <session> --hash <hash>`). A response releases exactly one prompt, once, and only when all hold:

* its author is on the owner-controlled allowlist (`approvers_file`, owner-only, never written by supervisor code);
* it names an open request id and the action hash of that exact action (no wildcard, no class approval);
* it is the first answer, not expired and not replayed (a `done/` marker is created exclusively);
* it was written by this OS user into a 0700, non-symlinked inbox (the file-inbox transport);
* its author is not the requesting pane itself.

Text anywhere else (a pane screen, a hand-back, a `note` field) never counts. The hard floor below is never released by
a peer approval, and the loop still applies the kill switch, `LimitGuard`, human lock and branch gate after it."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .audit import AuditLog, excerpt_hash
from .models import LOCAL_MACHINE, Finding, PromptKind
from .policy import (
    PROTECTED_PATH,
    approve_guard,
)

DEFAULT_TTL_S = 900.0
CLAIM_TTL_S = 120.0  # a claim never settled (crashed loop) is reclaimable after this
REFILE_COOLDOWN_S = 3600.0  # after an answer or an expiry the same prompt goes to the human, not to a new request


def approvers_file() -> Path:
    """The owner-controlled allowlist path; resolved on use, because an unresolvable home must not break import."""
    return Path.home() / ".config" / "herdr-eng" / "supervisor-approvers.yaml"


_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/-]{0,63}")
_ID = re.compile(r"pa-[0-9a-f]{8}")
_PEER_KINDS = frozenset({PromptKind.PERMISSION, PromptKind.CONTINUE_CONFIRM})
# Released only by the owner directly, whatever a policy rule or a response says.
_FLOOR: tuple[tuple[str, re.Pattern[str]], ...] = tuple((name, re.compile(rx, re.IGNORECASE)) for name, rx in (
    ("force push", r"\bpush\b[^\n]*(?:--force|\s-\w*f\b|\s\+\S)"),
    ("push or merge of a protected branch", r"(?<![\w.-])(?:main|master|trunk|develop|release[\w.-]*|prod|production)(?![\w.-])"),
    ("--admin or a merge", r"--admin\b|\bgh\s+pr\s+merge\b|\bgit\s+merge\b"),
    ("production deploy or rollout", r"\b(?:deploy|herdr-deploy|rollout|terraform|helm|kubectl|ansible-playbook)\b|\bprod(?:uction)?\b"),
    ("credential minting or use", r"\b(?:auth\s+(?:token|login|refresh)|sts|iam|ssh-keygen|genrsa|vault|credentials?|secrets?|"
                                  r"tokens?|passwords?|passwd|api[_-]?key|keychain|security)\b|\bcreate-(?:access-key|token)\b"),
    ("permission change or privilege", r"\b(?:chmod|chown|chgrp|setfacl|sudo|su|doas|visudo|usermod|permissions?|allowlist)\b"),
    ("delete or destroy", r"\b(?:rm|rmdir|unlink|shred|truncate|prune|destroy|delete|drop|wipe|mkfs|dd)\b|\bgit\s+(?:clean|reset|restore)\b|--delete\b"),
    ("download piped to a shell, or a payment", r"\|\s*(?:sh|bash|zsh)\b|\b(?:payments?|billing|stripe|invoice)\b"),
))


class PeerError(ValueError):
    """The peer-approval transport is unusable (unsafe inbox, bad allowlist); callers fall back to the human."""


def action_hash(finding: Finding) -> str:
    """Identity of one exact action at one pane: pane, harness, kind, the action text and the prompt's excerpt hash."""
    body = json.dumps({"v": 1, "pane": finding.pane.key, "harness": finding.pane.harness.value,
                       "kind": finding.kind.value, "action": finding.action or "",
                       "excerpt": excerpt_hash(finding.excerpt)}, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def hard_floor(finding: Finding) -> str | None:
    """Why a peer approval may never release this finding, or None. Re-checked when a request is filed and when it is used."""
    action = finding.action or ""
    if finding.kind not in _PEER_KINDS:
        return "only a yes/no permission or continue prompt can be answered by a peer"
    if not action.strip():
        return "an approval needs one plain single-line command"
    guard = approve_guard(finding.pane, action)
    if guard:
        return guard[1].replace("{rule} matched but", "peer approval refused:").replace("{rule}", "peer approval")
    if PROTECTED_PATH.search(finding.excerpt):
        return "touches an agent, git, CI, policy or secret path"
    for name, rx in _FLOOR:
        if rx.search(action):
            return f"hard floor: {name}"
    if finding.pane.machine != LOCAL_MACHINE and re.search(r"\b(?:rm|delete|remove|kill|stop)\b", action, re.IGNORECASE):
        return "hard floor: a delete on a remote machine"
    return None


def _owner_only(st: os.stat_result, *, directory: bool) -> str | None:
    if st.st_uid != os.geteuid():
        return "not owned by the current user"
    if st.st_mode & 0o077:
        return f"mode {stat.S_IMODE(st.st_mode):04o} lets group or others in (need {'0700' if directory else '0600'})"
    if directory and not stat.S_ISDIR(st.st_mode) or not directory and not stat.S_ISREG(st.st_mode):
        return "not a plain directory" if directory else "not a regular file"
    return None


def _read_owned_file(path: Path) -> str:
    """Read a regular file that this user owns and nobody else can write; never through a symlink."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise PeerError(f"{path}: {exc.strerror or exc}") from exc
    try:
        problem = _owner_only(os.fstat(fd), directory=False)
        if problem:
            raise PeerError(f"{path}: {problem}")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            return fh.read()
    except UnicodeDecodeError as exc:
        raise PeerError(f"{path}: not text") from exc
    finally:
        if fd >= 0:
            os.close(fd)


def _write_new(path: Path, payload: dict[str, Any]) -> None:
    """Create `path` exclusively (0600, no symlink following). FileExistsError means somebody got there first."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, sort_keys=True))


def load_approvers(path: Path) -> frozenset[str]:
    """The owner's allowlist. The file lives outside the agent-writable policy, is owner-only (mode 0600) and is never
    written by supervisor code. Format: `approvers: [name, ...]` (or mappings with a `name`)."""
    parent = path.parent
    try:
        pst = os.lstat(parent)
    except OSError as exc:
        raise PeerError(f"{parent}: {exc.strerror or exc}") from exc
    if stat.S_ISLNK(pst.st_mode) or pst.st_uid != os.geteuid() or pst.st_mode & 0o022:
        raise PeerError(f"{parent}: must be a real directory owned by the current user and not group/world-writable")
    try:
        data = yaml.safe_load(_read_owned_file(path))
    except yaml.YAMLError as exc:
        raise PeerError(f"{path}: not valid YAML ({exc})") from exc
    entries = data.get("approvers") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise PeerError(f"{path}: needs `approvers:` as a list of session names")
    names = {str(e.get("name") if isinstance(e, dict) else e) for e in entries}
    if not names or not all(_NAME.fullmatch(n) for n in names):
        raise PeerError(f"{path}: approver names must be 1-64 plain characters (letters, digits, . _ : @ / -)")
    return frozenset(names)


@dataclass(frozen=True)
class Request:
    id: str
    pane: str
    machine: str
    harness: str
    kind: str
    action: str
    rule_id: str
    reason: str
    action_hash: str
    created: float
    expires: float

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "pane": self.pane, "machine": self.machine, "harness": self.harness, "kind": self.kind,
                "action": self.action, "rule_id": self.rule_id, "reason": self.reason,
                "action_hash": self.action_hash, "created": self.created, "expires": self.expires}


def _request_from(raw: Any) -> Request | None:
    try:
        req = Request(str(raw["id"]), str(raw["pane"]), str(raw["machine"]), str(raw["harness"]), str(raw["kind"]),
                      str(raw["action"]), str(raw["rule_id"]), str(raw["reason"]), str(raw["action_hash"]),
                      float(raw["created"]), float(raw["expires"]))
    except (KeyError, TypeError, ValueError):
        return None
    return req if _ID.fullmatch(req.id) else None


@dataclass(frozen=True)
class Pending:
    request: Request


@dataclass(frozen=True)
class Granted:
    request: Request
    by: str


@dataclass(frozen=True)
class Unavailable:
    reason: str


class PeerInbox:
    """The durable inbox under `<state>/peer/`: `requests/`, `responses/`, `done/` (single-use markers), `rejected/`."""

    SUBDIRS = ("requests", "responses", "done", "rejected")

    def __init__(self, root: Path, approvers_file: Path, audit: AuditLog, *, ttl_s: float = DEFAULT_TTL_S,
                 clock: Callable[[], float] = time.time) -> None:
        self.root = root
        self.approvers_file = approvers_file
        self.audit = audit
        self.ttl_s = ttl_s
        self._clock = clock

    # --- transport safety -------------------------------------------------------------------------------------
    def ensure(self) -> None:
        """Create the inbox (0700) when missing and refuse any that is a symlink, not ours, or open to others."""
        for path in (self.root, *(self.root / sub for sub in self.SUBDIRS)):
            if not os.path.lexists(path):
                path.parent.mkdir(parents=True, exist_ok=True)
                os.mkdir(path, 0o700)
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                raise PeerError(f"{path}: is a symlink; the peer inbox must be a real directory")
            problem = _owner_only(st, directory=True)
            if problem:
                raise PeerError(f"{path}: {problem}")

    def approvers(self) -> frozenset[str]:
        return load_approvers(self.approvers_file)

    # --- reading ------------------------------------------------------------------------------------------------
    def _json_files(self, sub: str) -> list[tuple[Path, Any]]:
        out: list[tuple[Path, Any]] = []
        for path in sorted((self.root / sub).glob("*.json")):
            try:
                out.append((path, json.loads(_read_owned_file(path))))
            except (PeerError, ValueError):
                self._reject(path, "unreadable, not owner-only or not JSON")
        return out

    def requests(self) -> list[Request]:
        found = [r for _, raw in self._json_files("requests") if (r := _request_from(raw)) is not None]
        return sorted(found, key=lambda r: r.created)

    def request(self, request_id: str) -> Request | None:
        return next((r for r in self.requests() if r.id == request_id), None)

    def done(self, request_id: str) -> dict[str, Any] | None:
        try:
            raw = json.loads(_read_owned_file(self.root / "done" / f"{request_id}.json"))
        except (PeerError, ValueError):
            return None
        return raw if isinstance(raw, dict) else None

    def open_requests(self) -> list[Request]:
        now = self._clock()
        return [r for r in self.requests() if self.done(r.id) is None and now < r.expires]

    def _reject(self, path: Path, reason: str) -> None:
        """Move a bad file aside (a symlink is moved as a link, never followed) and audit it once."""
        try:
            target = self.root / "rejected" / f"{int(self._clock())}-{secrets.token_hex(3)}-{path.name}"
            os.rename(path, target)
        except OSError:
            return
        self.audit.record_event("peer_rejected", file=path.name, reason=reason)

    # --- writing ------------------------------------------------------------------------------------------------
    def file_request(self, finding: Finding, rule_reason: str) -> Request:
        now = self._clock()
        request = Request(f"pa-{secrets.token_hex(4)}", finding.pane.key, finding.pane.machine,
                          finding.pane.harness.value, finding.kind.value, finding.action or "", finding.rule_id,
                          rule_reason, action_hash(finding), now, now + self.ttl_s)
        _write_new(self.root / "requests" / f"{request.id}.json", request.to_json())
        self.audit.record_event("peer_request", id=request.id, pane=request.pane, harness=request.harness,
                                action=request.action, rule_id=request.rule_id, action_hash=request.action_hash,
                                expires=request.expires)
        return request

    def respond(self, request_id: str, decision: str, by: str, given_hash: str) -> Path:
        """What `supervisor approvals approve|deny` does: validate early and write one 0600 response file."""
        if decision not in ("approve", "deny"):
            raise PeerError("decision must be approve or deny")
        self.ensure()
        if by not in self.approvers():
            raise PeerError(f"{by!r} is not on the approvers allowlist ({self.approvers_file})")
        request = self.request(request_id)
        if request is None or self.done(request_id) is not None or self._clock() >= request.expires:
            raise PeerError(f"{request_id}: no open request with that id (unknown, answered or expired)")
        if decision == "approve" and given_hash != request.action_hash:
            raise PeerError("the hash does not match the request's action hash; run `approvals show` and compare")
        path = self.root / "responses" / f"{request_id}.{secrets.token_hex(3)}.json"
        _write_new(path, {"request_id": request_id, "decision": decision, "by": by, "action_hash": given_hash,
                          "ts": self._clock()})
        return path

    def _finish(self, request_id: str, state: str, **fields: Any) -> bool:
        """Create the single-use marker exclusively; False when another loop already did."""
        try:
            _write_new(self.root / "done" / f"{request_id}.json", {"state": state, "ts": self._clock(), **fields})
        except FileExistsError:
            return False
        return True

    def _replace_marker(self, request_id: str, state: str, **fields: Any) -> None:
        """Swap the marker atomically (temp file + rename): there is no moment without one, and a crash leaves either."""
        final = self.root / "done" / f"{request_id}.json"
        tmp = self.root / "done" / f"{request_id}.{secrets.token_hex(3)}.tmp"
        _write_new(tmp, {"state": state, "ts": self._clock(), **fields})
        os.replace(tmp, final)

    # --- the decision -------------------------------------------------------------------------------------------
    def _answer(self, request: Request, approvers: frozenset[str]) -> tuple[str, str] | None:
        """The first valid (decision, author) for a request; every invalid response is moved aside and audited."""
        pane_ids = {request.pane, request.pane.split("/", 1)[-1]}
        for path, raw in self._json_files("responses"):
            if not isinstance(raw, dict) or raw.get("request_id") != request.id:
                continue
            by, decision, given = str(raw.get("by")), raw.get("decision"), raw.get("action_hash")
            ts = raw.get("ts")
            problem = None
            if by not in approvers:
                problem = "author is not on the approvers allowlist"
            elif by in pane_ids:
                problem = "a pane cannot approve its own request"
            elif decision not in ("approve", "deny"):
                problem = "unknown decision"
            elif isinstance(ts, bool) or not isinstance(ts, (int, float)) or ts < request.created or ts >= request.expires:
                problem = "response time is outside the request's lifetime"
            elif decision == "approve" and given != request.action_hash:
                problem = "action hash does not match the request"
            if problem:
                self.audit.record_event("peer_response", id=request.id, by=by, decision=str(decision), accepted=False,
                                        reason=problem, action_hash=str(given))
                self._reject(path, problem)
                continue
            return str(decision), by
        return None

    def step(self, finding: Finding, *, floor: Callable[[Finding], str | None] = hard_floor) -> Pending | Granted | Unavailable:
        """For one peer-approvable ESCALATE finding: file or find its request and say whether a valid approval exists.
        A Granted result has claimed the single-use marker: call `settle` with the outcome."""
        why = floor(finding)
        if why:
            return Unavailable(why)
        try:
            self.ensure()
            approvers = self.approvers()
        except (PeerError, OSError) as exc:
            return Unavailable(f"peer approvals unavailable: {exc}")
        digest = action_hash(finding)
        now = self._clock()
        reclaimed = False
        mine = [r for r in self.requests() if r.action_hash == digest]
        latest = mine[-1] if mine else None
        if latest is not None:
            marker = self.done(latest.id)
            if marker is not None and marker.get("state") == "claimed" and now - float(marker.get("ts", 0)) >= CLAIM_TTL_S \
                    and now < latest.expires:
                self._replace_marker(latest.id, "reclaimed", by=str(marker.get("by", "")))  # the loop died before settle()
                self.audit.record_event("peer_reclaimed", id=latest.id, pane=latest.pane, action_hash=digest)
                marker, reclaimed = None, True
            if marker is not None:
                if now - float(marker.get("ts", 0)) < REFILE_COOLDOWN_S:
                    return Unavailable(f"request {latest.id} was already {marker.get('state')}; a human decides now")
                latest = None
            elif now >= latest.expires:
                self._finish(latest.id, "expired")
                self.audit.record_event("peer_expired", id=latest.id, pane=latest.pane, action_hash=digest)
                return Unavailable(f"request {latest.id} expired unanswered; a human decides now")
        if latest is None:
            return Pending(self.file_request(finding, finding.reason))
        answer = self._answer(latest, approvers)
        if answer is None:
            return Pending(latest)
        decision, by = answer
        if decision == "deny":
            if self._finish(latest.id, "denied", by=by):
                self.audit.record_event("peer_response", id=latest.id, by=by, decision="deny", accepted=True,
                                        action_hash=digest)
            return Unavailable(f"request {latest.id} was denied by {by}; a human decides now")
        if reclaimed:
            self._replace_marker(latest.id, "claimed", by=by)
        elif not self._finish(latest.id, "claimed", by=by):
            return Unavailable(f"request {latest.id} was already used")
        self.audit.record_event("peer_response", id=latest.id, by=by, decision="approve", accepted=True,
                                action_hash=digest, pane=latest.pane, action=latest.action)
        return Granted(latest, by)

    def settle(self, grant: Granted, *, burn: bool, result: str) -> None:
        """Burn the approval when keys went out or the prompt moved on; release it when a safeguard only paused the send."""
        if burn:
            self._replace_marker(grant.request.id, "consumed", by=grant.by, result=result)
        else:
            (self.root / "done" / f"{grant.request.id}.json").unlink(missing_ok=True)
        self.audit.record_event("peer_outcome", id=grant.request.id, by=grant.by, result=result, consumed=burn,
                                action_hash=grant.request.action_hash)
