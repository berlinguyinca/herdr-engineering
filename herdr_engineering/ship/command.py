"""`herdr-eng ship`: refuse unsafe states, run the local Opus review of the exact HEAD, record the round or the
approval, write a report, then push that SHA, open or update the PR and post the local result. `--wip` skips the
review and only pushes."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Sequence
from enum import IntEnum
from pathlib import Path
from typing import TextIO

from herdr_engineering.ship import approval, hook, review
from herdr_engineering.ship.github import GhClient, GhError
from herdr_engineering.ship.local_result import LOCAL_CONTEXT, LocalResult
from herdr_engineering.ship.pipeline_config import (
    PIPELINE_FILE,
    Mode,
    PipelineConfigError,
    read_pipeline_config,
)

GIT_TIMEOUT = 30
GITHUB_URL = re.compile(
    r"^(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)([^/\s]+/[^/\s]+?)(?:\.git)?/?$"
)
PUSH_TIMEOUT = 120
REPO_SLUG = GITHUB_URL
FALLBACK_LABEL = "Codex fallback: Opus out of usage"
CODEX_NOTE = f"{FALLBACK_LABEL}; this review was done by Codex."
CODEX_PRIMARY_NOTE = "This review was done by Codex (the requested primary reviewer)."


class ShipExit(IntEnum):
    OK = 0
    REFUSED = 1
    FINDINGS = 2
    REVIEWER_FAILED = 3
    ROUND_LIMIT = 4
    PUBLISH_FAILED = 5


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT,
        check=False,
    )


def _branch(repo: Path) -> str:
    return _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


def _origin_head(repo: Path) -> str | None:
    """`origin/<default>` as `origin/HEAD` names it, or None."""
    done = _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    ref = done.stdout.strip()
    return ref if done.returncode == 0 and "/" in ref else None


def _location(f: dict) -> str:
    return f"{f['file']}:{f['line']}" if f["line"] else str(f["file"])


def _default_branch(repo: Path) -> str | None:
    """`origin/HEAD`'s branch, else main or master when that one exists locally."""
    head = _origin_head(repo)
    if head:
        return head.split("/", 1)[1]
    for name in ("main", "master"):
        if _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{name}").returncode == 0:
            return name
    return None


def refusal(repo: Path) -> str | None:
    """Why `ship` must not run here, or None."""
    branch = _branch(repo)
    if branch == "HEAD":
        return "HEAD is detached; check out a work branch first"
    if branch == _default_branch(repo):
        return f"you are on the default branch ({branch}); work on a feature branch"
    if _git(repo, "status", "--porcelain").stdout.strip():
        return "the working tree has uncommitted changes; commit or discard them first"
    url = _git(repo, "config", "remote.origin.url").stdout.strip()
    if not GITHUB_URL.search(url):
        return "remote origin is not a GitHub remote"
    return None


def _base(repo: Path, base: str | None) -> str:
    if base:
        return base
    return _origin_head(repo) or "origin/main"


def _report(outcome: review.ReviewOutcome, branch: str, round_no: int) -> str:
    lines = [
        f"# Review of {outcome.head_sha}",
        "",
        f"- branch: {branch}",
        f"- verdict: {outcome.verdict}",
        f"- reviewer: {outcome.reviewer}",
        f"- round: {round_no}",
        f"- checked: {', '.join(outcome.checked) or 'nothing recorded'}",
        "",
    ]
    if outcome.reviewer == "codex-fallback":
        lines += [CODEX_NOTE, ""]
    elif outcome.reviewer == "codex":
        lines += [CODEX_PRIMARY_NOTE, ""]
    if outcome.findings:
        lines.append("## Findings")
        for f in outcome.findings:
            lines.append(f"- [{f['severity']}/{f['category']}] {_location(f)}: {f['why']}")
            if f.get("evidence"):
                lines.append(f"  evidence: {f['evidence']}")
            if f.get("how_it_fails"):
                lines.append(f"  how it fails: {f['how_it_fails']}")
    else:
        lines.append("No findings.")
    return "\n".join(lines) + "\n"


def _write_report(repo: Path, sha: str, text: str) -> Path:
    path = approval.store_dir(repo) / "reports" / f"{sha}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class PushFailed(RuntimeError):
    pass


