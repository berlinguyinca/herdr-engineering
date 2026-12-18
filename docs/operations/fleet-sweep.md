# Fleet sweep: `herdr-eng sweep` and `/herdr-sweep`

Question it answers: "check all my herdr sessions on all hosts, fetch upstream, say where each is, what it needs and what
work is left."

## Command

```
herdr-eng sweep [--host LABEL ...] [--no-fetch] [--tails N] [--rebase-threshold N] [--json] [--out DIR]
```

- Hosts: `local` plus every enabled `herdr machine list` machine. The herdr **label** is used for
  `herdr --machine <label> pane list`; the saved **target** is the ssh destination for the probe (`bigmac` is
  `mac-studio`). A host that does not answer in 8 s is retried once with 60 s before it is reported `unreachable`.
- Panes with an agent (not `shell`) become rows `{host, agent, status, cwd, title, label, pane_id, session_id,
  handoff_id}`; `foreground_cwd` is preferred over `cwd`.
- Each distinct git toplevel per host is probed once by `herdr_engineering/fleet_sweep_probe.py`, sent to the host as
  stdin of `python3 -` (Python, not bash: macOS bash 3.2 has no associative arrays). `git fetch --all --prune` (60 s),
  branch, upstream, ahead/behind upstream and default branch, dirty count, last commit, and when `gh` works
  `gh pr list --head <branch> --state all` with a CI summary (20 s). `gh` missing or unauthenticated is reported, not
  fatal. Woodpecker is never called. `~`, non-repos and removed worktrees are reported as `home`, `not_git`, `missing`.
- Read-only: nothing is written to a pane, and no repo is pulled, merged, checked out or reset (`fetch` updates remote
  refs only; `--no-fetch` skips even that).
- `--tails N` saves the last N lines of each pane under `<out>/tails/<host>/<pane>.txt`; the JSON carries only
  `tail_file`, never the text, so the document stays small.
- Output: `<out>/sweep.json` (schema_version 1) and a table; default `<out>` is `./.herdr-sweep/<UTC timestamp>/`, whose
  parent holds a `.gitignore` containing `*`.

## Flags (closed set)

| flag | meaning |
|---|---|
| `pr_merged` | the branch's PR is MERGED: the session is stale |
| `needs_rebase` | behind the default branch by more than the threshold and the PR is not merged |
| `dirty` | uncommitted files |
| `no_upstream` | branch has no upstream |
| `no_pr` | `gh` worked and found no PR for a non-default branch |
| `cwd_missing` | the pane's directory no longer exists |
| `usage_limit_hint` | the pane tail mentions a usage or weekly limit (needs `--tails`) |

A merged PR with a large behind count is a squash-merge artifact (`squash_merge_artifact: true`), not drift.

## Skill

`herdr-sweep` (`herdr_engineering/skill_data/herdr-sweep`, symlinked at `skills/herdr-sweep`) is installed by
`herdr-eng summary install` into the Claude, Codex, Pi and OpenCode skill directories (plus an OpenCode command), by
`scripts/install.sh`, and on every fleet host through `ansible/tasks/summary-skill.yml`. It runs the command with
`--json --tails 120`, groups panes into work items, fans out one read-only subagent per host group (sequential fallback
where a harness has no subagents) and writes the report; it never closes panes, merges, pushes or deploys.
