"""review_commit: real git repos in tmp_path; the `claude` and `codex` command prefixes are stand-in scripts on disk
that log what they saw (argv, cwd, HEAD, stdin) and answer from a plan file. All review logic runs for real."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from herdr_engineering.ship import review, reviewer
from herdr_engineering.ship.review import ReviewerFailed, clean_copy, review_commit
from tests.ship.shiphelp import commit, git

STAND_IN = """\
#!{python}
import json, os, subprocess, sys, time
here = os.path.dirname(os.path.abspath(__file__))
plan = json.load(open(os.path.join(here, {plan!r})))
head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
stdin = sys.stdin.read() if not sys.stdin.isatty() else ""
with open(os.path.join(here, {log!r}), "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "head": head, "stdin": stdin,
                        "env": sorted(os.environ)}}) + "\\n")
time.sleep(plan.get("sleep", 0))
answer = plan.get("answer")
if answer is not None:
    answer = {{**answer, "head_sha": head if answer["head_sha"] == "@HEAD" else answer["head_sha"]}}
out_flag = "--output-last-message"
if "stdout" in plan and out_flag in sys.argv:
    print(json.dumps({{"type": "error", "message": plan["stdout"]}}))
elif out_flag in sys.argv:
    open(sys.argv[sys.argv.index(out_flag) + 1], "w").write(json.dumps(answer))
    print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 1, "output_tokens": 1}}}}))
elif "stdout" in plan:
    print(plan["stdout"])
else:
    print(json.dumps({{"type": "result", "is_error": False, "structured_output": answer}}))
sys.exit(plan.get("exit", 0))
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    commit(path, "a.txt")
    git(path, "checkout", "-q", "-b", "feat/x")
    return path


def make_stand_in(tmp_path: Path, name: str, plan: dict) -> tuple[Path, Path]:
    """A script on disk; returns (script, log). The plan is a JSON file beside it."""
    d = tmp_path / name
    d.mkdir()
    (d / "plan.json").write_text(json.dumps(plan))
    script = d / "run"
    script.write_text(STAND_IN.format(python=sys.executable, plan="plan.json", log="log.jsonl"))
    script.chmod(0o755)
    return script, d / "log.jsonl"


def verdict(
    sha: str = "@HEAD", verdict: str = "approve", findings: list[dict] | None = None
) -> dict:
    return {
        "head_sha": sha,
        "verdict": verdict,
        "findings": findings or [],
        "checked": ["code", "security", "tests"],
        "checked_items": [],
    }


def note() -> dict:
    return {
        "file": "b.txt",
        "line": 1,
        "severity": "note",
        "category": "code",
        "why": "a nit",
        "evidence": "",
        "how_it_fails": "",
    }


