### Add: a durable ledger of pipeline sessions and their outcomes (#1125)

- Why: nothing recorded which agent, job, room and worktree handled an issue, or whether the merge was later reverted.
- Migration 0079 stores sessions and append-only receipts. Identical repeats are ignored and contradictions are refused.
- Operators can read live sessions, 7-day reverts, judge FAIL rate, failure causes and Claude tokens per night at `GET /api/v1/scheduler/accounting`. A rate with no observations is `null`, not zero.
- Recording only. No launcher writes to it yet.
