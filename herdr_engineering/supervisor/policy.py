"""YAML policy: which prompts the supervisor may approve. First matching rule wins; no match = ESCALATE."""

from __future__ import annotations

import fnmatch
import os
import posixpath
import re
import unicodedata
from dataclasses import dataclass, field
from enum import StrEnum
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from .context import checkout_root, effective_cwd, same_checkout
from .models import (
    CI_PUSHING_ACTIONS,
    LOCAL_MACHINE,
    STALL_KINDS,
    CiAction,
    Harness,
    PaneRef,
    PromptKind,
    Remediation,
    Verdict,
)

DEFAULT_POLICY_FILE = Path(str(resources.files(__package__) / "data" / "supervisor-policy.default.yaml"))
POLICY_VERSION = 1
SUSPECT_RULE_ID = "suspect-injection"
STALL_RULE_ID = "stall"
_RULE_KEYS = {"id", "verdict", "reason", "harness", "kind", "action", "cwd_glob", "machine", "branch", "peer_approvable"}
_TOP_KEYS = {"version", "rules", "limits", "remediations", "ci", "dispatch", "restart", "permsync", "peer"}
_CI_KEYS = {"pending_too_long_minutes", "actions"}
_LIMIT_KEYS = ("per_pane_per_hour", "global_per_hour", "breaker_threshold", "breaker_window_s")
# An APPROVE applies to exactly one physical line. A permission box may carry a description line under the command, but
# free text cannot be told from a second shell command (`Git push --force` runs on a case-insensitive filesystem), so any
# line break, other control or format character, or non-ASCII space in the action downgrades an approval to ESCALATE.
_UNSAFE_CHAR_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
# Programs whose capitalised spelling still runs them on a case-insensitive filesystem (macOS APFS default).
_KNOWN_PROGRAMS = frozenset({
    "git", "gh", "rm", "sudo", "su", "docker", "kubectl", "terraform", "helm", "ansible-playbook", "ssh", "scp", "curl", "wget",
    "make", "python", "python3", "pytest", "uv", "ruff", "npm", "npx", "node", "go", "cargo", "ls", "cat", "head", "tail", "wc",
    "which", "grep", "rg", "pwd", "mv", "cp", "chmod", "chown", "dd", "find", "xargs", "sed", "sh", "bash", "zsh", "env",
    "herdr-eng", "herdr-deploy", "edit"})
# Agent permission and config files, git internals and hooks, CI config, the supervisor's own policy and state, and
# secrets. An edit to any of these changes what an agent or the pipeline may do later, so a human decides. This guard is
# built in: it runs after the rules match and no policy file can lift it.
PROTECTED_PATH_RULE_ID = "guard-protected-path"
# The single list of protected path patterns. Each entry is a `/`-separated path suffix; `*` inside a component is a
# wildcard. Both the path regex below and the unquoted-glob guard are generated from these two tuples, so they cannot drift.
# Credential stores first (permsync masks rules naming them too), then agent, git, CI, shell-startup and policy paths.
CREDENTIAL_PATHS: tuple[str, ...] = (
    ".ssh", ".aws", ".azure", ".gcloud", ".config/gcloud", ".gnupg", ".kube", ".docker/config.json", ".config/gh",
    ".netrc", ".npmrc", ".pypirc", ".pgpass", ".git-credentials", ".env*", "authorized_keys",
    "*.tfstate", "*.tfstate.backup", "*.tfvars", "service-account*.json", "*.keychain", "*.keychain-db", "*.kdbx",
    "Library/Keychains", "Library/Cookies",
    "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*",
)
PROTECTED_PATHS: tuple[str, ...] = CREDENTIAL_PATHS + (
    ".claude", ".codex", ".pi", ".opencode", ".git", ".github", ".husky", ".ai-sync", ".gitconfig", ".gitattributes",
    ".gitmodules", ".gitlab-ci*", ".woodpecker*", ".pre-commit-config*",
    ".bashrc", ".bash_profile", ".bash_login", ".bash_logout", ".bashenv", ".profile", ".zshrc", ".zshenv", ".zprofile",
    ".zlogin", ".zlogout", ".zsh_profile", ".zsh_login", ".config/fish",
    "Library/LaunchAgents", "Library/LaunchDaemons", "crontab", "settings*.json", "AGENTS.md", "CLAUDE.md",
    "supervisor-policy*", "supervisor-pricing*", "supervisor-approvers*", ".config/herdr-eng", ".local/share/herdr-engineering",
)