def log_of(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_review_runs_in_clean_copy_of_the_commit(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    commit(repo, "later.txt")  # a later commit: the review must be of `sha`, not of HEAD
    (repo / "a.txt").write_text("dirty, uncommitted\n")
    script, log = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    out = review_commit(repo, sha, "main", claude=[str(script)], codex=None)
    (seen,) = log_of(log)
    assert out.verdict == "approve" and out.head_sha == sha and out.reviewer == "opus"
    assert seen["head"] == sha
    assert Path(seen["cwd"]).resolve() != repo.resolve()
    assert not Path(seen["cwd"]).exists()  # the copy is gone
    assert git(repo, "worktree", "list").count("\n") == 0  # and no worktree entry is left behind
    assert (repo / "a.txt").read_text() == "dirty, uncommitted\n"


def test_clean_copy_is_removed_after_an_error(repo: Path) -> None:
    sha = commit(repo, "b.txt")
    seen: list[Path] = []
    with pytest.raises(RuntimeError, match="boom"), clean_copy(repo, sha) as copy:
        seen.append(copy)
        assert git(copy, "rev-parse", "HEAD") == sha
        assert (copy / "b.txt").exists()
        raise RuntimeError("boom")
    assert not seen[0].exists()
    assert seen[0].parent.name == "work" and seen[0].name.startswith(sha)
    assert "herdr-review" in str(seen[0])
    assert git(repo, "worktree", "list").count("\n") == 0


def test_reviewer_command_is_the_shared_argv(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    script, log = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    review_commit(repo, sha, "main", claude=["nice", "-n", "5", str(script)], codex=None)
    (seen,) = log_of(log)
    expected = reviewer.claude_argv(
        command=str(script),
        wrapper=["nice", "-n", "5"],
        model="opus",
        system=review.SYSTEM,
        max_turns=review.MAX_TURNS,
    )
    assert seen["argv"] == expected[len(["nice", "-n", "5"]) + 1 :]
    assert "ANTHROPIC_API_KEY" not in seen["env"] and "GH_TOKEN" not in seen["env"]


def test_prompt_carries_the_diff_fenced_as_untrusted(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt", "unique-line-in-the-diff\n")
    script, log = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    review_commit(repo, sha, "main", claude=[str(script)], codex=None)
    (seen,) = log_of(log)
    assert "unique-line-in-the-diff" in seen["stdin"]
    assert "b.txt" in seen["stdin"] and "UNTRUSTED" in seen["stdin"]
    assert sha in seen["stdin"]


def test_findings_of_any_severity_make_it_block(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    script, _ = make_stand_in(tmp_path, "opus", {"answer": verdict(findings=[note()])})
    out = review_commit(repo, sha, "main", claude=[str(script)], codex=None)
    assert out.verdict == "block"
    assert len(out.findings) == 1 and out.findings[0]["severity"] == "note"
    assert out.checked == ("code", "security", "tests")


def test_head_sha_mismatch_is_reviewer_failure(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    script, _ = make_stand_in(tmp_path, "opus", {"answer": verdict(sha="f" * 40)})
    with pytest.raises(ReviewerFailed, match="head_sha"):
        review_commit(repo, sha, "main", claude=[str(script)], codex=None)


def test_a_verdict_with_the_wrong_shape_is_reviewer_failure(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    bad = {**verdict(), "verdict": "maybe"}
    script, _ = make_stand_in(tmp_path, "opus", {"answer": bad})
    with pytest.raises(ReviewerFailed):
        review_commit(repo, sha, "main", claude=[str(script)], codex=None)


def test_usage_limit_falls_back_to_codex_and_marks_it(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    opus, opus_log = make_stand_in(
        tmp_path, "opus", {"exit": 1, "stdout": "You've hit your weekly limit", "answer": None}
    )
    codex, codex_log = make_stand_in(tmp_path, "codex", {"answer": verdict()})
    out = review_commit(repo, sha, "main", claude=[str(opus)], codex=[str(codex)])
    assert out.reviewer == "codex-fallback" and out.verdict == "approve" and out.head_sha == sha
    assert len(log_of(opus_log)) == 1
    (seen,) = log_of(codex_log)
    argv = seen["argv"]
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert argv[0] == "exec" and "--output-schema" in argv
    assert seen["head"] == sha
    assert "UNTRUSTED" in seen["stdin"]  # same instructions and fenced diff as Opus got


def test_usage_limit_without_codex_is_reviewer_failure(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    opus, _ = make_stand_in(tmp_path, "opus", {"exit": 1, "stdout": "usage limit reached"})
    with pytest.raises(ReviewerFailed, match="usage limit") as e:
        review_commit(repo, sha, "main", claude=[str(opus)], codex=None)
    assert e.value.usage_limit is True


def test_codex_also_out_of_quota_is_reviewer_failure(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    opus, _ = make_stand_in(tmp_path, "opus", {"exit": 1, "stdout": "usage limit reached"})
    codex, _ = make_stand_in(tmp_path, "codex", {"exit": 1, "stdout": "usage limit reached"})
    with pytest.raises(ReviewerFailed) as e:
        review_commit(repo, sha, "main", claude=[str(opus)], codex=[str(codex)])
    assert e.value.usage_limit is True


@pytest.mark.parametrize(
    "plan, cap",
    [
        ({"sleep": 30, "answer": verdict()}, 1),
        ({"stdout": "this is not json at all"}, 60),
        ({"exit": 1, "stdout": "", "answer": None}, 60),
        ({"stdout": json.dumps({"is_error": True, "result": "model overloaded"})}, 60),
    ],
    ids=["timeout", "garbage-stdout", "exit-1-unrelated", "is-error-unrelated"],
)
def test_non_limit_failure_never_falls_back(
    tmp_path: Path, repo: Path, plan: dict, cap: float
) -> None:
    sha = commit(repo, "b.txt")
    opus, _ = make_stand_in(tmp_path, "opus", plan)
    codex, codex_log = make_stand_in(tmp_path, "codex", {"answer": verdict()})
    with pytest.raises(ReviewerFailed) as e:
        review_commit(repo, sha, "main", claude=[str(opus)], codex=[str(codex)], time_cap_s=cap)
    assert e.value.usage_limit is False
    assert not codex_log.exists()


def test_is_error_with_a_usage_limit_envelope_falls_back(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    out = json.dumps({"is_error": True, "api_error_status": 429, "result": "rate limited"})
    opus, _ = make_stand_in(tmp_path, "opus", {"stdout": out})
    codex, _ = make_stand_in(tmp_path, "codex", {"answer": verdict()})
    got = review_commit(repo, sha, "main", claude=[str(opus)], codex=[str(codex)])
    assert got.reviewer == "codex-fallback"


@pytest.mark.parametrize("exit_code", [0, 1], ids=["is-error-exit-0", "exit-1"])
def test_model_text_in_result_never_counts_as_a_usage_limit(
    tmp_path: Path, repo: Path, exit_code: int
) -> None:
    """`result` is the model's own text: a reviewed diff that says "You've hit your limit" must not switch reviewers."""
    sha = commit(repo, "b.txt")
    out = json.dumps({"is_error": True, "result": "You've hit your limit"})
    opus, _ = make_stand_in(tmp_path, "opus", {"stdout": out, "exit": exit_code})
    codex, codex_log = make_stand_in(tmp_path, "codex", {"answer": verdict()})
    with pytest.raises(ReviewerFailed) as e:
        review_commit(repo, sha, "main", claude=[str(opus)], codex=[str(codex)])
    assert e.value.usage_limit is False and not codex_log.exists()


def test_review_of_a_linked_worktree_uses_the_shared_common_dir(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "-b", "feat/y", str(linked), sha)
    script, log = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    review_commit(linked, sha, "main", claude=[str(script)], codex=None)
    (seen,) = log_of(log)
    assert Path(seen["cwd"]).resolve().parent == (repo / ".git/herdr-review/work").resolve()


def test_clean_copy_dirs_are_unique_per_run(repo: Path) -> None:
    sha = commit(repo, "b.txt")
    with clean_copy(repo, sha) as one, clean_copy(repo, sha) as two:
        assert one != two and one.exists() and two.exists()
    assert not one.exists() and not two.exists()


def test_failed_worktree_add_leaves_nothing_behind(repo: Path) -> None:
    commit(repo, "b.txt")
    with pytest.raises(ReviewerFailed), clean_copy(repo, "0" * 40):
        pass
    work = repo / ".git/herdr-review/work"
    assert not any(work.iterdir())
    assert git(repo, "worktree", "list").count("\n") == 0


def test_local_prompt_describes_the_commit_and_says_any_finding_blocks(
    tmp_path: Path, repo: Path
) -> None:
    sha = commit(repo, "b.txt")
    script, log = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    review_commit(repo, sha, "main", claude=[str(script)], codex=None)
    (seen,) = log_of(log)
    assert "on branch feat/x against main" in seen["stdin"]
    codex, codex_log = make_stand_in(tmp_path, "codex", {"answer": verdict()})
    opus, _ = make_stand_in(tmp_path, "opus2", {"exit": 1, "stdout": "usage limit reached"})
    review_commit(repo, sha, "main", claude=[str(opus)], codex=[str(codex)])
    (cseen,) = log_of(codex_log)
    prompt = cseen["stdin"]
    assert "repo#0" not in prompt and "pull request" not in prompt.split("UNTRUSTED")[0].replace(
        "not a pull request yet", ""
    )
    assert f"commit {sha} on branch feat/x against main" in prompt
    assert "ANY finding, blocking or note, blocks the push" in prompt
    assert "the PR's author" not in prompt


def test_the_server_prompt_is_unchanged_byte_for_byte() -> None:
    import hashlib

    req = reviewer.ReviewRequest(
        "acme/w", 7, "a" * 40, "t", "b", "c" * 40, "d", ["x.py"], rules=("r1",)
    )
    text = reviewer.instructions(req, "FENCE", "TOOLS\n")
    assert (
        hashlib.sha256(text.encode()).hexdigest()
        == "71141af0e6ec53ab939c2949491c4d14683eb4fef613ed9fbdb1b1bf3634264b"
    )


def test_time_cap_is_a_total_budget_across_the_fallback(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    opus, _ = make_stand_in(
        tmp_path, "opus", {"sleep": 1, "exit": 1, "stdout": "usage limit reached"}
    )
    codex, codex_log = make_stand_in(tmp_path, "codex", {"answer": verdict()})
    with pytest.raises(ReviewerFailed, match="time budget") as e:
        review_commit(repo, sha, "main", claude=[str(opus)], codex=[str(codex)], time_cap_s=3)
    assert e.value.usage_limit is True
    assert not codex_log.exists()


def test_reviewer_codex_makes_codex_the_primary(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    opus, opus_log = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    codex, codex_log = make_stand_in(tmp_path, "codex", {"answer": verdict()})
    out = review_commit(repo, sha, "main", claude=[str(opus)], codex=[str(codex)], reviewer_choice="codex")
    assert out.reviewer == "codex" and out.verdict == "approve" and out.head_sha == sha
    assert not opus_log.exists()  # Opus is only a fallback; it never runs when Codex answers
    (seen,) = log_of(codex_log)
    assert seen["argv"][0] == "exec" and seen["head"] == sha


def test_reviewer_codex_falls_back_to_opus_on_a_usage_limit(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    codex, _ = make_stand_in(tmp_path, "codex", {"exit": 1, "stdout": "usage limit reached"})
    opus, opus_log = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    out = review_commit(repo, sha, "main", claude=[str(opus)], codex=[str(codex)], reviewer_choice="codex")
    assert out.reviewer == "opus-fallback" and out.verdict == "approve"
    assert len(log_of(opus_log)) == 1


def test_reviewer_opus_never_runs_codex_even_on_a_usage_limit(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    opus, _ = make_stand_in(tmp_path, "opus", {"exit": 1, "stdout": "usage limit reached"})
    codex, codex_log = make_stand_in(tmp_path, "codex", {"answer": verdict()})
    with pytest.raises(ReviewerFailed) as e:
        review_commit(repo, sha, "main", claude=[str(opus)], codex=[str(codex)], reviewer_choice="opus")
    assert e.value.usage_limit is True
    assert not codex_log.exists()


def test_reviewer_codex_without_an_opus_fallback_is_reviewer_failure(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    codex, _ = make_stand_in(tmp_path, "codex", {"exit": 1, "stdout": "usage limit reached"})
    with pytest.raises(ReviewerFailed) as e:
        review_commit(repo, sha, "main", claude=(), codex=[str(codex)], reviewer_choice="codex")
    assert e.value.usage_limit is True


def test_an_unknown_reviewer_is_a_value_error(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    script, _ = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    with pytest.raises(ValueError, match="reviewer"):
        review_commit(repo, sha, "main", claude=[str(script)], codex=None, reviewer_choice="gemini")


def test_reviewer_codex_without_a_codex_command_is_a_reviewer_failure(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    script, _ = make_stand_in(tmp_path, "opus", {"answer": verdict()})
    with pytest.raises(ReviewerFailed, match="no codex command"):
        review_commit(repo, sha, "main", claude=[str(script)], codex=None, reviewer_choice="codex")


def test_codex_gets_only_the_remaining_budget(tmp_path: Path, repo: Path) -> None:
    sha = commit(repo, "b.txt")
    opus, _ = make_stand_in(
        tmp_path, "opus", {"sleep": 0.5, "exit": 1, "stdout": "usage limit reached"}
    )
    codex, _ = make_stand_in(tmp_path, "codex", {"sleep": 30, "answer": verdict()})
    import time

    t = time.monotonic()
    with pytest.raises(ReviewerFailed, match="time cap"):
        review_commit(repo, sha, "main", claude=[str(opus)], codex=[str(codex)], time_cap_s=12)
    # Codex got the remainder (about 11 s), not a fresh 12 s cap, and was cut by it.
    assert time.monotonic() - t < 16