def push_approved(
    repo: Path, branch: str, sha: str, last_pushed: str | None, *, wip: bool = False
) -> None:
    """Push exactly `sha` to the branch. With `last_pushed` set, only overwrite that value (a lease), so a push by
    someone else is never lost. Raises PushFailed."""
    argv = ["git", "-C", str(repo), "push"]
    if last_pushed:
        argv.append(f"--force-with-lease=refs/heads/{branch}:{last_pushed}")
    argv += ["origin", f"{sha}:refs/heads/{branch}"]
    env = {k: v for k, v in os.environ.items() if k != "HERDR_SHIP_WIP"}
    if wip:
        env["HERDR_SHIP_WIP"] = "1"
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=PUSH_TIMEOUT, check=False, env=env
        )
    except subprocess.TimeoutExpired as e:
        raise PushFailed(f"git push timed out after {PUSH_TIMEOUT}s") from e
    if done.returncode != 0:
        raise PushFailed(
            (done.stderr or done.stdout).strip() or f"git push exited {done.returncode}"
        )


def _remote_has(repo: Path, branch: str) -> bool:
    """Whether origin still has `refs/heads/<branch>`; an unreachable origin counts as present (the push then fails
    with its own message)."""
    done = _git(repo, "ls-remote", "--exit-code", "origin", f"refs/heads/{branch}")
    return done.returncode != 2


def _push(repo: Path, branch: str, sha: str, *, wip: bool, err: TextIO) -> bool:
    try:
        if approval.read_pushed(repo, branch) and not _remote_has(repo, branch):
            approval.clear_pushed(
                repo, branch
            )  # merged and deleted on GitHub: nothing left to lease against
        push_approved(repo, branch, sha, approval.read_pushed(repo, branch), wip=wip)
        approval.write_pushed(repo, branch, sha)
    except PushFailed as e:
        print(f"ship failed: git push of {sha} to {branch} failed: {e}", file=err)
        return False
    return True


def _base_branch(repo: Path, base: str | None) -> str:
    return base.removeprefix("origin/") if base else (_default_branch(repo) or "main")


NEXT_STEP_ON = "CI merges this pull request once its checks are green."
NEXT_STEP_NOT_ON = (
    "{base} is not at pipeline mode on: arm `gh pr merge --auto --squash` "
    "(see the repository's AGENTS.md)."
)
NEXT_STEP_UNREADABLE = (
    "could not read the base pipeline file; check its mode before merging "
    "(do not arm auto-merge until you know it is not at mode on)."
)


def _next_step(repo: Path, base: str | None) -> str:
    """What happens to the pull request next, read from `.herdr/pipeline.yaml` at the PR base (`origin/<base>` after a
    fetch of that ref), not from the branch being shipped. A file that is absent means not at mode on; one that cannot
    be read (offline, a bad file) says so and never advises auto-merge."""
    base_branch = _base_branch(repo, base)
    try:
        fetched = _git(repo, "fetch", "--quiet", "origin", base_branch)
        if fetched.returncode != 0:
            return NEXT_STEP_UNREADABLE
        config = read_pipeline_config(repo, f"origin/{base_branch}")
    except (PipelineConfigError, OSError, subprocess.SubprocessError):
        return NEXT_STEP_UNREADABLE
    if config is not None and config.mode == Mode.ON:
        return NEXT_STEP_ON
    return NEXT_STEP_NOT_ON.format(base=base_branch)


def _already_posted(client: GhClient, sha: str) -> bool:
    """Whether the newest `Opus local review` status on `sha` is already this login's success (a re-run adds nothing)."""
    me = client.login()
    for s in client.statuses(sha):  # newest first
        if s.get("context") == LOCAL_CONTEXT:
            return s.get("state") == "success" and (s.get("creator") or {}).get("login") == me
    return False


def _warn_untrusted(repo: Path, login: str, err: TextIO) -> None:
    """The merge side trusts a local result only from `trusted_logins` of the base's pipeline file; say so when this
    gh login is not in the one at HEAD (the base file is what counts, but HEAD is what the author can see and fix)."""
    try:
        config = read_pipeline_config(repo, "HEAD")
    except PipelineConfigError:
        return
    if config is not None and config.mode == Mode.ON and login not in config.trusted_logins:
        print(
            f"ship warning: gh login {login} is not in trusted_logins of {PIPELINE_FILE}; "
            "CI will not accept this local review result from it.",
            file=err,
        )