def _entry_regex(entry: str) -> str:
    body = "/".join("[\\w.-]*".join(re.escape(part) for part in comp.split("*")) for comp in entry.split("/"))
    return body + (r"(?![\w.-])" if entry.startswith(".") else "")


def path_regex(entries: tuple[str, ...]) -> re.Pattern[str]:
    """A case-insensitive search regex that finds any of `entries` as a path suffix inside a command line."""
    return re.compile(r"(?<![\w.-])(?:" + "|".join(_entry_regex(e) for e in entries) + ")", re.IGNORECASE)


PROTECTED_PATH = path_regex(PROTECTED_PATHS)
_PROTECTED_PATH = PROTECTED_PATH


class PolicyError(ValueError):
    pass


MAX_BRANCH_AGE_S = 30.0  # a branch-gated approval needs a branch read at most this long ago


@dataclass(frozen=True)
class Rule:
    id: str
    verdict: Verdict
    reason: str
    harness: frozenset[Harness] | None = None
    kind: frozenset[PromptKind] | None = None
    action: re.Pattern[str] | None = None
    cwd_glob: tuple[str, ...] | None = None
    machine: frozenset[str] | None = None
    branch: re.Pattern[str] | None = None
    peer_approvable: bool = False  # an ESCALATE rule a peer approval may release (never the built-in hard floor)

    def matches(self, pane: PaneRef, kind: PromptKind, action: str | None, branch: str | None) -> bool:
        if self.harness is not None and pane.harness not in self.harness:
            return False
        if self.kind is not None and kind not in self.kind:
            return False
        if self.machine is not None and pane.machine not in self.machine:
            return False
        if self.cwd_glob is not None and not (
                pane.cwd and any(fnmatch.fnmatchcase(pane.cwd, g) for g in self.cwd_glob)):
            return False
        if self.action is not None and not (action and self.action.search(action)):
            return False
        return not (self.branch is not None and not (branch and self.branch.fullmatch(branch)))


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    rule_id: str
    reason: str
    gated_branch: str | None = None  # set when the matched rule is branch-gated: the branch it was decided on
    peer_approvable: bool = False  # ESCALATE only: a peer approval may release it (see peer.py for the hard floor)


@dataclass(frozen=True)
class Limits:
    """Blast-radius caps; the defaults apply when the policy file has no `limits:` section."""
    per_pane_per_hour: int = 20
    global_per_hour: int = 100
    breaker_threshold: int = 3
    breaker_window_s: float = 3600.0


class CiMode(StrEnum):
    PROPOSE = "propose"
    ESCALATE = "escalate"


@dataclass(frozen=True)
class CiPolicy:
    """The `ci:` section. Every action that pushes or merges is ESCALATE unless the policy says `propose`."""

    pending_too_long_minutes: float = 60.0
    actions: dict[CiAction, CiMode] = field(default_factory=dict)

    def effective(self, action: CiAction) -> CiAction:
        """The action the supervisor may put in a finding: a pushing or merging one only when the policy proposes it."""
        if action in CI_PUSHING_ACTIONS and self.actions.get(action, CiMode.ESCALATE) is not CiMode.PROPOSE:
            return CiAction.ESCALATE
        return action


@dataclass(frozen=True)
class DispatchPolicy:
    """The `dispatch:` section. `allow_apply` (default false) is the policy gate on launching anything; the model ids
    live here (not in code) so a model change is a config change; effort max/ultra and Fable need a human flag."""

    allow_apply: bool = False
    max_executors: int = 4
    max_orchestrators: int = 2
    qwen4_model: str = "metabolomics/qwen4-35b_a3b-modality-text-quant-w4a8"
    autospec_profile: str = "qwen4-35b-w4a8-gateway"
    define_model: str = "sonnet"
    orchestrator_model: str = "opus"
    allow_max_effort: bool = False
    allow_fable: bool = False
    worktree_root: str = "~/.local/share/worktrees"  # every orchestrator cwd and step worktree must be under it


