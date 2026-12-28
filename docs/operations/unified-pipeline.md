# Unified review and merge pipeline

Status: herdr-engineering is enrolled at `mode: on` (owner-approved): changes ship through `herdr-eng ship`, which reviews them and arms GitHub's native auto-merge; GitHub merges.

## What it does

The `.herdr/pipeline.yaml` on the pull request's base branch enrols it; the file on the shipped branch does not decide. Two local conveniences do read the checked-out branch's file: whether `ship` installs the pre-push hook, and the `trusted_logins` warning.

1. `herdr-eng ship` reviews your branch locally with Opus, pushes the approved commit by SHA, opens the pull request and posts the `Opus local review` status.
   The review runs in rounds, at most 50 per branch (exit 4 after that). A fresh reviewer starts each round, so `ship` keeps a per-branch ledger of earlier findings in `<git-common-dir>/herdr-review/ledger.json` (reset when the branch is recreated or approved) and shows the newest ones to the reviewer: do not re-raise fixed findings, never undo a change made for an earlier finding, report regressions as `REGRESSION of round N:`. Mechanically, a finding raised, then absent, then raised again is a regression round (marked "regression of round N", not progress); 3 regression rounds, or one finding unchanged in 4 consecutive rounds, stop `ship` with exit 4 and "review is oscillating": tell the owner, do not retry.
   The stop is durable: the ledger still holds the branch's findings, so every later `ship` run on that branch is refused before any reviewer runs, until the branch is approved or recreated. Only the owner clears it, after deciding the findings are settled: delete the branch's top-level key from `<git-common-dir>/herdr-review/ledger.json` (`git rev-parse --git-common-dir` prints the directory; the file maps branch name to `{"created": ..., "entries": [...]}`), or delete and recreate the branch (a recreated branch gets a fresh ledger). `rounds.json` in the same directory counts the 50 rounds separately and is not touched by this. Agents must not edit either file: they stop and tell the owner.
2. Where the base branch is at `mode: on`, `ship` then arms GitHub's native squash auto-merge on the pull request. Arming is best-effort: a failure is only a warning, the publish still succeeds, and the pull request stays unarmed; run `herdr-eng ship` again to retry. A `--wip` push is not reviewed and arms nothing.
3. GitHub merges the pull request once what the base branch's protection and rulesets require is satisfied. The CI re-review of risky paths and the merge sweep were removed from this repository (#1093, #1202), but a host keeps running its installed copy until it is retired: as of 2026-12-27 bender's `herdr-always-on-review.timer` still runs the old sweep from `~/fleet/herdr-engineering`, and it merges pull requests by its own wider gate list.

   GitHub refuses to arm a pull request that nothing required is holding back ("unstable status"), which is the usual outcome while a fast check is the only required one. So make the Woodpecker checks and `Opus local review` required first, and only then retire the old sweep with `herdr-eng fleet retire-pollers` (`--dry-run` shows what it would do); in the other order, pull requests stay open or merge without waiting for the tests.

   `retire-pollers` is not limited to this repository. It also stops `autospec-fleet-sync`, and on bender (2026-12-27) the same always-on service posts `Opus agent review` for other repositories, which `github-fleet-automerge` waits for. Check what a host still serves before running it there.

## What auto-merge waits for

Native auto-merge waits **only** for the checks that GitHub's branch protection or rulesets require. It knows nothing of any wider list of gates, so a check that is not required there can still be running, or have failed, when the pull request merges. Branch protection must therefore require every check that has to pass.

- GitHub keeps auto-merge armed when someone with write access pushes again, so a later unreviewed commit (a plain push or `ship --wip`) can merge.
- A later blocking re-review posts `Opus local review` as failure. That stops the merge only if the status is a required check.
- `--admin` is never used, and people and agents do not arm auto-merge or run `gh pr merge` to merge in an enrolled repository at `mode: on`.

## What blocks a pull request

Severity decides in the local review, so that a correct change converges with no human step.

- Only a finding of severity `blocking` blocks. Every blocking finding blocks, with one softening: beside a blocker that has `evidence` and `how_it_fails`, a blocker without them is kept as a note; a block or approve whose blockers all lack them is an unusable answer.
- Every other finding is a note. `ship` keeps the notes in its report (`.git/herdr-review/reports/<sha>.md`) and still approves.
- The reviewer's definition (`BLOCKING_DEFINITION` in `herdr_engineering/ship/reviewer.py`): `blocking` is for a defect in the change itself (wrong behaviour, a broken or vacuous test, a security issue, data loss, docs that state something false). Requests to add operational or live-host procedures, requests for scope beyond the pull request's stated issue, style preferences and confirmations that something is fine are never blocking.
- A `block` verdict that carries no blocking finding (bare, or notes only) and an `approve` verdict that carries a blocker are unusable, neither a success nor a block.
- There is no label, login or manual approval that makes `ship` approve a blocked review. A real defect blocks until the author fixes it and re-ships.
- The review covers the branch's full change: `git diff <merge-base of the base branch and HEAD> HEAD`, the diff the pull request shows, not only the commits since the last approval. The prompt names that merge base.

## The file and the modes

`.herdr/pipeline.yaml` holds `mode`, `risky_globs` and `trusted_logins`. Arming reads `mode` from the base branch, never from the pull request head, so a pull request cannot switch the pipeline on or off for itself. `risky_globs` and `trusted_logins` were read by the removed CI side; `ship` still warns when your `gh` login is not in `trusted_logins`.

| Mode | Effect |
| --- | --- |
| `off`, `shadow` | `ship` arms nothing and installs no hook. |
| `on` | `ship` arms auto-merge and installs the pre-push hook. |

## Going back to off

Commit `mode: off` and merge it. It takes effect for arming when that commit lands on the base branch. Pull requests that are already armed stay armed: disarm them with `gh pr merge <n> --disable-auto`. Open unarmed pull requests are merged the old way (`gh pr merge --auto --squash`, per `AGENTS.md`). The installed pre-push hook lets pushes through unless the repository is at `mode: on`. To delete it, remove the managed `pre-push` file in the git hooks directory; a hook that was there before was kept beside it as `pre-push.herdr-chained` and can be moved back.

## The pre-push hook

`ship` installs a pre-push hook only at `mode: on`. It refuses a push of a commit `herdr-eng ship` has not approved, with exit code 77, and only 77. It fails open: if `herdr-eng` is not on PATH, the config cannot be read or the tool crashes, the push goes through. It is an early warning, not enforcement: `git push --no-verify` skips it. It chains to a hook that was there before.
