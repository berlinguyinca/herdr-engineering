# Unified Review and Merge Pipeline Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every pull request in `berlinguyinca/herdr-engineering` is reviewed by Opus on the developer's machine through one command, `herdr-eng ship`, and CI merges it on its own (with its own Opus review only for risky changes).

**Architecture:** A new package `herdr_engineering/ship/` holds the local side: pipeline config, reviewer invocation, approval record, GitHub posting, the `ship` command and the pre-push hook. The server script `deploy/ci-review/always-on-review.py` loads the stdlib-only parts of that package by file path (it imports nothing from the package today), so `ship` and CI share one reviewer invocation, one verdict schema and one local-result format. A per-repository `.herdr/pipeline.yaml` (read from the base branch by CI) holds `mode` (`off`/`shadow`/`on`), the risky list and trusted logins; the server script becomes the sole poster of `Opus agent review` and the only merger.

**Tech Stack:** Python 3.12, pytest (real git repos, real subprocesses), ruff (line length 100), PyYAML (already used by the script), `gh` CLI, Woodpecker CI, Claude Code CLI (`claude -p`), Bash for the hook.

**Spec:** `docs/superpowers/specs/2026-11-21-unified-review-merge-pipeline-design.md` (owner-approved 2026-12-02). Old design `docs/superpowers/specs/2026-11-21-opus-review-gate-design.md` holds where the new one is silent. The old plan `docs/superpowers/plans/2026-11-21-opus-review-gate.md` is superseded and untouched; some of its ideas are reused and marked.

Marks: **(call)** = my choice, not in the design. **(owner)** = the design's owner decision, copied. **(call, refreshed 2026-12-02)** = a task changed because the tree moved after the plan was first written (77 commits; see "Refresh against current main" at the end); line numbers are as of that refresh and drift, so re-find the named function first.

## Global Constraints

- Python 3.12 package, pytest, ruff; real git repositories and real subprocesses in tests, no mocks (repository and owner rules). Boundary exception: see "Open questions for the owner", question 1; nothing is faked until the owner answers.
- Per task, run `tests/ship` plus the directly touched test files and `ruff check` on changed files; the full suite runs once before the final review (ruling, 2026-12-02).
- Worktree under `~/.local/share/worktrees/`, never commit to main, nothing under `/tmp`. Tests use pytest `tmp_path`.
- Status names, verbatim: `Opus agent review` (required status, ruleset 25691548 on herdr-engineering) and `Opus local review`.
- Reviewer, verbatim: `claude -p --model opus` with read-only tools; the invocation is `claude_argv` in `deploy/ci-review/always-on-review.py` (lines 984-994): `--tools Read,Grep,Glob`, `--permission-mode dontAsk`, `--setting-sources ""`, `--no-session-persistence`, `--strict-mcp-config`, `--disable-slash-commands`, `--max-turns`, JSON schema output. It is the reviewer in every harness, Claude Code included (owner, 2026-12-02).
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
- Commits end with `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`; no push and no pull request from any task unless the owner asks in that message (call, refreshed 2026-12-02: this is the plan's own execution rule; the repository's `AGENTS.md` now lets agents push work branches and open PRs on their own, so the plan is stricter than the repository on purpose).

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
- `herdr_engineering/ship/github.py`: `GhClient` over the `gh` CLI (reuses `ai.Gh` from the script where its interface fits, rather than duplicating `statuses`, `comments` and status posting (ruling, 2026-12-02)).
- `herdr_engineering/ship/command.py`: `run_ship`, the orchestration; `herdr_engineering/ship/hook.py`: pre-push hook script text and installer.
- Modify `herdr_engineering/cli.py` (still one 6,200-line module; new `ship` subcommand beside `workflow`, whose parser starts at line 748, handler beside `_cmd_workflow` at line 1939 and `_cmd_workflow_hook` at 1970), `deploy/ci-review/always-on-review.py`, `deploy/ci-review/herdr-always-on-review.timer` (Task 12), `herdr_engineering/workflow_hooks.py`, `AGENTS.md`, `herdr_engineering/session_summary.py` (skill install). `herdr_engineering/workflow_guard.py` is no longer modified (call, refreshed 2026-12-02: Task 15).
- Tests in `tests/ship/` (new), plus existing `tests/ci_review/test_always_on_review.py`, `tests/test_workflow_hooks.py`, `tests/test_workflow_guard.py` (read-only reference now, Task 15). `tests/ship` needs no new pytest marker: `integration` already exists in `pyproject.toml` and is deselected by default. Style as in `tests/test_workflow_guard.py`: module `git(cwd, *args)` helper, `make_repo`, `subprocess.run([sys.executable, "-m", "herdr_engineering.cli", ...])` for CLI tests.

## Group A: `ship` with local review and approval record

### Task 0: Blocking prerequisite, the host token can merge (owner-gated, no code)

The design makes this the first task and says stop if it fails (settled point 2).

**Files:** Create `docs/operations/unified-pipeline.md` (the section "Merge token check" only; later tasks append).

**Interfaces:** Produces: a recorded yes/no that the token file `~/.config/herdr-engineering/opus-review.token` may run `gh pr merge --squash --match-head-commit` and read the ruleset's required checks.