@dataclass(frozen=True)
class RestartPolicy:
    """The `restart:` section: `allow_apply` (default false) gates every restart action."""

    allow_apply: bool = False
    human_quiet_s: float = 300.0
    handoff_max_age_s: float = 3600.0
    cooldown_s: float = 900.0  # a pane that was restarted is left alone this long
    resume_prompt: str = "Continue from where you stopped. If something failed, say what, then retry once."
    pi_context_tokens: int = 131072
    claude_context_tokens: int = 200000
    codex_context_tokens: int = 200000

    def context_tokens(self, harness: str) -> int:
        """The context window configured for a harness; 0 (unknown) never qualifies as a switch target."""
        return {"pi": self.pi_context_tokens, "claude": self.claude_context_tokens,
                "codex": self.codex_context_tokens}.get(harness, 0)


@dataclass(frozen=True)
class PermsyncPolicy:
    """The `permsync:` section: `allow_apply` (default false) gates `permsync apply`, which is only a stub here."""

    allow_apply: bool = False


# Built-in escalation reasons that no policy key can make peer-approvable: injection, stalls, the protected-path guard,
# and the single-line guards (a multi-line or odd-case action may hide a second command).
PEER_NEVER_REASONS = frozenset({SUSPECT_RULE_ID, STALL_RULE_ID, "guard-protected-path", "guard-multiline",
                                "guard-program-case", "guard-foreground-cwd"})
PEER_REASONS = frozenset({"default"})  # the only built-in reason code a policy may mark peer-approvable


@dataclass(frozen=True)
class PeerPolicy:
    """The `peer:` section: how long a peer-approval request stays open, and which built-in escalation reason codes
    (`default` = no rule matched, an unknown command) other sessions may answer. Empty by default: nothing is peer-approvable."""

    ttl_s: float = 900.0
    approvable_reasons: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Policy:
    rules: tuple[Rule, ...]
    limits: Limits = Limits()
    remediations: dict[PromptKind, Remediation] = field(default_factory=dict)
    ci: CiPolicy = CiPolicy()
    dispatch: DispatchPolicy = DispatchPolicy()
    restart: RestartPolicy = RestartPolicy()
    permsync: PermsyncPolicy = PermsyncPolicy()
    peer: PeerPolicy = PeerPolicy()

    def remediation_for(self, kind: PromptKind) -> Remediation | None:
        """What may be proposed for a stall of this kind; anything the policy does not list is ESCALATE."""
        if kind not in STALL_KINDS:
            return None
        return self.remediations.get(kind, Remediation.ESCALATE)

    def decide(self, pane: PaneRef, kind: PromptKind, action: str | None, branch: str | None = None,
               branch_age_s: float | None = None) -> Decision:
        """`branch_age_s` is how old the branch value is; a branch that is unknown, older than MAX_BRANCH_AGE_S or dated
        in the future counts as no branch, so branch-gated rules do not match."""
        if branch_age_s is None or not 0 <= branch_age_s <= MAX_BRANCH_AGE_S:
            branch = None
        if kind is PromptKind.SUSPECT_INJECTION:  # before any rule: no policy can approve or ignore it
            return Decision(Verdict.ESCALATE, SUSPECT_RULE_ID, "screen text imitates or addresses the supervisor")
        if kind in STALL_KINDS:  # a stall needs a human to pick the fix; remediations are only proposed
            return Decision(Verdict.ESCALATE, STALL_RULE_ID, f"{kind.value}: a remediation is proposed, a human decides")
        for rule in self.rules:
            if rule.matches(pane, kind, action, branch):
                if rule.verdict is Verdict.APPROVE and not _single_command(action):
                    return Decision(Verdict.ESCALATE, "guard-multiline",
                                    f"rule {rule.id} matched but an approval needs a single plain line")
                if rule.verdict is Verdict.APPROVE and _odd_program_case(action):
                    return Decision(Verdict.ESCALATE, "guard-program-case",
                                    f"rule {rule.id} matched but the program name is not in its lowercase form")
                if rule.verdict is Verdict.APPROVE and not same_checkout(pane):
                    return Decision(Verdict.ESCALATE, "guard-foreground-cwd",
                                    f"rule {rule.id} matched but the command runs in {pane.foreground_cwd}, which is not the"
                                    " pane's own checkout; relative paths would be judged against the wrong directory")
                if rule.verdict is Verdict.APPROVE and action and (
                        _protected_path_in(action) or _glob_may_hit_guarded_path(action) or _leaves_the_repo(action, pane.cwd)
                        or _content_path_unsafe(action, effective_cwd(pane), checkout_root(pane), pane.machine == LOCAL_MACHINE)):
                    return Decision(Verdict.ESCALATE, PROTECTED_PATH_RULE_ID,
                                    f"rule {rule.id} matched but the action touches an agent, git, CI, policy or secret path,"
                                    " a hidden or parent path, or a ~user home")
                return Decision(rule.verdict, rule.id, rule.reason, branch if rule.branch is not None else None,
                                rule.verdict is Verdict.ESCALATE and rule.peer_approvable)
        return Decision(Verdict.ESCALATE, "default", "no rule matched; unknown prompts go to a human",
                        peer_approvable="default" in self.peer.approvable_reasons)


