# herdr-engineering agent rules

Repo-specific rules. They add to the global rules in `~/.agent-rules/AGENTS.md` and override them where they conflict.

## Pushing
- Push your work branches and open PRs from them autonomously; never push to `main`, never force-push a branch someone else owns. In a repository with `.herdr/pipeline.yaml` at `mode: on`, do it through `herdr-eng ship` (it reviews with Opus, pushes the approved head, opens the PR and arms GitHub's native auto-merge); GitHub merges once the required checks pass.
- Never commit to `main`. Work on a branch in a worktree under `~/.local/share/worktrees/`.
- If a plain `git push` would target a differently named upstream, push `HEAD:<remote-branch>` explicitly.
- Where `.herdr/pipeline.yaml` is at `mode: on`, do not run `gh pr merge` yourself and never arm auto-merge by hand; `herdr-eng ship` arms it and GitHub merges once the required checks pass. If `ship` could not arm it, run `ship` again. Elsewhere, after opening a PR, arm `gh pr merge --auto --squash`. Fix CI failures rather than waiting on the user to merge.

## Changelog
- Never edit the `## [Unreleased]` section of `CHANGELOG.md` in a pull request: add one file `changelog.d/<branch-with-dashes>.md` starting with a `### <Kind>: <title>` heading (see `changelog.d/README.md`). Parallel PRs that all edit the top of CHANGELOG.md conflict on GitHub's merge, which CI uses, and each conflict costs a full CI run. `python3 scripts/changelog.py render` shows the result; `collect` folds the fragments in at release time.

## CI
- CI is Woodpecker only, at ci.metabolomics.us (repo id 140 since December 2026, earlier 120; `/api/repos/lookup/berlinguyinca/herdr-engineering` gives the current id); GitHub Actions is not used. `unit-gates` is slow and sometimes hangs at the one-hour limit with a truncated log; retrigger with an empty commit rather than assuming a code failure, and say so when you do.
- Never use or write Woodpecker tokens. Unauthenticated API reads work.

## Installed copy
- The installed `herdr-eng` is a copy in `~/.local/share/herdr-engineering/releases/<name>/venv`, not a link to the checkout. A change in the checkout does not reach it until the package is reinstalled (`scripts/install.sh`, or `uv pip install --no-deps <checkout>` into that venv).

## Files and scratch
- Nothing under `/tmp`, `/private/tmp` or the harness scratchpad. Use a gitignored directory in the repo.
- Handoffs go through `herdr-eng handoff harness`, `herdr-handoff create`, then `herdr-handoff takeover`; see `docs/operations/handoff.md`. Commit work before taking over.
