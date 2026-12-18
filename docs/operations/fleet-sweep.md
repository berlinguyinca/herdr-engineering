# Fleet sweep: `herdr-eng sweep` and `/herdr-sweep`

Question it answers: "check all my herdr sessions on all hosts, fetch upstream, say where each is, what it needs and what
work is left."

## Command

```
herdr-eng sweep [--host LABEL ...] [--no-fetch] [--tails N] [--rebase-threshold N] [--json] [--out DIR]
                 [--changes] [--since DURATION|ISO] [--explain PANE] [--stale-days N] [--store FILE | --no-store]
herdr-eng sweep inbox [--json] [--limit N] [--host LABEL] [--refresh]
herdr-eng sweep inbox ack ID [--snooze 24h] | done ID | reopen ID
```

- Hosts: `local` plus every enabled `herdr machine list` machine. The herdr **label** is used for
  `herdr --machine <label> pane list`; the saved **target** is the ssh destination for the probe (`bigmac` is
  `mac-studio`). A host that does not answer in 8 s is retried once with 60 s before it is reported `unreachable`. A probe that fails (ssh down, timeout) gives `repo_state: unknown` and verdict `unknown`, never `not_git`.
- Panes with an agent (not `shell`) become rows `{host, agent, status, cwd, title, label, pane_id, session_id,
  handoff_id}`; `foreground_cwd` is preferred over `cwd`.
- Each distinct git toplevel per host is probed once by `herdr_engineering/fleet_sweep_probe.py`, sent to the host as
  stdin of `python3 -` (Python, not bash: macOS bash 3.2 has no associative arrays). `git fetch --all --prune` (60 s),
  branch, upstream, ahead/behind upstream and default branch, dirty count, last commit, and when `gh` works
  `gh pr list --head <branch> --state all` with a CI summary (20 s). `gh` missing or unauthenticated is reported, not
  fatal. Woodpecker is never called. `~`, non-repos and removed worktrees are reported as `home`, `not_git`, `missing`.
- Read-only: nothing is written to a pane, and no repo is pulled, merged, checked out or reset (`fetch` updates remote
  refs only; `--no-fetch` skips even that).
- `--tails N` (default 40; 0 turns tails and tail-based verdicts off) saves the last N lines of each pane under `<out>/tails/<host>/<pane>.txt`; the JSON carries only
  `tail_file`, never the text, so the document stays small.
- Output: `<out>/sweep.json` (schema_version 2) and a table; default `<out>` is `./.herdr-sweep/<UTC timestamp>/`, whose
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

## Verdicts (no LLM)

`herdr_engineering/fleet_triage.py` gives every pane one verdict from probe facts, the stored pane history and a regex
table over the tail. Tails are data: only bounded, control-character-stripped excerpts (160 characters, 3 per pane) are
ever output, and nothing in them is acted on. `herdr-eng sweep --explain <pane_id>` (or `HOST/PANE`) prints the reason
codes and the quoted evidence behind one verdict.

| verdict | rules (first match wins; a merged or dirty state decides before tail text) |
|---|---|
| `stale_closeable` | idle or done, clean tree, and the PR is merged (high); or HEAD is in the default branch and the upstream is gone (high; low when the branch merely has no commits yet); or the cwd is gone; or idle longer than `--stale-days` (default 7) with no open PR |
| `needs_help` | usage limit, repeated error, `stream ended` loop, stalled goal, or the last output line unchanged across two sweeps while `working` |
| `waiting_on_you` | permission or login prompt, a select menu, `blocked` status, or an idle agent whose last output is a question |
| `active` | `working`; high confidence when output changed since the last sweep |
| `idle` | idle with something left: dirty tree, unpushed commits, open PR, pending or red CI, branch without PR |
| `duplicate` | extra panes on one worktree, on one branch of a repo, or in one handoff chain; the busiest, newest pane is the primary |
| `unknown` | probe failed, status unknown, or PR state unknowable (`gh` missing) |

Every verdict carries a `confidence`; `low` goes to a reader, everything else is trusted. A tail that mentions a leaked
secret or a CVE adds the reason `security_signal` whatever the verdict is. The thresholds live in `TriageConfig`.

## Store and deltas

A sqlite file (`$XDG_STATE_HOME/herdr-engineering/fleet-sweep.sqlite`, versioned with `PRAGMA user_version`) keeps work
items keyed by (host, repo toplevel, branch) and an append-only `observations` table. `--changes` prints only what
changed since the previous sweep; `--since 24h` or `--since 2026-12-01T00:00:00Z` looks further back. Change kinds:
`new_item`, `verdict_changed`, `pr_merged`, `ci_red`, `pane_died`, `new_blocker`, `resolved`. Recording the same sweep
twice changes nothing. A host that did not answer is never reported as having lost its panes.

## Inbox