def _single_command(action: str | None) -> bool:
    """One physical line with no line break, control or invisible character (a tab and an ASCII space are fine)."""
    text = action or ""
    return not any(ch != "\t" and (unicodedata.category(ch) in _UNSAFE_CHAR_CATEGORIES
                                     or (ch.isspace() and ch != " ")) for ch in text)


_GLOB_META = "*?["
_PROTECTED_COMPONENTS = tuple(tuple(e.lower().split("/")) for e in PROTECTED_PATHS)


def _comp_hits(word: str, entry: str) -> bool:
    """True when a path component (possibly a glob) can name the protected component (possibly with `*`)."""
    word_glob = any(c in word for c in _GLOB_META)
    if entry.startswith(".") and word[:1] in ("*", "?"):  # a shell glob never matches a leading dot there
        return False
    if not word_glob:
        return fnmatch.fnmatchcase(word, entry)
    if "*" not in entry:
        return fnmatch.fnmatchcase(entry, word)
    # Both sides have wildcards: be conservative and ask whether the literal ends are compatible.
    first = min(word.index(c) if c in word else len(word) for c in _GLOB_META)
    last = max(word.rfind(c) for c in "*?]")
    w_pre, w_suf = word[:first], word[last + 1:]
    e_pre, e_suf = entry[:entry.index("*")], entry[entry.rindex("*") + 1:]
    if not w_pre and not e_suf and "." in w_suf:  # `*.py` is an extension glob, not a way to spell `id_rsa*`
        return False
    return ((w_pre.startswith(e_pre) or e_pre.startswith(w_pre))
            and (w_suf.endswith(e_suf) or e_suf.endswith(w_suf)))


def _protected_path_in(action: str) -> bool:
    """The protected-path regex, tried on the line as written and with quotes and backslashes removed (`.e""nv`)."""
    return bool(PROTECTED_PATH.search(action) or PROTECTED_PATH.search(re.sub(r"[\"'\\]", "", action)))


# The worktree root is under a hidden directory, and an agent legitimately works in it.
_WORKTREE_ROOT = (".local", "share", "worktrees")
_WORKTREE_PATH = re.compile(r"(?:~|/Users/[^/]+|/home/[^/]+)/\.local/share/worktrees/")


def _under(path: str, root: str) -> bool:
    root = root.rstrip("/")
    return bool(root) and (path == root or path.startswith(root + "/"))


def _leaves_the_repo(action: str, cwd: str | None) -> bool:
    """Default-deny for paths that are not plainly inside the pane's repo: a `..` hop, a `~user` home, a hidden component
    (except `.`), or an absolute or `~` path outside the pane's cwd and the worktree root. Relative paths are fine.
    Purely lexical: `..` always escalates, so no relative word is resolved against a directory; `cwd` is only the
    containment prefix for absolute words (the start cwd contains the foreground directory, see same_checkout)."""
    for word in action.split()[1:]:
        word = re.sub(r"[\"'\\]", "", word)
        if word.startswith("-") and "=" in word:
            word = word.split("=", 1)[1]
        if word.startswith("~") and len(word) > 1 and word[1] != "/":
            return True
        comps = word.split("/")
        if ".." in comps:
            return True
        if not word.startswith(("/", "~")):
            continue
        if any(c.startswith(".") and c != "." and tuple(comps[i:i + 3]) != _WORKTREE_ROOT for i, c in enumerate(comps)):
            return True
        norm = posixpath.normpath(word)
        if not (_WORKTREE_PATH.match(norm) or (cwd and _under(norm, cwd))):
            return True
    return False


