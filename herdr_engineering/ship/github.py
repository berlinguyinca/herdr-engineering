"""`herdr-eng ship`'s GitHub client: `gh api` calls only, so a developer's existing `gh` login is all it needs.

The gh wrapper itself lives in ghapi.py and is shared with the server script (no parallel copy).
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from herdr_engineering.ship.ghapi import GhApi, GhError
from herdr_engineering.ship.local_result import LocalResult, format_block, parse_block

__all__ = ["GhClient", "GhError"]

_COMMENT_MAX = 65_000  # GitHub caps a comment at 65536 characters
_STATUS_DESC_MAX = 140
_ENABLE_AUTO_MERGE = (
    "mutation($id: ID!) { enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: SQUASH})"
    " { pullRequest { number } } }"
)


class GhClient:
    def __init__(self, repo: str, gh: Sequence[str] = ("gh",)):
        self.repo = repo
        self.api = GhApi(gh, GhError)

    def login(self) -> str:
        return self.api.viewer()

    def post_status(self, sha: str, context: str, state: str, description: str) -> None:
        self.api.write(
            "POST",
            f"repos/{self.repo}/statuses/{sha}",
            {"state": state, "context": context, "description": description[:_STATUS_DESC_MAX]},
        )

    def open_or_update_pr(
        self, branch: str, base: str, title: str, body: str, *, set_base: bool = False
    ) -> int:
        """Open the PR of `branch`, or update its title and body. An existing PR keeps its base unless `set_base`
        (the caller named one with --base); a new PR is made against `base`."""
        # ship pushes only to the repo itself; fork heads are out of scope
        owner = self.repo.split("/", 1)[0]
        open_prs = self.api.json(
            ["api", f"repos/{self.repo}/pulls?state=open&head={owner}:{branch}"]
        )
        if open_prs:
            number = int(open_prs[0]["number"])
            self.api.write(
                "PATCH",
                f"repos/{self.repo}/pulls/{number}",
                {"title": title, "body": body, **({"base": base} if set_base else {})},
            )
            return number
        made = self.api.write(
            "POST",
            f"repos/{self.repo}/pulls",
            {"title": title, "body": body, "head": branch, "base": base},
        )
        if "number" not in made:
            raise GhError(f"gh created no pull request for {branch}: the answer has no number")
        return int(made["number"])

    def post_report_comment(self, pr: int, result: LocalResult, report: str) -> None:
        block = format_block(result)
        body = f"{block}\n{report}"[:_COMMENT_MAX]
        me = self.login()
        for c in reversed(self.comments(pr)):  # the newest own comment for this commit
            mine = (c.get("user") or {}).get("login") == me
            earlier = parse_block(c.get("body") or "")
            if mine and earlier is not None and earlier.head_sha == result.head_sha:
                self.api.write(
                    "PATCH", f"repos/{self.repo}/issues/comments/{c['id']}", {"body": body}
                )
                return
        self.api.write("POST", f"repos/{self.repo}/issues/{pr}/comments", {"body": body})

    def enable_auto_merge(self, pr: int) -> None:
        """Arm GitHub's native auto-merge (squash) for the pull request. The caller decides when this is
        allowed (pipeline mode on at the base, not a `--wip` push). Raises GhError when GitHub refuses
        or when the pull request does not read back as armed.

        Auto-merge has no REST write: `PATCH pulls/{n}` answers 200 and ignores an `enabled` field, so
        the earlier REST call reported success while arming nothing. The only way in is the GraphQL
        mutation, addressed by the pull request's node id, and the only proof is reading `auto_merge`
        back from the pull request afterwards."""
        path = f"repos/{self.repo}/pulls/{pr}"
        pull = self.api.json(["api", path])
        if isinstance(pull, dict) and pull.get("auto_merge"):
            return  # already armed (a second ship of the same pull request)
        node = pull.get("node_id") if isinstance(pull, dict) else None
        if not node:
            raise GhError(f"pull request #{pr} has no node id, cannot arm auto-merge")
        raw = self.api.run(
            ["api", "graphql"],
            body={"query": _ENABLE_AUTO_MERGE, "variables": {"id": node}},
        )
        try:
            answer = json.loads(raw or b"{}")
        except json.JSONDecodeError as e:
            raise GhError("gh api graphql: not JSON") from e
        if isinstance(answer, dict) and answer.get("errors"):
            first = answer["errors"][0]
            message = first.get("message") if isinstance(first, dict) else first
            raise GhError(f"GitHub refused auto-merge for #{pr}: {message}")
        after = self.api.json(["api", path])
        if not (isinstance(after, dict) and after.get("auto_merge")):
            raise GhError(f"GitHub accepted the request but pull request #{pr} is not armed")

    def statuses(self, sha: str) -> list[dict]:
        return self.api.statuses(self.repo, sha)

    def comments(self, pr: int) -> list[dict]:
        return self.api.comments(self.repo, pr)
