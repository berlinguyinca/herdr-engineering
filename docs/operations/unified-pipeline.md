# Unified review and merge pipeline

Status: herdr-engineering is enrolled at `mode: on` (owner-approved): changes ship through `herdr-eng ship`, CI posts the statuses and is the only merger.

## What it does

Only the repository's default branch's `.herdr/pipeline.yaml` enrols a repository; a pull request into any other branch (or when the default branch cannot be read) runs today's flow and is never merged by the sweep.

1. `herdr-eng ship` reviews your branch locally with Opus, pushes the approved commit by SHA and opens the pull request.
   The review runs in rounds, at most 50 per branch (exit 4 after that). A fresh reviewer starts each round, so `ship` keeps a per-branch ledger of earlier findings in `<git-common-dir>/herdr-review/ledger.json` (reset when the branch is recreated or approved) and shows the newest ones to the reviewer: do not re-raise fixed findings, never undo a change made for an earlier finding, report regressions as `REGRESSION of round N:`. Mechanically, a finding raised, then absent, then raised again is a regression round (marked "regression of round N", not progress); 3 regression rounds, or one finding unchanged in 4 consecutive rounds, stop `ship` with exit 4 and "review is oscillating": tell the owner, do not retry.
   The stop is durable: the ledger still holds the branch's findings, so every later `ship` run on that branch is refused before any reviewer runs, until the branch is approved or recreated. Only the owner clears it, after deciding the findings are settled: delete the branch's top-level key from `<git-common-dir>/herdr-review/ledger.json` (`git rev-parse --git-common-dir` prints the directory; the file maps branch name to `{"created": ..., "entries": [...]}`), or delete and recreate the branch (a recreated branch gets a fresh ledger). `rounds.json` in the same directory counts the 50 rounds separately and is not touched by this. Agents must not edit either file: they stop and tell the owner.
2. CI re-reviews a pull request only when it touches a risky path (`risky_globs` in `.herdr/pipeline.yaml`). A change that touches none keeps the local review as its review.
3. CI is the only merger. The merge sweep in `deploy/ci-review/always-on-review.py` merges a pull request only when all of these hold, with exactly `gh pr merge <n> --repo <repo> --squash --delete-branch --match-head-commit <sha>`:
   - `Opus agent review` is success on the exact head, and this host's own state records that it posted that success for exactly this repository, head, base branch and `mode: on`. A success posted before `on`, by someone else, or for another base is not enough.
   - A fresh read of the local result (`Opus local review` success from a `trusted_logins` login plus the matching report comment) is still `ok` at merge time.
   - The required checks are green. The required set is the union of the base branch's ruleset `required_status_checks`, its classic branch protection required contexts (a 403 or 404 there is not an error) and the host `gates.required`, plus the host `gates.when_present` contexts that are present. If that union holds nothing but `Opus agent review`, the sweep refuses to merge and logs it.

   `--match-head-commit` makes GitHub refuse the merge if the branch moved after the reviewed commit. Nothing arms auto-merge or uses `--admin`, and people and agents do not run `gh pr merge` themselves in an enrolled repository at `mode: on`.

## What blocks a pull request

Severity decides, in the local review and in CI alike, so that a correct change converges to a merge with no human step.

- Only a finding of severity `blocking` blocks. In CI it must also survive the evidence rule (`apply_evidence`): a blocking finding with no `how_it_fails`, or whose `evidence` quote is not in the cited file's diff or head, is downgraded to a note and never posted as a verified blocker. A blocking finding that cites a file outside the pull request is dropped. On tier 2 (the required status), if the reviewer says `block` but none of its blockers can be verified, or all of them cite files outside the pull request, the status stays pending: it is neither a success nor a failure. The local review has no evidence check and no out-of-PR drop: every blocking finding blocks there. The one softening: beside a blocker that has `evidence` and `how_it_fails`, a blocker without them is kept as a note; a block or approve whose blockers all lack them is an unusable answer, as in CI. The local review is therefore stricter than CI and fails safe; it can only stop a push, never pass one.
- Every other finding is a note. CI lists the notes in the pull request comment under "Notes (non-blocking)" and does not fail the status; with no blocking finding it posts success. `ship` keeps the notes in its report (`.git/herdr-review/reports/<sha>.md`) and still approves.
- Both reviewers get the same definition (`BLOCKING_DEFINITION` in `herdr_engineering/ship/reviewer.py`): `blocking` is for a defect in the change itself (wrong behaviour, a broken or vacuous test, a security issue, data loss, docs that state something false). Requests to add operational or live-host procedures, requests for scope beyond the pull request's stated issue, style preferences and confirmations that something is fine are never blocking.
- Local and CI refuse the same malformed answers: a `block` verdict that carries no blocking finding (bare, or notes only) and an `approve` verdict that carries a blocker are unusable, neither a success nor a block.
- A success comment that only lists notes may use half of `max_comments_per_hour` (the notes share, rounded down, so none at a cap of 1); the rest is kept for failure comments.
- There is no label, login or manual approval that overrides a blocked review. A real defect blocks until the author fixes it and re-ships.
- The local review covers the branch's full change: `git diff <merge-base of the base branch and HEAD> HEAD`, the diff the pull request shows and CI reviews, not only the commits since the last approval. The local prompt names that merge base. (The diff was already taken from the merge base before this change; the full-branch tests are regression pins.)