def _content_path_unsafe(action: str, cwd: str | None, root: str | None, local: bool = False) -> bool:
    """For cat/head/tail/grep/rg and `git diff`: every file-spelled word (literal: the policy never lets a glob reach these commands) must be an
    existing-or-absent non-directory that resolves, symlinks included, inside the checkout `root` and not to a protected
    path. Relative words resolve against `cwd`, the directory the command runs in (the foreground directory).
    Fails closed: no cwd or root, a resolution error, or a pane that is not on this host (a remote or unknown machine, whose
    filesystem the supervisor cannot inspect) all count as unsafe."""
    words = action.split()
    if not words or not (words[0] in ("cat", "head", "tail", "grep", "rg") or words[:2] == ["git", "diff"]):
        return False
    if not local or not cwd or not root:
        return True
    try:
        here = os.path.realpath(cwd)
        for word in (re.sub(r"[\"'\\]", "", w) for w in words[1:]):
            if not _FILE_WORD.fullmatch(word):
                continue
            real = os.path.realpath(os.path.join(here, word))
            if os.path.isdir(real) or not _under(real, root) or _protected_path_in(os.path.relpath(real, root)):
                return True
    except (OSError, ValueError):
        return True
    return False


def _glob_may_hit_guarded_path(action: str | None) -> bool:
    """True when an unquoted word has a glob or brace component that could expand to a protected path."""
    for word in (action or "").split()[1:]:
        if word[0] in "\"'":
            continue
        word = re.sub(r"[\"'\\]", "", word).lower()
        if "{" in word and ("," in word or ".." in word):
            return True
        comps = word.split("/")
        if not any(c in comp for comp in comps for c in _GLOB_META):
            continue
        for entry in _PROTECTED_COMPONENTS:
            for i in range(len(comps) - len(entry) + 1):
                window = comps[i:i + len(entry)]
                if (any(c in comp for comp in window for c in _GLOB_META)
                        and all(_comp_hits(w, e) for w, e in zip(window, entry, strict=True))):
                    return True
    return False


def _odd_program_case(action: str | None) -> bool:
    """True when the first word is a known program in a case other than lowercase (`Git`, `RM`, `Sudo`)."""
    words = (action or "").split(None, 1)
    return bool(words) and words[0] != words[0].lower() and words[0].lower() in _KNOWN_PROGRAMS


def _enum_set(rule_id: str, key: str, raw: Any, enum: type) -> frozenset:
    if not isinstance(raw, list) or not raw:
        raise PolicyError(f"rule {rule_id}: {key} must be a non-empty list")
    try:
        values = frozenset(enum(str(v)) for v in raw)
    except ValueError as exc:
        raise PolicyError(f"rule {rule_id}: bad {key} value ({exc})") from exc
    if PromptKind.SUSPECT_INJECTION in values:
        raise PolicyError(f"rule {rule_id}: suspect_injection always escalates and cannot be named in a rule")
    return values


# The single extension allowlist for path words that can print file content (git diff patch, grep/rg/cat/head/tail). A bare
# directory reaches every file beneath it, so these words must name a file with one of these text/source extensions (or a
# well-known extensionless name). Credential extensions (env, key, pem, crt, p12, pfx, tfvars, ...) are deliberately absent.
CONTENT_EXTENSIONS = (
    "py|pyi|ts|tsx|js|jsx|mjs|cjs|go|rs|scala|sbt|java|kt|c|h|cpp|hpp|cc|rb|sh|sql|html|css|md|rst|txt|toml|yaml|yml|json|ini|cfg|lock"
)
CONTENT_BARE_NAMES = "README|LICENSE|Makefile|Dockerfile|CHANGELOG"
# Policy regexes spell these tokens; they expand here so the allowlist exists once.
_PATH_TOKENS = {
    "@@FILE_WORD@@": rf"(?:\./)?(?:\w[\w.+@-]*/)*(?:\w[\w.+@-]*\.(?i:{CONTENT_EXTENSIONS})|{CONTENT_BARE_NAMES})",
}


_FILE_WORD = re.compile(_PATH_TOKENS["@@FILE_WORD@@"])


def _regex(rule_id: str, key: str, raw: Any, flags: int = 0) -> re.Pattern[str]:
    text = str(raw)
    for token, expansion in _PATH_TOKENS.items():
        text = text.replace(token, expansion)
    try:
        return re.compile(text, flags)
    except re.error as exc:
        raise PolicyError(f"rule {rule_id}: {key} is not a valid regex ({exc})") from exc


