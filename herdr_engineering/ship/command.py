"""`herdr-eng ship`: refuse unsafe states, run the local Opus review of the exact HEAD, record the round or the
approval, write a report, then push that SHA, open or update the PR and post the local result. `--wip` skips the
review and only pushes."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from enum import IntEnum
from pathlib import Path
from typing import Literal, TextIO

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


def _plain(text: object) -> str:
    """Reviewer text for a terminal: anything not printable (ESC, BEL, ...) becomes `?`."""
    return "".join(c if c.isprintable() else "?" for c in str(text))


def _location(f: dict) -> str:
    return _plain(f"{f['file']}:{f['line']}" if f["line"] else f["file"])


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


def _report(
    outcome: review.ReviewOutcome, branch: str, round_no: int, regression: int | None = None
) -> str:
    lines = [
        f"# Review of {outcome.head_sha}",
        "",
        f"- branch: {branch}",
        f"- verdict: {outcome.verdict}",
        f"- reviewer: {outcome.reviewer}",
        f"- round: {round_no}",
        *([f"- regression of round {regression}"] if regression else []),
        f"- checked: {', '.join(outcome.checked) or 'nothing recorded'}",
        "",
    ]
    if outcome.reviewer == "codex-fallback":
        lines += [CODEX_NOTE, ""]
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
    someone else is never lost. When the branch on origin is already an ancestor of `sha` (someone, or a plain
    `git push`, moved it past `last_pushed` within this history), the push is a fast-forward: it goes without the
    lease, and git itself still refuses it if origin moves in between. Raises PushFailed."""
    argv = ["git", "-C", str(repo), "push"]
    if last_pushed and not _fast_forward_of_origin(repo, branch, sha):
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


def _fast_forward_of_origin(repo: Path, branch: str, sha: str) -> bool:
    """Whether origin's `refs/heads/<branch>` is a commit this repository has and an ancestor of `sha`. An unknown,
    unreachable or diverged origin answers False (the lease then decides)."""
    done = _git(repo, "ls-remote", "--exit-code", "origin", f"refs/heads/{branch}")
    if done.returncode != 0 or not done.stdout.split():
        return False
    remote = done.stdout.split()[0]
    return _git(repo, "merge-base", "--is-ancestor", remote, sha).returncode == 0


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


NEXT_STEP_ON = (
    "Native auto-merge is armed: the pull request merges by itself once the checks "
    "that branch protection requires are green (pipeline mode on; no host-side process needed)."
)
NEXT_STEP_ON_UNARMED = (
    "The base is at pipeline mode on but auto-merge could not be armed: run `herdr-eng ship` again "
    "to retry, and tell the owner if it keeps failing. Do not merge the pull request or arm auto-merge by hand."
)
NEXT_STEP_NOT_ON = (
    "{base} is not at pipeline mode on: arm `gh pr merge --auto --squash` "
    "(see the repository's AGENTS.md)."
)
NEXT_STEP_UNREADABLE = (
    "could not read the base pipeline file; check its mode before merging "
    "(do not arm auto-merge until you know it is not at mode on)."
)


def _base_pipeline_mode(repo: Path, base: str | None) -> tuple[Mode | None, bool]:
    """(mode, readable) of `.herdr/pipeline.yaml` at the PR base (`origin/<base>` after a fetch of that
    ref). The mode comes from the base, never from the shipped branch. An absent file is not enrolled
    (mode None); a file that cannot be read gives readable False and never advises anything."""
    base_branch = _base_branch(repo, base)
    try:
        fetched = _git(repo, "fetch", "--quiet", "origin", base_branch)
        if fetched.returncode != 0:
            return None, False
        config = read_pipeline_config(repo, f"origin/{base_branch}")
    except (PipelineConfigError, OSError, subprocess.SubprocessError):
        return None, False
    return (config.mode if config is not None else None), True


