"""Secrets and hygiene scan for ``herdr-eng sweep scan``: read-only over pane tails and probe data. No LLM, no network.

What it looks for (closed ``FindingKind`` enum):

- token-shaped strings in pane tails (provider keys, GitHub/AWS/Slack tokens, JWTs, private-key blocks, and a generic
  ``NAME_KEY=``/``TOKEN=``/``PASSWORD=`` with a high-entropy value);
- tails that mention a temporary firewall / security-group / SSH-allow rule, a ``--admin`` merge, ``chmod 777`` or a disabled
  hook / verification, with no later line saying it was removed, closed, revoked or restored;
- worktrees or scratch work under ``/tmp``, ``/private/tmp`` or the harness scratchpad (nothing durable lives in tmp);
- repos with unpushed commits older than N days, and branches with no upstream and no PR;
- disk-pressure hints, but only from data the probe already carries (``repo["disk"]``); the probe does not measure disk.

Safety contract: a secret value is turned into a redacted preview (first 4 + last 2 characters) and a one-way fingerprint the
moment it is matched, and never leaves this module in clear. ``Finding`` has no field that could hold it, so nothing written to
the store, the JSON or a log can contain it. ``redact_text`` applies the same redaction to any text that is about to be written
(tail files, evidence excerpts). Each finding carries an evidence *pointer* (pane + line number, or probe + repo), a severity
and a suggested action string that is advice for a person, never executed here.
"""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from dataclasses import dataclass, replace
from enum import StrEnum

from .fleet_triage import Reason, Verdict

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
DEFAULT_UNPUSHED_DAYS = 3.0
DISK_PRESSURE_BYTES = 5 * 1024 ** 3
MAX_POINTERS_NOTE = 1


class FindingKind(StrEnum):
    SECRET_API_KEY = "secret_api_key"
    SECRET_GITHUB_TOKEN = "secret_github_token"
    SECRET_AWS_KEY = "secret_aws_key"
    SECRET_SLACK_TOKEN = "secret_slack_token"
    SECRET_JWT = "secret_jwt"
    SECRET_PRIVATE_KEY = "secret_private_key"
    SECRET_GENERIC = "secret_generic"
    TEMP_FIREWALL_RULE = "temp_firewall_rule"
    ADMIN_MERGE = "admin_merge"
    CHMOD_777 = "chmod_777"
    DISABLED_VERIFICATION = "disabled_verification"
    TMP_WORK = "tmp_work"
    UNPUSHED_OLD = "unpushed_old"
    BRANCH_UNPUBLISHED = "branch_unpublished"
    DISK_PRESSURE = "disk_pressure"

    @property
    def is_secret(self) -> bool:
        return self.value.startswith("secret_")


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


SEVERITY_ORDER = [Severity.CRITICAL, Severity.HIGH, Severity.MEDIUM, Severity.LOW]

#: Fixed advice per kind. Shown to a person; nothing here is ever run.
ACTIONS: dict[FindingKind, str] = {
    FindingKind.SECRET_API_KEY: "rotate this API key at the provider, then clear it from the pane and any file it reached",
    FindingKind.SECRET_GITHUB_TOKEN: "revoke this GitHub token in github.com/settings/tokens and issue a new one",
    FindingKind.SECRET_AWS_KEY: "deactivate this AWS access key in IAM, then create a replacement",
    FindingKind.SECRET_SLACK_TOKEN: "revoke this Slack token in the Slack app admin and reinstall the app",
    FindingKind.SECRET_JWT: "treat this JWT as leaked: revoke the session or rotate the signing key if it is long-lived",
    FindingKind.SECRET_PRIVATE_KEY: "replace this private key everywhere it is trusted (authorized_keys, deploy keys, certificates)",
    FindingKind.SECRET_GENERIC: "check what this credential unlocks and rotate it if it is real",
    FindingKind.TEMP_FIREWALL_RULE: "confirm the temporary firewall / security-group / SSH-allow rule was removed; remove it if not",
    FindingKind.ADMIN_MERGE: "check that the --admin merge was intended and that the checks it skipped pass on main",
    FindingKind.CHMOD_777: "restore sane permissions (chmod 755 or 644, or tighter) on what was opened up",
    FindingKind.DISABLED_VERIFICATION: "re-enable the hook or verification that was switched off and re-run it",
    FindingKind.TMP_WORK: "move the work out of tmp into a project directory, or commit and push it, before the next reboot",
    FindingKind.UNPUSHED_OLD: "push the branch (or open a PR), or decide the commits are disposable",
    FindingKind.BRANCH_UNPUBLISHED: "push the branch and open a PR, or delete it if it is abandoned",
    FindingKind.DISK_PRESSURE: "clean build output with herdr-eng cleanup (target/, node_modules, docker) once nothing uses it",
}


