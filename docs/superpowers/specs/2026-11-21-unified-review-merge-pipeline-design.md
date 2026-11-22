# Unified review and merge pipeline: design

Date: 2026-11-21. Status: draft, awaiting builder check and owner approval. Nothing here
is built yet.

This design replaces the merge mechanics of
`docs/superpowers/specs/2026-11-21-opus-review-gate-design.md` (the "old design"). Its
plan, `docs/superpowers/plans/2026-11-21-opus-review-gate.md`, was never approved and is
superseded. Where this document is silent, the old design's owner decisions still hold;
where they conflict, this document wins and says so.

Lines marked **(owner)** are decisions the owner made in conversation. Lines marked
**(call)** are the design author's choices and may be overruled. Facts about existing
code come from a read-only fact-check on 2026-11-21
(`/Users/wohlgemuth/IdeaProjects/.sectordrive-work/pipeline-factcheck-2026-11-21.md`,
model output, spot-checked only where a line says so) and from the old design's scout at
`origin/main` 142b2a83.

## Intent

The owner wants fast, mostly autonomous development with one pipeline that behaves the
same in every agent tool (Claude Code, Codex, pi, OpenCode) and in autospec: every pull
request is reviewed by Claude Opus on the developer's machine before it is pushed, and CI
then merges it on its own. Today each tool and each skill reviews and merges in its own
way (Sonnet subagents, `/gw:merge-it`, autospec's `--admin` merge, the server reviewer),
with uneven strength. One pipeline, one command, one description should remain.

## Goals

1. **(owner)** Every pull request gets a local Opus review before it reaches GitHub. The
   session fixes every finding, small ones included, and asks for a fresh review, without
   stopping for the owner (old design goal 3, unchanged).
2. **(owner)** CI merges automatically. Nobody, human or agent, has to press merge.
3. **(owner)** CI runs its own Opus review only on risky changes: deploys, the gateway,
   database migrations, security. Everything else merges on the local approval plus the
   normal CI gates.
4. **(owner)** The same pipeline in every harness and in autospec.
5. **(owner)** Launch in `berlinguyinca/herdr-engineering` only. Other repositories join
   one at a time, each on the owner's go. A repository without CI gets CI first.
6. **(owner, old design)** Codex reviews instead of Opus only when Opus is out of usage,
   and such an approval is visibly marked as a Codex fallback.
7. **(owner, old design)** herdr-eng holds everything about reviews; review and merge
   prose in the owner's custom rule files goes away (reading of the owner's sentence in
   old design correction 3, still unconfirmed by the owner).

## Non-goals

- Replacing the existing CI gates (structural, unit, UI). They stay required.
- Making a local approval unforgeable. A session can in principle lie about a review it
  ran on its own machine. The owner accepted this for non-risky changes; risky changes are
  re-reviewed by CI, which the session cannot influence.
- Buying a GitHub plan (old design, owner).
- Enrolling any repository other than herdr-engineering in this project.
- Removing the gateway `review_gate` service. That stays in its own plan
  (`docs/superpowers/plans/2026-11-21-review-gate-removal.md`), not approved, not
  scheduled.

## Anti-goals

- A pull request merged without a local review of exactly its head commit.
- An approval that carries over to a later commit.
- A reviewer that can edit, push or merge.
- A risky change merged without CI's own Opus approval.
- A loop that runs forever, or quietly drops findings to get green.
- Codex used as reviewer because Opus was slow, crashed or asked for changes.
- A tool-specific path: if one harness or autospec merges differently, the design failed.

## How it works

### The flow, end to end

