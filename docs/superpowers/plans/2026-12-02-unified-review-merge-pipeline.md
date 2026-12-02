# Unified Review and Merge Pipeline Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every pull request in `berlinguyinca/herdr-engineering` is reviewed by Opus on the developer's machine through one command, `herdr-eng ship`, and CI merges it on its own (with its own Opus review only for risky changes).

**Architecture:** A new package `herdr_engineering/ship/` holds the local side: pipeline config, reviewer invocation, approval record, GitHub posting, the `ship` command and the pre-push hook. The server script `deploy/ci-review/always-on-review.py` loads the stdlib-only parts of that package by file path (it imports nothing from the package today), so `ship` and CI share one reviewer invocation, one verdict schema and one local-result format. A per-repository `.herdr/pipeline.yaml` (read from the base branch by CI) holds `mode` (`off`/`shadow`/`on`), the risky list and trusted logins; the server script becomes the sole poster of `Opus agent review` and the only merger.

**Tech Stack:** Python 3.12, pytest (real git repos, real subprocesses), ruff (line length 100), PyYAML (already used by the script), `gh` CLI, Woodpecker CI, Claude Code CLI (`claude -p`), Bash for the hook.

**Spec:** `docs/superpowers/specs/2026-11-21-unified-review-merge-pipeline-design.md` (owner-approved 2026-12-02). Old design `docs/superpowers/specs/2026-11-21-opus-review-gate-design.md` holds where the new one is silent. The old plan `docs/superpowers/plans/2026-11-21-opus-review-gate.md` is superseded and untouched; some of its ideas are reused and marked.

Marks: **(call)** = my choice, not in the design. **(owner)** = the design's owner decision, copied.

## Global Constraints

- Python 3.12 package, pytest, ruff; real git repositories and real subprocesses in tests, no mocks (repository and owner rules). Boundary exception: see "Open questions for the owner", question 1; nothing is faked until the owner answers.
- Worktree under `~/.local/share/worktrees/`, never commit to main, nothing under `/tmp`. Tests use pytest `tmp_path`.
- Status names, verbatim: `Opus agent review` (required status, ruleset 25691548 on herdr-engineering) and `Opus local review`.
- Reviewer, verbatim: `claude -p --model opus` with read-only tools; the invocation is `claude_argv` in `deploy/ci-review/always-on-review.py` (lines 862-873): `--tools Read,Grep,Glob`, `--permission-mode dontAsk`, `--setting-sources ""`, `--no-session-persistence`, JSON schema output. It is the reviewer in every harness, Claude Code included (owner, 2026-12-02).
- Any finding blocks (owner, old design). An approval counts only for its exact head commit.
- Round limit: 5 local rounds on one branch without a clean review, count kept in the local approval store keyed by branch, reset on a clean approval and when the branch is deleted or recreated, not on a force-push.
- Codex fallback only when `claude` reports a usage limit; wording `Codex fallback: Opus out of usage`; reviewer value `codex-fallback`. The second Codex review on risky paths is removed.
- Push by SHA: `git push origin <sha>:refs/heads/<branch>`; after amend or rebase `--force-with-lease=<branch>:<last sha it pushed>`.
- Merge: `gh pr merge --squash --delete-branch --match-head-commit <head>`, never a draft pull request, no GitHub auto-merge, no `--admin`.
- Pipeline file `.herdr/pipeline.yaml`: `mode` is `off` | `shadow` | `on`; holds the risky list and trusted logins. Default risky list = `deploy/**`, `**/migrations/**`, `**/*.sql`, `**/*security*/**`, `**/*auth*`, `**/*auth*/**`, `**/secrets*`, plus `herdr_engineering/review_gate/**`. Matched on the diff between the head and its merge base, old and new names of a rename.
- Approval record: `.git/herdr-review/<sha>.json` (commit SHA, verdict, reviewer, round, report path), never committed.
- `ship` refuses on the default branch, with uncommitted changes, or with no GitHub remote. `ship --wip` pushes without review, opens nothing, posts nothing.
- Nothing is switched on in any repository other than herdr-engineering. CI does not require a local result before `ship` is released and installed on the hosts (`off` -> `shadow` -> `on`).
- Never edit `~/.claude/CLAUDE.md`, `~/.agent-rules/CLAUDE.md`, `~/.agent-rules/AGENTS.md`, `~/.claude/commands/gw/merge-it.md` in this plan: the tasks only produce diffs for the owner.
- Commits end with `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`; no push and no pull request from any task unless the owner asks in that message.

## Review Focus

Most likely first; each is pinned by a named test in the owning task.

1. The pull request edits `.herdr/pipeline.yaml` itself (mode `off`, empty risky list, own login as trusted): CI must read the file from the base branch, never the head (Task 8, `test_pipeline_file_is_read_from_base_not_head`).
2. A forged, stale or wrong-author local result (comment text without the machine block, block for another SHA, posted by an untrusted login, `block` verdict): never counts, status is not `success` (Task 9, `test_untrusted_stale_and_forged_local_results_never_count`).
3. CI looks at a head before `ship` has posted the local result: no sticky terminal status, the next trigger or sweep picks it up without waiting out the 120-minute pending claim (Task 9, `test_missing_local_result_is_recomputed_on_next_pass`).
4. A commit made after the review (or the head moving before the merge): the remote only ever receives the approved SHA, and the merge is refused when the head moved (Task 7, `test_later_commit_does_not_ride_along`; Task 11, `test_merge_refused_when_head_moved`).
5. The reviewer fails for a reason other than a usage limit (timeout, garbage output, crash): no Codex run, no approval record, no push (Task 3, `test_non_limit_failure_never_falls_back`).

---

## File structure

- `herdr_engineering/ship/__init__.py`: empty.
- `herdr_engineering/ship/pipeline_config.py`: `.herdr/pipeline.yaml` model, default risky list, glob matcher. Stdlib + yaml.
- `herdr_engineering/ship/reviewer.py`: verdict schema, `claude_argv`, usage-limit detection. Stdlib only (loaded by path from the script).
- `herdr_engineering/ship/local_result.py`: machine-readable local-result block, format and parse. Stdlib only.
- `herdr_engineering/ship/approval.py`: approval record and round counter.
- `herdr_engineering/ship/review.py`: clean copy, reviewer run, Codex fallback, `review_commit`.
- `herdr_engineering/ship/github.py`: `GhClient` over the `gh` CLI.
- `herdr_engineering/ship/command.py`: `run_ship`, the orchestration; `herdr_engineering/ship/hook.py`: pre-push hook script text and installer.
- Modify `herdr_engineering/cli.py` (new `ship` subcommand beside `workflow`, around line 738, handler near `_cmd_workflow` at line 1942), `deploy/ci-review/always-on-review.py`, `.woodpecker/`, `herdr_engineering/workflow_hooks.py`, `herdr_engineering/workflow_guard.py`, `AGENTS.md`, `herdr_engineering/session_summary.py` (skill install).
- Tests in `tests/ship/` (new), plus existing `tests/ci_review/test_always_on_review.py`, `tests/test_workflow_hooks.py`, `tests/test_workflow_guard.py`. Style as in `tests/test_workflow_guard.py`: module `git(cwd, *args)` helper, `make_repo`, `subprocess.run([sys.executable, "-m", "herdr_engineering.cli", ...])` for CLI tests.

