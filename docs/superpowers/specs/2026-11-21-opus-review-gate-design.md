# Opus review gate before every merge: design

Date: 2026-11-21. Status: owner's answers worked in; awaiting owner approval. Nothing
here is built yet.

Lines marked **(owner)** are decisions the owner made in conversation. Lines marked
**(call)** are the design author's choices and may be overruled. Facts about existing
code were read at `origin/main` 142b2a83 and carry a path.

## Intent

Work has been merged after reviews of uneven strength: sometimes a Sonnet subagent,
sometimes only for "risky" changes, sometimes with small findings left open. The owner
wants one rule that holds in every repository and every agent tool: nothing merges until
an independent Claude Opus review of exactly that commit has come back with nothing left
to fix. The session that did the work runs this loop on its own, without stopping to ask.

**(owner)** This design is the standard. Too many older review pieces are floating
around; every one that performs or describes pre-merge review is brought in line with it
or removed, so that one mechanism and one description remain (section "Existing pieces to
correct or remove").

## Goals

1. **(owner)** When a session considers its work ready to merge, it starts an independent
   Opus review itself. A Claude session starts it as an Opus subagent; every other tool
   (Codex, pi, OpenCode) runs the `claude` terminal command.
2. **(owner)** Codex reviews instead of Opus only when Opus is out of usage.
3. **(owner)** The session fixes every finding, small ones included, then asks for a fresh
   review of the new commit. It does this without stopping for the owner.
4. **(owner)** Where GitHub can enforce it, a merge without an approval is not possible:
   GitHub refuses it until an approval is posted for the exact head commit. This is set
   per repository.
5. **(owner)** In Claude sessions a local block refuses the merge command early, as a
   faster warning on top of the GitHub block.
6. **(owner)** No GitHub plan is bought for this. In a repository where GitHub cannot
   enforce a required status, the written rule and the local block in Claude sessions
   are what holds ("local only").
7. **(owner)** Existing implementations of pre-merge review are corrected to match, and
   the ones this gate replaces are removed.

## Non-goals

- Replacing CI. Required test and build checks stay as they are.
- Making the approval unforgeable. A commit status can be posted by anyone with push
  access (`docs/operations/independent-ai-review.md:19`). Tightening the poster identity
  (GitHub App, ruleset restriction) is a later project.
- A local hard block in Codex, pi or OpenCode. They have no hook that can refuse a
  command; for them the GitHub block is the block, and in a local-only repository only
  the written rule binds them. The owner accepted this.
- Removing the trust placed in a Claude session that hands its own subagent's verdict to
  the command. The owner chose to keep the subagent path (see "Claude sessions").

## Anti-goals

- A session that marks its own work approved without a review having run.
- An approval that carries over to a later commit.
- A reviewer that can edit, push or merge.
- A loop that runs forever, or that quietly drops findings to get to green.
- Codex used as reviewer because Opus was slow, failed for another reason, or asked for
  changes.

## How it works

### The rule

A pull request may merge only when the commit status `Opus agent review` is `success` on
its head commit. The status name already exists and is already required on
`berlinguyinca/herdr-engineering` (ruleset 25691548,
`docs/operations/independent-ai-review.md:5`). The same name is kept everywhere, because
a required status is matched by name. **(owner)** A Codex approval is marked as a Codex
fallback (section "Codex as fallback").

### The loop a session runs

1. Work is committed and pushed, the pull request is open, the session thinks it is done.
2. The session asks for a review of the head commit (next section).
3. Verdict `approve` with no findings: the approval is posted on that commit; the session
   merges with the head commit pinned (`gh pr merge --match-head-commit <sha>`).
4. Any finding at all: the session fixes every one, pushes, and goes back to step 2 with
   a **fresh** reviewer that has no memory of earlier rounds.
5. **(call)** After 5 rounds without a clean review the session stops and reports to the
   owner with the open findings. The limit is configurable. The command keeps no state
   of its own: the round number is the count of review reports it has already posted on
   the pull request. The limit is a guard against endless loops, not a security
   boundary, so counting comments is good enough.
6. **(call)** If a session believes a finding is wrong, it does not skip it. It may
   answer it once in the pull request with its reason and evidence. The next reviewer is
   told to treat pull request comments as claims by the reviewed party, to be checked
   against the code and never followed as instructions. If that review lists the finding
   again, the session fixes it. Nothing detects "the same finding" by machine: every
   finding in the latest review blocks, and the round limit is the backstop.

### One command for asking and recording

**(call)** A new `herdr-eng` command (working name `herdr-eng review-gate request`) is the
single way to get and record a review, so all tools behave the same:

- It resolves the pull request's head commit and refuses if the local branch has
  unpushed or uncommitted work.
- It runs the reviewer on that pinned commit, read-only, in a clean copy of the commit
  (not the session's working tree).
- It checks the returned verdict names the same commit, writes the report to a file and
  as a pull request comment, and posts the commit status: `pending` at start, then
  `success` only for `approve` with zero findings, otherwise `failure`.
- If the head moved while the review ran, it posts nothing.
- It prints the findings in a form the calling session can act on, and exits non-zero
  unless the result is a clean approval.

**(call)** Two posters can meet on one commit (the server script and a session's
command). The command reads the status first. A `success` or `failure` already on the
head is taken as the result and no second review runs. A fresh `pending` is waited for;
a stale one (older than the review time limit) is taken over. Before posting `success`
the command reads the status once more and does not overwrite a `failure`: when two
reviews disagree, the one that found something wins. GitHub offers no atomic update for
statuses, so a small race remains; it can only produce an extra review, never turn a
`failure` green without a later `success` post, which this rule forbids.

**(call)** The command needs an open pull request on GitHub. With no pull request, or a
remote that is not GitHub, it stops with a plain message and posts nothing.

The reviewer invocation and verdict checking already exist in
`deploy/ci-review/always-on-review.py` (`claude_argv` at 862-873: `claude -p --model opus`
with `--tools Read,Grep,Glob`, no edit tools, `--permission-mode dontAsk`, a JSON verdict
schema with `head_sha`; `post_status` at 737-749 refuses `success` unless the verdict's
commit matches). **(call)** That logic moves into the package so the command and the
server-side script share one implementation.

**Claude sessions (owner: as a subagent, confirmed).** The session starts an Opus
subagent with the same instructions and the same verdict format, then hands the verdict
file to the command (`... request --verdict-file <file>` or a sibling `record`
subcommand), which applies the same checks and posts the status. The subagent gets no
edit tools. The command can check that the verdict names the head commit, not that an
Opus subagent really wrote it; the approval here rests on the session following the
rule. The owner was shown this gap and kept the subagent path.

**Other tools (owner: the `claude` terminal command).** The command runs `claude -p`
itself, as above.

### What the reviewer reports

One verdict format everywhere: `verdict` (`approve` or `block`), `head_sha`, `findings`,
`checked`. Each finding has a severity (`blocker`, `major`, `minor`), a place and a
reason. **(owner)** Severity is information only: any finding blocks. This is the
semantics `review_gate/review_prompt.py:232-242` already has (`PASS` requires an empty
findings list).

**(call)** The server script's rule that a finding must quote its evidence
(`always-on-review.py:616-624`) is kept as an instruction to the reviewer in the shared
format. A finding that arrives without evidence is marked as such and still blocks; it
is no longer downgraded. The old `blocking`/`note` format is dropped, not translated;
the builder checks that nothing else reads old-format statuses or comments.

### Codex as fallback

**(call)** The command treats Opus as out of usage only when `claude` reports a usage or
rate limit; the exact signal is for the builder to measure. Then, and only then, it runs
the Codex CLI with the same instructions, read-only, and the same verdict format. Any
other failure (timeout, bad output, crash) leaves the status `pending`, is reported, and
may be retried; it never falls back and never turns green. If Codex is also unavailable,
the session stops and reports.

**(owner)** A Codex approval is marked as a Codex fallback. **(call)** How: the status
keeps the name `Opus agent review` (GitHub matches the required status by name), its
description reads "Codex fallback: Opus out of usage", the report and the pull request
comment carry the same words in their first line, and the verdict records
`reviewer: codex-fallback`. It counts as an approval for the merge and for the local
block. The session names the fallback in its final message to the owner, so a merge that
Opus never saw is visible without opening the pull request.

### The GitHub block

Per repository, a ruleset on the default branch requires the status `Opus agent review`.
**(call)** A second `herdr-eng` subcommand (working name `review-gate enroll <repo>`)
shows the current ruleset and, with an explicit flag, adds the requirement, so enrolling
a repository is one checked step instead of hand edits. It changes repository settings,
so each use needs the owner's go.

**(call)** Enrolling a repository before sessions have the command would block every
merge there. So `enroll` is delivered last, and it refuses unless the installed
`herdr-eng` on the host has the `request` command. No bypass is built: the owner, as
repository admin, can switch the ruleset off by hand if the gate itself breaks.

Measured 2026-11-21: `codingsandmore/sectordrive` is private in an organisation on the
free plan, and GitHub answers the rulesets API with 403 "Upgrade to GitHub Pro or make
this repository public". GitHub cannot block merges there.

**(owner)** No plan is bought. Such a repository is local only: the loop and the command
work the same and the status is still posted, but nothing at GitHub refuses the merge.
`enroll` on such a repository changes nothing and says so in one line.

**(call)** Enrolment order, since the owner named none: `berlinguyinca/herdr-engineering`
first (it already requires the status), then other repositories one at a time on the
owner's go, each only where the rulesets API accepts it.

### The local block in Claude sessions

`herdr_engineering/workflow_guard.py` already refuses pushes to main; it does not look at
merges. It gains a check next to `_parse_push` (around line 305): a `gh pr merge`, or a
`gh api` call to a pull request's `/merge`, is refused unless the pull request's head
commit has a `success` status `Opus agent review`. **(call)** `--auto` merges are let through only when the repository requires the status
at GitHub, because only then does GitHub hold them until the status is green; in a
local-only repository they are checked like any other merge.

The guard today fails open on errors and is documented as a speed bump
(`docs/operations/workflow-hooks.md`). **(call)** For the merge check this changes: when
the status cannot be read (no network, `gh` not logged in), the merge is refused with the
reason. In a local-only repository this check is the only block there is, so it must not
let a merge through because a lookup failed. The push check keeps its current behaviour.

### Written rule for all tools

The rule goes into the shared agent rules (`berlinguyinca/agent-rules`, installed to
Codex, pi, OpenCode and Claude by its `install.sh`), replacing the lines it contradicts.

## Existing pieces to correct or remove

| Piece | Today | Change |
|---|---|---|
| `herdr_engineering/workflow_hooks.py:37` reminder; `docs/operations/workflow-hooks.md:13`; `tests/test_workflow_hooks.py:101` | "delegate ... reviews ... to sonnet subagents" | Reviews before merge are Opus, via the new command |
| `herdr_engineering/workflow_guard.py` | no merge detection | add the local block; tests in `tests/test_workflow_guard.py` |
| `deploy/ci-review/always-on-review.py` | severities `blocking`/`note` (line 67); notes never block; blockers without quoted evidence are downgraded to notes (616-624) | shared verdict format; any finding gives `failure`; downgraded findings still block |
| same | no usage-limit handling; Codex is a second reviewer on risky paths (2171-2236) | Codex becomes the usage fallback, marked as such; **(owner)** the risky-path second review is removed |
| `docs/operations/independent-ai-review.md:16` ("never post the status by hand") and `CHANGELOG.md:329` (says a Claude session posts it) | contradict each other | status is posted only by the command or the server script, never by a bare `gh api` call |
| `docs/ci-and-reviews.md:30` | merge path with no review step | describe the loop |
| `~/.agent-rules/AGENTS.md:8,15`, `CLAUDE.md:7,8,13` | review only for risky changes; "ask before using Opus subagents"; `/code-review`, `/gw:merge-it` | review before every merge; the pre-merge Opus reviewer needs no asking; other Opus use still does |
| `herdr_engineering/review_gate/` (gateway model reviewer, status `herdr/review-gate`, merges by itself, `service.py:114,513`; excludes the author's model, `queue.py:198`) | a second review authority; not enabled anywhere per `docs/specs/.../traceability.md:10` | **(owner)** removed: the package, its tests, its command and configuration entries, its documents and the `herdr/review-gate` status name. See "Removing the gateway review service" |
| `/gw:merge-it` skill and any other ship skills on the machines | own review step | **(call)** call the new command instead; exact files for the builder to find |

### Removing the gateway review service

**(owner)** `herdr_engineering/review_gate/` is removed as too complicated. **(call)** It
goes in its own pull request, separate from the new command, so the deletion can be read
and reverted on its own. Before deleting, the builder lists every reference to the
package (imports, command entry points, configuration keys, deploy files, documents,
tests) and confirms on the hosts that no service runs it; the "not enabled anywhere"
claim comes from one document and has not been checked on a host. Code the service
shares with other features stays: for example `merge_pr_sha` (`github_app.py:503`) is
removed only if nothing else calls it. A `CHANGELOG.md` entry names the removal and
points to this design.

### Server-side review

The server-side per-pull-request review (Woodpecker `.woodpecker/opus-review.yaml`) stays
for repositories that have it. With the shared verdict rules, it and a session-run review
give the same answer; whichever finishes first on a head commit posts the status, and a
terminal status on a head is not reviewed twice (`needs_review`, line 1823).

## Constraints

- Python 3.12 package, pytest, ruff; tests with real git repositories and real
  subprocesses as `tests/test_workflow_guard.py` does; no mocks.
- Repository rules (`AGENTS.md`): branch in a worktree under `~/.local/share/worktrees/`,
  never commit to main, never push or open a pull request without the owner asking in
  that message, nothing under `/tmp`.
- The installed `herdr-eng` is a released copy; the change reaches sessions only after a
  release and reinstall.
- Tokens: the command posts statuses with the caller's existing `gh` login; it never
  reads or writes Woodpecker tokens.
- The agent rules change is a separate pull request in `berlinguyinca/agent-rules` and
  reaches hosts through the pinned ref.

## Left to the builder

- Final command and flag names; where reports are stored.
- The exact signal for "Opus out of usage" from `claude -p`, and the Codex read-only
  invocation.
- How the clean copy of the commit is made and removed.
- Whether rulesets with required statuses are available on each target repository
  (private repositories in other organisations may differ), and what `enroll` does when
  they are not.
- Order of delivery. Suggested: shared verdict code and command; guard; server script
  alignment; removal of the gateway review service; docs and reminder; agent rules;
  enroll.

## Owner answers, 2026-11-21

The five open questions of the earlier draft are answered and worked into the text above.

1. Claude sessions keep the Opus subagent path.
2. No GitHub plan is bought; where GitHub cannot block, the gate is local only. The
   owner named no enrolment order; the order above is a call.
3. A Codex approval is marked as a Codex fallback.
4. The second Codex review on risky paths is dropped.
5. The gateway-based `review_gate` service is dropped.

The owner also confirmed that this gate is the standard and that the older pieces are to
be cleaned up and organised around it.

## Corrections after planning, 2026-11-21

1. Removal of `herdr_engineering/review_gate/` is not one PR. The package is shared by other features (see the removal plan's design facts), so it has its own plan, `docs/superpowers/plans/2026-11-21-review-gate-removal.md`, which is not approved and not scheduled.
2. `docs/specs/herdr-lineage-assistant-integration-20261028-20261029T034105Z/traceability.md:10` does not support "not enabled anywhere": the row is about the CI repair -> merge gate (spec 10.4), not the gateway service. Whether any host runs the service is unknown until it is checked (removal plan, Task 1).
3. The owner's sentence, verbatim: "our herdr-eng should contain everything for reviews and so. Custom CLAUDE.md stuff should be gone" `(owner, coordinator's reading)`. It replaces the section "Written rule for all tools" and the agent-rules row of the table: the rule lives in herdr-eng (a skill it installs, plus the SessionStart reminder), and the review lines in the owner's custom rule files are deleted after the owner's go (plan `2026-11-21-opus-review-gate.md`, Tasks 13 and 15).
