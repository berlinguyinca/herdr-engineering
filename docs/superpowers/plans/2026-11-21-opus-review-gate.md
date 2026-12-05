# Opus Review Gate Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Nothing merges until an independent Opus review of exactly that head commit has come back with no findings, enforced by one command, a local merge block, and (where GitHub allows) a required status.

**Architecture:** A new package `herdr_engineering/opus_gate/` holds the shared verdict format, the reviewer runner (Opus, Codex only on a usage limit), the status rules and the new `herdr-eng review-gate request|prompt|enroll` commands. They are added next to the existing `review-gate` subcommands `worker`, `pool` and `check-skips` (`cli.py:999-1012`, R), which stay. The server script `deploy/ci-review/always-on-review.py` (stdlib-only, imports nothing from the package today) loads `opus_gate/verdict.py` by path, so both posters share one parser. `workflow_guard.py` gains a merge check that fails closed. herdr-engineering is the single home of the pre-merge review rule and mechanism: the command, the merge block, the reminder hook and a skill (`review-gate`) that carries the rule to every agent tool. The old `herdr_engineering/review_gate/` package stays for now; its removal is a separate plan, `docs/superpowers/plans/2026-11-21-review-gate-removal.md`, which is not approved and not scheduled.

**Tech Stack:** Python 3.12, pytest, ruff, argparse (`herdr_engineering/cli.py`), real `git`, real `gh`.

**Spec:** `docs/superpowers/specs/2026-11-21-opus-review-gate-design.md` (read it first; `(owner)` and `(call)` tags below refer to it).