- [ ] **Step 1: Ask the owner for a throwaway repository and a yes** (open question 4). Do not use herdr-engineering.
- [ ] **Step 2:** On the review host, with that token only (`GH_TOKEN` from the file, never printed), open a throwaway PR, then run `gh api repos/<o>/<r>/rulesets` (read) and `gh pr merge <n> --squash --delete-branch --match-head-commit <sha>`.
- [ ] **Step 2b (call, refreshed 2026-12-02):** the script can now post statuses as a GitHub App (`status_app` in the host config, `deploy/ci-review/always-on-review.py:91`, `post_status` at 853). If the host uses it, the App token only has `statuses: write`; merging needs the `gh` login token (the file above) or an App grant of pull-request and contents write. Check which identity `merge_when_green` will use and record it.
- [ ] **Step 3:** Record the exact scopes needed and the result in `docs/operations/unified-pipeline.md`. Expected: merge succeeds. If it fails, stop and report; Tasks 1-10 and 13-16 do not depend on the token and may proceed, only Tasks 11-12 may not (ruling, 2026-12-02). The check is an outward-facing GitHub action and is deferred to the owner (ruling, 2026-12-02); if the token cannot merge, Task 11's merge step is reworked.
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
- [ ] **Step 3: Implement** the signatures above in `pipeline_config.py`. The glob semantics are exactly those of `glob_regex` (line 1659) and `risky_paths` (line 1680) in `deploy/ci-review/always-on-review.py` (`**/` any directories or none, `**` anything, `*` not `/`, `?` one non-`/`, a trailing `/` means everything below so `deploy/` is `deploy/**`, case-insensitive, fullmatch); copy the translation (the script delegates to this module in Task 8). `read_pipeline_config` uses `git show <ref>:.herdr/pipeline.yaml`. Glob validation as `_check_risky` (line 389): a string, not empty, no leading `/`, no `..` segment, and a glob made only of `*` and `/` containing `**` is refused as matching every path. Add that last case to the refused list in `test_unknown_mode_and_bad_globs_are_refused`.
- [ ] **Step 4: Run** the same command. Expected: PASS. Also `ruff check herdr_engineering/ship tests/ship`.
- [ ] **Step 5: Commit** `feat: pipeline config and risky-path matcher`.

### Task 2: One reviewer invocation, shared with the server script

**Files:**
- Create: `herdr_engineering/ship/reviewer.py`
- Modify: `deploy/ci-review/always-on-review.py` (`claude_argv` at 984, `VERDICT_SCHEMA` at 459 with `FINDING_SCHEMA` at 457, the key tuples `FINDING_KEYS`..`CHECK_DECISIONS` at 447-455 and `SEVERITIES`/`CATEGORIES` at 70-71: add a path-relative loader beside `_load_ai` at line 58; its only caller is `ClaudeBackend.argv`, line 1127)
- Test: `tests/ship/test_reviewer_argv.py`; regression `tests/ci_review/test_always_on_review.py -k show_command`

**Interfaces:**
- Produces in `reviewer.py` (stdlib only):
  - `VERDICT_SCHEMA: dict` (moved verbatim, with `FINDING_SCHEMA`, `SEVERITIES`, `CATEGORIES` and the `FINDING_*`/`VERDICT_*`/`CHECK_*` key tuples they are built from; the script re-exports the same names)
  - `def claude_argv(command: str, wrapper: Sequence[str], model: str, system: str, max_turns: int) -> list[str]`
  - `USAGE_LIMIT_RE` and `class UsageLimit` moved from the script (`always-on-review.py` lines 1018 and 1011; the script re-exports both), and `def is_usage_limit(returncode: int, stdout: str, stderr: str) -> bool` which uses `USAGE_LIMIT_RE` (ruling, 2026-12-02): the usage-limit signal already exists, nothing is determined later.
  - Also moved here, not copied (ruling, 2026-12-02): `CHILD_ENV_KEYS`, `OUTPUT_MAX`, `run_reviewer` and the prompt builders `instructions()`/`untrusted()`; the script imports them back through `_load_ship`.
- Changes: the script's `claude_argv(bcfg, model, system)` keeps its signature and calls the shared one with `bcfg["wrapper"], bcfg["command"], model, system, bcfg["max_turns"]`.