@dataclass(frozen=True)
class Finding:
    """One finding. There is deliberately no field for a secret value: only a redacted preview and a one-way fingerprint."""
    fingerprint: str
    host: str
    kind: FindingKind
    severity: Severity
    evidence: str                       # pointer: "pane w1:p2 line 14" or "probe <repo>"; never the matched text
    preview: str                        # redacted for secrets (first 4 + last 2 characters); a fixed fact for the rest
    action: str
    pane_id: str | None = None
    repo: str | None = None
    occurrences: int = 1

    def to_dict(self) -> dict:
        return {"fingerprint": self.fingerprint, "host": self.host, "kind": str(self.kind), "severity": str(self.severity),
                "evidence": self.evidence, "preview": self.preview, "action": self.action, "pane_id": self.pane_id,
                "repo": self.repo, "occurrences": self.occurrences}

    @classmethod
    def from_dict(cls, d: dict) -> Finding:
        return cls(d["fingerprint"], d["host"], FindingKind(d["kind"]), Severity(d["severity"]), d["evidence"], d["preview"],
                   d["action"], d.get("pane_id"), d.get("repo"), int(d.get("occurrences") or 1))


# ---- secrets ------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class _SecretRule:
    kind: FindingKind
    severity: Severity
    pattern: re.Pattern[str]


