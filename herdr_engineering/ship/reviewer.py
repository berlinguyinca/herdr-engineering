"""The one reviewer invocation, shared by `herdr ship` and deploy/ci-review/always-on-review.py.

Stdlib only: the server script loads this file by path and imports nothing else from the package.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence

SEVERITIES = ("blocking", "note")
CATEGORIES = ("code", "security", "tests", "docs", "performance", "migrations")
# nothing else reaches a reviewer: no tokens, no proxies
CHILD_ENV_KEYS = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
)
OUTPUT_MAX = 8_000_000

FINDING_KEYS = ("file", "line", "severity", "category", "why")  # required
FINDING_OPTIONAL = ("evidence", "how_it_fails")  # old-shape answers omit them
VERDICT_KEYS = ("head_sha", "verdict", "findings", "checked")  # required
VERDICT_OPTIONAL = ("checked_items", "tier1_checks")
CHECK_KEYS = ("id", "decision", "reason")
CHECK_DECISIONS = ("confirm", "reject")
_FPROPS = {
    "file": {"type": "string"},
    "line": {"type": ["integer", "null"]},
    "severity": {"type": "string", "enum": list(SEVERITIES)},
    "category": {"type": "string", "enum": list(CATEGORIES)},
    "why": {"type": "string"},
    "evidence": {"type": "string"},
    "how_it_fails": {"type": "string"},
}
FINDING_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": list(FINDING_KEYS),
    "properties": _FPROPS,
}
VERDICT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": list(VERDICT_KEYS),
    "properties": {
        "head_sha": {"type": "string"},
        "verdict": {"type": "string", "enum": ["approve", "block"]},
        "findings": {"type": "array", "items": FINDING_SCHEMA},
        "checked": {"type": "array", "items": {"type": "string"}},
        "checked_items": {"type": "array", "items": {"type": "string"}},
        "tier1_checks": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": list(CHECK_KEYS),
                "properties": {
                    "id": {"type": "string"},
                    "decision": {"type": "string", "enum": list(CHECK_DECISIONS)},
                    "reason": {"type": "string"},
                },
            },
        },
    },
}

USAGE_LIMIT_RE = re.compile(r"hit your.{0,40}limit|usage limit", re.I)


def is_usage_limit(returncode: int, stdout: str, stderr: str) -> bool:
    """A failed run whose output says the account is out of quota (claude prints its errors to stdout)."""
    return returncode != 0 and USAGE_LIMIT_RE.search(f"{stdout}\n{stderr}") is not None


def claude_argv(
    command: str, wrapper: Sequence[str], model: str, system: str, max_turns: int
) -> list[str]:
    """Headless Claude Code, read-only. Tools are an allowlist of Read, Grep and Glob only: no Bash at all (a git
    allow rule is not read-only: `git diff --output=PATH` writes a file). The diff and commit log are in the prompt.
    dontAsk denies everything else; --setting-sources "" ignores the user's and the PR's settings (measured:
    with `user`, a permissive user rule let Read leave the worktree)."""
    return [
        *wrapper,
        command,
        "-p",
        "--model",
        model,
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(VERDICT_SCHEMA, separators=(",", ":")),
        "--tools",
        "Read,Grep,Glob",
        "--disallowedTools",
        "WebFetch",
        "WebSearch",
        "Edit",
        "Write",
        "NotebookEdit",
        "Task",
        "--permission-mode",
        "dontAsk",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--max-turns",
        str(max_turns),
        "--append-system-prompt",
        system,
    ]
