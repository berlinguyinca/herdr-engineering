# Opus Review Gate Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Nothing merges until an independent Opus review of exactly that head commit has come back with no findings, enforced by one command, a local merge block, and (where GitHub allows) a required status.

**Architecture:** A new package `herdr_engineering/opus_gate/` holds the shared verdict format, the reviewer runner (Opus, Codex only on a usage limit), the status rules and the `herdr-eng review-gate request|prompt|enroll` commands. The server script `deploy/ci-review/always-on-review.py` (stdlib-only, imports nothing from the package today) loads `opus_gate/verdict.py` by path, so both posters share one parser. `workflow_guard.py` gains a merge check that fails closed. The old `review_gate/` package is removed in its own PR after its shared GitHub client is extracted.

**Tech Stack:** Python 3.12, pytest, ruff, argparse (`herdr_engineering/cli.py`), real `git`, real `gh`.

**Spec:** `docs/superpowers/specs/2026-11-21-opus-review-gate-design.md` (read it first; `(owner)` and `(call)` tags below refer to it).

**Delivery:** seven parts, one PR each, in this order. Tasks 1-6 = Part 1, 7-8 = Part 2, 9-11 = Part 3, 12-15 = Part 4, 16 = Part 5, 17 = Part 6, 18-19 = Part 7 (other repos). Do not start a part before the previous one is merged. 19 tasks.

## Global Constraints

- Python 3.12 package, pytest, ruff (`ruff check`, line length 100). Verify with `python -m pytest <path> -q` and `ruff check herdr_engineering tests`.
- No mocks, stubs or fakes in new tests: real git repos, real subprocesses, the real `gh` CLI. Exception, the one decision for the owner (Open point 1): `claude` and `codex` have no real offline form, so tests put stand-in executables on PATH, the same way `tests/ci_review/test_always_on_review.py` does (`Env`, `FAKE_REVIEWER`). They only emit JSON; every decision under test runs in real code.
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
- Create: `herdr_engineering/opus_gate/reviewer.py`, `tests/opus_gate/test_reviewer.py`

**Interfaces:**
- Consumes: `review_instructions`, `VERDICT_SCHEMA`, `parse_verdict` (Task 2).
- Produces: `class ReviewerOutcome` (frozen dataclass: `kind: Literal["verdict","usage_limit","error"]`, `verdict: Verdict | None`, `detail: str`); `claude_argv(model: str, max_turns: int) -> list[str]`; `run_claude(workdir: Path, head_sha: str, timeout_s: int, env: Mapping[str,str]) -> ReviewerOutcome`; `clean_copy(repo: Path, head_sha: str) -> contextlib.AbstractContextManager[Path]`.

