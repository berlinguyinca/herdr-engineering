---
name: coordinate
description: Check the other herdr panes, open pull requests and upstream main before starting work, before every push and when a failure looks shared, so two agents never do the same work, never collide on one branch or worktree, and never flood CI. Covers claiming work, merging main early, batching pushes, telling your failure from a shared one, and auto-merge once CI is green. Use at the start of any task in a repository or on shared infrastructure, before `git push` or `herdr-eng ship`, when CI fails in a file you did not change, and when ownership of an area moves. Triggers on "start", "fix", "push", "ship", "CI failed", "flaky", "someone else", "other session", "already", "merge".
---

# Coordinate: look around before you work, push and fix

Several agents work on this fleet at once, in herdr panes on several machines. Most wasted
work here was not wrong work: it was work someone else had already done, was doing, or owned.
Between 2026-12-09 and 12-11 alone:
- one Woodpecker breakage was fixed three ways (labels in herdr-engineering #1079, herdr-handoff #18
  and an unpushed commit; locale in #1084 and a conftest change) until the owner froze CI work and
  named one CI owner;
- a uv.lock failure was fixed twice (woodpecker-slurm #59 on the runner, herdr-engineering #1099),
  after hours spent watching PRs fail. The same commit passing and then failing pointed at the runner;
- pi-engineering #782 and main (#787, #790) built the same "quote the last result" guard. The
  merge took three conflict resolutions;
- two sessions staged pi releases (deploy/* branches) without knowing about each other;
- warnings and questions went to a CI owner that had already handed off, while the new owner
  could not be reached from this machine;
- pushes cancelled pipelines, including the one for the reviewed commit, while 26 heavy CI
  tasks waited for 4 agents.

The checks below take a minute or two. They guide; nothing blocks you. If a check finds an
owner or a duplicate, change course and say so in your report.

## 1. Before you start: who else is on this?

1. List the panes: `herdr agent list`. Read each pane's `terminal_title_stripped` (the session
   topic), `agent_status` and `pane_id`. `cwd` is usually the home directory for everyone and
   tells you nothing. Your own pane is `$HERDR_PANE_ID`.
2. For every pane whose title touches your repository, service or area, read what it is doing:
   `herdr agent read <pane_id> --source recent --lines 80`. Claude Code also has `ListAgents`
   (sessions by topic) and `SendMessage` (ask them directly).
3. Look upstream for the same change:
   - `gh pr list -R <owner>/<repo> --state open --search "<two or three keywords>"`, and the same
     with `--state merged` for the last few days;
   - `git fetch origin && git log --oneline origin/main -30 -- <the paths you will touch>`.
4. Look at the repository's worktrees and clones: `git worktree list`, and `ls ~/src/<repo>`
   before you clone something that may already be checked out. A worktree on a branch you did not
   create belongs to another session: never commit, reset, stash-pop or push in it.
5. Read the owner's standing decisions about the area (memory notes, AGENTS.md, CLAUDE.md).
   Some areas have one owner: since 2026-12-09 CI infrastructure (Woodpecker, the Slurm runner,
   CI images and agents) belongs to one CI session. Route such work to that owner, with the
   evidence you found, instead of fixing it from your session. An owner must be reachable:
   if they are not in `herdr agent list` or ListAgents on this machine, tell the user who the
   owner is and what you need, instead of messaging a session that handed off.
6. Releases and installed tools: before staging a release, check what is installed and staged
   (for pi: `~/.local/share/herdr-engineering/pi/installed.json` and
   `git branch -r --list 'origin/deploy/*'`). Before relying on an installed command, run its
   `--help` once: the installed `herdr-eng` can lag main and lack subcommands such as `ship`.

Then decide:
- **Someone is doing it:** do not start a second copy. Send them what you found and take a part
  that does not overlap, or move to your next task.
- **Main already has it:** reuse it. If your branch already overlaps, merge main and keep one
  version (see step 3).
- **An idle or done pane started it and stopped:** ask that pane or the owner before taking it
  over; never push to its branch.
- **Nobody:** claim it (step 2) and go.

## 2. Claim the work so others can see it

- Name your pane after the work: `herdr agent rename "$HERDR_PANE_ID" "<repo>: <what>"`.
- Use one branch and one worktree per piece of work, with a descriptive branch name. Push early
  with `herdr-eng ship --wip` (pushes, opens no PR) or open the PR as soon as the first commit
  is ready, so `gh pr list --search` finds it.
- When you hand off or ownership moves, write it where others look (the PR body, the memory
  note for that area) and tell the sessions that were routing work to you.

## 3. Upstream: merge main early and often

- Before every push and before every review run: `git fetch origin && git merge origin/main`.
  Merge, never rebase a pushed branch (that needs a force-push).
- If main gained the same feature or fix while you worked, keep one version: take main's
  where it is equivalent, keep only what yours adds, and say so in the PR.
- Stacked PRs: base the child on the parent's branch. When the parent merges (branches are
  deleted on merge), GitHub retargets the child to main: merge main into the child, run its
  tests, push.

## 4. CI: one push, one watch, and know whose failure it is

- Every push starts a full pipeline and cancels the one still running for that PR. Fix every
  finding you know of, run the local tests, then push once. Do not push to "see what CI says".
- When the queue is long (many pipelines `pending`, a pool down for maintenance), your push
  waits behind everyone else's. Batch harder; do not push again to "kick" it.
- Watch once: `gh pr checks <n> --watch --fail-fast` (exit 8 means pending), or one background
  wait. Never poll in a loop from the foreground.
- When a check fails in code you did not change, before fixing anything:
  1. reproduce it locally on your branch;
  2. check main's latest pipeline and the other open PRs: the same failure there means it is
     shared, not yours;
  3. search open PRs and the CI owner's notes for a fix already in progress;
  4. if the same commit passed before and fails now, the cause is the runner or its
     environment, not the code: give it to the CI owner instead of changing tests.

  A shared or infrastructure failure goes to its owner with the failing test and pipeline
  number. Then wait for their fix and merge main. Do not write a second fix.

## 5. Merge when green, without anyone pressing the button

- Where the base branch has `.herdr/pipeline.yaml` at `mode: on`, `herdr-eng ship` arms
  auto-merge and GitHub merges once the required checks are green: stop after `ship` succeeds
  and says auto-merge is armed. If it could not arm it, run `ship` again.
- Elsewhere arm auto-merge once, after the review: `gh pr merge <n> --auto --squash`, as the
  repository's AGENTS.md says. GitHub then merges when the required checks pass.
- Merge by hand only when the owner told you to for that PR. After a merge, the stacked
  children and the other open branches that touch the same files need main merged in.

## 6. Report

Say in your final message what you checked and what you found: which panes or PRs overlapped,
what you reused from main, what you routed to an owner and what you left to them.
