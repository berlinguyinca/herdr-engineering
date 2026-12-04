"""The machine-readable local-review result: one HTML-comment line at the START of a PR comment.

Stdlib only. The server-side CI reader loads this file by path, so it must not import the package.
Only a block that is the very first line of the comment counts: text before it (even one space) disqualifies the
comment, so quoted or prose-embedded blocks cannot forge a result. Text after the first line is ignored.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

LOCAL_CONTEXT = "Opus local review"

_PREFIX = "<!-- herdr-local-review "
_SUFFIX = " -->"
_SHA = re.compile(r"[0-9a-f]{40}")
_KEYS = {"head_sha", "reviewer", "round", "verdict"}


@dataclass(frozen=True)
class LocalResult:
    head_sha: str
    verdict: str
    reviewer: str
    round: int


def format_block(r: LocalResult) -> str:
    payload = {
        "head_sha": r.head_sha,
        "reviewer": r.reviewer,
        "round": r.round,
        "verdict": r.verdict,
    }
    text = json.dumps(payload, sort_keys=True)
    # Valid JSON escapes, so no field can close the comment early or open markup.
    text = text.replace("<", "\\u003c").replace(">", "\\u003e")
    return f"{_PREFIX}{text}{_SUFFIX}"


def parse_block(comment_body: str) -> LocalResult | None:
    first = comment_body.split("\n", 1)[0].rstrip("\r")
    if not (first.startswith(_PREFIX) and first.endswith(_SUFFIX)):
        return None
    try:
        data = json.loads(first[len(_PREFIX) : len(first) - len(_SUFFIX)])
    except ValueError:
        return None
    if not isinstance(data, dict) or set(data) != _KEYS:
        return None
    sha, verdict, reviewer, rnd = data["head_sha"], data["verdict"], data["reviewer"], data["round"]
    if not (isinstance(sha, str) and _SHA.fullmatch(sha)):
        return None
    if not (isinstance(verdict, str) and isinstance(reviewer, str)):
        return None
    if not isinstance(rnd, int) or isinstance(rnd, bool):
        return None
    return LocalResult(head_sha=sha, verdict=verdict, reviewer=reviewer, round=rnd)