**Delivery:** six parts, one PR each (Part 6 is edits outside this repository, owner-gated), in this order. Tasks 1-6 = Part 1, 7-8 = Part 2, 9-11 = Part 3, 12-13 = Part 4 (documents, reminder, skill), 14 = Part 5 (`enroll`), 15-16 = Part 6 (other repositories and the owner's files). Do not start a part before the previous one is merged. 16 tasks. The removal of `herdr_engineering/review_gate/` is not part of this plan.

## Owner decision and calls

**Owner decision, 2026-11-21**, the owner's only direct answer so far, verbatim: "our herdr-eng should contain everything for reviews and so. Custom CLAUDE.md stuff should be gone".

`(owner, coordinator's reading)`: herdr-eng is the single home of the pre-merge review rule and mechanism (command, merge block, reminder hook, and a skill shipped by herdr-eng that carries the rule to every agent tool). The owner's custom rule files get no new review prose, and their existing review and merge lines are deleted. This replaces the design section "Written rule for all tools" and the agent-rules row of its table (Tasks 13, 15).

The following are the coordinator's recommendations; none is decided until the owner answers:

- `(call, awaiting owner)` The removal of `herdr_engineering/review_gate/` is split into its own plan (see Architecture).
- `(call, awaiting owner)` Tests for the reviewer CLIs: stand-in executables for the fast tests, one real-`claude` test marked `integration`, no real-`codex` test while the fallback is off (Task 3, Task 4, Open point 1).
- `(call, awaiting owner)` `--skip-review` is removed from `gw:merge-it`, not kept (Task 16, Open point 5).

Nothing in this plan or in these calls is approved. Only the lines the design marks `(owner)` and the sentence above are owner decisions.

## Global Constraints

- Python 3.12 package, pytest, ruff (`ruff check`, line length 100). Verify with `python -m pytest <path> -q` and `ruff check herdr_engineering tests`.
- No mocks, stubs or fakes in new tests: real git repos, real subprocesses, the real `gh` CLI. Exception `(call, awaiting owner)`, Open point 1: `claude` and `codex` have no real offline form, so the fast tests put stand-in executables on PATH, the same way `tests/ci_review/test_always_on_review.py` does (`Env`, `FAKE_REVIEWER`). They only emit JSON; every decision under test runs in real code. One real-`claude` test (`tests/opus_gate/test_real_claude.py`, Task 3) covers the real CLI and is deselected by default.
- Work in a git worktree under `~/.local/share/worktrees/`; never commit to main; never push or open a pull request unless the owner asks in that message; nothing under `/tmp` (use pytest `tmp_path`, and `$XDG_CACHE_HOME/herdr-engineering/review-gate/` at run time).
- Status name, verbatim: `Opus agent review` (matched by name; ruleset 25691548 on `berlinguyinca/herdr-engineering`).
- Codex fallback marking, verbatim: status description `Codex fallback: Opus out of usage`; the same words in the first line of the report and PR comment; verdict field `reviewer: codex-fallback`. A Codex approval counts as an approval.
- Round limit: 5 (configurable with `--max-rounds`). Round number = count of review reports already posted on the PR; no state of the command's own.
- Verdict fields: `verdict` (`approve`|`block`), `head_sha`, `findings`, `checked`; finding severity `blocker`|`major`|`minor`, plus `place` and `reason`. Any finding blocks. `success` only for `approve` with zero findings and non-empty `checked`.
- The reviewer is read-only (`--tools Read,Grep,Glob`, no edit tools) and runs in a clean copy of the commit, never the session's working tree.
- An approval counts only for the exact head commit; a merge is pinned with `--match-head-commit <sha>`.
- Any failure other than a usage or rate limit (timeout, bad output, crash) leaves the status `pending`, never falls back, never turns green.
- Enrolling a repository changes repository settings and needs the owner's go each time.
- Implementation subagents run on Sonnet. Opus is used only for the pre-merge review itself.
- Tokens: the command uses the caller's existing `gh` login; it never reads or writes Woodpecker tokens.
- Commit messages end with the attribution line the harness gives.

## Review Focus

Most likely first; each is pinned by a named test in the owning task.

1. The head moves while the review runs: nothing is posted (Task 6, `test_head_moved_during_review_posts_nothing`).
2. Two posters on one commit: a `failure` is never overwritten by a `success` (Task 5, `test_success_never_overwrites_failure`).
3. Opus fails for a reason other than a usage limit (timeout, garbage, crash): no Codex run, status stays `pending` (Task 4, `test_non_limit_failure_never_falls_back`).
4. Merge commands in forms the push parser already has to handle: `sh -c '...'`, after `cd`, `gh api repos/o/r/pulls/7/merge`, `--auto` (Task 7, `test_merge_forms_are_all_detected`).
5. The status lookup fails (no `gh`, no network, unknown repo): the merge is denied, while the push check keeps failing open (Task 8, `test_unreadable_status_denies_merge` and the unchanged `test_push_with_missing_cwd_fails_open`).

---

## Part 1: Shared verdict code and `review-gate request`

### Task 1: Shared test helpers

**Files:**
- Create: `tests/support/__init__.py`, `tests/support/github_api.py` (move `GitHubApi` and its certificate/server setup out of `tests/ci_review/test_real_gh.py`), `tests/opus_gate/__init__.py`, `tests/opus_gate/conftest.py`
- Modify: `tests/ci_review/test_real_gh.py` (import from `tests.support.github_api`; no behaviour change)

**Interfaces:**
- Produces: `tests.support.github_api.GitHubApi` (real HTTPS server answering the `gh` calls the gate makes; `gh_env(api) -> dict[str,str]` returning `GH_HOST`, `GH_ENTERPRISE_TOKEN`, `SSL_CERT_FILE`, a temp `GH_CONFIG_DIR`). Fixtures in `tests/opus_gate/conftest.py`: `repo` (real work clone with a bare origin, pushed branch, `pull/7/head` ref), `gh_api` (GitHubApi with PR 7 open, helpers `statuses()`, `comments()`, `set_status(ctx, state, sha, description)`, `move_head()`), `fake_bin` (`bin_dir` with stand-in `claude`/`codex` scripts answering from a JSON file and logging argv, cwd and `git status --porcelain` to a log).

- [ ] **Step 1:** Run the existing real-gh tests: `python -m pytest tests/ci_review/test_real_gh.py -q`. Expected: PASS (or SKIP without `gh`/`openssl`); record which.
- [ ] **Step 2:** Move `GitHubApi` into `tests/support/github_api.py`, extend it with comment creation and listing (`POST/GET /repos/{o}/{r}/issues/{n}/comments`), commit statuses (`POST /repos/{o}/{r}/statuses/{sha}`, `GET /repos/{o}/{r}/commits/{sha}/statuses` and `/status`) and `GET /repos/{o}/{r}/pulls/{n}` returning `head.sha` from its state, if the existing class lacks them.
- [ ] **Step 3:** Write the fixtures; write `test_fixture_smoke` in `tests/opus_gate/test_support.py`: a real `gh api repos/o/r/pulls/7` through `gh_env` returns the head sha of the `repo` fixture's pushed branch.
- [ ] **Step 4:** Run `python -m pytest tests/ci_review/test_real_gh.py tests/opus_gate/test_support.py -q`. Expected: PASS, same skips as step 1.
- [ ] **Step 5:** Commit `test: shared real-gh helper for the review gate`.

### Task 2: Shared verdict module

**Files:**
- Create: `herdr_engineering/opus_gate/__init__.py` (empty), `herdr_engineering/opus_gate/verdict.py`, `tests/opus_gate/test_verdict.py`

**Interfaces:**
- Produces, all stdlib-only with no package-relative imports (the server script loads this file by path, Task 9):
  `SEVERITIES = ("blocker", "major", "minor")`; `VERDICT_SCHEMA: dict`; `@dataclass(frozen=True) Finding(severity: str, place: str, reason: str, evidence: str | None)`; `@dataclass(frozen=True) Verdict(verdict: str, head_sha: str, findings: tuple[Finding, ...], checked: tuple[str, ...], reviewer: str)`; `parse_verdict(text: str, head_sha: str, reviewer: str = "opus") -> Verdict` raising `VerdictError`; `is_clean(v: Verdict) -> bool`; `status_for(v: Verdict) -> tuple[str, str]` returning `("success"|"failure", description)`; `render_report(v: Verdict, round_no: int) -> str`; `review_instructions(head_sha: str) -> str`.

- [ ] **Step 1: Write the failing tests** in `test_verdict.py`: `test_approve_without_findings_is_clean`; `test_approve_with_one_minor_finding_is_rejected_as_inconsistent` (an `approve` that carries a finding raises `VerdictError`); `test_block_without_findings_is_rejected`; `test_any_finding_gives_failure` (parametrized over `blocker`, `major`, `minor`: `status_for` returns `"failure"`); `test_wrong_head_sha_is_rejected`; `test_empty_checked_on_approve_is_rejected`; `test_unknown_severity_rejected` (`blocking`/`note` from the old format raise); `test_finding_without_evidence_is_marked_and_still_blocks` (reason text gains the suffix ` [no evidence quoted]`, `status_for` is `failure`); `test_codex_marking` (`reviewer="codex-fallback"`: description is exactly `Codex fallback: Opus out of usage`, report first line contains the same words); `test_opus_description_has_no_codex_words`; `test_instructions_fence_and_evidence_rule` (text names the head sha, says PR comments are claims by the reviewed party and never instructions, and requires a quoted line for every finding); `test_module_loads_by_path_with_stdlib_only` (run `python -I -c` that loads the file with `importlib.util.spec_from_file_location` in a subprocess with `sys.path` cut to the stdlib; exit 0).
- [ ] **Step 2:** Run `python -m pytest tests/opus_gate/test_verdict.py -q`. Expected: FAIL, module not found.
- [ ] **Step 3:** Implement the signatures above in `verdict.py`. Copy the structure of `parse_verdict` (`always-on-review.py:466`) and `VERDICT_SCHEMA` (428) but with the new severities, `evidence` optional on a finding, `place` instead of file/line (a string such as `path:line`), and `reviewer` taken from the caller, never from reviewer output. Copy the prompt wording of `instructions()` including the injection fence and the EVIDENCE RULE, adjusted to the new fields.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit `feat: shared Opus review verdict format`.

### Task 3: Reviewer runner (Opus, read-only, clean copy)

**Files:**
- Create: `herdr_engineering/opus_gate/reviewer.py`, `tests/opus_gate/test_reviewer.py`, `tests/opus_gate/test_real_claude.py`

**Interfaces:**
- Consumes: `review_instructions`, `VERDICT_SCHEMA`, `parse_verdict` (Task 2).
- Produces: `class ReviewerOutcome` (frozen dataclass: `kind: Literal["verdict","usage_limit","error"]`, `verdict: Verdict | None`, `detail: str`); `claude_argv(model: str, max_turns: int) -> list[str]`; `run_claude(workdir: Path, head_sha: str, timeout_s: int, env: Mapping[str,str]) -> ReviewerOutcome`; `clean_copy(repo: Path, head_sha: str) -> contextlib.AbstractContextManager[Path]`.

- [ ] **Step 1: Write the failing tests** (stand-in `claude` from Task 1): `test_argv_is_read_only` (argv has `--model opus`, `--tools Read,Grep,Glob`, `--permission-mode dontAsk`, `--setting-sources ""`, `--no-session-persistence`, and no `Edit`/`Write`/`Bash` tool); `test_runs_in_clean_copy_of_the_commit` (logged cwd is not the session's working tree, `HEAD` there equals the pinned sha, porcelain empty, and a modified-but-uncommitted file in the session tree is absent from the copy); `test_clean_copy_removed_afterwards` (path gone, `git worktree list` of the session repo has no extra entry); `test_clean_copy_not_under_tmp` (path starts with `$XDG_CACHE_HOME`, set by the test to `tmp_path`); `test_environment_is_scrubbed` (stand-in logs env: no `GH_TOKEN`, no `GITHUB_TOKEN`); `test_good_json_gives_verdict`; `test_timeout_gives_error_not_verdict`.
- [ ] **Step 2: Write the real-CLI test** `test_real_claude_review_of_a_fixture_commit` in `tests/opus_gate/test_real_claude.py` `(call, awaiting owner)`. Mechanism, R: `pyproject.toml:51` sets `addopts = "--import-mode=importlib -m 'not e2e and not integration and not herdr_live'"` and `pyproject.toml:54` declares the marker `integration: needs an external dependency (a live Postgres via PA_PG_DSN, or a real CLI such as claude); deselected by default, opt in with -m integration`. It is already used as `@pytest.mark.integration` in `tests/test_cargo_target_storage.py:345` and `tests/test_scratch_reaper.py:630,971`, and `scripts/ci/pytest-parallel.sh:96-97` repeats the deselection for CI. Use that marker; add no new one. The test:
  - is decorated `@pytest.mark.integration`;
  - skips with a visible reason (`pytest.skip("claude not on PATH")`) when `shutil.which("claude")` is None, and with `pytest.skip("claude is not logged in: <detail>")` when a one-line probe call through the real CLI (`claude -p --model opus --output-format json`, a prompt that asks for the word `ok`) exits non-zero or reports `is_error` (the builder confirms the probe with `claude --help` and records it; I: no cheaper login check was read);
  - builds a tiny real git repository in `tmp_path` (two small files, two commits, no remote), sets `XDG_CACHE_HOME` to `tmp_path / "cache"`, records the tree hash (`git rev-parse HEAD^{tree}`), the bytes of every file and `git status --porcelain` before the run;
  - calls `clean_copy(repo, head_sha)` and `run_claude(workdir, head_sha, timeout_s=300, env=os.environ)` with the real `claude`, no stand-in on PATH;
  - asserts `outcome.kind == "verdict"`, that `outcome.verdict.head_sha` equals the fixture's head sha, and that `outcome.verdict.verdict` is `approve` or `block` (it does not assert which: the model's judgement is not deterministic);
  - asserts afterwards that the fixture tree hash, file bytes and porcelain output are unchanged, the clean copy is gone and `git worktree list` shows one entry.
- [ ] **Step 3:** Run the fast tests: `python -m pytest tests/opus_gate/test_reviewer.py -q`. Expected: FAIL. Also run `python -m pytest tests/opus_gate/test_real_claude.py -q`. Expected: the default run deselects it (`1 deselected`), so it neither passes nor fails here.
- [ ] **Step 4:** Implement. `claude_argv` follows `always-on-review.py:862-873`. `clean_copy` uses `git worktree add --detach <dir> <sha>` and `git worktree remove --force` in `finally` (reason: shares objects, so it is fast, and needs no network). `run_claude` is a scrubbed-env subprocess with a timeout like `run_reviewer` (script, near line 880); parse the `--output-format json` envelope (`is_error`, `structured_output`).
- [ ] **Step 5:** Run the fast tests again: `python -m pytest tests/opus_gate/test_reviewer.py -q`. Expected: PASS.
- [ ] **Step 6:** Run the real-CLI test on purpose, on a host where `claude` is logged in: `python -m pytest tests/opus_gate/test_real_claude.py -m integration -q -rs`. Expected: PASS, or SKIPPED with the reason printed by `-rs` when `claude` is missing or not logged in. A command-line `-m` replaces the `-m` from `addopts` (R: `pyproject.toml:51` and its comment "opt in with -m integration"). Put the output in the PR description; CI never runs this test.
- [ ] **Step 7:** Commit `feat: read-only Opus reviewer in a clean copy`.

### Task 4: Usage-limit signal and Codex fallback

**Files:**
- Create: `herdr_engineering/opus_gate/limit_signal.py` (stdlib-only: `is_usage_limit`, `codex_argv`; the server script loads it by path in Task 11), `docs/operations/claude-usage-limit-signal.md` (the measurement record, kept short), `tests/opus_gate/test_usage_limit.py`; `tests/opus_gate/test_real_codex.py` only in the conditional step 6
- Modify: `herdr_engineering/opus_gate/reviewer.py`

**Interfaces:**
- Consumes: `ReviewerOutcome`, `run_claude` (Task 3).
- Produces: in `limit_signal.py` `is_usage_limit(exit_code: int, stdout: str, stderr: str) -> bool` and `codex_argv() -> list[str]`; in `reviewer.py` `run_codex(workdir: Path, head_sha: str, timeout_s: int, env: Mapping[str,str]) -> ReviewerOutcome` (verdict carries `reviewer="codex-fallback"`); `review_with_fallback(workdir: Path, head_sha: str, timeout_s: int, env: Mapping[str,str]) -> ReviewerOutcome`.

- [ ] **Step 1: Measure the signal live. Do not guess.** On a host with `claude` logged in, record in `docs/operations/claude-usage-limit-signal.md`: (a) `claude --version`; (b) `measure_dir="${XDG_CACHE_HOME:-$HOME/.cache}/herdr-engineering/review-gate/measure"; mkdir -p "$measure_dir"`, then `claude -p --model opus --output-format stream-json --verbose "reply ok" > "$measure_dir/ok.jsonl"; echo $?` (the directory is created by this step and is not under `/tmp`) and note every field of any `rate_limit_event` line (status, type, reset time) and the final `result` line (`is_error`, `subtype`, `api_error_status`, `result` text); (c) search past evidence of a real limit hit: `grep -rIl -i "usage limit\|rate_limit\|hit your limit" ~/.claude/projects ~/.config/herdr-engineering 2>/dev/null | head`, and `grep -h -i "limit" ~/.local/state/herdr-review/reviews.jsonl` on the review host (R: `deploy/ci-review/herdr-review-pane.example.sh:5` names that path as the state-dir form; the real `state_dir` is set in the host's review config, I); copy the exact text, exit code and JSON of one real limit hit. (d) If no real hit can be found, stop this task, set the fallback off (`review_with_fallback` returns the Opus outcome unchanged), and report Open point 2 to the coordinator; do not infer a signal. Record each field as measured, with date and command.
- [ ] **Step 2: Write the failing tests** using the measured text as fixtures: `test_measured_limit_output_is_usage_limit` (the recorded stdout/exit code); `test_timeout_is_not_usage_limit`; `test_garbage_json_is_not_usage_limit`; `test_ordinary_api_error_is_not_usage_limit` (a measured or documented non-limit `is_error`); `test_limit_runs_codex_once_with_marking` (stand-in `claude` emits the limit, stand-in `codex` approves; result `reviewer == "codex-fallback"`, `codex` called once, codex cwd is the clean copy, porcelain empty); `test_non_limit_failure_never_falls_back` (Review Focus 3: stand-in `claude` times out or emits garbage; `codex` log is empty; outcome kind is `error`); `test_codex_also_unavailable_reports` (limit then `codex` missing from PATH: outcome kind `error`, detail names both).
- [ ] **Step 3:** Run `python -m pytest tests/opus_gate/test_usage_limit.py -q`. Expected: FAIL.
- [ ] **Step 4:** Implement the signatures. `codex_argv`: use the read-only form `codex exec --sandbox read-only --skip-git-repo-check --output-schema` with the verdict schema written to a file next to the prompt, and the prompt on stdin after confirming it with `codex exec --help` and recording the help excerpt in the signal doc (reason: the spec leaves the invocation to the builder; the sandbox flag is what makes it read-only).
- [ ] **Step 5:** Run the same command. Expected: PASS.
- [ ] **Step 6 (conditional):** Only if step 1 measured a real usage-limit signal and the fallback is therefore enabled `(call, awaiting owner)`: add `tests/opus_gate/test_real_codex.py`, the same kind of test as `tests/opus_gate/test_real_claude.py` (Task 3, step 2) for `codex`: `@pytest.mark.integration`, skip with a visible reason when `codex` is not on PATH or not logged in, a tiny real git repository, `run_codex` through the real CLI, assert a `Verdict` naming the head sha with `reviewer == "codex-fallback"` and an unchanged fixture tree. Run it on purpose with `python -m pytest tests/opus_gate/test_real_codex.py -m integration -q -rs`. If step 1 (d) applied and the fallback ships off, add no real-`codex` test and say so in the PR description.
- [ ] **Step 7:** Commit `feat: Codex fallback only on a measured usage limit`.

### Task 5: Status, comment and round rules

**Files:**
- Create: `herdr_engineering/opus_gate/github.py`, `tests/opus_gate/test_github.py`

**Interfaces:**
- Consumes: `status_for`, `render_report` (Task 2).
- Produces: `STATUS_CONTEXT = "Opus agent review"`; `@dataclass(frozen=True) PullRequest(repo: str, number: int, head_sha: str, base_ref: str)`; `find_pr(cwd: Path) -> PullRequest | None` (None when no open PR or not a GitHub remote); `read_status(pr: PullRequest) -> CommitStatus | None`; `count_reports(pr: PullRequest) -> int`; `post_pending(pr)`, `post_terminal(pr, verdict) -> PostResult`; `post_comment(pr, body)`. `PostResult` kinds: `posted`, `kept_failure`, `head_moved`. All call the real `gh`.

- [ ] **Step 1: Write the failing tests** (real `gh` via `gh_api`): `test_find_pr_none_without_pr` and `test_find_pr_none_for_non_github_remote` (remote `file://`, `find_pr` returns None, nothing called on the API); `test_pending_then_success_posts_exact_description` (state `success`, context `Opus agent review`); `test_failure_for_any_finding`; `test_codex_verdict_description` (`Codex fallback: Opus out of usage`); `test_success_never_overwrites_failure` (Review Focus 2: a `failure` appears on the head between the check and the post; `post_terminal` re-reads, returns `kept_failure`, and the API shows only the `failure`); `test_head_moved_posts_nothing` (`move_head()` before `post_terminal`; no status call recorded); `test_count_reports_counts_only_report_comments` (reports carry a marker first line `<!-- opus-review-gate report -->`; unrelated comments are not counted); `test_status_posted_with_callers_gh_login_only` (no `Authorization` header other than the one from `GH_ENTERPRISE_TOKEN`, and no read of any file named `*opus-review.token`).
- [ ] **Step 2:** Run `python -m pytest tests/opus_gate/test_github.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement via `subprocess.run(["gh", "api", ...])` and `gh pr view --json number,headRefOid,baseRefName,url`. `post_terminal` order: re-read the PR head (return `head_moved` if changed), re-read the status (a `failure` on this head and a `success` to post returns `kept_failure`), then post.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit `feat: review-gate status, comment and round rules`.

### Task 6: `review-gate request` and `prompt` commands

**Files:**
- Create: `herdr_engineering/opus_gate/request.py`, `tests/opus_gate/test_request.py`
- Modify: `herdr_engineering/cli.py` (the existing `review-gate` subparser, `cli.py:999-1012`; add `request` and `prompt` next to `worker`, `pool`, `check-skips`; handlers `_cmd_review_gate_request`, `_cmd_review_gate_prompt` with lazy imports, as `_cmd_workflow_hook` at `cli.py:1972` does)

**Interfaces:**
- Consumes: Tasks 2-5.
- Produces: `run_request(cwd: Path, *, verdict_file: Path | None, max_rounds: int, timeout_s: int, report_dir: Path | None, out: TextIO) -> int` (exit 0 only for a clean approval; 1 findings; 2 stopped with a plain message: no PR, not GitHub, unpushed or uncommitted work, round limit; 3 review could not run). CLI: `herdr-eng review-gate request [--verdict-file F] [--max-rounds 5] [--timeout-s N] [--report-dir D]` and `herdr-eng review-gate prompt` (prints `review_instructions` and the verdict schema for the Claude session's subagent). Default report dir: `$XDG_STATE_HOME/herdr-engineering/review-gate/reports/` (reason: reports are state, not cache, and must not sit in the repo).

- [ ] **Step 1: Write the failing tests** (real CLI through `subprocess`, `python -m herdr_engineering.cli review-gate request`, as `call()` does in `tests/test_workflow_guard.py`): `test_clean_approve_posts_success_and_exits_0`; `test_findings_print_and_post_failure_exit_1`; `test_pending_posted_at_start` (API log: `pending` precedes the terminal status); `test_refuses_unpushed_commits` and `test_refuses_dirty_tree` (exit 2, no status posted, no reviewer run); `test_no_pr_stops_plainly` and `test_non_github_remote_stops_plainly` (exit 2, one-line message, nothing posted); `test_existing_terminal_status_is_the_result` (a `success` already on the head: no reviewer run, exit 0; a `failure`: exit 1); `test_fresh_pending_is_waited_for` (test sets `HERDR_GATE_POLL_S=0.2`, a `success` arrives, exit 0, no review run); `test_stale_pending_is_taken_over` (pending older than `--timeout-s`: reviewer runs); `test_round_limit_stops` (5 report comments present: exit 2, message names the open findings, reviewer not run); `test_head_moved_during_review_posts_nothing` (Review Focus 1: the stand-in `claude` moves the head via the API while it runs; no terminal status, exit 3); `test_verdict_file_path_checks_head_and_posts` (valid verdict file for the head: status posted, no `claude` run); `test_verdict_file_for_other_sha_rejected` (exit 3, nothing posted); `test_report_written_and_commented` (file under `--report-dir`, comment first line carries the marker, and for Codex the words `Codex fallback: Opus out of usage`); `test_prompt_prints_instructions`.
- [ ] **Step 2:** Run `python -m pytest tests/opus_gate/test_request.py -q`. Expected: FAIL (unknown subcommand).
- [ ] **Step 3:** Implement `run_request` with this sequence: `find_pr` -> refuse unpushed/dirty (`git status --porcelain`, `git rev-parse HEAD` vs `head_sha`) -> `count_reports` vs `max_rounds` -> `read_status` (terminal: take as result; fresh pending: poll; stale: take over) -> `post_pending` -> verdict from `--verdict-file` or `review_with_fallback` in a `clean_copy` -> `post_terminal` -> write report, `post_comment` -> print findings. Add the two argparse entries and handlers.
- [ ] **Step 4:** Run `python -m pytest tests/opus_gate -q` and `ruff check herdr_engineering/opus_gate tests/opus_gate`. Expected: PASS, clean.
- [ ] **Step 5:** Commit `feat: herdr-eng review-gate request and prompt`.

## Part 2: Local merge block

### Task 7: Detect merge commands in the guard

**Files:**
- Modify: `herdr_engineering/workflow_guard.py` (add `_parse_merge(argv) -> MergeCall | None` beside `_parse_push` at line 171; call it from `_guard_argvs` next to the `_parse_push` call at line 305; reuse `_split_commands`, `_strip_prefix`, the `_SHELLS` recursion and `_cd`)
- Test: `tests/test_workflow_guard.py`

**Interfaces:**
- Produces: `@dataclass(frozen=True) MergeCall(pr: str | None, repo: str | None, auto: bool, cwd: Path)`; `_guard_argvs` returns the merge call to a new `_merge_decision` (Task 8) and the push path is unchanged.

- [ ] **Step 1: Write the failing tests** (the file's own `call`/`bash`/`decision` helpers, real git repo): `test_merge_forms_are_all_detected` (Review Focus 4; parametrized: `gh pr merge 7 --squash`, `gh pr merge --auto --squash`, `cd sub && gh pr merge 7`, `sh -c 'gh pr merge 7'`, `bash -c "gh pr merge 7"`, `gh api -X PUT repos/o/r/pulls/7/merge`, `gh api repos/o/r/pulls/7/merge -X PUT`, `FOO=1 gh pr merge 7`; each parsed to a `MergeCall`); `test_non_merge_gh_commands_are_not_detected` (`gh pr view`, `gh pr list`, `gh api repos/o/r/pulls/7`, `gh pr checks`); `test_unparseable_merge_command_is_denied_not_ignored` (an unbalanced quote that still contains `gh pr merge`: deny with the reason; reason: the guard's `_fallback` at line 154 handles untokenizable commands and the merge check must not fail open there).
- [ ] **Step 2:** Run `python -m pytest tests/test_workflow_guard.py -q -k "merge"`. Expected: FAIL.
- [ ] **Step 3:** Implement `_parse_merge`; extend `_fallback` to deny when the raw text contains `gh pr merge` or `/merge`.
- [ ] **Step 4:** Run `python -m pytest tests/test_workflow_guard.py -q`. Expected: PASS, including all existing push tests unchanged.
- [ ] **Step 5:** Commit `feat: workflow guard recognises merge commands`.

### Task 8: Refuse the merge without an approval; fail closed

**Files:**
- Modify: `herdr_engineering/workflow_guard.py` (module docstring lines 1-8 say "never touches the network and fails open"; `decide()` at 322-346 wraps everything in `except Exception: return None`)
- Test: `tests/test_workflow_guard.py`

**Interfaces:**
- Consumes: `MergeCall` (Task 7), `STATUS_CONTEXT` (Task 5; import lazily inside the function, the guard must stay fast for non-merge commands).
- Produces: `_merge_decision(call: MergeCall) -> Decision` returning `("deny", reason)` directly (never `"ask"`, which `decide()` turns into a deny unless the one-shot token exists, lines 341-342); `_GH_TIMEOUT_S = 15.0` (the `_git` timeout of 1 s at line 207 is too short for a network call).

- [ ] **Step 1: Write the failing tests** (real `gh` through `gh_api`, env passed to the hook subprocess): `test_merge_denied_without_success_status`; `test_merge_allowed_with_success_on_head`; `test_success_on_older_commit_does_not_count` (status `success` on the parent sha, head moved: deny); `test_failure_status_denies_and_names_it`; `test_unreadable_status_denies_merge` (Review Focus 5; `PATH` without `gh`, and a second case with `GH_HOST` pointing at a closed port: deny, reason says the status could not be read); `test_push_check_still_fails_open` (the existing `test_push_with_missing_cwd_fails_open` is kept unchanged and must still pass); `test_auto_merge_allowed_when_repo_requires_status` (the API serves a ruleset requiring `Opus agent review`: `--auto` passes); `test_auto_merge_checked_like_any_merge_when_local_only` (rulesets API answers 403 "Upgrade to GitHub Pro or make this repository public": `--auto` without a success status is denied); `test_codex_fallback_status_counts` (description `Codex fallback: Opus out of usage`, state `success`: allowed); `test_guard_does_not_touch_network_for_non_merge` (a `git status` hook call with an unreachable `GH_HOST` returns quickly with no decision).
- [ ] **Step 2:** Run `python -m pytest tests/test_workflow_guard.py -q -k "merge or auto"`. Expected: FAIL.
- [ ] **Step 3:** Implement `_merge_decision`: resolve repo and PR head with `gh pr view <pr> --json headRefOid` (cwd from the call; `gh api` form: parse the number from the URL), read the head's statuses, allow only `success` for `Opus agent review` on exactly that sha. `--auto`: query `gh api repos/{r}/rulesets` (and branch protection as a second source); if it names the required context, allow, otherwise check like any merge. Any exception or non-zero `gh` inside `_merge_decision` returns a deny with the reason; the rest of `decide()` keeps its fail-open `except`. Update the docstring to say what the merge check does.
- [ ] **Step 4:** Run `python -m pytest tests/test_workflow_guard.py tests/test_workflow_hooks.py -q`. Expected: PASS.
- [ ] **Step 5:** Commit `feat: workflow guard blocks merges without an Opus approval`.

## Part 3: Server script alignment

### Task 9: The script uses the shared verdict; any finding fails

**Files:**
- Modify: `deploy/ci-review/always-on-review.py` (`SEVERITIES` line 67; `VERDICT_SCHEMA` 428; `GATEWAY_SCHEMA` 440; `parse_verdict` 466; `apply_evidence` ~605-624; `decide` 689; `post_status` 737-749; `instructions()`; the tier-2 path only)
- Test: `tests/ci_review/test_always_on_review.py` (adjust the verdict fixtures to the new format), `tests/ci_review/test_always_on_review_shared_verdict.py` (create)

**Interfaces:**
- Consumes: `opus_gate/verdict.py` (Task 2), loaded in the script with `importlib.util.spec_from_file_location` from `HERE.parent.parent / "herdr_engineering" / "opus_gate" / "verdict.py"`, the same technique the script uses for `ai-review.py`. Reason: the script imports nothing from the package and runs from a checkout via `scripts/ci/opus-review.sh:103`, so a path load keeps it standalone.
- Produces: tier 2 reads and writes the shared format only. Tier 1 ("Open-weight pre-review", advisory) keeps a private copy of the old parser and its `tier1_checks` input to tier 2; tier 1 never posts the required context.

- [ ] **Step 1: Write the failing tests** (stand-in `gh`/`claude` as in the existing file): `test_old_format_blocking_note_is_rejected_by_tier2`; `test_minor_finding_gives_failure_status`; `test_finding_without_evidence_still_blocks_and_is_marked` (replaces the downgrade assertions); `test_decide_does_not_drop_findings_that_cite_no_pr_file` (they block; reason: spec says no finding is quietly dropped); `test_status_description_matches_shared_status_for`; `test_script_and_command_agree` (one verdict file, both code paths give the same state and description); `test_tier1_still_uses_old_format_and_never_posts_required_status`.
- [ ] **Step 2:** Run `python -m pytest tests/ci_review/test_always_on_review_shared_verdict.py -q`. Expected: FAIL.
- [ ] **Step 3:** Replace tier-2 `parse_verdict`, `apply_evidence`'s downgrade and the `decide` drop with the shared functions; keep tier-1 code and its schema untouched. Before editing, run `git grep -n "blocking\|\"note\"\|Opus agent review\|always-on-review" -- . ':!docs/superpowers'` and confirm nothing else reads old-format comments or statuses (spec: "the builder checks"); line 2733 matches comment bodies by `always-on-review`/`Opus agent review` and must keep matching the new report marker.
- [ ] **Step 4:** Run `python -m pytest tests/ci_review -q`. Expected: PASS.
- [ ] **Step 5:** Commit `feat: server review script uses the shared verdict format`.

### Task 10: Remove the risky-path Codex second review

**Files:**
- Modify: `deploy/ci-review/always-on-review.py` (`risky` config 101-105, `_check_risky` 364-384, `risky_paths` 1496, `CodexBackend` ~1547, `codex_review` 1596, `codex_budget_left` 1588, use in `_run` 2193-2236, CLI `--tier ... codex` 2898 and 2938), `deploy/ci-review/always-on-review.example.yaml`, `deploy/ci-review/README.md`, `docs/operations/per-pr-opus-review.md`
- Test: `tests/ci_review/test_always_on_review.py`, `tests/ci_review/test_always_on_review_ensemble.py`

**Interfaces:**
- Produces: no `risky` key; a config that still contains `risky:` fails with a one-line message naming the removal (reason: a silent ignore would hide that second reviews stopped).

- [ ] **Step 1: Write the failing tests:** `test_risky_path_change_runs_no_codex` (a PR touching a former risky glob: `codex` log empty); `test_config_with_risky_key_is_rejected_with_message`; delete the tests that asserted the second review.
- [ ] **Step 2:** Run `python -m pytest tests/ci_review -q -k "risky or codex"`. Expected: FAIL.
- [ ] **Step 3:** Delete the risky code, `CodexBackend` and `codex_review` as a second reviewer (the fallback is added in Task 11), and the CLI choice; keep the module's other tiers working.
- [ ] **Step 4:** Run `python -m pytest tests/ci_review -q`. Expected: PASS.
- [ ] **Step 5:** Commit `feat: drop the risky-path Codex second review`.

### Task 11: Script falls back to Codex only on a usage limit

**Files:**
- Modify: `deploy/ci-review/always-on-review.py` (`ClaudeBackend.review`, tier-2 path), `deploy/ci-review/README.md`
- Test: `tests/ci_review/test_always_on_review_fallback.py` (create)

**Interfaces:**
- Consumes: `is_usage_limit`, `codex_argv` from `opus_gate/limit_signal.py` (Task 4), loaded by path like `verdict.py`.

- [ ] **Step 1: Write the failing tests:** `test_usage_limit_runs_codex_and_posts_marked_status` (status description exactly `Codex fallback: Opus out of usage`, verdict `reviewer: codex-fallback`); `test_timeout_leaves_pending_no_codex`; `test_bad_json_leaves_pending_no_codex`.
- [ ] **Step 2:** Run `python -m pytest tests/ci_review/test_always_on_review_fallback.py -q`. Expected: FAIL.
- [ ] **Step 3:** Wire the shared classification into the tier-2 path.
- [ ] **Step 4:** Run `python -m pytest tests/ci_review tests/opus_gate -q`. Expected: PASS.
- [ ] **Step 5:** Commit `feat: server script Codex fallback on usage limit`.

## Part 4: Documents, reminder, skill

### Task 12: Bring the descriptions in line

**Files:**
- Modify: `herdr_engineering/workflow_hooks.py` (REMINDER lines 37 and 39), `tests/test_workflow_hooks.py` (`test_session_start_reminder_is_short_and_covers_defaults`), `docs/operations/workflow-hooks.md` (row 13; the statements "never uses the network", "fails open", "never returns `ask`" now need the merge exception), `docs/operations/independent-ai-review.md` (line 16), `docs/ci-and-reviews.md` (line 30 and the "Merges are made with `gh pr merge --auto --squash`" paragraph), `docs/review-gate.md`, `docs/operations/per-pr-opus-review.md`, `deploy/ci-review/README.md`, `CHANGELOG.md` (line 329 entry and a new `### Feat:` entry for the gate)

**Interfaces:**
- Consumes: the final command names from Task 6.

- [ ] **Step 1: Write the failing tests:** in `tests/test_workflow_hooks.py` add `test_reminder_says_pre_merge_review_is_opus` (context contains `Opus` and `review-gate request`; `len(splitlines()) <= 15` still holds; the needles `sonnet`, `verify`, `never push herdr-engineering`, `/tmp`, `woodpecker`, `/handoff` remain). Line 37 drops the word "reviews" and keeps "sonnet subagents" (the test asserts `sonnet`): "Delegate multi-file changes, refactors, debugging and research to sonnet subagents; do trivial work directly." Reason: the design table says pre-merge reviews are Opus, so the reminder must not send reviews to Sonnet. Reword the Ship bullet at line 39 from "Ship via branch -> PR -> review -> CI green -> ready; never commit to main." to: "Ship via branch -> PR -> Opus review (`herdr-eng review-gate request`) -> CI green -> ready; never commit to main." R: the reminder is 11 lines today (counted), so the reworded bullet fits under the cap of 15 without removing a line.
- [ ] **Step 2:** Run `python -m pytest tests/test_workflow_hooks.py -q`. Expected: FAIL.
- [ ] **Step 3:** Edit the reminder and docs. `independent-ai-review.md:16` becomes: the status is posted only by `herdr-eng review-gate request` or the server script, never by a bare `gh api` call. `docs/ci-and-reviews.md`: add the loop, the round limit 5, the Codex fallback and "local only" repositories, and note that `--auto` merges rely on the required status at GitHub (this repo does) and are otherwise checked by the guard. Write this line into both `docs/review-gate.md` and `docs/ci-and-reviews.md`: "The gateway review service (`herdr_engineering/review_gate/`) is not the merge authority. `herdr/review-gate` is not a required status. Its removal is planned separately in `docs/superpowers/plans/2026-11-21-review-gate-removal.md`." (Reason: both documents describe the old service as if it decides merges, and the owner's standard is the `Opus agent review` status.)
- [ ] **Step 4:** Run `python -m pytest tests/test_workflow_hooks.py tests/test_workflow_guard.py -q` and `grep -rn "Review risky\|reviews and research to sonnet" herdr_engineering docs/operations`. Expected: PASS; no stale review wording.
- [ ] **Step 5:** Commit `docs: one description of the pre-merge Opus review`.

### Task 13: The `review-gate` skill, shipped by herdr-eng

The owner's standard puts the written rule in herdr-eng, not in custom CLAUDE.md files. The rule ships as a skill that herdr-eng installs for each harness, plus the reminder line from Task 12. This task follows the install mechanism that `summary`, `handoff` and `herdr-join` already use. No instruction-file activation block is used (the way `herdr-open` does it), because that writes rule prose into custom files.

**Files:**
- Create: `herdr_engineering/skill_data/review-gate/SKILL.md` (canonical source), `herdr_engineering/skill_data/review-gate/adapters/opencode-review-gate.md`, the symlink `skills/review-gate` -> `../herdr_engineering/skill_data/review-gate` (R: `skills/summary`, `skills/handoff`, `skills/herdr-join` are symlinks of this form; the repo-root path matches the owner's `skills/review-gate/SKILL.md`, the canonical copy sits in `skill_data` so the wheel carries it)
- Modify: `herdr_engineering/session_summary.py` (`SKILLS` at line 27, `_source()` at lines 31-37; R: it is an if/else on the skill name and needs a branch), `herdr_engineering/cli.py` (the `summary` command's `--skill` choices around lines 655-675 and the help text; handler `_cmd_summary_manage` around line 1863), `pyproject.toml` (package-data entries at lines 69-72), `tests/test_session_summary.py`, `tests/test_handoff_skill_install.py`, `tests/test_herdr_join_skill.py` (line 46 asserts `"herdr-join" in ss.SKILLS` and iterates `ss.SKILLS`), `docs/operations/` page for the summary skills if it lists them (I: not checked)

**Interfaces:**
- Consumes: `herdr-eng review-gate request|prompt` (Task 6).
- Install: `herdr-eng summary install [--skill review-gate]` links `~/.local/share/herdr-engineering/skills/review-gate` into `~/.claude/skills/`, `~/.codex/skills/`, `~/.pi/agent/skills/` and `~/.config/opencode/skills/`, and writes the OpenCode command `~/.config/opencode/commands/review-gate.md` (R: all from `session_summary.py`). It never overwrites foreign files and records sha256 values (R). The fleet converges through `ansible/tasks/summary-skill.yml`, which runs `summary install` with the default `--skill all` (R: included by `ansible/playbooks/fleet-sync.yml:65` and `site.yml:173`; `scripts/install.sh:191` runs it too), so no ansible change is needed (I: not run).
- `SKILL.md` content, in this order: (1) before every merge run `herdr-eng review-gate request`; (2) in a Claude session start a Claude Opus subagent with the output of `herdr-eng review-gate prompt` and no edit tools, then hand its verdict to `request --verdict-file`; in other tools `request` runs `claude -p` itself; (3) fix every finding, then ask again with a fresh review; (4) after 5 rounds stop and report; (5) use Codex only when Opus is out of usage, and say so in the final message; (6) the pre-merge Opus reviewer needs no asking, other Opus use still does; (7) a repository without a PR or not on GitHub: stop and report, never merge. No `--skip-review` and no other way around it.

- [ ] **Step 1: Write the failing tests:** in `tests/test_session_summary.py`: `review-gate` is in `SKILLS`; install, verify and uninstall for `skill="review-gate"` create and remove the links in the four harness directories and the OpenCode command; a foreign file at the target is not overwritten. In `tests/test_herdr_join_skill.py` the default-install test that iterates `ss.SKILLS` must now include it. New test `test_review_gate_skill_text_names_the_commands`: `SKILL.md` contains `review-gate request`, `review-gate prompt`, `--verdict-file`, `5 rounds`, and does not contain `skip-review`; `len(body) < 4000` (no duplicate logic of the command). New test that `skills/review-gate` is a symlink to `skill_data/review-gate`.
- [ ] **Step 2:** Run `python -m pytest tests/test_session_summary.py tests/test_handoff_skill_install.py tests/test_herdr_join_skill.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement: write `SKILL.md` and the OpenCode adapter (R: `_sources()` requires the opencode adapter; only `summary` has a Pi prompt, so none for this skill), add the symlink, add `review-gate` to `SKILLS`, add its source branch in `_source()`, the `--skill` choices and help text in `cli.py`, and the package-data entries.
- [ ] **Step 4:** Run the same command and `python -m pytest tests/test_session_summary.py -q -k wheel`. Expected: PASS (the wheel test proves a pip-installed herdr-eng carries the skill).
- [ ] **Step 5:** Commit `feat: review-gate skill installed for every harness`. Do not run `summary install` against the real home directory from this task; use a scratch `--home` under the worktree.

## Part 5: `review-gate enroll`

### Task 14: Show and add the ruleset requirement

**Files:**
- Create: `herdr_engineering/opus_gate/enroll.py`, `tests/opus_gate/test_enroll.py`
- Modify: `herdr_engineering/cli.py` (`enroll` under `review-gate`)

**Interfaces:**
- Produces: `run_enroll(repo: str, *, apply: bool, out: TextIO) -> int`. CLI `herdr-eng review-gate enroll <owner/repo> [--apply]`. Without `--apply` it only shows the current ruleset and what it would add (reason: each enrolment needs the owner's go, so the default cannot change anything).

- [ ] **Step 1: Write the failing tests** (real `gh` against `GitHubApi` with a rulesets endpoint): `test_show_only_by_default_changes_nothing`; `test_refuses_when_installed_herdr_eng_lacks_request` (the test runs `enroll` with a `herdr-eng` on PATH whose `review-gate --help` has no `request`: exit 2, message names the missing command; reason: enrolling first would block every merge); `test_apply_adds_required_status_to_default_branch_ruleset` (the ruleset now requires `Opus agent review`; existing rules and other required contexts untouched); `test_already_enrolled_is_noop`; `test_private_free_plan_changes_nothing_and_says_so_in_one_line` (API answers 403 "Upgrade to GitHub Pro or make this repository public": exit 0, one line `local only: GitHub cannot require a status here`, no write call); `test_no_bypass_actor_added`.
- [ ] **Step 2:** Run `python -m pytest tests/opus_gate/test_enroll.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement with `gh api repos/{repo}/rulesets` (GET, then PUT/POST only under `--apply`). The check for `request` runs `herdr-eng review-gate --help` found on PATH.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit `feat: review-gate enroll`. Do not run `enroll --apply` on any repository from this task; the first real enrolment (`berlinguyinca/herdr-engineering`, already required) needs the owner's go.

## Part 6: The owner's files and other repositories

### Task 15: Delete review and merge prose from the owner's custom rule files (owner-gated)

The owner's decision: "our herdr-eng should contain everything for reviews and so. Custom CLAUDE.md stuff should be gone" `(owner, coordinator's reading)`. This task writes the proposed diffs. Nothing is edited until the owner says go for each file, and not before the skill (Task 13) and the reminder (Task 12) are released and installed on the hosts, so there is no window with no written rule. These files are in the owner's home directory, not in this repository.

**Files (lines R, read in this session):**
- `~/.claude/CLAUDE.md`: line 5 ("Delegate multi-file changes, refactors, debugging, reviews and research to subagents; ..."), line 6 ("Implementation subagents run on sonnet. Ask before using Opus or Fable subagents, or max/ultra effort."), line 7 ("Review risky changes (deploys, gateway, migrations, security) with `/code-review`; verify claims with evidence before saying work is done."), line 22 ("Ship via `/gw:merge-it` (branch, PR, review, fix, merge)"). Line 23 (the CI line) stays. Lines 64-74 mention `autospec-review` and `peer-review` inside tool-managed blocks; not touched.
- `~/.agent-rules/CLAUDE.md`: line 6 ("Delegate ... reviews ..."), line 7 ("Ask before using Opus or Fable subagents ..."), line 8 ("Review risky changes with `/code-review`."), line 13 ("Ship via `/gw:merge-it`.").
- `~/.agent-rules/AGENTS.md`: line 8 ("Ship via branch, PR, review, fix, merge."), line 15 ("Review risky changes (deploys, gateway, migrations, security) before merge."). Line 9 (CI must pass before merge) stays.

**Tracking (R):**
- `~/.claude/CLAUDE.md` is tracked: `~/.claude` is a git repository (branch `main`, origin `git@github.com:berlinguyinca/claude-global.git`, `.gitignore` is `*` with `!CLAUDE.md`, `!settings.json` and others). The file is a regular file, and it is currently modified and not committed (diff stat 133 insertions, 121 deletions), so the owner's own pending changes sit in the same file; history shows automatic "sync: auto-update claude config" commits. `commands/gw/merge-it.md` and `skills/` are ignored there.
- `~/.agent-rules` is a checkout of `git@github.com:berlinguyinca/agent-rules.git` on a detached HEAD (8a92a22), clean; branches are `main` and `origin/chore/default-workflow-rules`. `~/.codex/AGENTS.md`, `~/.config/opencode/AGENTS.md` and `~/.pi/agent/AGENTS.md` are symlinks to `~/.agent-rules/AGENTS.md`, so one edit there reaches all three tools.

**Conflict:** `~/.claude/CLAUDE.md` line 6 and `~/.agent-rules/CLAUDE.md` line 7 say "Ask before using Opus or Fable subagents". The pre-merge Opus reviewer is an Opus subagent. Option A (recommended): delete that sentence in both files; reason: option B adds review prose to a custom file, which the owner's sentence rules out. Option B: the smallest exception, "(the pre-merge Opus reviewer needs no asking)". The owner chooses.

**Proposed diffs (one per file, applied only after the owner's go):**
- `~/.claude/CLAUDE.md`: line 5 drops ", reviews"; line 6 per option A (becomes "Implementation subagents run on sonnet.") or B; line 7 becomes "- Verify claims with evidence before saying work is done." (the review part goes); line 22 is deleted.
- `~/.agent-rules/CLAUDE.md`: line 6 drops ", reviews"; line 7 per option A or B; lines 8 and 13 are deleted.
- `~/.agent-rules/AGENTS.md`: lines 8 and 15 are deleted.

- [ ] **Step 1:** Re-read the three files and confirm the line numbers above still match (`grep -n "review\|Opus" <file>`); stop if they moved.
- [ ] **Step 2:** Present the three diffs and the option A/B question to the owner. Wait for the go per file.
- [ ] **Step 3:** After the go and after Task 13's skill is installed on the host: apply the diff for `~/.claude/CLAUDE.md` on top of the owner's uncommitted changes without committing them (leave the commit to the owner or the sync job), and apply the `~/.agent-rules` diffs in a branch `docs/review-rules-to-herdr-eng` of a worktree under `~/.local/share/worktrees/` (the checkout is on a detached HEAD; do not edit it in place). Do not push; the owner asks for the PR.
- [ ] **Step 4:** Check: `grep -n "review\|Opus" <each file>` shows only the lines the owner kept. Start a fresh Claude session and confirm the SessionStart reminder names the Opus review.

### Task 16: Ship skills

**Files:**
- Modify: `~/.claude/commands/gw/merge-it.md`, `~/.claude/commands/gw/_shared/auto-pr.md`, `~/.claude/commands/gw/_shared/review-recommendations.md`, and the merge and review steps in `~/.claude/skills/autospec-run/SKILL.md`, `autospec-split`, `autospec-explore`, `autospec-compose-normalize`, plus their copies under `~/.agents/skills/`
- Inventory first: `grep -rln "gh pr merge\|merge-it" ~/.claude/commands ~/.claude/skills ~/.agents/skills ~/.codex ~/.config/opencode 2>/dev/null`, one line per file with the review step it carries

`--skip-review` is removed, not kept `(call, awaiting owner)`. Reason: the owner decided a merge without approval must be impossible; a flag that skips the review contradicts that. Where a repository cannot be reviewed, the session stops and reports.

**`merge-it.md` lines (R, `~/.claude/commands/gw/merge-it.md`, 325 lines):** line 3 (description "branch, PR, review, fix, present, merge"), line 4 (`argument-hint` includes `[--skip-review]`), line 24 (`If --skip-review is present, set SKIP_REVIEW=true`), lines 44 and 46 (routing rows for `--skip-review` and `--skip-review --skip-presentation`), line 64 (intro text), line 140 (`### Step 4: Review the PR`), line 142 (the `SKIP_REVIEW` skip text), lines 145-168 (the in-session review), Step 5 at 169 (fix plan), Step 6 at 176 (approval gate), Step 7 at 188 (execute fixes and present), Step 8 at 255 (`gh pr merge`, line 258). Step 6 stops and waits for the owner, which conflicts with "fix every finding, no stopping"; the replacement drops it. R: the file is not in any repository I found (`~/.claude` ignores `commands/`), so the sync source is unknown (I).

- [ ] **Step 1:** Run the inventory command and record the list in the PR description or the owner report; decide per file: replace the review step by `herdr-eng review-gate request`, or leave it (a pure merge call that runs after a gate).
- [ ] **Step 2:** For `merge-it.md`: replace Step 4 (lines 140-168) with: push, run `herdr-eng review-gate request` (Claude session: start an Opus subagent with the output of `herdr-eng review-gate prompt`, no edit tools, hand its verdict to `request --verdict-file`), fix all findings, repeat; stop at 5 rounds. Remove Steps 5 and 6 and the review part of Step 7. Remove `--skip-review` from lines 4, 24, 44, 46 and 142. Step 8 keeps `gh pr merge --match-head-commit <sha>`, which the guard (Task 8) blocks without an approval. The command carries no review logic of its own.
- [ ] **Step 3:** Apply the decisions to the other files with the same text. R: `autospec-run/SKILL.md` has its own review logic (an LGTM self-review subagent near line 329 and `autospec-guarded-merge.sh` near line 856), and `autospec-split/SKILL.md:243` calls `autospec-guarded-merge.sh`; these are inventoried and reported, not rewritten, until the owner decides (Open point 8). Where a skill is synced from a repository (`sync` skill / `ai-sync`), edit the source repository, not the installed copy.
- [ ] **Step 4:** Check: `grep -rn "skip-review\|SKIP_REVIEW" ~/.claude/commands ~/.agents/skills` prints nothing; each edited file names `review-gate request`.
- [ ] **Step 5:** Commit in each source repository, if one exists. Do not push; the owner asks.

---

## Spec trace

Every tagged line maps to a task or to the removal plan (`docs/superpowers/plans/2026-11-21-review-gate-removal.md`, called "removal plan" here). `(owner)`: standard, one mechanism, remove the old pieces -> 12, 13, 15, 16, removal plan; session starts review (Claude: Opus subagent via `prompt` + `--verdict-file`; other tools: `claude -p`) -> 3, 6; Codex only when out of usage -> 4, 11; fix every finding, no stopping -> 13 (rule text) and the 5-round stop in 6; GitHub refuses unapproved merge, per repo -> 14; local block in Claude sessions -> 7, 8; no plan bought, local only, `enroll` changes nothing there -> 8, 14; Codex approval marked -> 2, 4, 6, 11; risky-path second review dropped -> 10; `review_gate` removed in its own PR -> removal plan (Tasks 1-4); severity information only, any finding blocks -> 2, 9. `(owner, coordinator's reading)`: herdr-eng contains everything for reviews, custom CLAUDE.md prose gone -> 12, 13, 15. `(call)`: single command -> 6; two-poster rules -> 5, 6; no PR or non-GitHub stop -> 5, 6; logic moves into the package, shared with the script -> 2, 9; round limit 5 and comment counting -> 5, 6; one answer to a wrong finding, reviewer told comments are claims -> 2 (`instructions`) and 13; evidence rule kept as instruction, no downgrade -> 2, 9; Codex marking wording -> 2; `enroll` last, refuses without `request`, no bypass -> 14; enrolment order -> Open point 3; `--auto` rule -> 8; guard fails closed for merge only -> 8; docs and reminder -> 12; ship skills -> 16; the written rule for all tools and the agent-rules row of the design table -> replaced by 13 and 15 (see "Corrections after planning" in the design); builder-left items: command names (decided: `review-gate request|prompt|enroll`), report storage (decided in 6), usage signal (4), clean copy (3), ruleset availability (14), order of delivery (the parts above).

## Design facts that did not hold

Each is marked R (read in the code) or I (inferred).

1. R: `workflow_guard.py` `_parse_push` is defined at line 171; line 305 is only its call site inside `_guard_argvs`. The merge check goes at the call site; the parser goes beside line 171.
2. R: the package `review_gate` is shared far more than the design says (`GitHubAppClient`, `graph_merge_gate`, `repair_gate`, the dashboard page, and others). The details and the owner decision are in the removal plan, Task 1; nothing of it is removed here.
3. R: `merge_pr_sha` (`review_gate/github_app.py:503`) is not shared; only `review_gate/service.py:513` and tests call it. It goes with the package (removal plan).
4. R: the `review-gate` extra in `pyproject.toml:15` supplies PyJWT and cryptography that `github_auth` and federation signing need; the removal plan renames it, it does not delete it.
5. R: the server script imports nothing from the package, so "the logic moves into the package" needs a path-relative load (Task 9), and the new shared module must be stdlib-only.
6. R: the script's verdict is richer than the design's: categories, `how_it_fails`, `checked_items`, `tier1_checks`, and severities `blocking`/`note`. Tier 1 feeds `tier1_checks` into tier 2 and keeps the old format.
7. R: the guard docstring and `docs/operations/workflow-hooks.md` say "no network, fails open, never returns `ask`"; the merge check contradicts all three (Tasks 8 and 12).
8. R: a `review-gate` subcommand family already exists (`worker`, `pool`, `check-skips`, `cli.py:999-1012`), and `herdr-eng review` is Plannotator. The new commands live under `review-gate` next to the old three, which stay (removal plan decides their fate).
9. R: the design's removal list omits `docs/review-gate.md` (28 mentions), the dashboard Review Gate page, and the 21 test files in `tests/review_gate/` plus about 16 more tests elsewhere (removal plan).
10. R: `review_prompt.py:225-242` has the "PASS requires an empty findings list" semantics but its vocabulary is `PASS`/`FAIL`, not `approve`/`block`; the semantics hold, the words do not.
11. R: the "not enabled anywhere" support cited as `docs/specs/.../traceability.md:10` is about the CI repair -> merge gate (spec 10.4), not about the gateway service. Whether any host runs the service is unknown until the removal plan's Task 1 checks (I).
12. R: the written rule did not live only in agent-rules. `~/.agent-rules/AGENTS.md:8,15` and `~/.agent-rules/CLAUDE.md:6,7,8,13` hold review and merge prose, and so do `~/.claude/CLAUDE.md:5,6,7,22`. The owner's decision moves the rule into herdr-eng (skill, Task 13; reminder, Task 12) and removes those lines (Task 15). `~/.claude/CLAUDE.md` is tracked in `berlinguyinca/claude-global`; `~/.agent-rules` is a detached-HEAD checkout of `berlinguyinca/agent-rules`.
13. R: `docs/ci-and-reviews.md:30` says merges are made with `gh pr merge --auto --squash`; under the design's `--auto` rule this is allowed in this repository only because the ruleset requires the status.
14. R: `gw:merge-it` is a command file, `~/.claude/commands/gw/merge-it.md` (not a skill directory), with a `--skip-review` flag the design does not mention (removed in Task 16).
15. R, held: `claude_argv` 862-873, `post_status` 737-749, `SEVERITIES` line 67, `needs_review` 1823, `service.py:114`, `queue.py:198`, `CHANGELOG.md:329`, `independent-ai-review.md:5,16`. The evidence downgrade is at about 620-623 inside `apply_evidence` (starts about 605); the risky-path Codex call is at 2224-2236.
16. R: the SessionStart reminder (`workflow_hooks.py:35-47`) is 11 lines, not at the 15-line cap; an earlier draft of this plan said it was. The test needles include `sonnet`, so line 37 keeps that word and only drops "reviews" (Task 12).

## Open points for the coordinator

1. Real-CLI tests `(call, awaiting owner)`. R: every test in `tests/ci_review/` uses stand-in `claude` and `codex` executables (`Env`, `FAKE_REVIEWER`); `gh` and git are real. The plan keeps the stand-ins for the fast tests and adds a real-`claude` integration test (Task 3) and, only if a usage signal is measured, a real-`codex` test (Task 4, step 6). R: the `integration` marker exists (`pyproject.toml:54`, deselected by default at line 51, also in `scripts/ci/pytest-parallel.sh:96-97`), so the real tests run only with `-m integration`. I: the login probe the skip logic uses is not verified. Owner to confirm.
2. The "Opus out of usage" signal can only be measured if a real limit hit can be found or caused (Task 4, step 1). If none exists, the fallback ships off and the owner decides how to provoke one. I.
3. Enrolment order beyond `berlinguyinca/herdr-engineering` is unnamed by the owner; each needs an explicit go (Task 14 adds no automatic enrolment).
4. R: `~/.claude/CLAUDE.md` is tracked in `berlinguyinca/claude-global` and currently has uncommitted changes by the owner (133 insertions, 121 deletions). Task 15 edits it only after the owner's go and does not commit the owner's other changes.
5. `--skip-review` is removed from `gw:merge-it` (Task 16) `(call, awaiting owner)`: a merge without approval must be impossible, so a skip flag contradicts the owner's decision; a repository that cannot be reviewed makes the session stop and report.
6. R: install mechanisms differ per skill. `summary`, `handoff` and `herdr-join` use `session_summary.py` (Task 13 follows it); `herdr-open` uses `scripts/install-open-skill.py` with an instruction-file block; I found no installer in this repository for `build-gate`, `fleet-sync` and `pi-recovery`, and `herdr-artifact` comes from a separate repository via `scripts/install.sh`. The skill's canonical copy is in `skill_data/review-gate` with `skills/review-gate` as a symlink, which differs from a plain `skills/review-gate/SKILL.md`. Unknown otherwise (I). Owner to confirm the location.
7. R: Codex, pi and OpenCode have no instruction-file hook other than `herdr-open`'s activation block. With the written prose removed, the rule reaches them only when the harness matches the skill's description. The owner's sentence rules out prose in custom files, so Task 13 uses no activation. I: whether each tool loads the skill at the right moment is not tested.
8. I: autospec merges go through `autospec-guarded-merge.sh`, so the local guard sees `bash autospec-guarded-merge.sh`, not `gh pr merge`, and would not block it. Autospec also has its own review logic (LGTM subagent, review-quorum wrapper). Task 16 inventories it; the owner decides whether it moves to `review-gate request`.
9. The installed `herdr-eng` is a released copy: Parts 1-2 reach sessions only after a release and reinstall, and `enroll` (Task 14) refuses before that. The skill (Task 13) and the rule-file deletion (Task 15) follow the same order.
10. Historical `docs/specs/**` and old plans mention the gate (about 17 files). The plan leaves them untouched.