## Group A: `ship` with local review and approval record

### Task 0: Blocking prerequisite, the host token can merge (owner-gated, no code)

The design makes this the first task and says stop if it fails (settled point 2).

**Files:** Create `docs/operations/unified-pipeline.md` (the section "Merge token check" only; later tasks append).

**Interfaces:** Produces: a recorded yes/no that the token file `~/.config/herdr-engineering/opus-review.token` may run `gh pr merge --squash --match-head-commit` and read the ruleset's required checks.

- [ ] **Step 1: Ask the owner for a throwaway repository and a yes** (open question 4). Do not use herdr-engineering.
- [ ] **Step 2:** On the review host, with that token only (`GH_TOKEN` from the file, never printed), open a throwaway PR, then run `gh api repos/<o>/<r>/rulesets` (read) and `gh pr merge <n> --squash --delete-branch --match-head-commit <sha>`.
- [ ] **Step 3:** Record the exact scopes needed and the result in `docs/operations/unified-pipeline.md`. Expected: merge succeeds. If it fails, stop the whole plan and report; Tasks 1-7 may still proceed (they do not depend on it), Tasks 8-12 may not.
- [ ] **Step 4: Commit** `docs: record merge-token check for the unified pipeline`.

### Task 1: Pipeline config and the risky matcher

**Files:**
- Create: `herdr_engineering/ship/__init__.py`, `herdr_engineering/ship/pipeline_config.py`
- Test: `tests/ship/test_pipeline_config.py`