## The file and the modes

`.herdr/pipeline.yaml` holds `mode`, `risky_globs` and `trusted_logins`. CI reads it from the base branch (`main`), never from the pull request head, so a pull request cannot switch the pipeline off, empty the risky list or trust its own author. This repository states the default risky list and the trusted login (`berlinguyinca`) explicitly.

| Mode | Effect |
| --- | --- |
| `off` | Enrolled, no effect: reviews and merging stay as before. |
| `shadow` | CI posts a pull request comment saying what status it would post, but the host's own risky globs and status stay in force and nothing is merged by the pipeline. |
| `on` | The file's risky globs apply, the merge sweep merges, and `ship` installs the pre-push hook. |

## Cut-over, owner-gated

Each step needs the owner's yes in that message. Do not chain them.

1. Release this branch.
2. Update the code each host runs. On bender (the timer host) the unit runs `~/.local/bin/herdr-always-on-review-fleet`, a fleet wrapper over the host config `repos:` plus the fleet repos, and that runs `~/fleet/herdr-engineering/deploy/ci-review/always-on-review.py`. So on the timer host the step is updating `~/fleet/herdr-engineering` to the released commit, not `scripts/install.sh`. On every host that runs `herdr-eng ship`, reinstall: the installed `herdr-eng` is a separate venv, not a link to the checkout (AGENTS.md, "Installed copy"), so a checkout change does not reach it until `scripts/install.sh` is run.
3. Check, do not change, the host config `~/.config/herdr-engineering/always-on-review.yaml`: `post: true` is already set on bender (since 2026-11-16). Posting needs two keys: this config key and the `--post` flag, which `herdr-always-on-review.service` already passes. Leave `trusted_logins` in `.herdr/pipeline.yaml`; do not copy it to the host. `post: true` applies to every repository the host covers, not just herdr-engineering: the fleet wrapper watches the `repos:` list in that host config plus the fleet repos, so check that list.
   In the same file set `gates.required` to the Woodpecker contexts classic branch protection requires today: `ci/woodpecker/pr/structural-gates`, `ci/woodpecker/pr/artifact-handoff`, `GitGuardian Security Checks`, `ci/woodpecker/pr/unit-gates` and `ci/woodpecker/pr/ui-gates`. The ruleset (id 25691548) currently has only a `pull_request` rule and no required status checks, so without them the required set would hold nothing but `Opus agent review` and the sweep would refuse to merge.
4. Commit `mode: shadow` in `.herdr/pipeline.yaml` and merge it.
5. Check one shadow pull request against expectations: the risky or not-risky classification, the status posted and the merge that would have happened.
6. Commit `mode: on` and merge it. A pull request that was approved before `on` has no host record of a success posted at `mode: on`: the next poll gives it a new review pass (`needs_review` treats an `Opus agent review` success with no host record for that head, base and mode `on` as needing one). The pass recomputes the local result and the risky rules, posts its own success, writes the record, and the merge sweep then merges it. A head retargeted to another base gets the same fresh pass. A head that has a matching record is not reviewed again. A pass that posts a failure or a pending status clears the head's record.

## Merge token check

Run on 2026-12-03 on bender.

- The merge identity is bender's `gh` login `berlinguyinca`, with scopes `gist, read:org, repo`. No `opus-review.token` file exists on bender, beast or the laptop.
- Statuses are posted by the GitHub App `herdr-engineering[bot]` (`status_app` in the host config).
- On a throwaway private repository pull request, `gh pr merge --match-head-commit <wrong sha>` was refused ("Head branch was modified"), and with the right SHA it merged.

## Going back to off

Commit `mode: off` and merge it. Because CI reads the base branch, it takes effect when that commit lands on `main`. The installed pre-push hook is disarmed, not removed: it lets pushes through unless the repository is at `mode: on`. To delete it, remove the managed `pre-push` file in the git hooks directory; a hook that was there before was kept beside it as `pre-push.herdr-chained` and can be moved back. To stop posting altogether, set `post: false` in the host config. Once the off commit is on `main`, a pull request that is already open is no longer merged by the sweep, and it must then be merged the old way (`gh pr merge --auto --squash`, per `AGENTS.md`).

## The pre-push hook

`ship` installs a pre-push hook only at `mode: on`. It refuses a push of a commit `herdr-eng ship` has not approved, with exit code 77, and only 77. It fails open: if `herdr-eng` is not on PATH, the config cannot be read or the tool crashes, the push goes through. It is an early warning, not enforcement: `git push --no-verify` skips it, and CI's local-status check is the enforcement. It chains to a hook that was there before.

## The merge sweep

The merge runs in the poll of `herdr-always-on-review.timer`, every 5 minutes (`OnUnitActiveSec=5min`) plus up to 5 minutes of random delay (`RandomizedDelaySec=5min`). The sweep merges only in repositories at `mode: on`.
