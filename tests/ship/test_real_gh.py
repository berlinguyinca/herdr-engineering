"""GhClient against a real GitHub repository named by HERDR_SHIP_TEST_REPO (owner/name); skipped when unset.

Point it only at a throwaway repository you own. It pushes nothing: it opens a PR from an existing branch named by
HERDR_SHIP_TEST_BRANCH (default "herdr-ship-test") onto the default branch, posts one status and one comment, and
always closes the PR at the end. It needs a branch that differs from the base; without one it skips.
Run with `python3 -m pytest tests/ship/test_real_gh.py -m integration`.
"""

from __future__ import annotations

import json
import os
import subprocess
import uuid

import pytest

from herdr_engineering.ship.github import GhClient
from herdr_engineering.ship.local_result import LOCAL_CONTEXT, LocalResult, parse_block

REPO = os.environ.get("HERDR_SHIP_TEST_REPO", "")
BRANCH = os.environ.get("HERDR_SHIP_TEST_BRANCH", "herdr-ship-test")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not REPO, reason="HERDR_SHIP_TEST_REPO (owner/name of a throwaway repo) is not set"
    ),
]


def _gh(*args: str, stdin: dict | None = None) -> str:
    p = subprocess.run(
        ["gh", *args],
        input=json.dumps(stdin) if stdin is not None else None,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if p.returncode != 0:
        raise RuntimeError(p.stderr[-300:])
    return p.stdout


def test_status_pr_and_report_comment_round_trip():
    client = GhClient(REPO)
    me = client.login()
    assert me
    base = json.loads(_gh("api", f"repos/{REPO}"))["default_branch"]
    try:
        head_sha = json.loads(_gh("api", f"repos/{REPO}/branches/{BRANCH}"))["commit"]["sha"]
    except RuntimeError:
        pytest.skip(f"branch {BRANCH} does not exist in {REPO}")
    tag = uuid.uuid4().hex[:8]
    pr = client.open_or_update_pr(BRANCH, base, f"herdr ship test {tag}", "first")
    try:
        assert client.open_or_update_pr(BRANCH, base, f"herdr ship test {tag}", "second") == pr
        client.post_status(head_sha, LOCAL_CONTEXT, "success", "approved")
        sts = [s for s in client.statuses(head_sha) if s["context"] == LOCAL_CONTEXT]
        assert sts and sts[0]["creator"]["login"] == me
        r1 = LocalResult(head_sha, "changes_requested", "opus", 1)
        r2 = LocalResult(head_sha, "approved", "opus", 2)
        client.post_report_comment(pr, r1, "report one")
        client.post_report_comment(pr, r2, "report two")
        mine = [
            c for c in client.comments(pr) if c["user"]["login"] == me and parse_block(c["body"])
        ]
        assert len(mine) == 1 and parse_block(mine[0]["body"]) == r2
    finally:
        _gh(
            "api",
            "-X",
            "PATCH",
            f"repos/{REPO}/pulls/{pr}",
            "--input",
            "-",
            stdin={"state": "closed"},
        )