def _next_step(repo: Path, base: str | None, *, armed: bool = False) -> str:
    """What happens to the pull request next, read from `.herdr/pipeline.yaml` at the PR base, not from the
    branch being shipped. A file that is absent means not at mode on; one that cannot be read (offline, a bad
    file) says so and never advises auto-merge. `armed` is whether the native auto-merge arming actually
    succeeded this run (Issue #1093)."""
    mode, readable = _base_pipeline_mode(repo, base)
    if not readable:
        return NEXT_STEP_UNREADABLE
    if mode == Mode.ON:
        return NEXT_STEP_ON if armed else NEXT_STEP_ON_UNARMED
    return NEXT_STEP_NOT_ON.format(base=_base_branch(repo, base))


def _published_success(statuses: Sequence[dict]) -> bool:
    """Only the newest matching status can authorize merge, regardless of the checkout."""
    latest = next((item for item in statuses if item.get("context") == LOCAL_CONTEXT), None)
    return latest is not None and latest.get("state") == "success"


def _needs_block_status(statuses: Sequence[dict]) -> bool:
    """Every blocking verdict on an already reviewed head needs its own timestamp."""
    return any(item.get("context") == LOCAL_CONTEXT for item in statuses)


def _revoke_published(
    repo: Path, sha: str, reviewer: str, gh: Sequence[str], out: TextIO, err: TextIO
) -> None:
    """A blocking re-review must supersede success, even from a fresh worktree."""
    try:
        url = _git(repo, "config", "remote.origin.url").stdout.strip()
        slug = REPO_SLUG.search(url)
        if not slug:
            raise GhError("cannot identify origin repository")
        client = GhClient(slug.group(1), gh)
        history = client.statuses(sha)
        should_revoke = _needs_block_status(history)
        if not should_revoke:
            # A prior push may have succeeded before publishing its first status.
            refs = _git(repo, "ls-remote", "--heads", "origin")
            if refs.returncode:
                raise GhError("cannot verify published heads")
            should_revoke = bool(history) or any(
                line.startswith(sha + "\t") for line in refs.stdout.splitlines()
            )
        if should_revoke:
            client.post_status(sha, LOCAL_CONTEXT, "failure", f"Blocked by {reviewer} on re-review")
            print(f"Revoked the published approval for {sha}.", file=out)
    except (GhError, OSError, subprocess.SubprocessError):
        print(
            f"ship warning: could not verify or revoke a remote approval for {sha}. "
            "Check the status before merging if this commit has already been published.",
            file=err,
        )


def failure_predates(status: dict, started: datetime | None) -> bool:
    """A concurrent or undated blocking review wins, including same-second ties."""
    try:
        return started is not None and datetime.fromisoformat(status["created_at"]) < started.replace(microsecond=0)
    except (KeyError, ValueError, TypeError):
        return False


class ReviewRevoked(GhError):
    """A remote verdict explicitly invalidated this approval."""


def concurrent_block(before: Sequence[dict], after: Sequence[dict]) -> bool:
    """GitHub status writes append to history without compare-and-set."""
    known = {item["id"] for item in before if "id" in item}
    return any(item.get("context") == LOCAL_CONTEXT and item.get("state") == "failure"
               and item.get("id") not in known for item in after)


def check_review_history(history: Sequence[dict], *, cached: bool, started: datetime | None) -> None:
    latest = next((s for s in history if s.get("context") == LOCAL_CONTEXT), None)
    if not latest or _published_success(history):
        return
    if cached or (latest.get("state") == "failure" and not failure_predates(latest, started)):
        raise ReviewRevoked("approval revoked or unverified remotely, run ship again for a fresh review")


