"""Permission sync plans: a read-only comparison of the allow lists of claude, codex, opencode and pi, on this machine
and on saved machines, against the canonical ai-sync policy (`<sync repo>/policy/permissions.yaml`).

The plan only ever proposes adding a rule the canonical policy already allows, and removing a rule from the hard
escalate set (force-push, main, production deploys, credentials, sudo, rm -rf, payments, bender rollouts). It never
proposes broadening beyond canonical, never reads credential files and masks credential-bearing rules. Rules with no
canonical equivalent are reported, not removed. There is no apply path here: `permsync apply` refuses and points at the
existing `ai-sync` tool."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

import yaml

from .policy import CREDENTIAL_PATHS, path_regex

MASKED = "<credential-bearing rule masked>"


class ConfigHarness(StrEnum):
    CLAUDE = "claude"
    CODEX = "codex"
    OPENCODE = "opencode"
    PI = "pi"


# Files read per harness, relative to the home directory. No auth, token or credential file is ever listed.
_FILES: dict[ConfigHarness, tuple[str, ...]] = {
    ConfigHarness.CLAUDE: (".claude/settings.json", ".claude/settings.local.json"),
    ConfigHarness.CODEX: (".codex/rules/default.rules",),
    ConfigHarness.OPENCODE: (".config/opencode/opencode.json",),
    ConfigHarness.PI: (".pi/agent/settings.json",),
}

_CREDENTIAL = re.compile(r"password|passwd|pgpassword|token|secret|bearer|authorization|api[_-]?key|credential|"
                         + path_regex(CREDENTIAL_PATHS).pattern, re.I)
_HARD_ESCALATE = (
    _CREDENTIAL,
    re.compile(r"git\s+push\b.*(--force|--force-with-lease|\s-f\b)", re.I),
    re.compile(r"git\s+push\b.*\b(main|master)\b", re.I),
    re.compile(r"\bsudo\b", re.I),
    re.compile(r"\brm\s+-\w*(rf|fr)\w*", re.I),
    re.compile(r"\b(prod|production)\b", re.I),
    re.compile(r"stripe|paypal|payment|\bcharge", re.I),
    re.compile(r"herdr-deploy|\bbender\b", re.I),
)


def is_credential(rule: str) -> bool:
    return bool(_CREDENTIAL.search(rule))


def is_hard_escalate(rule: str) -> bool:
    return any(p.search(rule) for p in _HARD_ESCALATE)


def _show(rule: str) -> str:
    return MASKED if is_credential(rule) else rule


def _norm(rule: str) -> str:
    """One spelling for a Bash rule: `Bash(cmd args *)` and `Bash(cmd args:*)` are the same prefix rule."""
    if rule.startswith("Bash(") and rule.endswith(")"):
        inner = rule[5:-1].strip()
        if inner.endswith(" *"):
            inner = inner[:-2] + ":*"
        return f"Bash({inner})"
    return rule.strip()


def _is_bash(rule: str) -> bool:
    return rule.startswith("Bash(")


# --- canonical policy ---------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Canonical:
    path: Path
    allow: tuple[str, ...]


@dataclass(frozen=True)
class CanonicalAbsent:
    reason: str


def load_canonical(sync_repo: Path) -> Canonical | CanonicalAbsent:
    path = sync_repo / "policy" / "permissions.yaml"
    try:
        data = yaml.safe_load(path.read_text())
    except OSError:
        return CanonicalAbsent(f"no canonical policy at {path} (policy/permissions.yaml)")
    except yaml.YAMLError as exc:
        return CanonicalAbsent(f"policy/permissions.yaml is not valid YAML: {exc}")
    allow = data.get("allow", []) if isinstance(data, dict) else None
    if not isinstance(allow, list) or not all(isinstance(r, str) and r.strip() for r in allow):
        return CanonicalAbsent("policy/permissions.yaml has no valid `allow` list")
    return Canonical(path, tuple(_norm(r) for r in allow))


# --- reading harness config ----------------------------------------------------------------------------------------

class ConfigSource(Protocol):
    def read(self, relpath: str) -> str | None: ...


class DirSource:
    """A home directory on this machine, read-only."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def read(self, relpath: str) -> str | None:
        try:
            return (self.root / relpath).read_text()
        except OSError:
            return None


class SshSource:
    """A saved machine's home directory, read with `ssh <machine> cat` (read-only, batch mode, bounded)."""

    def __init__(self, machine: str, timeout_s: float = 15.0) -> None:
        self.machine = machine
        self.timeout_s = timeout_s
        self.failed = False

    def read(self, relpath: str) -> str | None:
        try:
            done = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "--", self.machine,
                                   "cat", "--", f"$HOME/{relpath}"],
                                  capture_output=True, text=True, timeout=self.timeout_s, check=False)
        except (OSError, subprocess.TimeoutExpired):
            self.failed = True
            return None
        if done.returncode == 255:
            self.failed = True
            return None
        return done.stdout if done.returncode == 0 else None


@dataclass(frozen=True)
class HarnessRules:
    present: bool
    allow: frozenset[str] = frozenset()
    note: str = ""


_PREFIX_RULE = re.compile(r'prefix_rule\(\s*pattern=\[(?P<pat>[^\]]*)\]\s*,\s*decision="(?P<dec>\w+)"')


