---
name: ship
description: Review and publish committed work through `herdr-eng ship`: a local Opus review of the branch, then push and PR. Where the base branch is at pipeline mode on, `ship` also arms auto-merge and GitHub merges. Use whenever work on a branch is committed and ready to leave the machine, in any harness.
---

# Ship committed work

Every PR gets a local Opus review (`claude -p --model opus`) in every harness, Claude Code included. Where the PR's base branch has `.herdr/pipeline.yaml` at `mode: on`, `ship` arms GitHub's native auto-merge (a failure to arm is only a warning), which merges once the required checks are green, and nobody presses merge; elsewhere `ship` tells you to arm `gh pr merge --auto --squash` (see the repository's AGENTS.md). Codex reviews only when Opus reports a usage limit (Codex fallback).

1. When your work is committed on its branch, run `herdr-eng ship`. Never ship from main.
2. On exit 0: reviewed clean, pushed, PR open. Read the "Next:" line `ship` printed: at mode on, stop (do not merge by hand, even if it says arming failed); otherwise arm `gh pr merge --auto --squash` as the repository's AGENTS.md says, then stop. A Codex-fallback run that comes back clean also exits 0; the PR and status then carry "Codex fallback: Opus out of usage".
3. On exit 2: the review has findings. Fix every one, commit, run `herdr-eng ship` again. Each run starts a fresh reviewer. The limit is 50 rounds. Each fresh reviewer is shown the findings of earlier rounds: do not undo a change you made for an earlier finding.
4. On exit 4: the 50 rounds are used up, or `ship` stopped because the review is oscillating (rounds undoing earlier fixes, or one finding unchanged in 4 rounds in a row). Stop and tell the owner; do not run `ship` again. Later runs on that branch stay refused until the owner clears the review state (docs/operations/unified-pipeline.md); never edit `herdr-review/ledger.json` or recreate the branch yourself.
5. On exit 3 (the reviewer failed) and exit 5 (the push or PR failed): report the message `ship` printed. Do not retry in a loop.
6. On exit 1: `ship` refused: on the default branch, with uncommitted changes, or with no GitHub remote. Read the message, fix the cause, run it once more.
7. `herdr-eng ship --wip` pushes the branch without review, opens no pull request and posts nothing; use it for work in progress only.

Never merge by hand, never skip the review, and never delegate the review to a subagent. If the review ran as a Codex fallback, say so in your final message ("Codex fallback: Opus out of usage").