def _already_posted(client: GhClient, sha: str, *, cached: bool = False,
                    started: datetime | None = None, history: Sequence[dict] | None = None) -> bool:
    """Whether the newest `Opus local review` status on `sha` is already this login's success (a re-run adds nothing)."""
    me = client.login()
    statuses = history if history is not None else client.statuses(sha)
    check_review_history(statuses, cached=cached, started=started)
    latest = next((s for s in statuses if s.get("context") == LOCAL_CONTEXT), None)
    return bool(latest and _published_success(statuses) and (latest.get("creator") or {}).get("login") == me)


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
    repo: Path,
    branch: str,
    base: str | None,
    gh: Sequence[str],
    a: approval.Approval,
    err: TextIO,
    *,
    cached: bool = False,
    started: datetime | None = None,
) -> tuple[bool, bool]:
    """Publish the review result and return (published, auto_merge_armed). The arming outcome is
    reported separately so the caller's `Next:` line can say what actually happened."""
    armed = False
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
        try:
            before = client.statuses(a.sha)
            posted = _already_posted(client, a.sha, cached=cached, started=started, history=before)
            if not posted:
                client.post_status(a.sha, LOCAL_CONTEXT, "success", f"{who}, round {a.round}")
                try:
                    conflict = concurrent_block(before, client.statuses(a.sha))
                except (GhError, OSError, subprocess.SubprocessError):
                    approval.revoke_approval(repo, a.sha)
                    client.post_status(a.sha, LOCAL_CONTEXT, "failure", "Could not verify review publication")
                    raise
                if conflict:
                    approval.revoke_approval(repo, a.sha)
                    client.post_status(a.sha, LOCAL_CONTEXT, "failure", "Blocking review during publication")
                    raise GhError("concurrent blocking verdict, run ship again for a fresh review")
        except ReviewRevoked:
            approval.revoke_approval(repo, a.sha)
            raise
        client.post_report_comment(pr, LocalResult(a.sha, "approve", a.reviewer, a.round), report)
        # Issue #1093: in an enrolled repo (base at pipeline mode on) `ship` arms GitHub's native
        # auto-merge itself, so the pull request merges by itself once its checks are green and no host-side
        # process is needed. A `--wip` push never reaches here (it skips the review and the PR). Arming is
        # best-effort: a failure is a warning, never a failed publish.
        mode, readable = _base_pipeline_mode(repo, base)
        if readable and mode == Mode.ON:
            try:
                client.enable_auto_merge(pr)
                armed = True
            except (GhError, OSError, subprocess.SubprocessError) as e:
                print(f"ship warning: could not arm auto-merge for PR #{pr}: {e}", file=err)
    except (GhError, OSError, subprocess.SubprocessError) as e:
        print(f"ship failed: publishing to GitHub failed: {e}", file=err)
        return False, False
    return True, armed


def _publish_approved(
    repo: Path,
    branch: str,
    sha: str,
    base: str | None,
    gh: Sequence[str],
    a: approval.Approval,
    out: TextIO,
    err: TextIO,
    *,
    cached: bool = False,
    started: datetime | None = None,
) -> ShipExit:
    if cached:
        try:
            url = _git(repo, "config", "remote.origin.url").stdout.strip()
            slug = REPO_SLUG.search(url)
            if not slug:
                raise GhError("cannot identify origin repository")
            _already_posted(GhClient(slug.group(1), gh), sha, cached=True)
        except (GhError, OSError, subprocess.SubprocessError) as exc:
            if isinstance(exc, ReviewRevoked):
                approval.revoke_approval(repo, sha)
            print(f"ship failed: cannot reuse cached approval: {exc}", file=err)
            return ShipExit.PUBLISH_FAILED
    if not _push(repo, branch, sha, wip=False, err=err):
        return ShipExit.PUBLISH_FAILED
    published, armed = _publish(repo, branch, base, gh, a, err, cached=cached, started=started)
    if not published:
        return ShipExit.PUBLISH_FAILED
    print(f"Pushed {sha} to {branch} and posted the local review result.", file=out)
    print(f"Next: {_next_step(repo, base, armed=armed)}", file=out)
    return ShipExit.OK


def _repair_hook(repo: Path, err: TextIO) -> None:
    """Install or repair the pre-push hook when this repo's pipeline mode is on. It is an early warning, so a failure here
    never stops a ship."""
    try:
        config = read_pipeline_config(repo, "HEAD")
        if config is not None and config.mode == Mode.ON:
            hook.install_pre_push(repo)
    except (PipelineConfigError, OSError, RuntimeError, subprocess.SubprocessError) as e:
        print(f"ship note: pre-push hook not installed: {e}", file=err)