def _publish(
    repo: Path, branch: str, base: str | None, gh: Sequence[str], a: approval.Approval, err: TextIO
) -> bool:
    try:
        url = _git(repo, "config", "remote.origin.url").stdout.strip()
        slug = REPO_SLUG.search(url)
        if not slug:
            print(f"ship failed: cannot read owner/repo from remote origin {url}", file=err)
            return False
        base_branch = _base_branch(repo, base)
        report = Path(a.report_path).read_text(encoding="utf-8")
        title = _git(repo, "log", "-1", "--format=%s", a.sha).stdout.strip() or branch
        body = (
            f"Local review of {a.sha} by {a.reviewer} (round {a.round}); "
            f'the full report is in the comment titled "Review of {a.sha}".'
        )
        client = GhClient(slug.group(1), gh)
        _warn_untrusted(repo, client.login(), err)
        pr = client.open_or_update_pr(branch, base_branch, title, body, set_base=base is not None)
        who = FALLBACK_LABEL if a.reviewer == "codex-fallback" else f"approved by {a.reviewer}"
        if not _already_posted(client, a.sha):
            client.post_status(a.sha, LOCAL_CONTEXT, "success", f"{who}, round {a.round}")
        client.post_report_comment(pr, LocalResult(a.sha, "approve", a.reviewer, a.round), report)
    except (GhError, OSError, subprocess.SubprocessError) as e:
        print(f"ship failed: publishing to GitHub failed: {e}", file=err)
        return False
    return True


def _publish_approved(
    repo: Path,
    branch: str,
    sha: str,
    base: str | None,
    gh: Sequence[str],
    a: approval.Approval,
    out: TextIO,
    err: TextIO,
) -> ShipExit:
    if not _push(repo, branch, sha, wip=False, err=err):
        return ShipExit.PUBLISH_FAILED
    if not _publish(repo, branch, base, gh, a, err):
        return ShipExit.PUBLISH_FAILED
    print(f"Pushed {sha} to {branch} and posted the local review result.", file=out)
    print(f"Next: {_next_step(repo, base)}", file=out)
    return ShipExit.OK


def _published_success(repo: Path, sha: str, gh: Sequence[str]) -> bool:
    """Does GitHub already carry a success status on this SHA? Asked of the remote, never of the local approval
    cache: the cache lives in this worktree's git dir, so a fresh clone of the same commit has none even though the
    status it must void was published from another checkout. Best effort — an unanswerable question counts as
    "not published", which leaves the status alone rather than posting a failure that was never earned."""
    try:
        url = _git(repo, "config", "remote.origin.url").stdout.strip()
        slug = REPO_SLUG.search(url)
        if not slug:
            return False
        return any(
            s.get("state") == "success" and s.get("context") == LOCAL_CONTEXT for s in GhClient(slug.group(1), gh).statuses(sha)
        )
    except (GhError, OSError, subprocess.SubprocessError):
        return False


def _revoke_published(repo: Path, sha: str, reviewer: str, gh: Sequence[str], out: TextIO, err: TextIO) -> None:
    """Void the published success status when a later re-review blocks a head that once held an approval: the
    pipeline merges on that status, so leaving it up would merge a commit this review blocked. The status is keyed
    by SHA and the approval is too, so the revocation does not depend on which branch pushed it. Best effort, but a
    status that cannot be voided is shouted about, not swallowed: the block verdict is already local."""
    try:
        url = _git(repo, "config", "remote.origin.url").stdout.strip()
        slug = REPO_SLUG.search(url)
        if not slug:
            raise GhError(f"cannot read owner/repo from remote origin {url}")
        GhClient(slug.group(1), gh).post_status(
            sha, LOCAL_CONTEXT, "failure", f"re-review by {reviewer} blocked this head; the earlier approval is void"
        )
        print(f"Voided the published approval for {sha}: this re-review blocked it.", file=out)
    except (GhError, OSError, subprocess.SubprocessError) as e:
        print(
            f"ship warning: the re-review blocked {sha[:12]} but the published approval could not be voided ({e}); "
            "the pipeline may still merge this head until the status is cleared by hand.",
            file=err,
        )


def _repair_hook(repo: Path, err: TextIO) -> None:
    """Install or repair the pre-push hook when this repo's pipeline mode is on. It is an early warning, so a failure here
    never stops a ship."""
    try:
        config = read_pipeline_config(repo, "HEAD")
        if config is not None and config.mode == Mode.ON:
            hook.install_pre_push(repo)
    except (PipelineConfigError, OSError, RuntimeError, subprocess.SubprocessError) as e:
        print(f"ship note: pre-push hook not installed: {e}", file=err)