- [ ] **Step 1: Write the failing test.** `test_ship_and_server_build_the_same_argv`: load the script by path (as `tests/ci_review/test_always_on_review.py:load()` does); for a `bcfg` with a wrapper and `max_turns: 7`, assert `script.claude_argv(bcfg, "opus", "SYS") == reviewer.claude_argv(bcfg["command"], bcfg["wrapper"], "opus", "SYS", 7)`. `test_argv_is_read_only`: argv contains `--tools`, `Read,Grep,Glob`, `--permission-mode`, `dontAsk`, `--setting-sources`, `""`; contains none of `Bash`, `Edit` outside the `--disallowedTools` list.
- [ ] **Step 2: Run** `python -m pytest tests/ship/test_reviewer_argv.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Move the argv body from `deploy/ci-review/always-on-review.py:984-994` and the schema constants into `reviewer.py`; in the script add `_load_ship(name)` (importlib `spec_from_file_location` on `HERE.parent.parent / "herdr_engineering/ship/<name>.py"`, registered in `sys.modules` under a private name) and use it. Do not `import herdr_engineering`: the package `__init__` is not stdlib-light (call; fact "script imports nothing from the package").
- [ ] **Step 4: Run** the new test and `python -m pytest tests/ci_review/test_always_on_review.py -q -k "show_command or argv"`. Expected: PASS, no existing test changed.
- [ ] **Step 5: Commit** `refactor: reviewer invocation lives in herdr_engineering/ship/reviewer.py`.

Note (contradiction with the design, see "Where the code contradicts the design"): the schema moved here is the script's (`blocking`/`note`, required `file`, `line`, `category`, `why`, optional `evidence`/`how_it_fails`, verdict-level optional `checked_items`/`tier1_checks`), not the design's `blocker`/`major`/`minor`/`place`/`reason`. (call) One schema for ship and CI, because CI already parses it; "any finding blocks" is applied in Tasks 6 and 9 regardless of severity. Owner to confirm (question 2).

### Task 3: Clean copy, reviewer run, usage-limit fallback

**Files:**
- Create: `herdr_engineering/ship/review.py`
- Test: `tests/ship/test_review.py`; `tests/ship/test_real_claude.py` (marker `integration`)

**Interfaces:**
- Consumes: `reviewer.claude_argv`, `reviewer.VERDICT_SCHEMA`, `reviewer.is_usage_limit`, `reviewer.run_reviewer`, `reviewer.CHILD_ENV_KEYS`, `reviewer.OUTPUT_MAX`, `reviewer.instructions`, `reviewer.untrusted` (ruling, 2026-12-02) (shared with the script, not copied).
- `review.py` holds the constants `MAX_TURNS: int` and `SYSTEM: str` (the `system` prompt), and maps the `claude` prefix to `reviewer.claude_argv(command=claude[-1], wrapper=claude[:-1], model="opus", system=SYSTEM, max_turns=MAX_TURNS)` (ruling, 2026-12-02).
- Produces:
  - `class ReviewerFailed(Exception)`; the usage-limit case is the existing `reviewer.UsageLimit` (ruling, 2026-12-02) (raised when `is_usage_limit` is true; `review.py` catches it for the fallback)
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
- [ ] **Step 3: Implement** the signatures. Move `run_reviewer` (`always-on-review.py:1084`), `CHILD_ENV_KEYS` (line 74) and `OUTPUT_MAX` (line 77) into `reviewer.py` and import them in both places; do not copy them (ruling, 2026-12-02) (scrubbed env, own process group killed whole on the time cap, output cap 8,000,000). Algorithm that the signatures do not determine: run Opus; if `is_usage_limit(...)` and `codex` is not None run Codex read-only with the same instructions and schema, else raise; never fall back on any other failure. Prompt text: `instructions()`/`untrusted()` (`always-on-review.py:939-983`) move to `reviewer.py` and the script imports them (ruling, 2026-12-02) (the diff and commit log go in the message, fenced as untrusted). This touches the server script earlier than Group B; the existing script tests must stay green.
- [ ] **Step 4: Usage-limit signal (ruling, 2026-12-02).** The signal is known: `reviewer.USAGE_LIMIT_RE`/`UsageLimit` from Task 2. Confirm the regex against one real message only if an existing log has one; do not provoke a limit. The Codex fallback ships on (default `codex=("codex",)`), unless the owner objects (question 5).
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
  - `def read_pushed(repo: Path, branch: str) -> str | None`; `def write_pushed(repo: Path, branch: str, sha: str) -> None` (the last SHA `ship` pushed, in `<store>/pushed.json` keyed by branch) (ruling, 2026-12-02)
  - `Approval.report_path` is the path of `<store>/reports/<sha>.md`, written by Task 6 (ruling, 2026-12-02)

- [ ] **Step 1: Write the failing tests** (real repo via `make_repo`)
  - `test_approval_roundtrip_and_other_sha_is_absent`.
  - `test_worktrees_share_the_store`: write from the main checkout, read from `git worktree add` copy.
  - `test_rounds_count_and_reset_on_clean_approval`.
  - `test_pushed_sha_roundtrip_per_branch` (ruling, 2026-12-02).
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
  - Reuse (ruling, 2026-12-02): `GhClient` reuses the script's `ai.Gh` wrappers (`statuses`, `comments`, status posting) where their interface fits; only what `ai.Gh` lacks (`open_or_update_pr`, `post_report_comment`, `login`) is new. No parallel copy of the `gh api` wrappers.

- [ ] **Step 1: Write the failing tests.** `test_block_roundtrip`; `test_parse_ignores_free_text_and_malformed_blocks` (a comment that says "approved for abcd..." without the block, a block with an extra key, a 39-character SHA); `test_a_second_block_in_prose_cannot_override`: only a block at the start of the comment counts (call). Client tests need a GitHub boundary: write them against the injected `gh` command prefix and mark them per question 1; plus `tests/ship/test_real_gh.py` (`integration`) against the owner's throwaway repo, same pattern as `tests/ci_review/test_real_gh.py`.
- [ ] **Step 2: Run** `python -m pytest tests/ship/test_local_result.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** both modules.
- [ ] **Step 4: Run** the same command plus `tests/ship/test_github_client.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: machine-readable local result and gh client`.

### Task 6: `herdr-eng ship`, the review loop (no network)

**Files:**
- Create: `herdr_engineering/ship/command.py`
- Modify: `herdr_engineering/cli.py` (subparser `ship`, flags `--wip`, `--base`, `--claude-cmd`, `--codex-cmd`, `--gh-cmd` (the last three are the injection points, hidden in help; call), handler `_cmd_ship`; the three `--*-cmd` flags are parsed with `shlex.split` into `Sequence[str]` (ruling, 2026-12-02))
- Test: `tests/ship/test_ship_command.py` (real git repos with a real bare `origin`, CLI via `python -m herdr_engineering.cli ship`)

**Interfaces:**
- Consumes: Tasks 1-5.
- Produces:
  - `class ShipExit(IntEnum): OK = 0; REFUSED = 1; FINDINGS = 2; REVIEWER_FAILED = 3; ROUND_LIMIT = 4; PUBLISH_FAILED = 5` (call: exit codes are not in the design; skills read them)
  - `def run_ship(repo: Path, *, wip: bool, base: str | None, claude: Sequence[str], codex: Sequence[str] | None, gh: Sequence[str], out: TextIO) -> ShipExit` (ruling, 2026-12-02): gains `base`; `gh` is accepted but unused until Task 7 (this task makes no network call). `_cmd_ship` passes `--base` through and splits the flags with `shlex.split`
  - `def refusal(repo: Path) -> str | None` (reason or None): default branch, dirty tree (`git status --porcelain` non-empty), no GitHub remote. A GitHub remote is the raw `git config remote.origin.url` matching `github.com[:/]<owner>/<repo>` (ruling, 2026-12-02); tests set `url.<bare path>.insteadOf=https://github.com/o/r.git` so the raw URL stays GitHub while pushes land in the real bare repo.
  - Report file (ruling, 2026-12-02): for every review (approve and block) `run_ship` writes `<store>/reports/<sha>.md` and prints its path on stdout; `Approval.report_path` points at it. Task 7's PR body and autospec Task A3 read this path.

- [ ] **Step 1: Write the failing tests**
  - `test_refuses_on_default_branch_dirty_tree_and_without_github_remote` (three repos; the GitHub-remote case uses `url.<bare>.insteadOf` as above; exit 1, message names the reason, reviewer script log absent).
  - `test_finding_prints_findings_and_exits_2_without_approval`: reviewer returns one finding; exit 2, stdout lists file, line, why; `read_approval` is None; `rounds_used == 1`.
  - `test_clean_review_writes_approval_for_exact_head`: `run_ship(...) == ShipExit.OK`, the approval record exists for the head SHA with `read_approval(repo, head).reviewer == "opus"`, rounds reset (ruling, 2026-12-02).
  - `test_report_file_is_written_and_its_path_printed` (ruling, 2026-12-02): for a finding run and a clean run, `<store>/reports/<sha>.md` exists and its path is in stdout.
  - `test_sixth_round_stops_with_owner_message`: five finding runs, the sixth exits 4 without running the reviewer (its log has five entries) and prints that the owner must be told.
  - `test_codex_fallback_is_marked_in_output_and_record`: output contains `Codex fallback: Opus out of usage`; `Approval.reviewer == "codex-fallback"`.