_SECRET_RULES: tuple[_SecretRule, ...] = (
    _SecretRule(FindingKind.SECRET_PRIVATE_KEY, Severity.CRITICAL, re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
    _SecretRule(FindingKind.SECRET_GITHUB_TOKEN, Severity.CRITICAL,
                re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})")),
    _SecretRule(FindingKind.SECRET_AWS_KEY, Severity.CRITICAL, re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA)[0-9A-Z]{16}\b")),
    _SecretRule(FindingKind.SECRET_SLACK_TOKEN, Severity.CRITICAL, re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    _SecretRule(FindingKind.SECRET_API_KEY, Severity.CRITICAL,
                re.compile(r"\b(?:sk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{20,}|[sr]k_(?:live|test)_[A-Za-z0-9]{16,})")),
    _SecretRule(FindingKind.SECRET_JWT, Severity.HIGH, re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
)
_GENERIC = re.compile(r"\b([A-Za-z0-9_]*(?:KEY|TOKEN|PASSWORD|PASSWD|SECRET))\b\s*[=:]\s*[\"']?([^\s\"'`]{12,})", re.IGNORECASE)
_PLACEHOLDER = re.compile(r"^[\$<{(\[]|[>)}\]]$|redacted|changeme|placeholder|example|your[_-]|xxxx|\*{3,}|\.{3,}|^\w+\(\)$|^[./~]",
                          re.IGNORECASE)
_PRIVATE_END = re.compile(r"-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----")
GENERIC_MIN_ENTROPY = 3.3


def entropy(value: str) -> float:
    """Shannon entropy in bits per character."""
    if not value:
        return 0.0
    n = len(value)
    return -sum(c / n * math.log2(c / n) for c in Counter(value).values())


def _generic_is_secret(value: str) -> bool:
    return (not _PLACEHOLDER.search(value) and any(ch.isdigit() for ch in value) and any(ch.isalpha() for ch in value)
            and entropy(value) >= GENERIC_MIN_ENTROPY)


def redact_value(value: str) -> str:
    """First 4 + last 2 characters only (``ghp_…Zx``); the middle is never kept."""
    return f"{value[:4]}…{value[-2:]}" if len(value) >= 12 else "…"


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:12]


@dataclass(frozen=True)
class _Hit:
    kind: FindingKind
    severity: Severity
    start: int
    end: int
    value: str


def _secret_hits(line: str) -> list[_Hit]:
    hits: list[_Hit] = []
    for rule in _SECRET_RULES:
        hits += [_Hit(rule.kind, rule.severity, m.start(), m.end(), m.group(0)) for m in rule.pattern.finditer(line)]
    for m in _GENERIC.finditer(line):
        start, end = m.span(2)
        if not any(h.start < end and start < h.end for h in hits) and _generic_is_secret(m.group(2)):
            hits.append(_Hit(FindingKind.SECRET_GENERIC, Severity.HIGH, start, end, m.group(2)))
    return sorted(hits, key=lambda h: h.start)


def clean_lines(text: str) -> list[str]:
    """The lines a pointer's line number refers to: ANSI stripped, carriage returns dropped (what the tail file holds)."""
    return _ANSI.sub("", text).replace("\r", "").split("\n")


def redact_text(text: str) -> str:
    """``text`` with every secret replaced by ``[REDACTED:<kind> <preview>]``; the line count is unchanged.

    A private-key block is blanked line by line through its END line (or to the end of a truncated tail)."""
    out: list[str] = []
    in_key = False
    for line in clean_lines(text):
        if in_key:
            out.append("[REDACTED:secret_private_key]")
            in_key = not _PRIVATE_END.search(line)
            continue
        original = line
        hits = _secret_hits(line)
        for h in reversed(hits):
            tag = "[REDACTED:secret_private_key]" if h.kind is FindingKind.SECRET_PRIVATE_KEY else f"[REDACTED:{h.kind} {redact_value(h.value)}]"
            line = line[:h.start] + tag + line[h.end:]
        out.append(line)
        keys = [h for h in hits if h.kind is FindingKind.SECRET_PRIVATE_KEY]
        in_key = bool(keys) and not _PRIVATE_END.search(original[keys[-1].end:])
    return "\n".join(out)


def redact_line(line: str) -> str:
    """A single line, for evidence excerpts (a private-key header is redacted; its body is not on this line)."""
    return redact_text(line)


# ---- hygiene lines ------------------------------------------------------------------------------------------
def _rx(text: str) -> re.Pattern[str]:
    return re.compile(text, re.IGNORECASE)


@dataclass(frozen=True)
class _LineRule:
    kind: FindingKind
    severity: Severity
    add: re.Pattern[str]
    clear: re.Pattern[str] | None        # a LATER line matching this means the thing was undone; None = never undone


_LINE_RULES: tuple[_LineRule, ...] = (
    _LineRule(FindingKind.TEMP_FIREWALL_RULE, Severity.HIGH, _rx(
        r"authorize-security-group-ingress|ufw allow\b|firewall-cmd[^\n]*--add-|iptables\s+-[AI]\s+INPUT[^\n]*ACCEPT"
        r"|temporar\w*[^\n]{0,30}(?:firewall|security[- ]group|ssh)[^\n]{0,20}(?:rule|allow|access)"
        r"|(?:allow|open)\w*[^\n]{0,20}ssh[^\n]{0,40}0\.0\.0\.0/0|--cidr\s+0\.0\.0\.0/0"),
              _rx(r"revoke-security-group-ingress|ufw delete|firewall-cmd[^\n]*--remove-"
                  r"|\b(?:removed|closed|revoked|deleted|reverted|rolled back|cleaned up)\b[^\n]{0,60}(?:rule|firewall|security[- ]group|ssh|port|ingress|access)"
                  r"|(?:rule|firewall|security[- ]group|ssh|port|ingress)[^\n]{0,40}\b(?:removed|closed|revoked|deleted|gone)\b")),
    _LineRule(FindingKind.ADMIN_MERGE, Severity.MEDIUM, _rx(r"gh\s+pr\s+merge\b[^\n]*--admin\b"), None),
    _LineRule(FindingKind.CHMOD_777, Severity.MEDIUM, _rx(r"chmod\s+(?:-[A-Za-z]+\s+)*(?:0?777|a\+rwx|ugo\+rwx)\b"),
              _rx(r"chmod\s+(?:-[A-Za-z]+\s+)*(?:[0-7]?[0-7][0-5][0-5]|[ug]\w*[+=][rwx]*\b)|\b(?:restored|reverted)\b[^\n]{0,40}permission")),
    _LineRule(FindingKind.DISABLED_VERIFICATION, Severity.MEDIUM, _rx(
        r"--no-verify\b|--no-gpg-sign\b|core\.hooksPath[= ]+/dev/null|\bHUSKY=0\b|\bSKIP_(?:VERIFY|HOOKS|CHECKS)=1\b"
        r"|GIT_SSL_NO_VERIFY|NODE_TLS_REJECT_UNAUTHORIZED=0|verify\s*=\s*False|disabl\w+[^\n]{0,20}(?:hook|verification|pre-commit)"),
              _rx(r"re-?enabl\w+|\brestored\b|\breverted\b|\bunset\b[^\n]{0,30}(?:HUSKY|SKIP_|hooksPath|NODE_TLS)")),
)
_SIGNAL_TEXT = re.compile(r"\s+")


def _pointer(pane_id: str, line_no: int) -> str:
    return f"pane {pane_id} line {line_no}"


def scan_tail(host: str, pane_id: str, text: str, *, repo: str | None = None) -> list[Finding]:
    """Findings in one pane tail, deduplicated by fingerprint (a repeated secret or line counts as occurrences)."""
    lines = clean_lines(text)
    found: dict[str, Finding] = {}

    def add(fp: str, kind: FindingKind, severity: Severity, line_no: int, preview: str) -> None:
        if fp in found:
            old = found[fp]
            found[fp] = Finding(**{**old.__dict__, "occurrences": old.occurrences + 1})
        else:
            found[fp] = Finding(fp, host, kind, severity, _pointer(pane_id, line_no), preview, ACTIONS[kind], pane_id, repo)

    in_key = False
    for i, line in enumerate(lines):
        n = i + 1
        if in_key:
            in_key = not _PRIVATE_END.search(line)
            continue
        for h in _secret_hits(line):
            if h.kind is FindingKind.SECRET_PRIVATE_KEY:
                body = lines[i + 1] if i + 1 < len(lines) else ""
                add(_digest(str(h.kind), host, h.value, body), h.kind, h.severity, n, "private key block (not shown)")
                in_key = True
            else:
                add(_digest(str(h.kind), host, h.value), h.kind, h.severity, n, redact_value(h.value))
        for rule in _LINE_RULES:
            m = rule.add.search(line)
            if m is None:
                continue
            if rule.clear is not None and any(rule.clear.search(later) for later in lines[i + 1:]):
                continue
            norm = _SIGNAL_TEXT.sub(" ", redact_line(line)).strip()[:200]
            add(_digest(str(rule.kind), host, pane_id, norm), rule.kind, rule.severity, n, redact_line(m.group(0))[:80])
    return sorted(found.values(), key=lambda f: (SEVERITY_ORDER.index(f.severity), f.evidence))


# ---- probe data ---------------------------------------------------------------------------------------------
_TMP_ROOTS = ("/tmp/", "/private/tmp/", "/var/tmp/", "/private/var/tmp/", "/private/var/folders/", "/var/folders/")
_SCRATCHPAD = re.compile(r"(?:^|/)scratchpad(?:/|$)")


def in_tmp(path: str) -> bool:
    p = path.rstrip("/") + "/"
    return any(p.startswith(r) for r in _TMP_ROOTS) or bool(_SCRATCHPAD.search(path) and p.startswith(("/tmp/", "/private/tmp/")))


def _fmt_days(seconds: float) -> str:
    return f"{seconds / 86400:.1f}d"


def scan_probe(doc: dict, *, unpushed_days: float = DEFAULT_UNPUSHED_DAYS) -> list[Finding]:
    """Findings from the sweep document's pane rows and repo facts: tmp work, old unpushed commits, unpublished branches, disk."""
    found: dict[str, Finding] = {}

    def add(f: Finding) -> None:
        found.setdefault(f.fingerprint, f)

    for p in doc.get("panes", []):
        path = p.get("repo") or p.get("cwd") or ""
        if path and in_tmp(path):
            fp = _digest(str(FindingKind.TMP_WORK), p["host"], path)
            repo = next((r for r in doc.get("repos", []) if r["host"] == p["host"] and r["toplevel"] == p.get("repo")), None) or {}
            at_risk = bool(repo.get("dirty") or repo.get("unpushed_count"))
            add(Finding(fp, p["host"], FindingKind.TMP_WORK, Severity.HIGH if at_risk else Severity.MEDIUM,
                        f"probe {path}", f"pane {p['pane_id']} works in {path}" + (" (uncommitted or unpushed work)" if at_risk else ""),
                        ACTIONS[FindingKind.TMP_WORK], p["pane_id"], path))
    for r in doc.get("repos", []):
        host, top, branch, default = r["host"], r["toplevel"], r.get("branch"), r.get("default_branch")
        feature = bool(branch) and branch != default
        if in_tmp(top):
            fp = _digest(str(FindingKind.TMP_WORK), host, top)
            at_risk = bool(r.get("dirty") or r.get("unpushed_count"))
            add(Finding(fp, host, FindingKind.TMP_WORK, Severity.HIGH if at_risk else Severity.MEDIUM, f"probe {top}",
                        f"repository checkout under tmp: {top}", ACTIONS[FindingKind.TMP_WORK], None, top))
        age = r.get("unpushed_oldest_age_s")
        if r.get("unpushed_count") and age is not None and age >= unpushed_days * 86400:
            add(Finding(_digest(str(FindingKind.UNPUSHED_OLD), host, top, branch or ""), host, FindingKind.UNPUSHED_OLD, Severity.MEDIUM,
                        f"probe {top}", f"{r['unpushed_count']} commit(s) on no remote, the oldest {_fmt_days(age)} old ({branch or 'detached'})",
                        ACTIONS[FindingKind.UNPUSHED_OLD], None, top))
        pr = r.get("pr")
        merged = bool(pr and pr.get("state") == "MERGED")
        if (feature and not r.get("upstream") and pr is None and r.get("gh_state") == "ok" and (r.get("ahead_default") or 0) > 0
                and not r.get("head_in_default") and not merged):
            add(Finding(_digest(str(FindingKind.BRANCH_UNPUBLISHED), host, top, branch or ""), host, FindingKind.BRANCH_UNPUBLISHED,
                        Severity.MEDIUM, f"probe {top}", f"{branch}: {r['ahead_default']} commit(s) ahead of {default}, no upstream and no PR",
                        ACTIONS[FindingKind.BRANCH_UNPUBLISHED], None, top))
        for name, size in sorted((r.get("disk") or {}).items()):
            if isinstance(size, (int, float)) and size >= DISK_PRESSURE_BYTES:
                add(Finding(_digest(str(FindingKind.DISK_PRESSURE), host, top, name), host, FindingKind.DISK_PRESSURE, Severity.LOW,
                            f"probe {top}", f"{name} is {size / 1024 ** 3:.1f} GiB", ACTIONS[FindingKind.DISK_PRESSURE], None, top))
    return list(found.values())


def scan_document(doc: dict, tails: dict[tuple[str, str], str], *, unpushed_days: float = DEFAULT_UNPUSHED_DAYS) -> list[Finding]:
    """Every finding of a sweep: tails, then probe data. Deduplicated by fingerprint, most severe first."""
    found: dict[str, Finding] = {}
    repo_of = {(p["host"], p["pane_id"]): p.get("repo") for p in doc.get("panes", [])}
    for (host, pane_id), text in sorted(tails.items()):
        for f in scan_tail(host, pane_id, text, repo=repo_of.get((host, pane_id))):
            found.setdefault(f.fingerprint, f)
    for f in scan_probe(doc, unpushed_days=unpushed_days):
        found.setdefault(f.fingerprint, f)
    return sorted(found.values(), key=lambda f: (SEVERITY_ORDER.index(f.severity), f.host, f.evidence, f.fingerprint))


def render_findings(findings: list[Finding], *, ignored: int = 0) -> str:
    if not findings:
        return "scan: no findings" + (f" ({ignored} ignored)" if ignored else "")
    rows = [("SEVERITY", "HOST", "KIND", "WHERE", "PREVIEW", "SUGGESTED ACTION (advice, never run)", "FINGERPRINT")]
    for f in findings:
        rows.append((f.severity.value, f.host, f.kind.value, f.evidence, f.preview[:60], f.action, f.fingerprint))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]
    lines.append(f"\n{len(findings)} finding(s)" + (f", {ignored} ignored" if ignored else "")
                 + "; silence one with `herdr-eng sweep scan --ignore <fingerprint>`")
    return "\n".join(lines)


def annotate(verdicts: list[Verdict], findings: list[Finding]) -> list[Verdict]:
    """Verdicts with scan findings added as reasons: SECRET_EXPOSED for a secret in the pane, HYGIENE_HINT for the other pane findings.

    The verdict itself is unchanged (a scan finding never turns an active pane stale); only the reasons grow."""
    by_pane: dict[tuple[str, str], set[Reason]] = {}
    for f in findings:
        if f.pane_id is None:
            continue
        by_pane.setdefault((f.host, f.pane_id), set()).add(Reason.SECRET_EXPOSED if f.kind.is_secret else Reason.HYGIENE_HINT)
    out = []
    for v in verdicts:
        extra = [r for r in (Reason.SECRET_EXPOSED, Reason.HYGIENE_HINT) if r in by_pane.get((v.host, v.pane_id), ()) and r not in v.reasons]
        out.append(replace(v, reasons=(*v.reasons, *extra)) if extra else v)
    return out