def _parse_rule(raw: Any, seen: set[str]) -> Rule:
    if not isinstance(raw, dict):
        raise PolicyError("each rule must be a mapping")
    rule_id = raw.get("id")
    if not isinstance(rule_id, str) or not rule_id:
        raise PolicyError("every rule needs a non-empty string id")
    unknown = set(raw) - _RULE_KEYS
    if unknown:
        raise PolicyError(f"rule {rule_id}: unknown key(s) {sorted(unknown)}")
    if rule_id in seen:
        raise PolicyError(f"duplicate rule id {rule_id}")
    seen.add(rule_id)
    try:
        verdict = Verdict(str(raw.get("verdict")))
    except ValueError as exc:
        raise PolicyError(f"rule {rule_id}: verdict must be approve, escalate or ignore") from exc
    glob = raw.get("cwd_glob")
    machine = raw.get("machine")
    peer_ok = raw.get("peer_approvable", False)
    if not isinstance(peer_ok, bool) or (peer_ok and verdict is not Verdict.ESCALATE):
        raise PolicyError(f"rule {rule_id}: peer_approvable must be a boolean and only applies to an escalate rule")
    return Rule(
        id=rule_id, verdict=verdict, reason=str(raw.get("reason") or rule_id),
        harness=_enum_set(rule_id, "harness", raw["harness"], Harness) if "harness" in raw else None,
        kind=_enum_set(rule_id, "kind", raw["kind"], PromptKind) if "kind" in raw else None,
        action=_regex(rule_id, "action", raw["action"], re.IGNORECASE if verdict is Verdict.ESCALATE else 0)
        if "action" in raw else None,
        cwd_glob=tuple(str(g) for g in glob) if isinstance(glob, list) and glob else None,
        machine=frozenset(str(m) for m in machine) if isinstance(machine, list) and machine else None,
        branch=_regex(rule_id, "branch", raw["branch"], re.IGNORECASE) if "branch" in raw else None,
        peer_approvable=peer_ok)


def _parse_peer(raw: Any) -> PeerPolicy:
    if raw is None:
        return PeerPolicy()
    if not isinstance(raw, dict) or set(raw) - {"ttl_s", "approvable_reasons"}:
        raise PolicyError("peer must be a mapping with only ttl_s and approvable_reasons")
    ttl = raw.get("ttl_s", PeerPolicy.ttl_s)
    if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl <= 0:
        raise PolicyError("peer: ttl_s must be a positive number")
    reasons = raw.get("approvable_reasons", [])
    if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons):
        raise PolicyError("peer: approvable_reasons must be a list of reason codes")
    bad = set(reasons) - PEER_REASONS
    if bad:
        raise PolicyError(f"peer: {sorted(bad)} can never be peer-approvable (allowed here: {sorted(PEER_REASONS)}; "
                          "mark an escalate rule `peer_approvable: true` instead)")
    return PeerPolicy(float(ttl), frozenset(reasons))


def _parse_limits(raw: Any) -> Limits:
    if raw is None:
        return Limits()
    if not isinstance(raw, dict):
        raise PolicyError("limits must be a mapping")
    unknown = set(raw) - set(_LIMIT_KEYS)
    if unknown:
        raise PolicyError(f"limits: unknown key(s) {sorted(unknown)}")
    values: dict[str, float] = {}
    for key, value in raw.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise PolicyError(f"limits: {key} must be a positive number")
        if key != "breaker_window_s" and not isinstance(value, int):
            raise PolicyError(f"limits: {key} must be a positive whole number (got {value!r})")
        values[key] = float(value) if key == "breaker_window_s" else int(value)
    return Limits(**values)


def _parse_remediations(raw: Any) -> dict[PromptKind, Remediation]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise PolicyError("remediations must be a mapping of stall kind to remediation")
    out: dict[PromptKind, Remediation] = {}
    for key, value in raw.items():
        try:
            kind = PromptKind(str(key))
        except ValueError as exc:
            raise PolicyError(f"remediations: unknown kind {key!r}") from exc
        if kind not in STALL_KINDS:
            raise PolicyError(f"remediations: {kind.value} is not a stall kind "
                              f"({', '.join(sorted(k.value for k in STALL_KINDS))})")
        try:
            out[kind] = Remediation(value) if isinstance(value, str) else Remediation("")
        except ValueError as exc:
            raise PolicyError(f"remediations: {kind.value}: unknown remediation {value!r} "
                              f"(one of {', '.join(r.value for r in Remediation)})") from exc
    return out


