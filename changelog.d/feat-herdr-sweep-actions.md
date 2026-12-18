### Add: `sweep close-stale`, `sweep scan` and `sweep conflicts` for the fleet sweep

- Why: the sweep could name stale panes, leaked secrets and clashing agents, but a person still had to act on every one by hand.
- `sweep close-stale` is a dry run by default. `--apply` (with `--host` or `--all-hosts`, `--limit` default 10) re-checks every
  pane live and closes only idle, unfocused, quiet (`--min-quiet`, default 6h), clean panes whose work is merged or whose
  cwd is gone, with no unpushed commits outside a merged PR and no unconfirmed handoff successor. It closes through
  `herdr pane close` only and writes an append-only audit row per pane. `--also-worktrees` prints cleanup commands, never runs them.
- `sweep scan` is read-only: secrets and hygiene findings with redacted previews (first 4 and last 2 characters); the full
  value is never stored, logged or written to tail files. `--ignore <fingerprint>` silences a finding. Findings feed triage and the inbox.
- `sweep conflicts` ranks overlapping files, shared branches, migration and lockfile collisions and stacked PRs that need a retarget.
- Fix: `sweep inbox --refresh` now fails loudly and marks data age when the refresh fails; `repo_family` updates on
  conflict; `slug()` truncation collisions get a short stable hash.