def run_ship(
    repo: Path,
    *,
    wip: bool,
    base: str | None,
    claude: Sequence[str],
    codex: Sequence[str] | None,
    gh: Sequence[str],
    out: TextIO,
    err: TextIO | None = None,
    reviewer: str = "auto",
) -> ShipExit:
    err = err or sys.stderr
    if reviewer not in ("auto", "opus", "codex"):
        print(
            f"ship refused: --reviewer must be auto, opus or codex, not {reviewer!r}", file=err
        )
        return ShipExit.REFUSED
    try:
        why = refusal(repo)
        branch = _branch(repo)
        head = _git(repo, "rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError) as e:
        print(f"ship refused: cannot read the repository state: {e}", file=err)
        return ShipExit.REFUSED
    if why:
        print(f"ship refused: {why}", file=err)
        return ShipExit.REFUSED
    sha = head.stdout.strip()
    if head.returncode != 0 or not sha:
        print(f"ship refused: git rev-parse HEAD failed: {head.stderr.strip()}", file=err)
        return ShipExit.REFUSED
    _repair_hook(repo, err)
    if wip:  # no review state is read or written, so the round limit does not apply
        if not _push(repo, branch, sha, wip=True, err=err):
            return ShipExit.PUBLISH_FAILED
        print(f"Pushed {sha} to {branch} without review (--wip).", file=out)
        return ShipExit.OK
    earlier = approval.read_approval(repo, sha)
    review_base = _base(repo, base)
    if (
        earlier is not None
        and reviewer == "auto"  # an explicit --reviewer selection always runs the chosen reviewer, cache or not
        and earlier.verdict == "approve"
        and earlier.base
        == review_base  # an approval for another base (or from before bases were recorded) is stale
        and Path(earlier.report_path).is_file()
    ):
        print(f"Review of {sha}: already approved by {earlier.reviewer}; publishing.", file=out)
        return _publish_approved(repo, branch, sha, base, gh, earlier, out, err)
    if approval.rounds_used(repo, branch) >= approval.MAX_ROUNDS:
        print(
            f"ship stopped: {approval.MAX_ROUNDS} review rounds on {branch} found problems and none came back "
            "clean. The owner must be told; do not retry.",
            file=err,
        )
        return ShipExit.ROUND_LIMIT
    try:
        outcome = review.review_commit(
            repo, sha, review_base, claude=claude, codex=codex, reviewer_choice=reviewer  # validated above
        )
    except review.ReviewerFailed as e:
        print(f"ship failed: the reviewer gave no verdict: {e}", file=err)
        return ShipExit.REVIEWER_FAILED
    if outcome.reviewer == "codex-fallback":
        print(CODEX_NOTE, file=out)
    elif outcome.reviewer == "codex":
        print(CODEX_PRIMARY_NOTE, file=out)
    round_no = approval.rounds_used(repo, branch) + 1
    report = _write_report(repo, sha, _report(outcome, branch, round_no))
    if outcome.verdict == "block":
        approval.record_round(repo, branch)
        # A prior approval for this SHA must not survive a blocking re-review: the report just written replaces the
        # one the old approval points at, and a later auto run would otherwise publish the blocked commit under a
        # stale approval. Record the block so the cache can never hand back the old verdict.
        if earlier is not None:
            approval.write_approval(
                repo, approval.Approval(sha, "block", outcome.reviewer, round_no, str(report), review_base)
            )
        # The status belongs to the SHA; the push record belongs to the branch, and so does the approval cache.
        # The same commit shipped from another checkout (or from another branch) leaves the published status
        # reachable for the PR while this worktree holds no approval for it at all — so what decides the revocation
        # is the remote's own state, never the local cache. A failure status on a head that was never published is
        # harmless: it matches the latest verdict.
        if _published_success(repo, sha, gh):
            _revoke_published(repo, sha, outcome.reviewer, gh, out, err)
        print(f"Review of {sha}: {len(outcome.findings)} finding(s), round {round_no}.", file=out)
        for f in outcome.findings:
            print(f"- {_location(f)}: {f['why']}", file=out)
        print(f"Report: {report}", file=out)
        return ShipExit.FINDINGS
    recorded = approval.Approval(
        sha, "approve", outcome.reviewer, round_no, str(report), review_base
    )
    approval.write_approval(repo, recorded)
    approval.reset_rounds(repo, branch)
    print(f"Review of {sha}: approved by {outcome.reviewer}.", file=out)
    print(f"Report: {report}", file=out)
    return _publish_approved(repo, branch, sha, base, gh, recorded, out, err)
