### Add: `herdr-eng sweep` and the `herdr-sweep` skill, a read-only census of every agent session on every host

- Why: finding out where every session is, what it needs and what is left took a hand-written bash probe that broke on
  macOS bash 3.2, a 5 s host timeout that reported reachable hosts as down, and a manual pass over removed worktrees.
- `herdr-eng sweep [--host] [--no-fetch] [--tails N] [--json] [--out DIR]` lists agent panes per host, probes each git
  toplevel once (fetch, ahead/behind, dirty, last commit, PR and CI state) with a Python probe that runs on macOS system
  Python, retries a silent host once with 60 s, and flags `pr_merged`, `needs_rebase`, `dirty`, `no_upstream`, `no_pr`,
  `cwd_missing`, `usage_limit_hint`. Results go to a self-ignoring `.herdr-sweep/<timestamp>/`; it never writes to a pane
  or changes a repo.
- `/herdr-sweep` (`/herdr::sweep`) installs on Claude Code, Codex, Pi and OpenCode and on every fleet host with the other
  skills, and turns the result into a "needs your decision / running / stalled / safe to close" report.
