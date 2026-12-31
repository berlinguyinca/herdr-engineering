"""The one wrapper around the gh CLI (`gh api` calls), shared by `herdr-eng ship` and the server script.

Stdlib only and free of package imports, so deploy/ci-review/ai-review.py can load this file by path (its `Gh`
delegates here and passes its own error class) while the installed package imports it normally.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence

_PAGES = 50


class GhError(Exception):
    """A gh call that failed or answered something that is not JSON."""


class GhApi:
    """Every GitHub call goes through the gh CLI. Bodies are sent on stdin (--input -), never in argv."""

    def __init__(self, gh: Sequence[str] = ("gh",), error: type[Exception] = GhError, timeout: float = 300):
        self.gh = tuple(gh)
        self.error = error
        self.timeout = timeout

    def run(self, args: list[str], body: dict | None = None) -> bytes:
        inp = json.dumps(body).encode() if body is not None else None
        if body is not None:
            args = [*args, "--input", "-"]
        p = subprocess.run([*self.gh, *args], input=inp, capture_output=True, timeout=self.timeout)
        if p.returncode != 0:
            raise self.error(
                f"gh {' '.join(args[:3])} failed: {p.stderr.decode(errors='replace')[-300:]}"
            )
        return p.stdout

    def json(self, args: list[str]):
        try:
            return json.loads(self.run(args))
        except json.JSONDecodeError as e:
            raise self.error(f"gh {' '.join(args[:3])}: not JSON") from e

    def write(self, method: str, path: str, body: dict) -> dict:
        out = self.run(["api", "-X", method, path], body=body)
        try:
            return json.loads(out or b"{}")
        except json.JSONDecodeError as e:
            raise self.error(f"gh api -X {method} {path}: not JSON") from e

    def viewer(self) -> str:
        return str(self.json(["api", "user"]).get("login", ""))

    def statuses(self, repo: str, sha: str) -> list[dict]:
        """Every status entry of this commit, newest first, each with its `creator`. This is the LIST endpoint on
        purpose: the combined `commits/{sha}/status` carries no `creator`, so who posted a status could not be told."""
        out: list[dict] = []
        for page in range(1, _PAGES + 1):
            got = self.json(
                ["api", f"repos/{repo}/commits/{sha}/statuses?per_page=100&page={page}"]
            )
            batch = got if isinstance(got, list) else []
            out.extend(batch)
            if len(batch) < 100:
                break
        return out

    def check_runs(self, repo: str, sha: str) -> list[dict]:
        """Every check run of this commit (all pages), newest (highest id) first, so the first of a duplicated name wins."""
        out: list[dict] = []
        for page in range(1, _PAGES + 1):
            batch = (
                self.json(
                    ["api", f"repos/{repo}/commits/{sha}/check-runs?per_page=100&page={page}"]
                ).get("check_runs", [])
                or []
            )
            out.extend(batch)
            if len(batch) < 100:
                break
        return sorted(out, key=lambda c: int(c.get("id") or 0), reverse=True)

    def comments(self, repo: str, n: int) -> list[dict]:
        out: list[dict] = []
        for page in range(1, _PAGES + 1):
            batch = self.json(["api", f"repos/{repo}/issues/{n}/comments?per_page=100&page={page}"])
            if not isinstance(batch, list) or not batch:
                break
            out.extend(batch)
            if len(batch) < 100:
                break
        return out