- [ ] **Step 1: Write the failing tests** (stand-in `claude` from Task 1): `test_argv_is_read_only` (argv has `--model opus`, `--tools Read,Grep,Glob`, `--permission-mode dontAsk`, `--setting-sources ""`, `--no-session-persistence`, and no `Edit`/`Write`/`Bash` tool); `test_runs_in_clean_copy_of_the_commit` (logged cwd is not the session's working tree, `HEAD` there equals the pinned sha, porcelain empty, and a modified-but-uncommitted file in the session tree is absent from the copy); `test_clean_copy_removed_afterwards` (path gone, `git worktree list` of the session repo has no extra entry); `test_clean_copy_not_under_tmp` (path starts with `$XDG_CACHE_HOME`, set by the test to `tmp_path`); `test_environment_is_scrubbed` (stand-in logs env: no `GH_TOKEN`, no `GITHUB_TOKEN`); `test_good_json_gives_verdict`; `test_timeout_gives_error_not_verdict`.
- [ ] **Step 2:** Run `python -m pytest tests/opus_gate/test_reviewer.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement. `claude_argv` follows `always-on-review.py:862-873`. `clean_copy` uses `git worktree add --detach <dir> <sha>` and `git worktree remove --force` in `finally` (reason: shares objects, so it is fast, and needs no network). `run_claude` is a scrubbed-env subprocess with a timeout like `run_reviewer` (script, near line 880); parse the `--output-format json` envelope (`is_error`, `structured_output`).
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit `feat: read-only Opus reviewer in a clean copy`.

### Task 4: Usage-limit signal and Codex fallback

**Files:**
- Create: `herdr_engineering/opus_gate/limit_signal.py` (stdlib-only: `is_usage_limit`, `codex_argv`; the server script loads it by path in Task 11), `docs/operations/claude-usage-limit-signal.md` (the measurement record, kept short), `tests/opus_gate/test_usage_limit.py`
- Modify: `herdr_engineering/opus_gate/reviewer.py`

**Interfaces:**
- Consumes: `ReviewerOutcome`, `run_claude` (Task 3).
- Produces: in `limit_signal.py` `is_usage_limit(exit_code: int, stdout: str, stderr: str) -> bool` and `codex_argv() -> list[str]`; in `reviewer.py` `run_codex(workdir: Path, head_sha: str, timeout_s: int, env: Mapping[str,str]) -> ReviewerOutcome` (verdict carries `reviewer="codex-fallback"`); `review_with_fallback(workdir: Path, head_sha: str, timeout_s: int, env: Mapping[str,str]) -> ReviewerOutcome`.

- [ ] **Step 1: Measure the signal live. Do not guess.** On a host with `claude` logged in, record in `docs/operations/claude-usage-limit-signal.md`: (a) `claude --version`; (b) `claude -p --model opus --output-format stream-json --verbose "reply ok" > <scratch>/ok.jsonl; echo $?` and note every field of any `rate_limit_event` line (status, type, reset time) and the final `result` line (`is_error`, `subtype`, `api_error_status`, `result` text); (c) search past evidence of a real limit hit: `grep -rIl -i "usage limit\|rate_limit\|hit your limit" ~/.claude/projects ~/.config/herdr-engineering 2>/dev/null | head`, and `grep -h -i "limit" <host reviews.jsonl>` on the review host; copy the exact text, exit code and JSON of one real limit hit. (d) If no real hit can be found, stop this task, set the fallback off (`review_with_fallback` returns the Opus outcome unchanged), and report Open point 2 to the coordinator; do not infer a signal. Record each field as measured, with date and command.
- [ ] **Step 2: Write the failing tests** using the measured text as fixtures: `test_measured_limit_output_is_usage_limit` (the recorded stdout/exit code); `test_timeout_is_not_usage_limit`; `test_garbage_json_is_not_usage_limit`; `test_ordinary_api_error_is_not_usage_limit` (a measured or documented non-limit `is_error`); `test_limit_runs_codex_once_with_marking` (stand-in `claude` emits the limit, stand-in `codex` approves; result `reviewer == "codex-fallback"`, `codex` called once, codex cwd is the clean copy, porcelain empty); `test_non_limit_failure_never_falls_back` (Review Focus 3: stand-in `claude` times out or emits garbage; `codex` log is empty; outcome kind is `error`); `test_codex_also_unavailable_reports` (limit then `codex` missing from PATH: outcome kind `error`, detail names both).
- [ ] **Step 3:** Run `python -m pytest tests/opus_gate/test_usage_limit.py -q`. Expected: FAIL.
- [ ] **Step 4:** Implement the signatures. `codex_argv`: use the read-only form `codex exec --sandbox read-only --skip-git-repo-check --output-schema <schema file> -` after confirming it with `codex exec --help` and recording the help excerpt in the signal doc (reason: the spec leaves the invocation to the builder; the sandbox flag is what makes it read-only).
- [ ] **Step 5:** Run the same command. Expected: PASS.
- [ ] **Step 6:** Commit `feat: Codex fallback only on a measured usage limit`.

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

## Part 4: Remove `herdr_engineering/review_gate/` (own PR)

This is not a package delete (see "Design facts that did not hold"). It is four tasks in one PR; Task 12 needs the owner and stops the part until answered.

### Task 12: Reference inventory and host check (owner-gated, no code)

**Files:**
- Create: `docs/superpowers/plans/2026-11-21-review-gate-removal-inventory.md` (the list, with the owner's decisions)

- [ ] **Step 1:** Regenerate the reference list: `git grep -n -i "review_gate\|review-gate\|herdr/review-gate\|ReviewGate" -- . ':!docs/superpowers' ':!uv.lock'` and sort by path into: delete outright, extract first, edit, historical (leave). Start from the paths in "Reference paths" at the end of this plan.
- [ ] **Step 2:** Confirm no host runs the service. For each host in the fleet config, run `systemctl --user list-units --all | grep -i review-gate`, `ps aux | grep -i "review-gate\|review_gate"` and `herdr-eng fleet status` (or the equivalent in `deploy/control-plane/README.md:530-549`); record host, command and output. Check `fleet-config.example.yaml:280` keys in the real fleet config of every host.
- [ ] **Step 3:** Ask the owner (through the coordinator): do the gate-only features go with the package? These are `graph_merge_gate`, `graph_evidence_writer`, `repair_gate`, `intel_*` gate callers, the dashboard Review Gate page and API routes, and the `review_gate_v1` capability. Record the answer in the inventory. Do not start Task 13 before it.
- [ ] **Step 4:** Commit the inventory `docs: review gate removal inventory`.

### Task 13: Extract the shared GitHub client

**Files:**
- Create: `herdr_engineering/github_app_client.py` (moved from `review_gate/github_app.py`: `GitHubAppClient`, `commit_status`, `check_runs`, open-PR listing; not `merge_pr_sha`)
- Modify: `herdr_engineering/control_plane/assistant_hub/preconditions.py:271`, `herdr_engineering/control_plane/project_intelligence_api.py` (`github_app_fn`, `open_prs`), `herdr_engineering/control_plane/api.py` (imports), and every other importer found in Task 12
- Test: the existing tests of those modules, unchanged except imports

**Interfaces:**
- Produces: `herdr_engineering.github_app_client.GitHubAppClient` with the same public methods and signatures as today (read them in `review_gate/github_app.py` first and copy them exactly).

- [ ] **Step 1:** Run the existing tests of the importers: `python -m pytest tests/control_plane/test_assistant_hub_preconditions.py tests/control_plane/test_assistant_hub_*.py tests/test_github_auth.py -q`. Expected: PASS; this is the baseline.
- [ ] **Step 2:** Move the client; leave `review_gate/github_app.py` importing from the new module so nothing breaks mid-PR.
- [ ] **Step 3:** Repoint every importer outside `review_gate/` to the new module.
- [ ] **Step 4:** Rerun step 1's command plus `python -m pytest tests/control_plane -q -x`. Expected: PASS.
- [ ] **Step 5:** Commit `refactor: GitHub App client leaves the review gate package`.

### Task 14: Remove the gate-only dependents (as the owner decided in Task 12)

**Files:**
- Modify or delete, per the inventory: `control_plane/graph_merge_gate.py`, `graph_evidence_writer.py`, `repair_gate.py`, `repair_policy.py`, `ingest.py:19,349` (`RESERVED_ENTITY_PREFIXES`), `control_plane/api.py` (`_start_review_gate` 1424-1500, builders 1485-1579, capability `review_gate_v1` 1738, routes), `fleet_config.py:146-150`, `fleet_config_cli.py:1515`, `settings_catalog.py:37`, `github_auth.py` (capability `review_gate` at 92 and 295), `packages/app.js`, `packages/review-gate-view.js`, `packages/service-catalog.js:13`, `packages/service-catalog.test.js:17`, `tests/playwright/*review-gate*`
- Keep the `review-gate` extra in `pyproject.toml:15` until Task 15 (it supplies PyJWT/cryptography, which `github_auth` and federation signing need: rename it to `jwt` in Task 15, do not delete).

- [ ] **Step 1: Write the failing tests:** `test_catalog_matches_js` (`tests/test_settings_cli.py`) is the existing parity test and must stay green after removing the service from both `settings_catalog.py` and `service-catalog.js`; add `test_fleet_config_rejects_review_gate_key_with_message` (a removed key in YAML fails with one line, as in Task 10 reason).
- [ ] **Step 2:** Run `python -m pytest tests/test_settings_cli.py tests/test_central_config_servers.py tests/control_plane/test_service_capabilities.py -q`. Expected: baseline PASS; after step 1's new test, FAIL.
- [ ] **Step 3:** Remove in the order: UI and Playwright, API routes and capability, dependents, config keys. Run the matching tests after each group. Anything the owner said to keep stays and keeps its import from `github_app_client`.
- [ ] **Step 4:** Run `python -m pytest tests -q -x --deselect tests/review_gate` and `npm test` (the JS tests in `packages/`) if present. Expected: PASS.
- [ ] **Step 5:** Commit `refactor: remove gate-only control-plane features`.

### Task 15: Delete the package, its command, tests and documents

**Files:**
- Delete: `herdr_engineering/review_gate/` (18 files), `tests/review_gate/` (21 files), `docs/review-gate.md`, `deploy/fabric-stack/Dockerfile:34` line, `docs/design/dashboard-refresh` review-gate images if unreferenced
- Modify: `herdr_engineering/cli.py` (remove `worker`, `pool`, `check-skips` at 999-1012 and handlers 4075-4150, `_require_durable_review_gate` 4929-4942 and its call 5150; keep `request`, `prompt`), `pyproject.toml:15` (rename the extra `review-gate` to `jwt`), `.github/workflows/agent-communications.yml`, `build-metrics.yml`, `cargo-host.yml`, `scripts/ci/unit-gates.sh:55` (extra name), `uv.lock` (regenerate with `uv lock`), `deploy/control-plane/README.md`, `deploy/control-plane/fleet-config.example.yaml:280`, `README.md:677`, `docs/operations/*` and `docs/contracts/*` mentions found in Task 12, `CHANGELOG.md`
- Leave untouched: historical `docs/specs/**` and `docs/superpowers/plans/2026-1*/*review-gate*` files (listed in the inventory; flagged, Open point 5)

**Interfaces:**
- Produces: `git grep -n "herdr/review-gate\|herdr_engineering.review_gate\|review_gate_v1"` returns only the historical files and the CHANGELOG entry.

- [ ] **Step 1: Write the failing test** `test_no_review_gate_package_references` in `tests/test_review_gate_removed.py`: runs `git grep -l` for `herdr_engineering.review_gate` and `herdr/review-gate` over tracked files minus an explicit allowlist (historical docs, the CHANGELOG, this test) and asserts the result is empty; plus `test_removed_subcommands_are_gone` (`herdr-eng review-gate worker` exits 2 with argparse's invalid choice; `request` still parses).
- [ ] **Step 2:** Run `python -m pytest tests/test_review_gate_removed.py -q`. Expected: FAIL.
- [ ] **Step 3:** Delete and edit as listed. Remove `merge_pr_sha` with the package (read-in-code: only `review_gate/service.py:513` and the tests call it). Add the CHANGELOG entry under `## [Unreleased]` in the file's own style (`### Refactor: removed the gateway review service`, bullets: what went, that `Opus agent review` is the one gate, link to the spec).
- [ ] **Step 4:** Run `python -m pytest tests -q -x`, `ruff check herdr_engineering tests`, `uv lock --check`, and the Playwright suite the repo runs for UI changes (`npx playwright test tests/playwright`). Expected: all PASS.
- [ ] **Step 5:** Commit `refactor: remove herdr_engineering/review_gate`.

## Part 5: Documents, reminder, changelog

### Task 16: Bring the descriptions in line

**Files:**
- Modify: `herdr_engineering/workflow_hooks.py:37` (REMINDER), `tests/test_workflow_hooks.py:101` (and the 15-line test at `test_session_start_reminder_is_short_and_covers_defaults`), `docs/operations/workflow-hooks.md` (row 13; the statements "never uses the network", "fails open", "never returns `ask`" now need the merge exception), `docs/operations/independent-ai-review.md` (line 16), `docs/ci-and-reviews.md` (line 30 and the "Merges are made with `gh pr merge --auto --squash`" paragraph), `docs/operations/per-pr-opus-review.md`, `deploy/ci-review/README.md`, `CHANGELOG.md` (line 329 entry and a new `### Feat:` entry for the gate)

**Interfaces:**
- Consumes: the final command names from Task 6.

- [ ] **Step 1: Write the failing tests:** in `tests/test_workflow_hooks.py` change the sonnet assertion to a new one: `test_reminder_says_pre_merge_review_is_opus` (context contains `Opus` and `review-gate request`; still `len(splitlines()) <= 15`, and the other needles `verify`, `never push herdr-engineering`, `/tmp`, `woodpecker`, `/handoff` remain). Implementation subagents stay on Sonnet, so reword the bullet at line 37 to: delegate work to sonnet subagents, but the review before every merge is Opus via `herdr-eng review-gate request` (reason: the reminder is already at the 15-line cap, so the text replaces the bullet, it does not add one).
- [ ] **Step 2:** Run `python -m pytest tests/test_workflow_hooks.py -q`. Expected: FAIL.
- [ ] **Step 3:** Edit the reminder and docs. `independent-ai-review.md:16` becomes: the status is posted only by `herdr-eng review-gate request` or the server script, never by a bare `gh api` call. `docs/ci-and-reviews.md`: add the loop, the round limit 5, the Codex fallback and "local only" repositories, and note that `--auto` merges rely on the required status at GitHub (this repo does) and are otherwise checked by the guard.
- [ ] **Step 4:** Run `python -m pytest tests/test_workflow_hooks.py tests/test_workflow_guard.py -q` and `grep -rn "sonnet subagents" herdr_engineering docs/operations`. Expected: PASS; no stale review wording.
- [ ] **Step 5:** Commit `docs: one description of the pre-merge Opus review`.

## Part 6: `review-gate enroll`

### Task 17: Show and add the ruleset requirement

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

## Part 7: Separate repositories

### Task 18: Agent rules (`berlinguyinca/agent-rules`, own PR there)

**Files:**
- Modify in the agent-rules checkout (`~/.agent-rules`, remote `git@github.com:berlinguyinca/agent-rules.git`): `AGENTS.md` lines 8 and 15 ("Ship via branch, PR, review, fix, merge." and "Review risky changes ... before merge."), `CLAUDE.md` Delegation lines (6 and 8: "Review risky changes with `/code-review`")
- Check: `~/.claude/CLAUDE.md` holds the "Ask before using Opus or Fable subagents" line and the "Review risky changes" line; it is not in the agent-rules repo (read-in-code), see Open point 4.

- [ ] **Step 1:** Create a worktree of agent-rules under `~/.local/share/worktrees/` and a branch `docs/opus-review-gate`.
- [ ] **Step 2:** Write the replacement text as a test first: if the repo has a lint or install test (read its `install.sh` and any `tests/`), add the check that `AGENTS.md` contains `review-gate request` and not `Review risky changes`; if it has none, say so in the PR and skip.
- [ ] **Step 3:** Edit: before every merge, run `herdr-eng review-gate request`, fix every finding, ask again with a fresh review, after 5 rounds stop and report; the pre-merge Opus reviewer needs no asking, other Opus use still does; Codex reviews only when Opus is out of usage and the final message must say so.
- [ ] **Step 4:** Run the repo's own checks (install in a scratch `HOME` under the worktree: `HOME=<worktree>/home bash install.sh`).
- [ ] **Step 5:** Commit `docs: Opus review before every merge`. Do not push; the owner asks for the PR.

### Task 19: Ship skills

**Files:**
- Modify: `~/.claude/commands/gw/merge-it.md` (Step 4 "Review the PR" at line 140, flag `--skip-review` at lines 4, 24, 44-46; and Steps 5-7a that act on the review), `~/.claude/commands/gw/_shared/auto-pr.md`, `~/.claude/commands/gw/_shared/review-recommendations.md`, and the `gh pr merge` callers in `~/.claude/skills/autospec-run/SKILL.md`, `autospec-split`, `autospec-explore`, `autospec-compose-normalize`, plus their copies under `~/.agents/skills/`
- Inventory first: `grep -rln "gh pr merge\|merge-it" ~/.claude/commands ~/.claude/skills ~/.agents/skills ~/.codex ~/.config/opencode 2>/dev/null`, one line per file with the review step it carries

- [ ] **Step 1:** Run the inventory command and record the list in the PR description; decide per file: replace the review step by `herdr-eng review-gate request`, or leave it (pure merge call that runs after a gate).
- [ ] **Step 2:** For `merge-it.md`, replace Step 4's in-session review with: push, run `herdr-eng review-gate request` (Claude session: start an Opus subagent with the output of `herdr-eng review-gate prompt`, no edit tools, hand its verdict to `request --verdict-file`), fix all findings, repeat; stop at 5 rounds. `--skip-review` stays an explicit owner flag and the merge step still runs `gh pr merge --match-head-commit <sha>`, which the guard (Task 8) blocks without an approval, so the flag cannot bypass the gate in Claude sessions (reason: Open point 6).
- [ ] **Step 3:** Apply the decisions to the other files with the same text; where a skill is synced from a repo (`sync` skill / `ai-sync`), edit the source repo, not the installed copy.
- [ ] **Step 4:** Check: run `grep -rn "Review risky\|review-gate request" <each file>`; each edited file names the command, none still says review only for risky changes.
- [ ] **Step 5:** Commit in each source repo. Do not push; the owner asks.

---

## Spec trace

Every tagged line maps to a task. `(owner)`: standard, one mechanism, remove the old pieces -> 15, 16, 18, 19; session starts review (Claude: Opus subagent via `prompt` + `--verdict-file`; other tools: `claude -p`) -> 3, 6; Codex only when out of usage -> 4, 11; fix every finding, no stopping -> 18 (rule text) and the 5-round stop in 6; GitHub refuses unapproved merge, per repo -> 17; local block in Claude sessions -> 7, 8; no plan bought, local only, `enroll` changes nothing there -> 8, 17; Codex approval marked -> 2, 4, 6, 11; risky-path second review dropped -> 10; `review_gate` removed in its own PR -> 12-15; severity information only, any finding blocks -> 2, 9. `(call)`: single command -> 6; two-poster rules -> 5, 6; no PR or non-GitHub stop -> 5, 6; logic moves into the package, shared with the script -> 2, 9; round limit 5 and comment counting -> 5, 6; one answer to a wrong finding, reviewer told comments are claims -> 2 (`instructions`) and 18; evidence rule kept as instruction, no downgrade -> 2, 9; Codex marking wording -> 2; `enroll` last, refuses without `request`, no bypass -> 17; enrolment order -> Open point 3; `--auto` rule -> 8; guard fails closed for merge only -> 8; docs and reminder -> 16; ship skills -> 19; builder-left items: command names (decided: `review-gate request|prompt|enroll`), report storage (decided in 6), usage signal (4), clean copy (3), ruleset availability (17), order of delivery (the parts above).

## Design facts that did not hold

Each is marked R (read in the code) or I (inferred).

1. R: `workflow_guard.py` `_parse_push` is defined at line 171; line 305 is only its call site inside `_guard_argvs`. The merge check goes at the call site; the parser goes beside line 171.
2. R: `merge_pr_sha` (`review_gate/github_app.py:503`) is not shared; only `review_gate/service.py:513` and tests call it. It is removed with the package.
3. R: the package is shared far more than the spec says. `GitHubAppClient` is used live by `control_plane/assistant_hub/preconditions.py:271` and project intelligence (`github_app_fn`, `open_prs`); `graph_merge_gate.py:23-24`, `graph_evidence_writer.py:35`, `repair_gate.py`, `ingest.py:19,349`, `fleet_config.py:146-150`, `settings_catalog.py:37`, `github_auth.py` (capability `review_gate`) and the dashboard page depend on it. Removal needs the extraction in Task 13 and an owner decision in Task 12.
4. R: the `review-gate` extra in `pyproject.toml:15` supplies PyJWT and cryptography that `github_auth` and federation signing need; it is renamed, not deleted.
5. R: the server script imports nothing from the package, so "the logic moves into the package" needs a path-relative load (Task 9), and the new shared module must be stdlib-only.
6. R: the script's verdict is richer than the spec's: categories, `how_it_fails`, `checked_items`, `tier1_checks`, and severities `blocking`/`note`. Tier 1 feeds `tier1_checks` into tier 2 and keeps the old format.
7. R: the guard docstring and `docs/operations/workflow-hooks.md` say "no network, fails open, never returns `ask`"; the merge check contradicts all three (Task 8, 16).
8. R: a `review-gate` subcommand family already exists (`worker`, `pool`, `check-skips`, `cli.py:999-1012`), and `herdr-eng review` is Plannotator. The new commands live under `review-gate`; the old three go in Task 15.
9. R: the design's removal list omits `docs/review-gate.md` (28 mentions of the gate), the dashboard Review Gate page, and 21 test files in `tests/review_gate/` plus about 16 more tests elsewhere.
10. R: `review_prompt.py:225-242` has the "PASS requires an empty findings list" semantics but its vocabulary is `PASS`/`FAIL`, not `approve`/`block`; the semantics hold, the words do not.
11. R: the "not enabled anywhere" support cited as `docs/specs/.../traceability.md:10` says "the section is not enabled anywhere" about a different section (the evidence writer); it does not clearly say the gateway service is off. Task 12 checks hosts.
12. R: `~/.agent-rules/AGENTS.md:8,15` hold, but `CLAUDE.md` lines are 6 and 8, not 7, 8, 13, and the "ask before using Opus or Fable subagents" line is in `~/.claude/CLAUDE.md`, not in agent-rules.
13. R: `docs/ci-and-reviews.md:30` says merges are made with `gh pr merge --auto --squash`; under the spec's `--auto` rule this is allowed in this repository only because the ruleset requires the status.
14. R: `gw:merge-it` is a command file, `~/.claude/commands/gw/merge-it.md` (not a skill directory), with a `--skip-review` flag the spec does not mention (Task 19).
15. R, held: `claude_argv` 862-873, `post_status` 737-749, `SEVERITIES` line 67, `needs_review` 1823, `service.py:114`, `queue.py:198`, `CHANGELOG.md:329`, `independent-ai-review.md:5,16`. The evidence downgrade is at about 620-623 inside `apply_evidence` (starts about 605); the risky-path Codex call is at 2224-2236.

## Open points for the coordinator

1. Stand-in `claude` and `codex` executables conflict with "no fakes". R: this is how every test in `tests/ci_review/` works today (`Env`, `FAKE_REVIEWER`), and there is no offline real form. `gh` and git are real. Needs the owner's yes, or an `integration`-marked test with the real CLIs (pyproject deselects those by default).
2. The "Opus out of usage" signal can only be measured if a real limit hit can be found or caused (Task 4, step 1). If none exists, the fallback ships off and the owner decides how to provoke one. I.
3. Enrolment order beyond `berlinguyinca/herdr-engineering` is unnamed by the owner; each needs an explicit go (Task 17 adds no automatic enrolment).
4. `~/.claude/CLAUDE.md` is outside the repos the spec lists; it carries "ask before Opus" and "review risky changes". Who edits it, and in which repo does it live?
5. Historical `docs/specs/**` and old plans mention the gate (about 17 files). The plan leaves them untouched.
6. `--skip-review` in `gw:merge-it`: keep as an owner-only flag. Under Task 8 the guard still blocks the merge in Claude sessions without an approval, so the flag skips the loop, not the gate. Owner to confirm. I.
7. Task 14 depends on the owner's answer whether the graph merge gate, repair gate, evidence writer and dashboard page go with the package.
8. The installed `herdr-eng` is a released copy: Parts 1-2 reach sessions only after a release and reinstall, and `enroll` (Task 17) refuses before that.

## Reference paths (`review_gate`, read-in-code via `git grep`, `docs/superpowers` excluded)

Package: `herdr_engineering/review_gate/` (`__init__`, `config`, `coordinator`, `decision`, `entities`, `fingerprint`, `github_app`, `main_verify`, `models`, `notifier`, `pool`, `queue`, `registry`, `review_prompt`, `service`, `skips`, `store`, `trigger`, `worker`). Source importers: `cli.py`, `control_plane/api.py`, `assistant_hub/preconditions.py`, `dashboard_proxy.py`, `federation_sign.py`, `graph_evidence_writer.py`, `graph_merge_gate.py`, `ingest.py`, `intel_assistant.py`, `intel_bridge.py`, `intel_incidents.py`, `intel_webhook.py`, `project_intelligence_api.py`, `repair_gate.py`, `repair_policy.py`, `request_metrics.py`, `fleet_config.py`, `fleet_config_cli.py`, `github_auth.py`, `settings_catalog.py`. Build and CI: `pyproject.toml`, `uv.lock`, `scripts/ci/unit-gates.sh`, `.github/workflows/{agent-communications,build-metrics,cargo-host}.yml`, `deploy/fabric-stack/Dockerfile`, `deploy/control-plane/{README.md,fleet-config.example.yaml}`. Frontend: `packages/{app.js,review-gate-view.js,service-catalog.js,service-catalog.test.js}`, `packages/herdr-web-components/review-gate.test.js`, `tests/playwright/{fabric-routes,motion-hosts,nav-availability,nav-groups,review-gate-page,settings}`. Tests: `tests/review_gate/*` (21), `tests/control_plane/{test_review_gate_api,test_review_gate_reviewer_api,test_ci_repair_rereview_gate,test_repair_gate,test_graph_merge_gate,test_graph_evidence_writer,test_graph_evidence_liveness,test_assistant_hub_preconditions,test_ci_pr_merged,test_ingest,test_intel_incidents,test_repair_policy,test_api,test_service_capabilities,test_t16_herdr_gaps,test_t16_security}.py`, `tests/architecture/test_overlays.py`, `tests/{test_central_config_servers,test_github_auth,test_settings_cli}.py`. Docs: `CHANGELOG.md`, `README.md:677`, `docs/review-gate.md`, `docs/adr/ADR-0008-independent-server-federation.md`, `docs/contracts/{federation-export,lineage-events}.md`, `docs/design/dashboard-refresh/{index,proposal}.html` and two jpgs, `docs/operations/{collaboration-network,lineage-continuity-runbook,lineage-release-checklist}.md`. Historical, left alone: `docs/specs/**` files (about 17) and `docs/superpowers/plans/*review-gate*`.