1. The session (any harness, or autospec's implementer) commits its work on a branch and
   runs `herdr-eng ship`.
2. `ship` reviews the committed head with Opus locally (next section). Any finding: it
   prints them and exits non-zero; the session fixes all of them, commits, runs `ship`
   again. A fresh reviewer each time.
3. Clean approval: `ship` records the approval for that exact commit, pushes exactly that
   commit, opens the pull request if none exists (or updates it), and posts the local
   result on the commit (status `Opus local review`, report as a pull request comment).
4. CI runs its normal gates. CI decides whether the change is risky (path list below).
5. Risky: CI runs its own Opus review on the head commit.
6. CI posts the required status `Opus agent review` as `success` only when the local
   result is a clean approval for this head commit and, for a risky change, its own review
   also approved. Then, once every required check on the head is green, CI merges with
   `gh pr merge --squash --delete-branch --match-head-commit <head>`.
7. CI's own review finds something: status `failure`, findings posted on the pull
   request. The session (or autospec) fixes them through step 1 again, which means a new
   local review too.

### `herdr-eng ship`: the one command

**(call)** One command for every harness and for autospec. Skills (`/gw:merge-it`,
autospec-run, any ship skill) call it and keep no review or merge logic of their own.

- Refuses on the default branch, with uncommitted changes, or with no GitHub remote.
- Resolves the commit to review: the local branch head. Reviews that commit in a clean
  copy (not the working tree), read-only.
- Reviewer: `claude -p --model opus` with read-only tools, the same invocation the server
  reviewer already uses (`deploy/ci-review/always-on-review.py`, `claude_argv`, about
  lines 862-873 per the old scout; the fact-check could not locate it, the builder
  confirms). **(call)** This is the reviewer in every harness, Claude Code included. It
  reverses old owner decision 1 (Claude sessions used an Opus subagent): one invocation
  everywhere means one behaviour, and the verdict comes from a process the session does
  not write. This needs the owner's confirmation (see "Open questions").
- Verdict format as in the old design: `verdict` (`approve`/`block`), `head_sha`,
  `findings` (severity `blocker`/`major`/`minor`, place, reason, quoted evidence),
  `checked`. Any finding blocks (owner, old design).
- Round limit **(call)**: 5 local rounds on one branch without a clean review, then
  `ship` stops and the session reports to the owner. The count lives in the local
  approval store, keyed by branch.
- Codex fallback (owner): only when `claude` reports a usage limit; same instructions,
  read-only, same format; the status description, report and final message say
  "Codex fallback: Opus out of usage" (old design wording, call).
- After a clean approval it writes the approval record (below), pushes the reviewed
  commit by SHA (`git push origin <sha>:refs/heads/<branch>`), so a commit made after the
  review cannot ride along, then opens or updates the pull request and posts
  `Opus local review` plus the report comment.
- `ship --wip` **(call)** pushes without review for backup or sharing, opens nothing, and
  posts nothing; CI never merges a head that has no local approval.

### The local approval record

**(call)** Stored under the repository's git directory (for example
`.git/herdr-review/<sha>.json`), never committed: commit SHA, verdict, reviewer
(`opus` or `codex-fallback`), round, report path. It is what the pre-push hook reads.
CI does not trust this file (it never sees it); CI reads the `Opus local review` status
and report comment on the head commit.

### The pre-push hook

**(call)** Replaces the old design's Claude-only merge block in `workflow_guard.py`,
because a git hook runs the same in every harness. Installed by herdr-eng into each
enrolled repository's own `.git/hooks/pre-push` (not a global `core.hooksPath`: the
fact-check found a global hooks folder would switch off any hooks a repository sets up
itself; none are set globally today). If a repository already has a pre-push hook, the
installer chains to it instead of replacing it.

It refuses a push whose tip has no approval record, unless the push comes from
`ship --wip`. It is an early warning, not the enforcement: `git push --no-verify` skips
it, and CI's check (local status present for the head) is what actually holds.

### CI: risky detection, re-review, merge

Existing pieces (fact-check): Woodpecker `.woodpecker/opus-review.yaml` runs
`/usr/local/bin/herdr-opus-review` (`scripts/ci/opus-review.sh`) on every pull request on
a host labelled `review-host`; it runs `deploy/ci-review/always-on-review.py`, which
posts the required status `Opus agent review` and a review comment. Its token is a host
file, `~/.config/herdr-engineering/opus-review.token`. Nothing in CI merges today. The
script already has a risky-path matcher, off by default (`risky_globs: []`, line 101);
the example config lists `deploy/**`, `**/migrations/**`, `**/*.sql`,
`**/*security*/**`, `**/*auth*`, `**/*auth*/**`, `**/secrets*`
(`always-on-review.example.yaml:109-117`).

Changes:

- **(owner)** The CI Opus review runs only when the change is risky. **(call)** Risky =
  the example list switched on as the default, plus the gateway code (path for the
  builder to name; the owner said "gateway"). The list lives in the repository's config
  so each enrolled repository can extend it.
- **(owner, old design)** The second Codex review on risky paths is removed; Codex only
  as a usage fallback.
- **(call)** The server script becomes the single poster of the required status
  `Opus agent review`. Non-risky: `success` when the head commit carries a clean
  `Opus local review` and report comment for that same SHA, else `failure` (or `pending`
  while the local result is missing). Risky: additionally its own review must approve.
  The ruleset on herdr-engineering already requires this status name (ruleset 25691548,
  old design), so even a manual merge without it is refused by GitHub.
- **(call)** The merge is done by the same host process, because it already watches
  every pull request, has a token and has an hourly sweep: when `Opus agent review` is
  `success` and every other required check on the head is green, it merges with
  `--match-head-commit`. It never merges a draft pull request. The token needs merge
  permission; whether the current token has it is for the builder to check.
