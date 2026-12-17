### Feature: always-on review scales out to whiteale Slurm, fails over between reviewer accounts, and says when it is out of usage

- Why: one host (bender) and one Claude account reviewed every fleet PR, about 10 an hour; when the account ran out
  (2026-12-07..08, 12-13..15) no review was posted and every repo's merges stalled behind a silent pending status.
- `accounts:` (login, `oauth_token` from `claude setup-token`, `api_key` with `daily_budget_usd`): a usage limit on one
  account moves the same review to the next (`usage.strategy` failover or round_robin, `usage.retry_minutes`).
- `executor:` `workers: N` parallel reviews per poll; `kind: slurm` runs each reviewer run as a Slurm job on whiteale
  through the forced-command gate `deploy/ci-review/review-worker.py` (partition `low`, never the head, own scratch
  tree, secret read by NAME on the node), with crash-safe job claims the next run adopts.
- When every account is out, waiting heads get "Reviewer out of usage since ..., retrying", an alert row
  (`alerts.jsonl`, optional herdr toast / command) is raised once per outage and on recovery, and pipeline-on heads that
  need no reviewer are still decided by the local result.
- One summary line per poll (`poll.jsonl`): heads in scope, oldest wait, reviews, workers busy, account states.
- Default config: unchanged behaviour, except that a head hit by a usage limit now carries the out-of-usage pending
  status instead of "Review running". Rollback: remove the new keys (or `executor.kind: local`).
- Docs: `docs/operations/independent-ai-review.md`, "Fan-out to whiteale, reviewer accounts and out of usage".
