"""Check the Woodpecker visual workflow of the published main commit."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.request

REPO = "berlinguyinca/herdr-engineering"
CI = "https://ci.metabolomics.us"
CONTEXT = "ci/woodpecker/push/ui-gates"


def successful(state: object) -> bool:
    return state == "success"


def passed(row: dict, commit: str, number: int) -> bool:
    if (row.get("number"), row.get("event"), row.get("branch"), row.get("commit")) != (
        number,
        "push",
        "main",
        commit,
    ):
        return False
    workflows = [w for w in row.get("workflows", []) if w.get("name") == "ui-gates"]
    if len(workflows) != 1 or not successful(workflows[0].get("state")):
        return False
    return [
        step.get("state")
        for step in workflows[0].get("children", [])
        if step.get("name") == "ui-gates"
    ] == ["success"]


def pipeline_number(status: dict, commit: str) -> int:
    if not re.fullmatch("[0-9a-f]{40}", commit) or status.get("sha") != commit:
        raise ValueError("stale main")
    matches = [s for s in status["statuses"] if s.get("context") == CONTEXT]
    if len(matches) != 1 or not successful(matches[0].get("state")):
        raise ValueError("missing or unsuccessful UI status")
    link = re.fullmatch(
        re.escape(CI) + r"/repos/140/pipeline/([0-9]+)/[0-9]+", matches[0].get("target_url", "")
    )
    if not link:
        raise ValueError("unexpected pipeline reference")
    return int(link.group(1))


def check(commit: str) -> int:
    # GitHub supplies the published tip and latest status pointer. The named
    # workflow and actual step are verified against Woodpecker independently.
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", f"repos/{REPO}/commits/main/status"],
        check=True,
        timeout=20,
        capture_output=True,
    )
    number = pipeline_number(json.loads(result.stdout), commit)
    url = f"{CI}/api/repos/140/pipelines/{number}"
    with urllib.request.urlopen(url, timeout=15) as response:
        if response.geturl() != url or not passed(json.load(response), commit, number):
            raise ValueError("unverified workflow")
    return number


def needs_verification(commit: str, ref: str | None) -> bool:
    if ref in (None, "origin/main", "main", "refs/heads/main", "refs/remotes/origin/main"):
        return True
    # Discover main without updating any local refs, even under --no-fetch.
    line = subprocess.check_output(
        ["git", "ls-remote", "--exit-code", f"https://github.com/{REPO}.git", "refs/heads/main"],
        # Never discover Git configuration in the caller's checkout or via
        # inherited Git-specific overrides. Only the operator's home is trusted.
        cwd="/",
        env={
            "HOME": os.environ["HOME"],
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        },
        text=True,
        timeout=20,
        stderr=subprocess.DEVNULL,
    )
    match = re.fullmatch(r"([0-9a-f]{40})\trefs/heads/main\n?", line)
    if not match:
        raise ValueError("invalid published main revision")
    return commit == match.group(1)


def main(commit: str, ref: str | None = None) -> int:
    try:
        if not needs_verification(commit, ref):
            return 0
        number = check(commit)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        print(
            "Cannot verify a successful Woodpecker UI run for the selected main commit. "
            "Check the published main revision, gh access and ci/woodpecker/push/ui-gates.",
            file=sys.stderr,
        )
        return 1
    print(f"Woodpecker UI passed for main {commit[:12]} in pipeline {number}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