**Interfaces:**
- Produces:
  - `PIPELINE_FILE = ".herdr/pipeline.yaml"`
  - `class Mode(StrEnum): OFF = "off"; SHADOW = "shadow"; ON = "on"`
  - `@dataclass(frozen=True) class PipelineConfig: mode: Mode; risky_globs: tuple[str, ...]; trusted_logins: tuple[str, ...]`
  - `DEFAULT_RISKY_GLOBS: tuple[str, ...]` (the Global Constraints list), `DEFAULT_TRUSTED_LOGINS = ("berlinguyinca",)` (call: the owner's login from git config; settled point 1 says "the owner's account")
  - `class PipelineConfigError(ValueError)`
  - `def parse_pipeline_config(text: str) -> PipelineConfig`
  - `def read_pipeline_config(repo: Path, ref: str) -> PipelineConfig | None` (None = file absent at `ref` = not enrolled; invalid file raises)
  - `def risky_paths(globs: Sequence[str], paths: Iterable[str]) -> list[str]`

- [ ] **Step 1: Write the failing tests**

```python
def test_defaults_when_only_mode_is_given():
    c = parse_pipeline_config("mode: shadow\n")
    assert c.mode is Mode.SHADOW and c.risky_globs == DEFAULT_RISKY_GLOBS
    assert "herdr_engineering/review_gate/**" in c.risky_globs

def test_unknown_mode_and_bad_globs_are_refused():
    for bad in ("mode: maybe\n", "mode: on\nrisky_globs: ['/etc/**']\n", "mode: on\nrisky_globs: ['../x']\n", ""):
        with pytest.raises(PipelineConfigError): parse_pipeline_config(bad)

def test_risky_matching_is_case_insensitive_and_counts_both_rename_names():
    assert risky_paths(DEFAULT_RISKY_GLOBS, ["Deploy/a.yml", "src/AUTH_x.py", "README.md"]) == ["Deploy/a.yml", "src/AUTH_x.py"]
    assert risky_paths(DEFAULT_RISKY_GLOBS, ["docs/x.md", "deploy/old.yml"]) == ["deploy/old.yml"]  # caller passes old and new names

def test_read_at_ref_distinguishes_absent_from_present(tmp_path):  # real git repo, two commits
    ...  # assert read_pipeline_config(repo, "main") is None before the file is committed, a config after
```

- [ ] **Step 2: Run** `python -m pytest tests/ship/test_pipeline_config.py -q`. Expected: FAIL (module not found).
- [ ] **Step 3: Implement** the signatures above in `pipeline_config.py`. The glob semantics are exactly those of `glob_regex`/`risky_paths` at `deploy/ci-review/always-on-review.py:1478-1506` (`**/` any directories or none, `**` anything, `*` not `/`, `?` one non-`/`, case-insensitive, fullmatch); copy the translation (the script delegates to this module in Task 8). `read_pipeline_config` uses `git show <ref>:.herdr/pipeline.yaml`. Glob validation as `_check_risky` (line 364): repo-relative, no leading `/`, no `..`.
- [ ] **Step 4: Run** the same command. Expected: PASS. Also `ruff check herdr_engineering/ship tests/ship`.
- [ ] **Step 5: Commit** `feat: pipeline config and risky-path matcher`.

### Task 2: One reviewer invocation, shared with the server script

**Files:**
- Create: `herdr_engineering/ship/reviewer.py`
- Modify: `deploy/ci-review/always-on-review.py` (`claude_argv` at 862, `VERDICT_SCHEMA` at 428 and the schema pieces above it, 41-47 area: add a path-relative loader beside `_load_ai` at line 55)
- Test: `tests/ship/test_reviewer_argv.py`; regression `tests/ci_review/test_always_on_review.py -k show_command`

**Interfaces:**
- Produces in `reviewer.py` (stdlib only):
  - `VERDICT_SCHEMA: dict` (moved verbatim, with `FINDING_SCHEMA`, `SEVERITIES`, `CATEGORIES`; the script re-exports the same names)
  - `def claude_argv(command: str, wrapper: Sequence[str], model: str, system: str, max_turns: int) -> list[str]`
  - `def is_usage_limit(returncode: int, stdout: str, stderr: str) -> bool` (signal fixed in Task 3)
- Changes: the script's `claude_argv(bcfg, model, system)` keeps its signature and calls the shared one with `bcfg["wrapper"], bcfg["command"], model, system, bcfg["max_turns"]`.

- [ ] **Step 1: Write the failing test.** `test_ship_and_server_build_the_same_argv`: load the script by path (as `tests/ci_review/test_always_on_review.py:load()` does); for a `bcfg` with a wrapper and `max_turns: 7`, assert `script.claude_argv(bcfg, "opus", "SYS") == reviewer.claude_argv(bcfg["command"], bcfg["wrapper"], "opus", "SYS", 7)`. `test_argv_is_read_only`: argv contains `--tools`, `Read,Grep,Glob`, `--permission-mode`, `dontAsk`, `--setting-sources`, `""`; contains none of `Bash`, `Edit` outside the `--disallowedTools` list.
- [ ] **Step 2: Run** `python -m pytest tests/ship/test_reviewer_argv.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Move the argv body from `deploy/ci-review/always-on-review.py:862-873` and the schema constants into `reviewer.py`; in the script add `_load_ship(name)` (importlib `spec_from_file_location` on `HERE.parent.parent / "herdr_engineering/ship/<name>.py"`, registered in `sys.modules` under a private name) and use it. Do not `import herdr_engineering`: the package `__init__` is not stdlib-light (call; fact "script imports nothing from the package").
- [ ] **Step 4: Run** the new test and `python -m pytest tests/ci_review/test_always_on_review.py -q -k "show_command or argv"`. Expected: PASS, no existing test changed.
- [ ] **Step 5: Commit** `refactor: reviewer invocation lives in herdr_engineering/ship/reviewer.py`.

Note (contradiction with the design, see "Where the code contradicts the design"): the schema moved here is the script's (`blocking`/`note`, `file`, `line`, `category`, `why`, `evidence`), not the design's `blocker`/`major`/`minor`/`place`/`reason`. (call) One schema for ship and CI, because CI already parses it; "any finding blocks" is applied in Tasks 6 and 9 regardless of severity. Owner to confirm (question 2).

### Task 3: Clean copy, reviewer run, usage-limit fallback

**Files:**
- Create: `herdr_engineering/ship/review.py`
- Test: `tests/ship/test_review.py`; `tests/ship/test_real_claude.py` (marker `integration`)

**Interfaces:**
- Consumes: `reviewer.claude_argv`, `reviewer.VERDICT_SCHEMA`, `reviewer.is_usage_limit`.
- Produces:
  - `class ReviewerFailed(Exception)`; `class ReviewerUsageLimit(ReviewerFailed)`
  - `@dataclass(frozen=True) class ReviewOutcome: verdict: Literal["approve", "block"]; head_sha: str; findings: tuple[dict, ...]; checked: tuple[str, ...]; reviewer: Literal["opus", "codex-fallback"]`
  - `def clean_copy(repo: Path, sha: str) -> ContextManager[Path]` (a detached `git worktree` under `<git-common-dir>/herdr-review/work/<sha>`, removed on exit even after an error)
  - `def review_commit(repo: Path, sha: str, base: str, *, claude: Sequence[str] = ("claude",), codex: Sequence[str] | None = ("codex",), time_cap_s: float = 1800) -> ReviewOutcome`
  - Injection: `claude` and `codex` are command prefixes, so tests pass a real script on disk (open question 1). Nothing else is injected.

- [ ] **Step 1: Write the failing tests** (reviewer = script on disk that reads its stdin/argv and prints the JSON a real `claude -p --output-format json` prints; it also writes a log of its cwd and `git rev-parse HEAD` so tests can assert what it saw)
  - `test_review_runs_in_clean_copy_of_the_commit`: dirty working tree plus a later commit; reviewer logs cwd != repo and HEAD == reviewed sha; the copy is gone afterwards.
  - `test_reviewer_command_is_the_shared_argv`: the logged argv equals `reviewer.claude_argv(...)` for the same inputs.
  - `test_findings_of_any_severity_make_it_block`: answer has one `note` finding and verdict `approve`; `review_commit(...).verdict == "block"`.
  - `test_head_sha_mismatch_is_reviewer_failure`: answer for another SHA raises `ReviewerFailed`.
  - `test_usage_limit_falls_back_to_codex_and_marks_it`: Opus script exits with the usage-limit signal; Codex script approves; outcome `reviewer == "codex-fallback"`, Codex script saw a read-only invocation.
  - `test_non_limit_failure_never_falls_back` (Review Focus 5): parametrize timeout (time cap 1 s, sleeping script), garbage stdout, exit 1 with unrelated stderr; each raises `ReviewerFailed`, and the Codex script's log file does not exist.
- [ ] **Step 2: Run** `python -m pytest tests/ship/test_review.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the signatures. Reuse the shape of the script's `run_reviewer` (`always-on-review.py:906`): scrubbed env (keep the `CHILD_ENV_KEYS` list, line 79), own process group killed whole on the time cap, output cap 8,000,000. Algorithm that the signatures do not determine: run Opus; if `is_usage_limit(...)` and `codex` is not None run Codex read-only with the same instructions and schema, else raise; never fall back on any other failure. Prompt text: reuse `instructions()`/`untrusted()` ideas from `always-on-review.py:817-858` (the diff and commit log go in the message, fenced as untrusted); (call) copy the minimum, do not move those two functions.
- [ ] **Step 4: Determine the usage-limit signal** (the design leaves it to the builder): with the owner's yes (question 5) read what `claude -p --output-format json` prints at a real limit, from an existing log or a provoked one; put it in `reviewer.is_usage_limit` and its test. If it cannot be observed, ship `codex=None` as the default and say so in the final report; the fallback stays off.
- [ ] **Step 5: Run** `python -m pytest tests/ship/test_review.py -q` (Expected: PASS) and, once, `python -m pytest tests/ship/test_real_claude.py -m integration -q` on a machine with a login: a real `claude` approves a trivial one-line commit (checks that real output parses).
- [ ] **Step 6: Commit** `feat: local Opus review of a clean copy, Codex only on a usage limit`.

### Task 4: Approval record and round counter

**Files:**
- Create: `herdr_engineering/ship/approval.py`
- Test: `tests/ship/test_approval.py`

**Interfaces:**
- Produces:
  - `MAX_ROUNDS = 5`
  - `@dataclass(frozen=True) class Approval: sha: str; verdict: str; reviewer: str; round: int; report_path: str`
  - `def store_dir(repo: Path) -> Path` (`git rev-parse --git-common-dir`, so worktrees share it)
  - `def write_approval(repo: Path, a: Approval) -> None`; `def read_approval(repo: Path, sha: str) -> Approval | None`
  - `def rounds_used(repo: Path, branch: str) -> int`; `def record_round(repo: Path, branch: str) -> int`; `def reset_rounds(repo: Path, branch: str) -> None`

- [ ] **Step 1: Write the failing tests** (real repo via `make_repo`)
  - `test_approval_roundtrip_and_other_sha_is_absent`.
  - `test_worktrees_share_the_store`: write from the main checkout, read from `git worktree add` copy.
  - `test_rounds_count_and_reset_on_clean_approval`.
  - `test_delete_and_recreate_branch_resets_rounds`; `test_force_push_style_rewrite_does_not_reset`: `commit --amend` on the same branch keeps the count.
- [ ] **Step 2: Run** `python -m pytest tests/ship/test_approval.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Rounds live in `<store>/rounds.json` keyed by branch with the branch's creation entry from `git reflog show --format=%H <branch>` (last line); a different creation entry means recreated and the count resets (call). With no reflog the count only resets on a clean approval. Files written atomically (temp file in the store dir, `os.replace`).
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat: local approval record and round counter`.

### Task 5: Local-result block and GitHub client

**Files:**
- Create: `herdr_engineering/ship/local_result.py` (stdlib only), `herdr_engineering/ship/github.py`
- Test: `tests/ship/test_local_result.py`, `tests/ship/test_github_client.py`

**Interfaces:**
- Produces in `local_result.py`:
  - `LOCAL_CONTEXT = "Opus local review"`
  - `@dataclass(frozen=True) class LocalResult: head_sha: str; verdict: str; reviewer: str; round: int`
  - `def format_block(r: LocalResult) -> str` returns `<!-- herdr-local-review {"head_sha": ..., "reviewer": ..., "round": ..., "verdict": ...} -->` (sorted keys, one line)
  - `def parse_block(comment_body: str) -> LocalResult | None` (None for free text, bad JSON, missing or extra keys, a non-hex40 SHA; text outside the block is ignored)
- Produces in `github.py`:
  - `class GhClient: __init__(self, repo: str, gh: Sequence[str] = ("gh",))` with
    `login(self) -> str`, `post_status(self, sha: str, context: str, state: str, description: str) -> None`, `open_or_update_pr(self, branch: str, base: str, title: str, body: str) -> int`, `post_report_comment(self, pr: int, result: LocalResult, report: str) -> None` (updates its own earlier comment for the same SHA instead of adding one), `statuses(self, sha: str) -> list[dict]` (with `creator.login`), `comments(self, pr: int) -> list[dict]` (with `user.login`)
  - Uses `gh api` calls only, so a developer's existing login is all it needs (settled point 1).

- [ ] **Step 1: Write the failing tests.** `test_block_roundtrip`; `test_parse_ignores_free_text_and_malformed_blocks` (a comment that says "approved for abcd..." without the block, a block with an extra key, a 39-character SHA); `test_a_second_block_in_prose_cannot_override`: only a block at the start of the comment counts (call). Client tests need a GitHub boundary: write them against the injected `gh` command prefix and mark them per question 1; plus `tests/ship/test_real_gh.py` (`integration`) against the owner's throwaway repo, same pattern as `tests/ci_review/test_real_gh.py`.
- [ ] **Step 2: Run** `python -m pytest tests/ship/test_local_result.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** both modules.
- [ ] **Step 4: Run** the same command plus `tests/ship/test_github_client.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: machine-readable local result and gh client`.

### Task 6: `herdr-eng ship`, the review loop (no network)

**Files:**
- Create: `herdr_engineering/ship/command.py`
- Modify: `herdr_engineering/cli.py` (subparser `ship`, flags `--wip`, `--base`, `--claude-cmd`, `--codex-cmd`, `--gh-cmd` (the last three are the injection points, hidden in help; call), handler `_cmd_ship`)
- Test: `tests/ship/test_ship_command.py` (real git repos with a real bare `origin`, CLI via `python -m herdr_engineering.cli ship`)

**Interfaces:**
- Consumes: Tasks 1-5.
- Produces:
  - `class ShipExit(IntEnum): OK = 0; REFUSED = 1; FINDINGS = 2; REVIEWER_FAILED = 3; ROUND_LIMIT = 4; PUBLISH_FAILED = 5` (call: exit codes are not in the design; skills read them)
  - `def run_ship(repo: Path, *, wip: bool, claude: Sequence[str], codex: Sequence[str] | None, gh: Sequence[str], out: TextIO) -> ShipExit`
  - `def refusal(repo: Path) -> str | None` (reason or None): default branch, dirty tree (`git status --porcelain` non-empty), no GitHub remote.

- [ ] **Step 1: Write the failing tests**
  - `test_refuses_on_default_branch_dirty_tree_and_without_github_remote` (three repos; exit 1, message names the reason, reviewer script log absent).
  - `test_finding_prints_findings_and_exits_2_without_approval`: reviewer returns one finding; exit 2, stdout lists file, line, why; `read_approval` is None; `rounds_used == 1`.
  - `test_clean_review_writes_approval_for_exact_head`: exit proceeds past review, `read_approval(repo, head).reviewer == "opus"`, rounds reset.
  - `test_sixth_round_stops_with_owner_message`: five finding runs, the sixth exits 4 without running the reviewer (its log has five entries) and prints that the owner must be told.
  - `test_codex_fallback_is_marked_in_output_and_record`: output contains `Codex fallback: Opus out of usage`; `Approval.reviewer == "codex-fallback"`.
- [ ] **Step 2: Run** `python -m pytest tests/ship/test_ship_command.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `refusal` and the review half of `run_ship` (resolve head with `git rev-parse HEAD`, base from `origin/HEAD` or `--base`, call `review_commit`, record round or approval); the publish half is Task 7, so `run_ship` returns `OK` after approval here and a later task extends it. Register the subcommand in `cli.py` next to `workflow`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat: herdr-eng ship runs the local Opus review`.

### Task 7: `ship` publishes: push by SHA, pull request, local result, `--wip`

**Files:**
- Modify: `herdr_engineering/ship/command.py`
- Test: `tests/ship/test_ship_publish.py`

**Interfaces:**
- Consumes: `approval.read_approval`, `GhClient`, `format_block`.
- Produces: `def push_approved(repo: Path, branch: str, sha: str, last_pushed: str | None) -> None` (`git push origin <sha>:refs/heads/<branch>`; with `last_pushed` set, adds `--force-with-lease=<branch>:<last_pushed>`; the last pushed SHA is read from `origin/<branch>` tracking ref or the approval store (call: store it as `pushed.json` beside the rounds file)).

- [ ] **Step 1: Write the failing tests** (real bare origin; `gh` stand-in per question 1)
  - `test_later_commit_does_not_ride_along` (Review Focus 4): approve commit A, create commit B before the push step (a script hook between review and push simulating a racing commit, or run `push_approved` directly with A while HEAD is B); the origin branch tip is A.
  - `test_amend_pushes_with_lease_and_never_overwrites_a_foreign_push`: another clone pushes to the branch; `ship` fails with exit 5 and the foreign commit is intact.
  - `test_wip_pushes_without_review_and_posts_nothing`: reviewer log absent, gh log absent, origin has the commit, no approval record.
  - `test_publish_posts_status_and_report_comment_for_the_head`: gh log shows one `Opus local review` `success` status on the head SHA and a comment whose block parses to the head SHA, `opus`, round.
  - `test_findings_post_nothing_and_push_nothing`.
- [ ] **Step 2: Run** `python -m pytest tests/ship/test_ship_publish.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `push_approved` and the publish half: order is approval record, push, open or update the pull request (title from the branch's last commit subject, body links the report; (call)), post status, post comment. `--wip` skips everything after the push and sets `HERDR_SHIP_WIP=1` in the push environment (Task 13 reads it).
- [ ] **Step 4: Run** the same command and `tests/ship`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: ship pushes the approved SHA and posts the local result`.

## Group B: server script behind the config switch

### Task 8: `mode` and the base-branch config read (Review Focus 1)

**Files:**
- Modify: `deploy/ci-review/always-on-review.py` (`review_tier` at 2016 reads the config after `pr = gh.pr(...)`; `risky_paths` at 1496 delegates to `ship/pipeline_config.py`)
- Test: `tests/ci_review/test_always_on_review_pipeline.py` (same fixtures as `test_always_on_review.py`: real temp git origin, PR head under `refs/pull/N/head`)

**Interfaces:**
- Consumes: `pipeline_config.read_pipeline_config(repo, ref)`, `Mode`.
- Produces in the script: `def pipeline_for(cfg: dict, repo_clone: Path, base_ref: str) -> PipelineConfig | None` (None = not enrolled = today's behaviour); the existing host config key `risky.globs` stays as the fallback for repositories without a pipeline file.

- [ ] **Step 1: Write the failing tests**
  - `test_mode_off_or_absent_file_keeps_todays_behaviour`: same statuses as the existing tests.
  - `test_pipeline_file_is_read_from_base_not_head`: the base branch has `mode: on`; the PR head commit rewrites the file to `mode: off` and `risky_globs: []` and `trusted_logins: [mallory]`; the script still decides under the base file (assert via the status it posts and the log line).
  - `test_invalid_pipeline_file_refuses_and_posts_nothing`.
- [ ] **Step 2: Run** `python -m pytest tests/ci_review/test_always_on_review_pipeline.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `pipeline_for` using the clone the script already makes (`clone_for_review`, line 1712) and `git show origin/<base>:.herdr/pipeline.yaml`; replace the script's own `glob_regex`/`risky_paths` bodies with the shared matcher, keeping the names (existing tests call them).
- [ ] **Step 4: Run** the new file and `python -m pytest tests/ci_review/test_always_on_review.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: server review reads .herdr/pipeline.yaml from the base branch`.

### Task 9: Local-result check; the script is the sole poster of `Opus agent review` (Review Focus 2 and 3)

**Files:**
- Modify: `deploy/ci-review/always-on-review.py` (`needs_review` at 1823, `review_tier`, `post_status` at 737, `decide` at 689)
- Test: `tests/ci_review/test_always_on_review_pipeline.py`

**Interfaces:**
- Consumes: `local_result.parse_block`, `LOCAL_CONTEXT`, `Mode`.
- Produces: `def local_result_state(statuses: list[dict], comments: list[dict], sha: str, trusted: Sequence[str]) -> tuple[Literal["ok", "missing", "invalid"], str]` (reason text for the status description).
  Rules (mode `on`, non-risky): `ok` only when a status named `Opus local review` is `success` on `sha` with `creator.login` in `trusted`, and a comment by a trusted login carries a block with `head_sha == sha`, `verdict == "approve"`. `missing` = no such status yet; `invalid` = present but fails a rule.
  Posting: `ok` -> `Opus agent review` `success` (description names `codex-fallback` when the block says so); `invalid` -> `failure` with the reason; `missing` -> post nothing (call: the design says "failure (or pending while missing)"; posting nothing avoids the 120-minute stale-pending claim in `needs_review`, line 1823).
  Mode `shadow`: compute and put "would post: ..." in a PR comment, post the status as today, never merge. In `on`, `decide` is strict: any finding of any severity, and any dropped or downgraded finding, makes `failure` (owner: any finding blocks; today `decide` lets notes through, lines 689-720).

- [ ] **Step 1: Write the failing tests**
  - `test_untrusted_stale_and_forged_local_results_never_count` (Review Focus 2), parametrized: comment without block; block for the previous head SHA; right block posted by an untrusted login; status by an untrusted creator; verdict `block`; a block quoted inside a longer comment by an untrusted author. Each: no `success` posted.
  - `test_missing_local_result_is_recomputed_on_next_pass` (Review Focus 3): first pass with no local status posts nothing (gh log has no `Opus agent review` write); add the local result; the second `review` call, with no force flag and no clock change, posts `success`.
  - `test_clean_local_result_posts_success_for_non_risky_without_running_the_reviewer` (reviewer script log absent).
  - `test_strict_decide_any_finding_blocks_in_mode_on_but_not_in_mode_off`.
  - `test_shadow_posts_comment_and_never_merges`.
- [ ] **Step 2: Run** `python -m pytest tests/ci_review/test_always_on_review_pipeline.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `local_result_state` and wire it in `review_tier` before the reviewer is made; `needs_review` unchanged for mode `off`.
- [ ] **Step 4: Run** the same command and `tests/ci_review`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: Opus agent review needs a trusted local result when mode is on`.

### Task 10: Review only risky changes; drop the second Codex review

**Files:**
- Modify: `deploy/ci-review/always-on-review.py` (`_run` risky block at about 2224-2240, `codex_review` 1596, `CodexBackend` 1546, `risky` defaults line 101 and `_check_risky` 364), `deploy/ci-review/always-on-review.example.yaml` (lines 100-124), `docs/operations/per-pr-opus-review.md`
- Test: `tests/ci_review/test_always_on_review_pipeline.py`; update the existing risky/codex tests in `tests/ci_review/test_always_on_review.py` that assert a second Codex review

**Interfaces:**
- Consumes: `pipeline_config.risky_paths`, `ReviewerUsageLimit`-style signal from `reviewer.is_usage_limit`.
- Produces: in mode `on`, a non-risky head never starts a reviewer; a risky head runs the Opus review (diff vs merge base, old and new rename names) and its approval is required in addition to the local result; Codex runs only in place of Opus on a usage limit and the status description carries `Codex fallback: Opus out of usage`.

- [ ] **Step 1: Write the failing tests:** `test_non_risky_head_never_starts_a_reviewer`; `test_risky_head_needs_both_local_result_and_own_approval` (own review blocks -> `failure` with findings in a PR comment); `test_rename_out_of_deploy_is_risky`; `test_codex_only_replaces_opus_on_usage_limit_and_is_marked`; `test_no_second_codex_review_on_risky_paths` (Codex script log absent when Opus approves).
- [ ] **Step 2: Run** `python -m pytest tests/ci_review -q -k "pipeline or risky or codex"`. Expected: FAIL.
- [ ] **Step 3: Implement.** Gateway paths: run `grep -rn "review_gate" --include=*.py --include=*.yml --include=*.yaml -l .` and add to `DEFAULT_RISKY_GLOBS` only gateway code the owner meant; `herdr_engineering/review_gate/**` is in the design, any further path goes to the owner first (settled point 4: "builder confirms no other gateway path"). Delete the Codex second-review call and its budget keys only for mode `on` repositories; mode `off` keeps the old path until Task 16 completes (call: lets the cut-over be reversed).
- [ ] **Step 4: Run** `python -m pytest tests/ci_review -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: CI Opus review runs only on risky changes`.

### Task 11: Merge step (Review Focus 4)

**Files:**
- Modify: `deploy/ci-review/always-on-review.py` (new `merge_when_green`, called at the end of a pass in mode `on` and by `poll`)
- Test: `tests/ci_review/test_always_on_review_merge.py`

**Interfaces:**
- Consumes: `gate_states` at 1796, `gates_green` at 1811.
- Produces: `def required_checks(gh, repo: str, branch: str) -> list[str]` (from the ruleset through the API, settled point 2); `def merge_when_green(cfg: dict, gh, repo: str, n: int, sha: str) -> Literal["merged", "waiting", "refused"]`. It merges only when `Opus agent review` is `success` on `sha` and every required check is `success` (`gates_green` semantics: neutral or skipped is not green), never a draft, with `gh pr merge <n> --squash --delete-branch --match-head-commit <sha>`.

- [ ] **Step 1: Write the failing tests:** `test_merge_refused_when_head_moved` (the head advances between the check and the merge call: the merge command carries the old SHA, GitHub-side refusal is surfaced as `refused`, not an exception, and nothing else is posted); `test_draft_pr_is_never_merged`; `test_one_pending_required_check_waits`; `test_mode_shadow_never_merges`; `test_merge_uses_exact_flags` (assert the argv recorded at the process boundary). Boundary per question 1.
- [ ] **Step 2: Run** `python -m pytest tests/ci_review/test_always_on_review_merge.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the two functions; no GitHub auto-merge, no `--admin`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat: the review host merges when every required check is green`.

### Task 12: Merge trigger after the other gates (call)

The opus-review pipeline starts at the pull request event, so other required checks are usually still running; without a later trigger merging waits for the hourly sweep.

**Files:**
- Create: `.woodpecker/pipeline-merge.yaml`
- Modify: `scripts/ci/opus-review.sh` (add `--merge-only` that runs `always-on-review.py review --pr N --post` and exits 0 on SKIPPED), `docs/operations/per-pr-opus-review.md`
- Test: `tests/ci_review/test_per_pr_opus_review.py`

**Interfaces:** Produces `.woodpecker/pipeline-merge.yaml` with the same `when`/`labels` as `.woodpecker/opus-review.yaml` plus `depends_on` the workflow names of `structural-gates.yml`, `unit-gates*.yml`, `ui-gates.yml` and `opus-review` (read the real `name:` lines first, e.g. `unit-gates` at `.woodpecker/unit-gates.yml:26`), `runs_on: [success, failure]` so it runs even when a gate failed (it then does nothing).

- [ ] **Step 1: Write the failing tests** in the style of `test_per_pr_opus_review.py` (parse YAML with `yaml`, run the wrapper for real with stand-ins at the process boundary): `test_merge_workflow_depends_on_every_gate_workflow`; `test_wrapper_merge_only_forwards_to_review_pass`.
- [ ] **Step 2: Run** `python -m pytest tests/ci_review/test_per_pr_opus_review.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the workflow and the flag. If the owner prefers sweep-only latency (open question 8), drop this task; nothing else depends on it.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `ci: a merge pass after all gates`.

## Group C: pre-push hook

### Task 13: Hook installer; `ship` repairs it on every run

**Files:**
- Create: `herdr_engineering/ship/hook.py`
- Modify: `herdr_engineering/ship/command.py` (call the installer when `read_pipeline_config(repo, "HEAD")` is enrolled), `herdr_engineering/cli.py` (hidden `ship pre-push` entry the hook calls)
- Test: `tests/ship/test_hook.py`

**Interfaces:**
- Produces: `HOOK_MARKER = "# herdr-ship pre-push (managed)"`; `def install_pre_push(repo: Path) -> Literal["installed", "chained", "current"]` (writes `<git-common-dir>/hooks/pre-push`; an existing foreign hook is kept as `pre-push.herdr-chained` and called after ours; never touches `core.hooksPath`); `def check_push(repo: Path, stdin_lines: Iterable[str], env: Mapping[str, str]) -> str | None` (reason or None).
  Rule: each pushed `local_sha` that is not all zeros (deletion) needs a `read_approval` record, unless `env["HERDR_SHIP_WIP"] == "1"`. The hook fails open when `herdr-eng` is missing (call: it is an early warning; CI's local-status check is the enforcement).

- [ ] **Step 1: Write the failing tests** (real repo, real `git push` to a bare origin, so git itself runs the hook): `test_push_without_approval_is_refused`; `test_push_of_approved_sha_passes`; `test_wip_push_passes`; `test_no_verify_skips_it` (documents the limit); `test_existing_pre_push_is_chained_not_replaced` (the foreign hook still runs and can still veto); `test_install_is_idempotent_and_repairs_a_modified_hook`; `test_worktree_shares_the_hook`; `test_hook_fails_open_without_herdr_eng_on_path`.
- [ ] **Step 2: Run** `python -m pytest tests/ship/test_hook.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** The hook is a tiny POSIX shell script: `herdr-eng ship pre-push "$@"` with stdin passed through, `exit 0` if the command is not found.
- [ ] **Step 4: Run** the same command and `tests/ship`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: pre-push hook installed by ship`.

## Group D: reminder and skill

### Task 14: SessionStart reminder and the `ship` skill

**Files:**
- Modify: `herdr_engineering/workflow_hooks.py` (`REMINDER`, lines 35-47: line 37 "Delegate ... reviews ... to sonnet subagents", line 38 "Ship via branch -> PR -> review -> CI green -> ready", line 41 "Never push herdr-engineering"), `herdr_engineering/session_summary.py` (`SKILLS` at line 27, `_source` at line 32), `pyproject.toml` package data, `tests/test_workflow_hooks.py` (line 101 needle list), `tests/test_session_summary.py`, `tests/test_herdr_join_skill.py`
- Create: `herdr_engineering/skill_data/ship/SKILL.md`, `herdr_engineering/skill_data/ship/adapters/opencode-ship.md`, symlink `skills/ship -> ../herdr_engineering/skill_data/ship` (same shape as `skills/handoff`)

**Interfaces:** Consumes: the exit codes of Task 6. Produces: reminder text that keeps the `sonnet` word (delegation) and says reviews and merges go through `herdr-eng ship`; the skill is installed by `herdr-eng summary install`, as `summary`, `handoff` and `herdr-join` are (the old plan's Task 13 reached the same mechanism).

- [ ] **Step 1: Write the failing tests:** in `tests/test_workflow_hooks.py` update the needles (`"never push herdr-engineering"` becomes `"herdr-eng ship"`; `sonnet` stays) and add `test_reminder_does_not_tell_sessions_to_review_with_subagents` (no `reviews`/`review` next to `subagents`); keep the existing `<= 15` lines check. In `tests/test_session_summary.py`: `ship` in `SKILLS`; install, verify and uninstall create and remove the links in a scratch `--home` under `tmp_path`; a foreign file is not overwritten. New `test_ship_skill_text`: contains `herdr-eng ship`, the five exit codes, `5 rounds`, `Codex fallback`, and no `--skip-review`; `len(body) < 4000` (no logic of its own). `test_skills_ship_is_a_symlink`.
- [ ] **Step 2: Run** `python -m pytest tests/test_workflow_hooks.py tests/test_session_summary.py tests/test_herdr_join_skill.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the edits. Skill content in this order: run `herdr-eng ship` when work is committed; on exit 2 fix every finding and run again (fresh reviewer each time); exit 4: stop and tell the owner; exit 3 and 5: report, do not retry in a loop; never merge by hand, CI merges; Codex marking is reported in the final message.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat: reminder and ship skill point to herdr-eng ship`. Do not run `summary install` against the real home.

## Group E: switch on in herdr-engineering

Order is fixed by the design: release and reinstall `ship` on the hosts first (`AGENTS.md`, "Installed copy": `scripts/install.sh`), then `off` -> `shadow` -> `on`.

### Task 15: Narrow the no-push rule and the guard

**Files:**
- Modify: `AGENTS.md` (the first "Pushing" bullet), `herdr_engineering/workflow_guard.py` (`_check_push` at 227), `tests/test_workflow_guard.py`

**Interfaces:**
- Consumes: `approval.read_approval`.
- Produces: in `_check_push`, a push whose refspec is exactly `<40-hex sha>:refs/heads/<branch>` with `<branch>` not in `_PROTECTED` and an approval record with verdict `approve` for that SHA in that repository is not asked about (no token consumed); every other herdr-engineering push still returns `("ask", HERDR_REASON)`; `main`/`master` still `("deny", MAIN_REASON)`. The guard stays offline and fail-open (module docstring).

Fact to keep in view (contradiction): the guard only parses the session's own Bash command. `herdr-eng ship` pushes from inside its own process, which the guard never sees, so `ship` needs no guard change; the change matters for a session that runs the documented `git push origin <sha>:refs/heads/<branch>` itself.

- [ ] **Step 1: Write the failing tests** (style of the existing file, `bash(cmd, cwd)` through the real CLI hook): `test_exact_approved_sha_push_to_feature_branch_needs_no_token`; `test_unapproved_sha_still_needs_token`; `test_approved_sha_to_main_is_still_denied`; `test_approved_sha_other_branch_name_in_refspec_mismatch_asks` (refspec SHA differs from the approved one); `test_herdr_eng_ship_command_is_not_blocked` (a Bash payload `herdr-eng ship` returns no decision).
- [ ] **Step 2: Run** `python -m pytest tests/test_workflow_guard.py -q -k "approved or ship"`. Expected: FAIL.
- [ ] **Step 3: Implement** the check inside `_check_push`; edit the `AGENTS.md` bullet to: "Never push this repository, and never open a PR from it, unless the user explicitly asks in that message, outside `herdr-eng ship`. `herdr-eng ship` may push the approved head of a non-default branch and open the pull request; CI is the only merger." Keep the remaining bullets.
- [ ] **Step 4: Run** `python -m pytest tests/test_workflow_guard.py tests/test_workflow_hooks.py -q`. Expected: PASS (the old guard tests unchanged).
- [ ] **Step 5: Commit** `feat: guard lets the exact approved head through; AGENTS.md narrows the push rule`.

### Task 16: Enrol herdr-engineering (owner-gated per step)

**Files:**
- Create: `.herdr/pipeline.yaml`
- Modify: `docs/operations/unified-pipeline.md`, `docs/operations/per-pr-opus-review.md`, `docs/ci-and-reviews.md` (line 30 mentions `gh pr merge --auto --squash`), `CHANGELOG.md`
- Test: `tests/ship/test_enrolment.py`

**Interfaces:** Produces `.herdr/pipeline.yaml` committed with `mode: off`; `shadow` and `on` are separate commits, each after the owner's yes.

- [ ] **Step 1: Write the failing test:** `test_repo_pipeline_file_parses_and_defaults_are_the_design_list` (parse the committed file with `parse_pipeline_config`; assert `risky_globs` equals the Global Constraints list and `trusted_logins == ("berlinguyinca",)`).
- [ ] **Step 2: Run** `python -m pytest tests/ship/test_enrolment.py -q`. Expected: FAIL (file absent).
- [ ] **Step 3:** Commit the file with `mode: off`; write the runbook (release, reinstall on hosts, set `post: true` and trusted logins in the host config, shadow, check one shadow pull request against expectations, then `on`; how to go back to `off`).
- [ ] **Step 4: Run** the test. Expected: PASS.
- [ ] **Step 5: Commit** `docs: enrol herdr-engineering in the pipeline, mode off`. Then, one at a time and only on the owner's yes in that message: release plus reinstall, a commit setting `mode: shadow`, a commit setting `mode: on`.

## Group F: autospec change (separate pull request in `~/IdeaProjects/autospec`)

Read the repository's `AGENTS.md`/`CLAUDE.md` and its bats tests (`tests/*.bats`; the fact-check did not read them) first. Own branch, own pull request, own CI.

### Task A1: Enrolled-repository helper

**Files:** Create `scripts/lib/autospec-herdr-ship.sh`; Test `tests/autospec-herdr-ship.bats` (style of the existing bats tests, real git repos).

**Interfaces:** Produces `autospec_ship_enrolled <repo-dir>`: exit 0 only when `<repo-dir>/.herdr/pipeline.yaml` at the default branch has `mode: on` and `herdr-eng ship --help` runs; exit 1 otherwise (fail to today's behaviour).

- [ ] **Step 1:** Write `@test`s: enrolled-on repo, `shadow` repo, `off` repo, no file, file only on a feature branch (must not count), `herdr-eng` missing. **Step 2:** run `bats tests/autospec-herdr-ship.bats` (FAIL). **Step 3:** implement with `git show <default>:.herdr/pipeline.yaml`. **Step 4:** run (PASS). **Step 5:** commit `feat: detect repositories enrolled in the herdr pipeline`.

### Task A2: No `--admin` merge in enrolled repositories; the implementer ends with `ship`

**Files:** Modify `scripts/autospec-guarded-merge.sh` (line 60 `MERGE_ARGS`, merge at 221), `scripts/autospec-autonomous-run-drain.sh:252`, `scripts/lib/autospec-loop.sh:854`, `skills/autospec-run/SKILL.md` (lines 303, 1545-1553), `codex/prompt.md` (mirror); Test: `tests/autospec-guarded-merge.bats` (extend) and `tests/autospec-ship-flow.bats`.

**Interfaces:** Consumes `autospec_ship_enrolled`. Produces: in an enrolled repository each of the three scripts exits 0 without calling `gh pr merge` and prints that CI merges; the Phase 4 implementer text ends with `herdr-eng ship`, then waits for CI to merge or report findings; autospec's Codex peer review stays as an extra step and never replaces `ship` (design: builder's call, kept).

- [ ] **Step 1:** Write `@test`s with a stand-in-free setup: a real repo with the pipeline file and a recording `gh` on PATH (boundary, question 1): `enrolled repo never receives gh pr merge --admin from any of the three scripts`; `non-enrolled repo behaves exactly as before` (existing tests still green). **Step 2:** run `bats tests/autospec-guarded-merge.bats tests/autospec-ship-flow.bats` (FAIL). **Step 3:** implement the guard at each merge site and edit the SKILL/prompt text. **Step 4:** run (PASS). **Step 5:** commit `feat: enrolled repositories ship through herdr-eng ship`.

### Task A3: Round limit becomes `needs-owner`

**Files:** Modify `scripts/lib/autospec-loop.sh` (the per-issue result handling), `skills/autospec-run/SKILL.md`; Test: `tests/autospec-ship-flow.bats`.

**Interfaces:** Consumes the `ship` exit code 4. Produces: on exit 4 the issue gets label `needs-owner`, a comment with the last findings (read from the report path `ship` prints), and the run for that issue ends as failed (settled point 6).

- [ ] **Step 1:** `@test "ship exit 4 labels needs-owner, comments, fails the issue"` with a recording `gh`. **Step 2:** run (FAIL). **Step 3:** implement. **Step 4:** run (PASS). **Step 5:** commit `feat: round limit hands the issue to the owner`. Open the autospec pull request only when the owner asks.

## Group G: owner-gated diffs (these tasks never edit the owner's files)

### Task G1: Produce the four proposed diffs

**Files:**
- Create (gitignored scratch dir, add it to `.gitignore` if absent): `.herdr-pipeline/owner-diffs/claude-md.diff`, `agent-rules-claude-md.diff`, `agent-rules-agents-md.diff`, `merge-it.diff`

**Interfaces:** Produces four unified diffs, shown to the owner in the final message of this task. Nothing is applied.

- [ ] **Step 1:** For each source file, copy it to `.herdr-pipeline/owner-diffs/work/<name>`, edit only the copy: replace the review and merge lines (the old plan found them at `~/.claude/CLAUDE.md:5,6,7,22`, `~/.agent-rules/CLAUDE.md:6,7,8,13`, `~/.agent-rules/AGENTS.md:8,15`; re-read, line numbers move) with one pointer line: "Review and merge: run `herdr-eng ship`; it reviews with Opus, pushes, and CI merges. No review or merge logic lives here." The files themselves stay. For `merge-it.md`: reduce it to a thin call to `herdr-eng ship` (preflight, ship, report the pull request link; no review, no approval gate, no `gh pr merge`), and drop `--skip-review` (call: a merge without approval must be impossible; the old plan's open point 5, still unanswered).
- [ ] **Step 2:** Create each diff with `diff -u <original> <copy> > <name>.diff`.
- [ ] **Step 3: Verify nothing was touched:** `shasum` of the four originals before and after are equal; `git -C ~/.agent-rules status --short` and `git -C ~/.claude status --short` print what they printed before (note that `~/.claude/CLAUDE.md` is tracked in `berlinguyinca/claude-global` and may carry the owner's uncommitted edits; the diff is against the file as it is). Expected: identical.
- [ ] **Step 4:** Present the four diffs and wait for the owner's go per file. Applying is outside this plan; after a go it is a one-file edit and a commit in that file's own repository.
- [ ] **Step 5: Commit** nothing (the diffs are gitignored).

## Open questions for the owner

1. **Stand-in executables at the process boundary (the old plan's unanswered question 3).** `claude`, `codex` and `gh` need a network and a login, so tests of `ship`, the client, the merge step and the autospec scripts cannot use real ones offline. Existing tests in `tests/ci_review/` already put recording stand-in scripts on PATH. The plan injects the command prefix (`--claude-cmd`, `--codex-cmd`, `--gh-cmd`, and the script's config) so that a real script on disk is the only substitute and all decisions run in real code; real-CLI checks are marked `integration` (`test_real_claude.py`, `test_real_gh.py`). Need the owner's yes on: scripts on disk for the fast tests, or only `integration` tests against real CLIs (slower, needs a login and a throwaway repository). Not decided here.
2. **Verdict shape.** The server script's schema (`blocking`/`note`, `file`, `line`, `category`, `why`, `evidence`) differs from the design's (`blocker`/`major`/`minor`, `place`, `reason`). Plan keeps the script's, one schema everywhere. Yes, or move both to the design's?
3. **Strictness.** Today CI `decide` lets notes pass, drops findings that cite no file of the pull request and downgrades unverifiable blockers (`always-on-review.py:689-720`, `apply_evidence` near 605). The design says any finding blocks. Plan makes mode `on` strict (any finding of any kind blocks) and leaves mode `off` as is. Yes?
4. **Merge token check (Task 0)** needs a throwaway repository and a yes, and decides whether Group B may start.
5. **Usage-limit signal (Task 3 step 4)** can only be read from a real limit hit. May the builder read existing logs or provoke one? Without it the Codex fallback ships off.
6. **Enrolment steps (Task 16):** release plus reinstall, `shadow`, `on` are each an owner go.
7. **Autospec pull request:** separate repository, own review; open it only on the owner's ask.
8. **Merge trigger (Task 12):** extra Woodpecker workflow, or accept up to one hour (sweep) between green and merge?
9. **`--skip-review` in `merge-it` (Task G1):** removed in the proposed diff (call).
10. **Default trusted login** `berlinguyinca` (call): correct?

## Where the code contradicts the design or the fact-check

- `claude_argv` is in `deploy/ci-review/always-on-review.py` at line 862 (body 862-873, called from `ClaudeBackend.argv` at line 948). The fact-check could not find it; the old scout was right.
- The script's verdict schema and `decide` differ from the design (questions 2 and 3). The design says "verdict format as in the old design" and "any finding blocks"; the script today lets notes and dropped findings through.
- `needs_review` (line 1823) treats a `pending` status as another run's claim for 120 minutes; the design's "pending while the local result is missing" would stall a head that way. Plan posts nothing while the local result is missing (Task 9).
- The design's `workflow_guard.py` change does not apply to `ship` itself: the PreToolUse guard sees only the session's own Bash command, and `ship` pushes from inside its own process (Task 15).
- Risky-list location: the design puts it in the repository's pipeline file, but a file read from the pull request head could be edited by the pull request. The plan reads it from the base branch (Review Focus 1, Task 8). The design does not say this.
- The script has a host-config risky list (`risky.globs`, line 101) and a second-reviewer Codex path; both remain for `off` repositories until cut-over.
- The fact-check says the repository has no merge step and no hooks: confirmed (`opus-review.yaml` only posts the status; no `ship` command in `cli.py`).
- `tests/test_workflow_hooks.py:101` asserts the word `sonnet` and `never push herdr-engineering` in the reminder; Task 14 changes the second needle.

## Self-review

- **Spec coverage:** flow steps 1-7 -> Tasks 6-7 (local), 8-12 (CI); `ship` details (refusals, clean copy, reviewer, round limit, Codex, SHA push, `--wip`) -> 3, 4, 6, 7; approval record -> 4; pre-push hook -> 13; CI risky detection, sole poster, merge, no auto-merge -> 8-12; autospec -> Group F; reminder and skill -> 14; constraints (AGENTS.md, guard, installed copy, cut-over) -> 15, 16; builder-check points 1-7 -> Tasks 5/9 (1), 11 and 0 (2), 8/16 (3, 5), 10 (4), 4 (6), 7 (7); owner-gated files -> G1; delivery order matches the design's suggested order (A, B, C, D, E, F, G).
- **Step scan:** every code step names file, signature and pinned values; no function bodies; the two algorithms the signatures do not determine (fallback, round reset) are described in one line each.
- **Type consistency:** `LocalResult`, `Approval`, `PipelineConfig`, `Mode`, `ShipExit`, `ReviewOutcome` are used with the same names where consumed. `risky_paths` takes `(globs, paths)` in the new module while the script's `risky_paths(cfg, files)` keeps its signature and delegates (Task 8).
- **Review Focus:** five lines, each with a named test in its task.
- **Proportion:** the spec is about 300 lines; this plan is longer because it lists test names and paths, but carries no function bodies.
- **Numbering:** Tasks 0-16 run in delivery order, then A1-A3 (autospec) and G1 (owner diffs).