def _oscillation_message(branch: str, why: str) -> str:
    return (
        f"ship stopped: review is oscillating on {branch}: {why}. "
        "The owner must be told; do not retry."
    )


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
    review_engine: Literal["auto", "codex"] = "auto",
) -> ShipExit:
    err = err or sys.stderr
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
        and earlier.verdict == "approve"
        and earlier.base
        == review_base  # an approval for another base (or from before bases were recorded) is stale
        and Path(earlier.report_path).is_file()
    ):
        print(f"Review of {sha}: already approved by {earlier.reviewer}; publishing.", file=out)
        return _publish_approved(repo, branch, sha, base, gh, earlier, out, err, cached=True)
    if approval.rounds_used(repo, branch) >= approval.MAX_ROUNDS:
        print(
            f"ship stopped: {approval.MAX_ROUNDS} review rounds on {branch} found problems and none came back "
            "clean. The owner must be told; do not retry.",
            file=err,
        )
        return ShipExit.ROUND_LIMIT
    started = datetime.now(UTC)
    ledger = approval.read_ledger(repo, branch)
    if (why_stuck := approval.oscillation(ledger)) is not None:
        print(_oscillation_message(branch, why_stuck), file=err)
        return ShipExit.ROUND_LIMIT
    try:
        outcome = review.review_commit(
            repo,
            sha,
            review_base,
            claude=claude,
            codex=codex,
            earlier=ledger,
            review_engine=review_engine,
        )
    except review.ReviewerFailed as e:
        print(f"ship failed: the reviewer gave no verdict: {e}", file=err)
        return ShipExit.REVIEWER_FAILED
    if outcome.reviewer == "codex-fallback":
        print(CODEX_NOTE, file=out)
    round_no = approval.rounds_used(repo, branch) + 1
    regression = None
    blockers = [f for f in outcome.findings if f["severity"] == "blocking"]
    notes = [f for f in outcome.findings if f["severity"] != "blocking"]
    if outcome.verdict == "block":
        try:
            approval.revoke_approval(repo, sha)
        finally:
            _revoke_published(repo, sha, outcome.reviewer, gh, out, err)
        raised = {approval.fingerprint(str(f["file"]), str(f["why"])) for f in blockers}
        regression = approval.regression_of(ledger, raised, round_no)
    report = _write_report(repo, sha, _report(outcome, branch, round_no, regression))
    if outcome.verdict == "block":
        approval.record_round(repo, branch)
        approval.record_findings(repo, branch, round_no, blockers)
        tail = f" (regression of round {regression}: not progress)" if regression else ""
        print(
            f"Review of {sha}: {len(blockers)} finding(s), round {round_no}{tail}.",
            file=out,
        )
        for f in blockers:
            print(f"- {_location(f)}: {_plain(f['why'])}", file=out)
        for f in notes:
            print(f"- note: {_location(f)}: {_plain(f['why'])}", file=out)
        print(f"Report: {report}", file=out)
        if (why_stuck := approval.oscillation(approval.read_ledger(repo, branch))) is not None:
            print(_oscillation_message(branch, why_stuck), file=err)
            return (
                ShipExit.ROUND_LIMIT
            )  # same exit as the cap: stop and tell the owner, never retry
        return ShipExit.FINDINGS
    recorded = approval.Approval(
        sha, "approve", outcome.reviewer, round_no, str(report), review_base
    )
    approval.write_approval(repo, recorded)
    approval.reset_rounds(repo, branch)
    approval.reset_ledger(repo, branch)
    print(f"Review of {sha}: approved by {outcome.reviewer}.", file=out)
    for f in outcome.findings:  # only notes can remain on an approve; the author should see them
        print(f"- note: {_location(f)}: {_plain(f['why'])}", file=out)
    print(f"Report: {report}", file=out)
    return _publish_approved(repo, branch, sha, base, gh, recorded, out, err, started=started)