- [ ] **Step 2: Run** `python -m pytest tests/ship/test_ship_command.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `refusal` and the review half of `run_ship` (resolve head with `git rev-parse HEAD`, base from `origin/HEAD` or `--base`, call `review_commit`, record round or approval); the publish half is Task 7, so `run_ship` returns `OK` after approval here and a later task extends it. Register the subcommand in `cli.py` next to `workflow`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat: herdr-eng ship runs the local Opus review`.

### Task 7: `ship` publishes: push by SHA, pull request, local result, `--wip`

**Files:**
- Modify: `herdr_engineering/ship/command.py`, `herdr_engineering/ship/approval.py` (uses `read_pushed`/`write_pushed` from Task 4; listed (ruling, 2026-12-02)), `tests/ship/test_ship_command.py` (Task 6 tests updated, see step 3)
- Test: `tests/ship/test_ship_publish.py`

**Interfaces:**
- Consumes: `approval.read_approval`, `GhClient`, `format_block`.
- Produces: `def push_approved(repo: Path, branch: str, sha: str, last_pushed: str | None) -> None` (`git push origin <sha>:refs/heads/<branch>`; with `last_pushed` set, adds `--force-with-lease=<branch>:<last_pushed>`; the last pushed SHA comes from `approval.read_pushed` and is recorded with `approval.write_pushed` after a successful push (ruling, 2026-12-02)).

- [ ] **Step 1: Write the failing tests** (real bare origin; `gh` stand-in per question 1)
  - `test_later_commit_does_not_ride_along` (Review Focus 4): approve commit A, create commit B before the push step (a script hook between review and push simulating a racing commit, or run `push_approved` directly with A while HEAD is B); the origin branch tip is A.
  - `test_amend_pushes_with_lease_and_never_overwrites_a_foreign_push`: another clone pushes to the branch; `ship` fails with exit 5 and the foreign commit is intact.
  - `test_wip_pushes_without_review_and_posts_nothing`: reviewer log absent, gh log absent, origin has the commit, no approval record.
  - `test_publish_posts_status_and_report_comment_for_the_head`: gh log shows one `Opus local review` `success` status on the head SHA and a comment whose block parses to the head SHA, `opus`, round.
  - `test_findings_post_nothing_and_push_nothing`.
