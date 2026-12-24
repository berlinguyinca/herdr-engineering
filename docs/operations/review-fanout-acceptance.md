# Acceptance contract: always-on review fan-out to whiteale Slurm

> Historical. The fan-out was removed together with the polling reviewer it extended (#1093, #1202). The scripts and tests
> named below are no longer in the repository.

Source: owner request 2026-12-16 ("the reviewer should be running on the whiteale cluster as well, so they can scale";
"if we are out of usage, we don't shut everything down"). Owner: Gert.
Target: repo berlinguyinca/herdr-engineering, branch `feat/review-slurm-fanout`; repo metabolomics-us/fiehnlab-slurm-cluster,
branch `feat/review-workers-slurm`. Deploy: none in this change (owner enables; steps in
`docs/operations/independent-ai-review.md`, "Fan-out to whiteale").

(Kept here rather than in the root `ACCEPTANCE.md`, which belongs to another change on `main`.)

## Criteria

| # | Criterion | How it is verified | Status |
|---|---|---|---|
| A1 | One coordinator keeps exactly-once per (repo, PR, head, tier): no double review, no double post | `test_review_fanout.py::test_parallel_poll_reviews_each_head_once` (2 workers, 3 PRs, each head one claude run and one terminal status) | pass |
| A2 | Crash-safe claims with expiry: a coordinator that dies mid-job adopts the job on the next run; an expired claim is cancelled, not adopted | `test_a_live_claim_is_adopted_not_resubmitted`, `test_an_expired_claim_is_cancelled_and_resubmitted`, `test_an_adopted_job_is_booked_to_the_account_it_runs_on`, `test_a_claim_for_a_job_that_never_reached_the_cluster_is_resubmitted`, `test_a_busy_cluster_is_no_strike_against_the_pr` | pass (local, 2026-12-17) |
| A3 | Review execution fans out to Slurm jobs, N in parallel, each in its own scratch tree; results come back to the coordinator, which posts | `test_slurm_fanout_end_to_end` (real `review-worker.py`, real git push into a mirror over the forced-command gate, stand-in ssh/sbatch/squeue/claude at the process boundary); real whiteale jobs 18525, 18528+18529 (two at once) on partition `low`, kvm-node-1, via the real coordinator SlurmExecutor and a stand-in claude, 2026-12-16 | pass | |
| A4 | Isolation: the tree has no `.git`, symlinks are plain files, env is scrubbed, `HOME`/`CLAUDE_CONFIG_DIR` are private per job, never on the head node | `test_slurm_fanout_end_to_end` (cwd/HOME/CLAUDE_CONFIG_DIR under the job scratch, no `.git`, symlink is a file, env set), `test_slurm_job_refuses_the_head_node` | pass | |
| A5 | Credentials: the reviewer secret is read on the node from `~/.config/herdr-engineering/secrets/<NAME>` (0600), never in the job script, sbatch argv, slurm.out or result; only allowlisted names | `test_slurm_fanout_end_to_end` (token absent from ssh/sbatch logs, gh state, reviews.jsonl), `test_slurm_refuses_a_secret_the_cluster_does_not_allow` | pass | |
| A6 | Several accounts: one out of usage fails over to the next in the same review; a limited account is skipped for `usage.retry_minutes`; round-robin spreads load | `test_account_failover_in_one_review`, `test_slurm_usage_limit_fails_over_to_the_next_account`, `test_outage_status_alert_and_recovery` (retry_minutes), `test_round_robin_spreads_reviews_over_accounts` | pass | |
| A7 | API-key backend behind config: `kind: api_key` feeds ANTHROPIC_API_KEY only to that account's run, with a daily dollar cap; off unless configured | `test_api_key_account_gets_only_its_key_and_stops_at_its_daily_cap`, `test_bad_fanout_config_is_refused` (11 cases), `test_a_missing_secret_is_named_not_guessed` | pass | |
| A8 | Out of usage degrades: when every account is out, waiting heads get pending "Reviewer out of usage since ..., retrying", an alert row (and toast/command) once per outage, recovery alert once, waiting heads are reviewed as soon as quota returns; pipeline-on non-risky heads are still decided by the local result | `test_outage_status_alert_and_recovery`, `test_marked_out_accounts_start_no_reviewer_but_the_local_gate_and_codex_still_decide`, `test_always_on_review.py::test_a_usage_limit_is_not_run_and_not_a_cooldown_strike` (expectation changed on purpose: the owner asked for this status) | pass | |
| A9 | Observability: one summary line per poll run with queue length, oldest wait, workers busy, accounts available; also `poll.jsonl` | `test_parallel_poll_reviews_each_head_once` (summary line and poll.jsonl), `test_marked_out_accounts_start_no_reviewer_but_the_local_gate_and_codex_still_decide` (account state in poll.jsonl) | pass | |
| A10 | Default config behaves as before | the whole `tests/ci_review` suite passes; one expectation changed (A8) | pass (macOS: the Linux-only `/proc` test fails on main too) | |
| A11 | whiteale side reproducible from Ansible: claude pinned by version + sha256, worker pinned by commit + sha256, config, forced-command key, gc cron, secrets from the vault with no_log, head never runs reviews | fiehnlab-slurm-cluster `scripts/test-review-workers.sh` PASS; `ops/ci/woodpecker-gates.sh` on macOS: the new test passes, 2 unrelated tests fail the same way off Linux; CI decides | pass locally | |
| A12 | Docs: `docs/operations/independent-ai-review.md` and the example config describe fan-out, accounts, outage and enable steps | review of the diff | pass | |
| D1 | Compiles | `python -m py_compile` on the changed scripts; worker parses as Python 3.9 (`ast.parse(feature_version=(3, 9))` test) | pass | |
| D2 | All local tests pass | `uv run --extra dev pytest tests/ci_review -n 8` after the last change, 0 failures | see the PR | |
| D3 | CI green | Woodpecker on both PRs after the last push | see the PR | |

## Invariants

- Never deploy or enable anything live without owner approval; report the enable steps.
- whiteale is the permanent primary CI cluster; review jobs use partition `low` like CI; never on the head (head = failover only); always pass `--mem`.
- Nothing Docker on bigmac. All whiteale state reproducible from fiehnlab-slurm-cluster; no secrets or new private hostnames in that repo (origin is public).
- Secrets: 0600 files at `~/.config/herdr-engineering/secrets/<NAME>`, used by name; never printed, logged or put on a command line.
- No mocks of the code under test; stand-ins only for external processes (gh, ssh, sbatch, claude). Never change test expectations to pass.
- `herdr-eng ship`; never merge by hand, never force-push; CI merges herdr-engineering on green. Changelog via `changelog.d/` fragment.
- Never guess interfaces: claude env names (CLAUDE_CODE_OAUTH_TOKEN, ANTHROPIC_API_KEY, CLAUDE_CONFIG_DIR) and the download URL/manifest come from the claude binary and `claude.ai/install.sh`.

## Out of scope

- Moving the coordinator off bender (it stays; see the docs for why). A ci.mcp view (only the `poll.jsonl` source is added).
- Choosing which fallback (second subscription, API key, Codex) is enabled: owner decision.