- **(call)** GitHub auto-merge is not used: it needs branch protection, which private
  free-plan repositories refuse (403 measured on `codingsandmore/sectordrive`), and the
  pipeline must work the same everywhere.

### autospec

Fact-check: autospec merges by itself with `--admin` (bypasses GitHub's merge rules) in
`scripts/autospec-guarded-merge.sh:60,221`, `scripts/autospec-autonomous-run-drain.sh:252`,
`scripts/lib/autospec-loop.sh:854` and the merge steps in `skills/autospec-run/SKILL.md`
(303, 1545-1553, mirrored in `codex/prompt.md`). Its own review is a Codex peer review
plus a self-review subagent earlier in the loop.

**(call)** In an enrolled repository, autospec's implementer ends with `herdr-eng ship`
and waits for CI to merge (or report findings) instead of merging. The `--admin` merge
paths are switched off for enrolled repositories. Whether autospec keeps its Codex peer
review as an extra step is for the builder; it does not replace the Opus review. This is
a change in the autospec repository, its own pull request.

### Written rule and reminder

The rule lives in herdr-eng: a herdr-eng-shipped skill describing `ship` for every
harness, and the SessionStart reminder in `herdr_engineering/workflow_hooks.py`, which
today says to delegate reviews to Sonnet subagents (line 37). Review and merge lines in
`~/.claude/CLAUDE.md`, `~/.agent-rules/CLAUDE.md` and `~/.agent-rules/AGENTS.md` are
replaced by a pointer to `herdr-eng ship`, with the exact diff shown to the owner before
any of those files changes (standing owner rule). `~/.claude/commands/gw/merge-it.md`
becomes a thin call to `ship`, also only on the owner's go on the diff.

## Existing pieces and what happens to them

| Piece | Today (fact-check) | Change |
|---|---|---|
| `deploy/ci-review/always-on-review.py` | reviews every PR, posts `Opus agent review`, risky list off, Codex second review on risky, never merges | reviews only risky PRs; checks local result for all; sole poster of the required status; merges |
| `.woodpecker/opus-review.yaml` | triggers per PR | unchanged trigger; may need status events so the merge happens without waiting for the sweep (builder) |
| `herdr_engineering/workflow_guard.py` | blocks pushes to main, one-shot allow-push token for herdr-engineering | unchanged; no merge block (old design's block dropped) |
| `herdr_engineering/workflow_hooks.py:37` | "delegate ... reviews ... to sonnet subagents" | points to `herdr-eng ship` |
| `cli.py` | no `ship` or `merge` command (fact-check) | new `ship` command |
| autospec merge scripts | `--admin` self-merge | off in enrolled repositories; implementer calls `ship` |
| `/gw:merge-it` | own review, user approval gate, `gh pr merge`, `--skip-review` | thin call to `ship` (owner's go on diff) |
| old design and plan | not built | superseded in merge mechanics; plan withdrawn |
| `herdr_engineering/review_gate/` | gateway reviewer | untouched here; own plan |

## Constraints

- Python 3.12 package, pytest, ruff; real git repositories and real subprocesses in
  tests, no mocks (repository and owner rules).
- herdr-engineering rules: worktree under `~/.local/share/worktrees/`, never commit to
  main, nothing under `/tmp`. Its `AGENTS.md` says never push or open a pull request
  unless the owner asks in that message, and `workflow_guard.py` enforces a one-shot
  allow-push token. That rule and an autonomous pipeline in that same repository collide
  (see "Open questions").
- The installed `herdr-eng` is a released copy: `ship` reaches sessions only after a
  release and reinstall. CI must not start requiring a local result before `ship` is
  installed on the hosts, or every merge stops.
- Changes to the owner's rule files and commands only on the owner's go on the exact
  diff.

## Left to the builder

- Final flag names; where reports are stored; how the clean copy is made and removed.
- The exact "Opus out of usage" signal from `claude -p`, and the Codex read-only
  invocation.
- The gateway path(s) for the risky list.
- Whether the review host's token can merge, and how the merge step learns that the
  other required checks are green (Woodpecker pipelines are separate workflows).
- Delivery order. Suggested: `ship` with local review and approval record; server script
  (risky-only review, local-result check, merge) behind a config switch; pre-push hook
  installer; reminder and skill; switch on in herdr-engineering; autospec change;
  owner-gated rule-file and `/gw:merge-it` diffs.

## Open questions for the owner

To be settled after the builder check, in one message:

1. Claude Code sessions review with `claude -p` like every other tool, instead of an
   Opus subagent (reverses old decision 1).
2. In herdr-engineering itself, may the pipeline push, open pull requests and merge
   without the owner asking each time, overriding the repository's current rule?