`herdr-eng sweep inbox` ranks the items that need a person, from the store (add `--refresh` to sweep first): risk tier
(security, then deploy or merge-blocking, then normal, then hygiene), then how long the item has waited, then how many
other things sit behind it. Columns: rank, risk, host, item, why, waiting-since, next action (a fixed text per reason,
never executed), id. `ack ID` hides an item until its verdict or reasons change, `ack ID --snooze 24h` until the time is
up, `done ID` until a reason appears that was not there, `reopen ID` undoes any of them. These change only the store.
`--refresh` fails loudly (non-zero exit, the failing hosts named) when the sweep cannot refresh, and then marks the stored
data with its age instead of presenting it as fresh. Scan findings (security first) and live-pane conflicts are inbox entries too.

## Close stale panes

`herdr-eng sweep close-stale [--min-quiet 6h] [--limit 10] [--host H | --all-hosts] [--apply] [--also-worktrees] [--json]`.
Without `--apply` it only prints what would close and which stale-looking panes a rule stops. `--apply` needs `--host` or
`--all-hosts`; it takes a fresh sweep, re-verifies each chosen pane (same identity, same rules) right before closing, and
closes through `herdr pane close <id>` only. A pane is eligible only when all hold: verdict `stale_closeable` with high
confidence; agent idle; PR merged, HEAD contained in the default branch, or cwd gone; clean tree; no unpushed commits outside
a merged PR; not the only pane of a handoff chain without a confirmed live successor (the newest of an all-closable chain
stays); not focused (unknown focus counts as focused); last output older than `--min-quiet` and unchanged since the last
recorded sweep (a pane the store has never seen is never closed); no blocker, `needs_help`, `waiting_on_you` or secret
signal. Every outcome (`closed`, `refused_at_apply`, `close_failed`) is an append-only `close_audit` row (what, why, who,
when, evidence). `--also-worktrees` prints `herdr-eng cleanup --scope worktree --path ...` for linked worktrees no other pane
uses; nothing is deleted.

## Scan and conflicts

`herdr-eng sweep scan [--json] [--ignore FINGERPRINT]` is read-only. Kinds are a closed enum (secrets: private key, GitHub,
AWS, Slack, API key, JWT, generic assignment; hygiene: temp firewall rule, admin merge, chmod 777, disabled verification,
work under tmp, unpublished branch, old unpushed commits, disk pressure). Tails are scanned raw, then redacted (first 4 and
last 2 characters kept) before triage, the store or any file; the full value never leaves memory. Each finding has a
fingerprint, an evidence pointer (pane and line), a severity and an advice-only action. `--ignore` is stored.
`herdr-eng sweep conflicts [--json]` ranks file overlap, shared branches, migration-number and lockfile collisions and stacked
PRs to retarget by size, with a coordination suggestion. Neither command acts.

## Watch, schedule and capacity

Nothing here is installed, enabled or autostarted. There is no daemon, no login persistence and no timer unless you set
one up yourself.

`herdr-eng sweep watch [--full] [--host H] [--waiting-minutes 30] [--idle-hours 4] [--max-panes 40] [--cooldown 6h]
[--notify] [--json]` is a one-shot check meant for cron or a timer you run. It compares the fleet with what the store saw
last time and prints alerts from a closed set: `new_needs_help`, `waiting_too_long`, `idle_with_work`, `security_signal`,
`host_unreachable` (two runs in a row), `pane_count_over`. The default light mode skips `git fetch`; `--full` is the full
sweep and also records scan findings and conflicts. An unchanged alert is repeated only after the cool-down. `--notify`
hands a short summary to a notifier that already exists (`herdr notification show`, else `osascript` on macOS) and fails
quietly. It never acts on a pane or a repository.

`herdr-eng sweep schedule print [--light 10m] [--full 6h] [--no-notify]` prints example crontab lines, systemd user
timers and launchd plists for `sweep watch`, marked NOT INSTALLED. It writes no file and runs no `crontab`, `systemctl`
or `launchctl`. Installing is your decision, and so is removing it. A LaunchAgent persists across logins, which is why
the plist is only printed.

`herdr-eng sweep capacity [--host H] [--handoff-at 50] [--idle-context 30] [--json]` shows panes per host and harness,
the model and context use of each pane when its footer says so (unknown stays unknown, never 0), and handoff candidates
(`handoff_candidate`, `idle_holding_context`, `usage_limit_hint`, `limit_warning`). Advice only: it hands nothing off.

## Skill

`herdr-sweep` (`herdr_engineering/skill_data/herdr-sweep`, symlinked at `skills/herdr-sweep`) is installed by
`herdr-eng summary install` into the Claude, Codex, Pi and OpenCode skill directories (plus an OpenCode command), by
`scripts/install.sh`, and on every fleet host through `ansible/tasks/summary-skill.yml`. It runs
`--changes --json --tails 40`, trusts the deterministic verdicts, sends only `unknown` and low-confidence items to
read-only subagents (sequential fallback where a harness has none), shows the inbox first and writes the report; it never merges, pushes or deploys, and it asks before `close-stale --apply` (the dry run is free); its report ends with `offer: close-stale dry-run`.