- [ ] **Step 2: Run** `python -m pytest tests/ship/test_ship_publish.py -q`. Expected: FAIL.
- [ ] **Step 3: Update Task 6's tests (ruling, 2026-12-02).** Once `run_ship` pushes and calls `gh`, `test_clean_review_writes_approval_for_exact_head` and `test_codex_fallback_is_marked_in_output_and_record` must pass `--gh-cmd` (the recording `gh` per question 1) and use a real bare `origin` reachable through the GitHub-URL rewrite of Task 6.
- [ ] **Step 3b: Implement** `push_approved` and the publish half: order is approval record, push, open or update the pull request (title from the branch's last commit subject, body links the report; (call)), post status, post comment. `--wip` skips everything after the push and sets `HERDR_SHIP_WIP=1` in the push environment (Task 13 reads it).
- [ ] **Step 4: Run** the same command and `tests/ship`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: ship pushes the approved SHA and posts the local result`.

## Group B: server script behind the config switch

### Task 8: `mode` and the base-branch config read (Review Focus 1)

**Files:**
- Modify: `deploy/ci-review/always-on-review.py` (`review_tier` at 2223 reads the config after `pr = gh.pr(...)` at 2248 and before `needs_review`; `glob_regex` at 1659 and `risky_paths` at 1680 delegate to `ship/pipeline_config.py`)
- Test: `tests/ci_review/test_always_on_review_pipeline.py` (same fixtures as `test_always_on_review.py`: real temp git origin, PR head under `refs/pull/N/head`)

**Interfaces:**
- Consumes: `pipeline_config.read_pipeline_config(repo, ref)`, `Mode`.
- Produces in the script: `def pipeline_for(cfg: dict, gh, repo: str, base_ref: str) -> PipelineConfig | None` (ruling, 2026-12-02) (parses the `gh api contents?ref=<base>` payload with `parse_pipeline_config`) (None = not enrolled = today's behaviour); the existing host config key `risky.globs` (default at line 105, validated by `_check_risky`) stays as the fallback for repositories without a pipeline file.

- [ ] **Step 1: Write the failing tests**
  - `test_mode_off_or_absent_file_keeps_todays_behaviour`: same statuses as the existing tests.
  - `test_pipeline_file_is_read_from_base_not_head`: the base branch has `mode: on`; the PR head commit rewrites the file to `mode: off` and `risky_globs: []` and `trusted_logins: [mallory]`; the script still decides under the base file (assert via the status it posts and the log line).
  - `test_invalid_pipeline_file_refuses_and_posts_nothing`.
- [ ] **Step 2: Run** `python -m pytest tests/ci_review/test_always_on_review_pipeline.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `pipeline_for` (ruling, 2026-12-02): read the base-branch file with `gh api repos/{o}/{r}/contents/.herdr/pipeline.yaml?ref=<base>` (base64 `content`, 404 = not enrolled) before `needs_review` is called; the clone is made later, inside `_run` (`clone_for_review`), so it is not used for this read. Cost: one extra API call per PR. `pipeline_for` then takes the `gh` wrapper and the base ref instead of a clone path; replace the script's own `glob_regex`/`risky_paths` bodies with the shared matcher, keeping the names (existing tests call them).
- [ ] **Step 4: Run** the new file and `python -m pytest tests/ci_review/test_always_on_review.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: server review reads .herdr/pipeline.yaml from the base branch`.

### Task 9: Local-result check; the script is the sole poster of `Opus agent review` (Review Focus 2 and 3)

**Files:**
- Modify: `deploy/ci-review/always-on-review.py` (`needs_review` at 2030, `review_tier` at 2223 where `needs_review` is called at 2258 and the existing `gates.wait_for_green` wait follows at about 2266, `post_status` at 853, `decide` at 720)
- Test: `tests/ci_review/test_always_on_review_pipeline.py`

**Interfaces:**
- Consumes: `local_result.parse_block`, `LOCAL_CONTEXT`, `Mode`.
- Produces: `def local_result_state(statuses: list[dict], comments: list[dict], sha: str, trusted: Sequence[str]) -> tuple[Literal["ok", "missing", "invalid"], str]` (reason text for the status description).
  Rules (mode `on`; until Task 10 lands, `success` is posted only when `risky_paths` is empty and risky heads fall through to the existing review path (ruling, 2026-12-02)): `ok` only when a status named `Opus local review` is `success` on `sha` with `creator.login` in `trusted`, and a comment by a trusted login carries a block with `head_sha == sha`, `verdict == "approve"`. `missing` = no such status yet; `invalid` = present but fails a rule.
  Posting: `ok` -> `Opus agent review` `success` (description names `codex-fallback` when the block says so); `invalid` -> `failure` with the reason; `missing` -> post nothing (call: the design says "failure (or pending while missing)"; posting nothing avoids the 120-minute stale-pending claim in `needs_review`, line 2030).
  Mode `shadow`: compute and put "would post: ..." in a PR comment, post the status as today, never merge. In `on`, `decide` is strict: any finding of any severity, and any dropped or downgraded finding, makes `failure` (owner: any finding blocks; today `decide` lets notes through and drops blockers that cite no file of the PR, lines 720-750).

- [ ] **Step 1: Write the failing tests**
  - `test_untrusted_stale_and_forged_local_results_never_count` (Review Focus 2), parametrized: comment without block; block for the previous head SHA; right block posted by an untrusted login; status by an untrusted creator; verdict `block`; a block quoted inside a longer comment by an untrusted author. Each: no `success` posted.
  - `test_missing_local_result_is_recomputed_on_next_pass` (Review Focus 3): first pass with no local status posts nothing (gh log has no `Opus agent review` write); add the local result; the second `review` call, with no force flag and no clock change, posts `success`.
  - `test_clean_local_result_posts_success_for_non_risky_without_running_the_reviewer` (reviewer script log absent).
  - `test_strict_decide_any_finding_blocks_in_mode_on_but_not_in_mode_off`.
  - `test_shadow_posts_comment_and_never_merges`.
  - `test_risky_head_gets_no_success_from_local_result_alone` (ruling, 2026-12-02).
- [ ] **Step 2: Run** `python -m pytest tests/ci_review/test_always_on_review_pipeline.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `local_result_state` and wire it in `review_tier` after the `needs_review` check and the gates wait (so a local result is only read once the other gates are green) and before the reviewer is made; `needs_review` unchanged for mode `off`. (call, refreshed 2026-12-02) The `Opus agent review` status may now be posted by a GitHub App (`status_app`); that does not change this task, since only the `Opus local review` status creator is checked against `trusted_logins`.
- [ ] **Step 4: Run** the same command and `tests/ci_review`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: Opus agent review needs a trusted local result when mode is on`.

### Task 10: Review only risky changes; drop the second Codex review

**Files:**
- Modify: `deploy/ci-review/always-on-review.py` (`_run` risky block at 2433-2490 including `remembered_opus` at 2328 and the `codex_review` call at 2475, `codex_budget_left` 1793, `codex_review` 1801, `CodexBackend` 1730, `risky` defaults line 105 and `_check_risky` 389), `deploy/ci-review/always-on-review.example.yaml` (the `risky:` block and its comment, lines 111-130), `docs/operations/independent-ai-review.md` (call, refreshed 2026-12-02: `per-pr-opus-review.md` was deleted in #932)
- Test: `tests/ci_review/test_always_on_review_pipeline.py`; the existing risky/codex tests in `tests/ci_review/test_always_on_review.py` that assert a second Codex review are NOT edited or deleted (ruling, 2026-12-02) (mode `off` keeps that path, so they must stay green unchanged); add mode-`on` variants of them in `test_always_on_review_pipeline.py` instead (the tests in question: `test_a_risky_pr_needs_both_verdicts_then_posts_success` at 917, `test_a_codex_block_posts_failure_with_its_finding`, `test_codex_that_cannot_run_leaves_the_status_pending`, the Codex budget tests from 1011 to 1048, and `test_a_file_moved_out_of_a_risky_path_still_counts` at 1079)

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
- Modify: `deploy/ci-review/always-on-review.py` (new `merge_when_green`, called at the end of a pass in mode `on`, and by `poll` for every open enrolled PR whose head already has `Opus agent review` `success`, independent of `needs_review` (ruling, 2026-12-02))
- Test: `tests/ci_review/test_always_on_review_merge.py`

**Interfaces:**
- Consumes: `gate_states` at 2003, `gates_green` at 2018 (it takes the host config's `gates.required`/`gates.when_present`; (call, refreshed 2026-12-02) use those as the fallback when the ruleset read fails or is not permitted).
- Produces: `def required_checks(gh, repo: str, branch: str) -> list[str]` (from the ruleset through the API, settled point 2); `def merge_when_green(cfg: dict, gh, repo: str, n: int, sha: str) -> Literal["merged", "waiting", "refused"]`. It merges only when `Opus agent review` is `success` on `sha` and every required check is `success` (`gates_green` semantics: neutral or skipped is not green), never a draft, with `gh pr merge <n> --squash --delete-branch --match-head-commit <sha>`.

- [ ] **Step 1: Write the failing tests:** `test_merge_refused_when_head_moved` (the head advances between the check and the merge call: the merge command carries the old SHA, GitHub-side refusal is surfaced as `refused`, not an exception, and nothing else is posted); `test_draft_pr_is_never_merged`; `test_one_pending_required_check_waits`; `test_mode_shadow_never_merges`; `test_merge_uses_exact_flags` (assert the argv recorded at the process boundary); `test_poll_retries_merge_for_head_with_success_status` (ruling, 2026-12-02) (a head that already has `success` and whose earlier merge was `waiting` or `refused` is merged on a later `poll` pass, without `needs_review` returning true). `test_mode_shadow_never_merges` is the one shadow-never-merges assertion in the plan; Task 9's shadow test asserts only the comment. Boundary per question 1.
- [ ] **Step 2: Run** `python -m pytest tests/ci_review/test_always_on_review_merge.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the two functions; no GitHub auto-merge, no `--admin`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat: the review host merges when every required check is green`.

### Task 12: Merge cadence after the other gates (call, refreshed 2026-12-02)

Structural change: the Woodpecker `opus-review` workflow, `scripts/ci/opus-review.sh` and `tests/ci_review/test_per_pr_opus_review.py` were deleted in #932 (it needed a review-host agent that was never installed); the `herdr-always-on-review` systemd timer is now the only path that posts `Opus agent review`, and it will be the only merger. The old Task 12 (new Woodpecker workflow plus `--merge-only` wrapper flag) cannot run: a Woodpecker agent cannot reach the review host's token and `claude`. The need is unchanged: other gates finish after the pull request event, so merging would otherwise wait for the next timer run. Mitigation that already exists: `review_tier` waits for `gates.required` to be green before it reviews (about line 2266), so a pass that posts `Opus agent review` also sees the other gates green and calls `merge_when_green` in the same pass. What is left is the cadence of the timer.

**Files:**
- Modify: `deploy/ci-review/herdr-always-on-review.timer` (`OnUnitActiveSec=1h` today; propose 5 min, `RandomizedDelaySec` kept), `deploy/ci-review/README.md`, `docs/operations/independent-ai-review.md` (one paragraph on merge latency)
- Test: `tests/ci_review/test_always_on_review_merge.py` (add `test_timer_interval_is_short_enough_for_merging`: parse the unit file as INI and assert `OnUnitActiveSec` is at most 10 minutes)

**Interfaces:** Produces only the timer change. A shorter interval is safe because `poll` is idempotent, takes the PR lock and the host slot, and a head with a terminal status is not reviewed again (`deploy/ci-review/README.md`); it does cost one `gh` listing per enrolled repository per run.

- [ ] **Step 1: Write the failing test** above.
- [ ] **Step 2: Run** `python -m pytest tests/ci_review/test_always_on_review_merge.py -q -k timer`. Expected: FAIL (1h).
- [ ] **Step 3: Implement** the timer and the two doc edits. If the owner prefers sweep-only latency (open question 8), drop this task; nothing else depends on it. Hosts that override the interval keep their override (the unit header says so).
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `ci: review timer runs every five minutes so merges follow green gates`.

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
- Modify: `herdr_engineering/workflow_hooks.py` (`REMINDER`, lines 38-48: line 39 "Delegate ... reviews ... to sonnet subagents", line 41 "Ship via branch -> PR -> review -> CI green -> ready", line 43 "Push your own work branches and open PRs yourself; never push main, never force-push or push someone else's branch"), `herdr_engineering/session_summary.py` (`SKILLS` at line 27, `_source` at line 32), `pyproject.toml` package data (the `skill_data/<skill>/*.md` and `skill_data/<skill>/adapters/*.md` pairs at lines 72-74: add `ship`), `tests/test_workflow_hooks.py` (needle list at line 174), `tests/test_session_summary.py`, `tests/test_herdr_join_skill.py`
- Create: `herdr_engineering/skill_data/ship/SKILL.md`, `herdr_engineering/skill_data/ship/adapters/opencode-ship.md`, symlink `skills/ship -> ../herdr_engineering/skill_data/ship` (same shape as `skills/handoff`)

**Interfaces:** Consumes: the exit codes of Task 6. Produces: reminder text that keeps the `sonnet` word (delegation) and says reviews and merges go through `herdr-eng ship`; the skill is installed by `herdr-eng summary install`, as `summary`, `handoff` and `herdr-join` are (the old plan's Task 13 reached the same mechanism). (call, refreshed 2026-12-02) The `PreCompact` reminder is gone from the hooks module; there is no second message to update.

- [ ] **Step 1: Write the failing tests:** in `tests/test_workflow_hooks.py` update the needles (the tuple is now `"sonnet", "verify", "never push main", "never force-push", "/tmp", "woodpecker"`: keep them and add `"herdr-eng ship"`; the push line is reworded, not removed, so `never push main` and `never force-push` stay in it) and add `test_reminder_does_not_tell_sessions_to_review_with_subagents` (no `reviews`/`review` next to `subagents`); keep the existing `<= 15` lines check (the reminder is 11 lines now; the added line must keep it within 15) and `test_reminder_does_not_mention_handoff` (the new text must not use the word `handoff`). In `tests/test_session_summary.py`: `ship` in `SKILLS`; install, verify and uninstall create and remove the links in a scratch `--home` under `tmp_path`; a foreign file is not overwritten. New `test_ship_skill_text`: contains `herdr-eng ship`, the five exit codes, `5 rounds`, `Codex fallback`, and no `--skip-review`; `len(body) < 4000` (no logic of its own). `test_skills_ship_is_a_symlink`.
- [ ] **Step 2: Run** `python -m pytest tests/test_workflow_hooks.py tests/test_session_summary.py tests/test_herdr_join_skill.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the edits. Skill content in this order: run `herdr-eng ship` when work is committed; on exit 2 fix every finding and run again (fresh reviewer each time); exit 4: stop and tell the owner; exit 3 and 5: report, do not retry in a loop; never merge by hand, CI merges; Codex marking is reported in the final message.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat: reminder and ship skill point to herdr-eng ship`. Do not run `summary install` against the real home.

## Group E: switch on in herdr-engineering

Order is fixed by the design: release and reinstall `ship` on the hosts first (`AGENTS.md`, "Installed copy": `scripts/install.sh`), then `off` -> `shadow` -> `on`.

### Task 15: Narrow the push rule in `AGENTS.md`; pin the guard (call, refreshed 2026-12-02)

Structural change: on current main the guard no longer asks about plain pushes. `workflow_guard._check_push` (line 261) returns `("ask", HERDR_REASON)` for a herdr-engineering push only when the push is destructive (force, `--force-with-lease`, delete, mirror, prune, a `+` or `:dst` refspec, a glob); `HERDR_REASON` now reads "force or destructive push to herdr-engineering needs explicit user approval"; main/master pushes still `("deny", MAIN_REASON)`; the one-shot token (`_consume_token`, line 51) only releases a destructive ask. Existing tests already pin this (`test_plain_herdr_engineering_push_allowed`, `test_force_or_destructive_herdr_engineering_push_denied`, `test_plain_herdr_push_does_not_consume_token`). So `git push origin <sha>:refs/heads/<branch>` from a session needs no token and no guard change, and `ship`'s own pushes are invisible to the guard as before. The design's guard change is therefore dropped; only the repository rule text and regression tests remain. `AGENTS.md` also changed: its first "Pushing" bullet now says to push work branches and open PRs autonomously (never push to `main`, never force-push someone else's branch), and a fourth bullet says to arm `gh pr merge --auto --squash` after opening a PR.

**Files:**
- Create: `tests/ship/test_enrolment.py` (listed here (ruling, 2026-12-02); Task 16 appends to it)
- Modify: `AGENTS.md` (the first and fourth "Pushing" bullets), `tests/test_workflow_guard.py` (new tests only; `herdr_engineering/workflow_guard.py` is not changed)

**Interfaces:**
- Consumes: nothing from `approval`.
- Produces: `AGENTS.md` text that makes `herdr-eng ship` the way to push and open a pull request once the repository is enrolled at `mode: on`, and removes the instruction to arm GitHub auto-merge there (CI is the only merger; Global Constraints, no GitHub auto-merge); guard behaviour pinned by tests: an exact `<40-hex sha>:refs/heads/<feature>` push is not asked about, the same refspec with `--force-with-lease` still asks, main/master still deny.

- [ ] **Step 1: Write the failing tests** (style of the existing file: `bash(cmd, cwd)` through the real CLI hook, `make_repo(path, origin=...herdr-engineering...)`): `test_exact_sha_refspec_push_to_feature_branch_needs_no_token` (likely already green: that is the point, it pins the behaviour `ship`'s documented command relies on); `test_exact_sha_refspec_with_force_with_lease_still_asks`; `test_exact_sha_refspec_to_main_is_still_denied`; `test_herdr_eng_ship_command_is_not_blocked` (a Bash payload `herdr-eng ship` returns no decision). Add `test_agents_md_push_rule_points_to_ship` in `tests/ship/test_enrolment.py`: `AGENTS.md` contains `herdr-eng ship`, and asserts the absence of the instruction `gh pr merge --auto` outside the "Elsewhere" clause, not of the phrase `arm auto-merge` (ruling, 2026-12-02) (the new bullet itself says "never arm auto-merge").
- [ ] **Step 2: Run** `python -m pytest tests/test_workflow_guard.py -q -k "exact_sha or ship"` and `python -m pytest tests/ship/test_enrolment.py -q -k agents_md`. Expected: the AGENTS.md test FAILS; the guard tests may already pass.
- [ ] **Step 3: Implement** the `AGENTS.md` edit. Replace the first bullet with: "Push your work branches and open PRs from them autonomously; never push to `main`, never force-push a branch someone else owns. In a repository with `.herdr/pipeline.yaml` at `mode: on`, do it through `herdr-eng ship` (it reviews with Opus, pushes the approved head and opens the PR); CI is the only merger." Replace the fourth bullet with: "Where `.herdr/pipeline.yaml` is at `mode: on`, never arm auto-merge or run `gh pr merge`: CI merges after its checks. Elsewhere, after opening a PR, arm `gh pr merge --auto --squash`." Keep the other bullets. This edit is committed in Task 16's enrolment commit if the owner wants it to land only with `mode: on`; by default it lands here.
- [ ] **Step 4: Run** `python -m pytest tests/test_workflow_guard.py tests/test_workflow_hooks.py tests/ship/test_enrolment.py -q `, no `-k` deselect (ruling, 2026-12-02). Expected: PASS (the old guard tests unchanged).
- [ ] **Step 5: Commit** `docs: AGENTS.md points pushes and merges at herdr-eng ship; guard behaviour pinned`.

### Task 16: Enrol herdr-engineering (owner-gated per step)

**Files:**
- Create: `.herdr/pipeline.yaml`
- Modify: `docs/operations/unified-pipeline.md`, `docs/operations/independent-ai-review.md` (call, refreshed 2026-12-02: replaces the deleted `per-pr-opus-review.md`), `docs/ci-and-reviews.md` (line 30 mentions `gh pr merge --auto --squash`), `CHANGELOG.md`
- Test: `tests/ship/test_enrolment.py`

**Interfaces:** Produces `.herdr/pipeline.yaml` committed with `mode: off`; `shadow` and `on` are separate commits, each after the owner's yes.

- [ ] **Step 1: Write the failing test:** `test_repo_pipeline_file_parses_and_defaults_are_the_design_list` (parse the committed file with `parse_pipeline_config`; assert `risky_globs` equals the Global Constraints list and `trusted_logins == ("berlinguyinca",)`).
- [ ] **Step 2: Run** `python -m pytest tests/ship/test_enrolment.py -q`. Expected: FAIL (file absent).
- [ ] **Step 3:** Commit the file with `mode: off`; write the runbook (creating `docs/operations/unified-pipeline.md` if Task 0 did not, since Task 0 is deferred (ruling, 2026-12-02); release, reinstall on hosts, set only `post: true` in the host config, with the trusted logins staying in `.herdr/pipeline.yaml` (ruling, 2026-12-02) and `post` confirmed as an existing host key, shadow, check one shadow pull request against expectations, then `on`; how to go back to `off`).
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

- [ ] **Step 1:** Write `@test`s with a stand-in-free setup: a real repo with the pipeline file and a recording `gh` on PATH (a stand-in executable, so this task waits for the owner's answer to question 1 (ruling, 2026-12-02)): `enrolled repo never receives gh pr merge --admin from any of the three scripts`; `non-enrolled repo behaves exactly as before` (existing tests still green). **Step 2:** run `bats tests/autospec-guarded-merge.bats tests/autospec-ship-flow.bats` (FAIL). **Step 3:** implement the guard at each merge site and edit the SKILL/prompt text. **Step 4:** run (PASS). **Step 5:** commit `feat: enrolled repositories ship through herdr-eng ship`.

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
3. **Strictness.** Today CI `decide` lets notes pass, drops findings that cite no file of the pull request and downgrades unverifiable blockers (`always-on-review.py:720-750`, `apply_evidence` at 636). The design says any finding blocks. Plan makes mode `on` strict (any finding of any kind blocks) and leaves mode `off` as is. Yes?
4. **Merge token check (Task 0)** needs a throwaway repository and a yes, and decides whether Group B may start.
5. **Usage-limit signal (ruling, 2026-12-02).** Reuse the script's existing `USAGE_LIMIT_RE`/`UsageLimit` (moved into `reviewer.py` in Task 2); the signal is known and nothing is provoked. The Codex fallback ships on unless the owner objects; cost: it fires on a regex that may miss new wording.
6. **Enrolment steps (Task 16):** release plus reinstall, `shadow`, `on` are each an owner go.
7. **Autospec pull request:** separate repository, own review; open it only on the owner's ask.
8. **Merge cadence (ruling, 2026-12-02).** There is no Woodpecker workflow any more (deleted in #932); the merge trigger is the timer cadence of Task 12 (proposed 5 minutes instead of 1 hour). Accept 5 minutes, or keep the one-hour sweep?
9. **`--skip-review` in `merge-it` (Task G1):** removed in the proposed diff (call).
10. **Default trusted login** `berlinguyinca` (call): correct?

## Where the code contradicts the design or the fact-check

- `claude_argv` is in `deploy/ci-review/always-on-review.py` at line 984 (body 984-994, called from `ClaudeBackend.argv` at line 1127). The fact-check could not find it; the old scout was right.
- The script's verdict schema and `decide` differ from the design (questions 2 and 3). The design says "verdict format as in the old design" and "any finding blocks"; the script today lets notes and dropped findings through.
- `needs_review` (line 2030) treats a `pending` status as another run's claim for 120 minutes; the design's "pending while the local result is missing" would stall a head that way. Plan posts nothing while the local result is missing (Task 9).
- The design's `workflow_guard.py` change does not apply: the PreToolUse guard sees only the session's own Bash command, `ship` pushes from inside its own process, and since the rebase the guard only asks about destructive pushes, so a plain `<sha>:refs/heads/<branch>` push already needs no token (Task 15, refreshed 2026-12-02).
- Risky-list location: the design puts it in the repository's pipeline file, but a file read from the pull request head could be edited by the pull request. The plan reads it from the base branch (Review Focus 1, Task 8). The design does not say this.
- The script has a host-config risky list (`risky.globs`, line 105) and a second-reviewer Codex path; both remain for `off` repositories until cut-over.
- The fact-check says the repository has no merge step and no hooks: still true on current main (no `ship` command in `cli.py`, no merge call in the script). The Woodpecker `opus-review.yaml` it names no longer exists (deleted in #932); the systemd timer posts the status.
- `tests/test_workflow_hooks.py:174` asserts `sonnet`, `never push main`, `never force-push` and others in the reminder; Task 14 keeps them and adds `herdr-eng ship` (the old `never push herdr-engineering` needle no longer exists).

## Self-review

- **Spec coverage:** flow steps 1-7 -> Tasks 6-7 (local), 8-12 (CI; Task 12 is now the timer cadence); `ship` details (refusals, clean copy, reviewer, round limit, Codex, SHA push, `--wip`) -> 3, 4, 6, 7; approval record -> 4; pre-push hook -> 13; CI risky detection, sole poster, merge, no auto-merge -> 8-12; autospec -> Group F; reminder and skill -> 14; constraints (AGENTS.md, installed copy, cut-over) -> 15, 16 (guard change dropped, Task 15); builder-check points 1-7 -> Tasks 5/9 (1), 11 and 0 (2), 8/16 (3, 5), 10 (4), 4 (6), 7 (7); owner-gated files -> G1; delivery order matches the design's suggested order (A, B, C, D, E, F, G).
- **Step scan:** every code step names file, signature and pinned values; no function bodies; the two algorithms the signatures do not determine (fallback, round reset) are described in one line each.
- **Type consistency:** `LocalResult`, `Approval`, `PipelineConfig`, `Mode`, `ShipExit`, `ReviewOutcome` are used with the same names where consumed. `risky_paths` takes `(globs, paths)` in the new module while the script's `risky_paths(cfg, files)` keeps its signature and delegates (Task 8).
- **Review Focus:** five lines, each with a named test in its task.
- **Proportion:** the spec is about 300 lines; this plan is longer because it lists test names and paths, but carries no function bodies.
- **Numbering:** Tasks 0-16 run in delivery order, then A1-A3 (autospec) and G1 (owner diffs).

## Refresh against current main (call, refreshed 2026-12-02)

Written against base 0b2a6519; refreshed after a rebase onto origin/main (77 commits later). Structural conflicts and what changed:

- **Woodpecker `opus-review` is gone** (#932): `.woodpecker/opus-review.yaml`, `scripts/ci/opus-review.sh`, `docs/operations/per-pr-opus-review.md`, `tests/ci_review/test_per_pr_opus_review.py` no longer exist. Task 12 is rewritten to a timer-cadence change; Task 10 and Task 16 cite `docs/operations/independent-ai-review.md` instead.
- **The guard no longer asks about plain pushes** (only destructive ones); `AGENTS.md` now allows autonomous push and PRs and tells agents to arm `gh pr merge --auto --squash`. Task 15 no longer changes `workflow_guard.py`; it narrows `AGENTS.md` (including the auto-merge bullet, which conflicts with "CI is the only merger") and pins the guard with tests.
- **Reminder text changed** (push line reworded, `PreCompact` message removed, handoff text removed). Task 14 needles updated.
- **Script grew** `status_app` (statuses posted as a GitHub App), a tier-1 ensemble, a `gates.wait_for_green` wait before the tier-2 review, and optional schema keys. Tasks 0, 9, 11 note the effect; the task set and decisions are unchanged.
- Not changed by the refresh: `cli.py` is still one module with `workflow` registered as `sub.add_parser("workflow", ...)` and a `_cmd_workflow` handler; `skills/<name>` symlinks and `skill_data/` layout; `tests/test_session_summary.py`, `tests/test_herdr_join_skill.py`; the autospec tasks (Group F) and Group G1, which live outside this repository and were not re-verified.