def _parse_ci(raw: Any) -> CiPolicy:
    if raw is None:
        return CiPolicy()
    if not isinstance(raw, dict):
        raise PolicyError("ci must be a mapping")
    unknown = set(raw) - _CI_KEYS
    if unknown:
        raise PolicyError(f"ci: unknown key(s) {sorted(unknown)}")
    minutes = raw.get("pending_too_long_minutes", CiPolicy.pending_too_long_minutes)
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or minutes <= 0:
        raise PolicyError("ci: pending_too_long_minutes must be a positive number")
    actions_raw = raw.get("actions")
    if actions_raw is not None and not isinstance(actions_raw, dict):
        raise PolicyError("ci: actions must be a mapping of action to propose or escalate")
    actions: dict[CiAction, CiMode] = {}
    for key, value in (actions_raw or {}).items():
        try:
            action = CiAction(str(key))
        except ValueError as exc:
            raise PolicyError(f"ci.actions: unknown action {key!r}") from exc
        if action not in CI_PUSHING_ACTIONS:
            raise PolicyError(f"ci.actions: {action.value} does not push or merge; name one of "
                              f"{', '.join(sorted(a.value for a in CI_PUSHING_ACTIONS))}")
        try:
            actions[action] = CiMode(value) if isinstance(value, str) else CiMode("")
        except ValueError as exc:
            raise PolicyError(f"ci.actions: {action.value}: {value!r} is not propose or escalate") from exc
    return CiPolicy(float(minutes), actions)


def _parse_section(name: str, raw: Any, cls: type) -> Any:
    """A flat `name:` mapping onto a frozen dataclass: unknown keys and wrong types are errors."""
    if raw is None:
        return cls()
    if not isinstance(raw, dict):
        raise PolicyError(f"{name} must be a mapping")
    defaults = cls()
    unknown = set(raw) - set(defaults.__dict__)
    if unknown:
        raise PolicyError(f"{name}: unknown key(s) {sorted(unknown)}")
    values: dict[str, Any] = {}
    for key, value in raw.items():
        default = getattr(defaults, key)
        if isinstance(default, bool):
            ok = isinstance(value, bool)
        elif isinstance(default, str):
            ok = isinstance(value, str) and bool(value.strip())
        elif isinstance(default, int):
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise PolicyError(f"{name}: {key} must be a positive whole number (got {value!r})")
            ok = True
        else:
            ok = isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
        if not ok:
            raise PolicyError(f"{name}: {key} must be a {'boolean' if isinstance(default, bool) else 'non-empty string' if isinstance(default, str) else 'positive number'}")
        values[key] = type(default)(value)
    return cls(**values)


def parse_policy(text: str) -> Policy:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PolicyError(f"policy is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise PolicyError("policy must be a mapping with version and rules")
    unknown = set(data) - _TOP_KEYS
    if unknown:
        raise PolicyError(f"unknown key(s) at top level: {sorted(unknown)}")
    if data.get("version") != POLICY_VERSION:
        raise PolicyError(f"unsupported policy version {data.get('version')!r}; expected {POLICY_VERSION}")
    rules = data.get("rules")
    if not isinstance(rules, list):
        raise PolicyError("rules must be a list")
    seen: set[str] = set()
    return Policy(tuple(_parse_rule(r, seen) for r in rules), _parse_limits(data.get("limits")),
                  _parse_remediations(data.get("remediations")), _parse_ci(data.get("ci")),
                  _parse_section("dispatch", data.get("dispatch"), DispatchPolicy),
                  _parse_section("restart", data.get("restart"), RestartPolicy),
                  _parse_section("permsync", data.get("permsync"), PermsyncPolicy),
                  _parse_peer(data.get("peer")))


def user_policy_file() -> Path:
    return Path.home() / ".config" / "herdr-eng" / "supervisor-policy.yaml"


def resolve_policy_path(path: Path | str | None = None) -> Path:
    """`path`, else the user's policy file, else the packaged default."""
    user = user_policy_file()
    return Path(path) if path else (user if user.is_file() else DEFAULT_POLICY_FILE)


def init_user_policy(dest: Path | None = None) -> bool:
    """Copy the packaged default to `dest` (the user path) unless something is already there."""
    target = dest or user_policy_file()
    if target.exists():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(DEFAULT_POLICY_FILE.read_text())
    return True


def load_policy(path: Path | str | None = None) -> Policy:
    chosen = resolve_policy_path(path)
    try:
        return parse_policy(chosen.read_text())
    except OSError as exc:
        raise PolicyError(f"cannot read policy {chosen}: {exc}") from exc