def _claude_rules(src: ConfigSource) -> HarnessRules:
    present, allow, note = False, set(), ""
    for rel in _FILES[ConfigHarness.CLAUDE]:
        text = src.read(rel)
        if text is None:
            continue
        try:
            data = json.loads(text)
            rules = data.get("permissions", {}).get("allow", [])
            allow |= {_norm(r) for r in rules if isinstance(r, str)}
            present = True
        except (ValueError, AttributeError):
            note = f"{rel} is unparsable"
    return HarnessRules(present, frozenset(allow), "" if present else note)


def _codex_rules(src: ConfigSource) -> HarnessRules:
    text = src.read(_FILES[ConfigHarness.CODEX][0])
    if text is None:
        return HarnessRules(False)
    allow = set()
    for m in _PREFIX_RULE.finditer(text):
        if m["dec"] != "allow":
            continue
        words = [w.strip().strip('"') for w in m["pat"].split(",") if w.strip()]
        if words:
            allow.add(f"Bash({' '.join(words)}:*)")
    return HarnessRules(True, frozenset(allow))


def _opencode_rules(src: ConfigSource) -> HarnessRules:
    text = src.read(_FILES[ConfigHarness.OPENCODE][0])
    if text is None:
        return HarnessRules(False)
    try:
        bash = (json.loads(text).get("permission") or {}).get("bash") or {}
    except (ValueError, AttributeError):
        return HarnessRules(False, note="opencode.json is unparsable")
    allow = set()
    for pattern, decision in bash.items() if isinstance(bash, dict) else []:
        if decision == "allow" and isinstance(pattern, str):
            body = pattern.strip()
            allow.add(_norm(f"Bash({body[:-1].strip()}:*)" if body.endswith("*") else f"Bash({body})"))
    return HarnessRules(True, frozenset(allow))


def _pi_rules(src: ConfigSource) -> HarnessRules:
    text = src.read(_FILES[ConfigHarness.PI][0])
    if text is None:
        return HarnessRules(False)
    try:
        json.loads(text)
    except ValueError:
        return HarnessRules(False, note="pi settings.json is unparsable")
    return HarnessRules(True, note="pi has no permission allow list; nothing to sync")


_READERS = {ConfigHarness.CLAUDE: _claude_rules, ConfigHarness.CODEX: _codex_rules,
            ConfigHarness.OPENCODE: _opencode_rules, ConfigHarness.PI: _pi_rules}


def read_harness_rules(harness: ConfigHarness, src: ConfigSource) -> HarnessRules:
    return _READERS[harness](src)


# --- the plan -------------------------------------------------------------------------------------------------------

@dataclass
class MachinePlan:
    machine: str
    harness: ConfigHarness
    present: bool
    add: list[str] = field(default_factory=list)
    remove: list[str] = field(default_factory=list)
    harness_specific: list[str] = field(default_factory=list)
    credential_rules: int = 0
    note: str = ""

    @property
    def in_sync(self) -> bool:
        return self.present and not self.add and not self.remove

    def to_dict(self) -> dict[str, Any]:
        return {"machine": self.machine, "harness": self.harness.value, "present": self.present, "add": self.add,
                "remove": self.remove, "harness_specific": self.harness_specific,
                "credential_rules": self.credential_rules, "note": self.note, "in_sync": self.in_sync}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> MachinePlan:
        return cls(d["machine"], ConfigHarness(d["harness"]), bool(d["present"]), list(d["add"]), list(d["remove"]),
                   list(d["harness_specific"]), int(d["credential_rules"]), str(d.get("note", "")))


@dataclass
class PermsyncPlan:
    refused: str | None
    canonical_source: str | None = None
    canonical_hard_escalate: list[str] = field(default_factory=list)
    machines: list[MachinePlan] = field(default_factory=list)
    unreachable: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"refused": self.refused, "canonical_source": self.canonical_source,
                "canonical_hard_escalate": self.canonical_hard_escalate,
                "machines": [m.to_dict() for m in self.machines], "unreachable": self.unreachable}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> PermsyncPlan:
        return cls(d["refused"], d.get("canonical_source"), list(d["canonical_hard_escalate"]),
                   [MachinePlan.from_dict(m) for m in d["machines"]], list(d["unreachable"]))


def _machine_plan(machine: str, harness: ConfigHarness, rules: HarnessRules, canon: set[str]) -> MachinePlan:
    entry = MachinePlan(machine, harness, rules.present, note=rules.note)
    if not rules.present:
        return entry
    comparable = canon if harness is ConfigHarness.CLAUDE else {r for r in canon if _is_bash(r)}
    entry.credential_rules = sum(1 for r in rules.allow if is_credential(r))
    entry.add = sorted(r for r in comparable - rules.allow if not is_hard_escalate(r))
    extra = sorted(r for r in rules.allow - canon if not is_credential(r))
    entry.remove = [r for r in extra if is_hard_escalate(r)]
    entry.harness_specific = [r for r in extra if not is_hard_escalate(r)]
    return entry


def build_permsync_plan(canonical: Canonical | CanonicalAbsent,
                        sources: dict[str, ConfigSource | None]) -> PermsyncPlan:
    if isinstance(canonical, CanonicalAbsent):
        return PermsyncPlan(f"refused: canonical policy absent ({canonical.reason}); permsync will not guess")
    canon = set(canonical.allow)
    plan = PermsyncPlan(None, str(canonical.path),
                        sorted(_show(r) for r in canon if is_hard_escalate(r)))
    for machine, src in sources.items():
        if src is None:
            plan.unreachable.append(machine)
            continue
        entries = [_machine_plan(machine, h, read_harness_rules(h, src), canon) for h in ConfigHarness]
        if getattr(src, "failed", False):
            plan.unreachable.append(machine)
            continue
        plan.machines.extend(entries)
    return plan
