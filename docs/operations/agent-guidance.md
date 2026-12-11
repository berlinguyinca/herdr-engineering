# Guiding agents out of the places they get stuck

Principle: guide, never just block. Every pattern below pairs the failure with the action to take
instead. Evidence is 14 days of real sessions on one workstation (94 sessions with the waiting
pattern analysed; scripts under `~/.local/share/agent-stuck-research/`).

Layers:

- **Block** (`HERDR:VERIFY` activation block): one rule plus the right action per line, installed into
  `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, `~/.pi/agent/AGENTS.md` and
  `~/.config/opencode/AGENTS.md` by `scripts/install-verify-skills.py --activate`. Works on every harness.
- **Hook** (Claude Code only): managed hooks in `~/.claude/settings.json`, installed by
  `herdr-eng workflow install` (the same installer and marker as the SessionStart "Engineering
  defaults" hook). They add `additionalContext`; they never set `permissionDecision` for guidance.
  Code: `herdr_engineering/agent_guidance.py`, wired in `herdr_engineering/workflow_hooks.py`.
- **Tool**: `herdr-eng doctor ssh` (`herdr_engineering/doctor_ssh.py`).

| # | Pattern | Evidence | Guidance | Owner |
|---|---------|----------|----------|-------|
| 1 | Sleep-and-poll waiting for builds, CI, logs | 29 of 94 sessions, about 11 h idle; Claude Code only rejects `sleep N; cmd` after the attempt | Start the work in the background, wait once on a condition (`run_in_background` + one Monitor `until <check>; do sleep 5; done`); CI: `gh pr checks <n> --watch --fail-fast` or `gh run watch --exit-status` | Block line "Waiting"; PreToolUse hook (before the attempt) |
| 2 | Retrying variants after an auto-mode classifier denial (ssh, `gh pr merge`, secret reads) | 21 denials in 12 sessions | Note it as blocked, continue, report the exact command | Block line "Denied" |
| 3 | SSH: `Host key verification failed`, `Permission denied (publickey)` with guessed key paths, `Could not resolve hostname` | venus, whiteale, gose, hive, bender, beast | `ssh -o BatchMode=yes <host>`; on failure run `herdr-eng doctor ssh <host>` and report; never search `~/.ssh`, vaults or keys; never add or replace a host key (no `ssh-keyscan >> known_hosts`, no `ssh-keygen -R`): report the fingerprint (`ssh-keyscan <host> \| ssh-keygen -lf -`) to the owner and stop. `doctor ssh` refuses hosts starting with `-` and passes `--` before the host | Block line "SSH"; `doctor ssh` |
| 4 | Missing tools or modules (`No module named yaml` from system `python3 -I`), missing git identity | several sessions | Install the tool (uv, brew); already in the verification block ("A missing build or test tool is something to install") | Block (existing line) |
| 5 | Identical call at least 3 times; `gh pr checks` exit 8 treated as failure | 59 signatures in 16 sessions | Change approach on the 3rd identical call; exit 8 means pending, use `--watch` | Block line "Repetition"; PostToolUse hooks |
| 6 | Guessed CLI flags or subcommands (`invalid choice`, `unrecognized arguments`) | 22 in 11 sessions | Read `<cmd> --help` before the first use and before retrying | Block line "Help first"; PostToolUse hooks |
| 7 | Subagents calling a non-existent tool (`No such tool available: bash`) | seen in subagent sessions | Not solved here: the tool name is a harness property (Claude Code names it `Bash`), so the fix belongs in the subagent's prompt | Open |
| 8 | Agents parked on an owner question for 10 h and 69 h | two sessions | Take the safe default, record the open question in the report, continue | Block line "Owner questions" |

Secrets (parallel PR): the block names `herdr-eng secret run` and `herdr-eng secret path` so agents use
secrets by name and never print a value.

## Hooks

Field names come from the Claude Code hooks reference (code.claude.com/docs/en/hooks): every event
carries `session_id`, `cwd`, `hook_event_name`, `tool_name`, `tool_input`; `PostToolUse` adds
`tool_response` (Bash: `stdout`, `stderr`, `interrupted`, `isImage`); `PostToolUseFailure` adds `error`
(Bash: first line `Exit code N`) and `is_interrupt`. A non-zero Bash exit is delivered as
`PostToolUseFailure`, which is why the installer registers both post events.

- **PreToolUse (Bash)**: a foreground `sleep N` with N of at least 5 seconds inside a loop or chained to
  another command, or `watch -n`, gets the waiting guidance. `run_in_background` commands, heredoc
  bodies and a lone `sleep` are left alone. The existing push guard keeps precedence.
- **PostToolUse / PostToolUseFailure (all tools)**: identical calls (tool name plus whitespace-normalised
  input, hashed) are counted per session in
  `$XDG_STATE_HOME/herdr-engineering/hooks/<session_id>.json` (default `~/.local/state`); only hashes are
  stored, files older than 7 days are pruned. Every 3rd identical call injects "Same call made 3 times
  with the same result. Change approach: read the error, check --help/docs/code, or report it."
  Bash output containing `invalid choice`, `unrecognized arguments`, `unknown option`, `No such option`
  injects "Read `<cmd> --help` before retrying."; `gh pr checks` with exit 8 injects "exit 8 = checks
  pending; wait with `gh pr checks <n> --watch`".
- Install or refresh with `herdr-eng workflow install` (or `repair` when the status is stale); remove with
  `herdr-eng workflow uninstall`.

## `herdr-eng doctor ssh [host...]`

Hosts default to the fleet inventory (`ansible/inventory/hosts.yml`, found like `herdr-eng fleet`). Each
host is probed with `ssh -o BatchMode=yes -o ConnectTimeout=8 <host> true` and the real stderr is
classified: `ok`, `host_key_unknown`, `host_key_changed`, `auth_failed`, `unresolvable`, `timeout`, plus
`refused`, `unreachable` and `error`. The table lists the fix per failing host (`--json` for machines).
It never reads or prints a private key, never passes `-i`, and removes host-key fingerprints from
the detail. Exit 0 only when every host is `ok`.

Coordinate: the block points at `skills/coordinate/SKILL.md`, which tells agents to check other herdr
panes, open and merged PRs, `origin/main` and area owners before starting, before every push and when
CI fails in code they did not change. Evidence: duplicate CI fixes (#1079, herdr-handoff #18, #1084),
the uv.lock fix written twice (woodpecker-slurm #59, #1099), pi-engineering #782 duplicating main's
#787/#790, and parallel pi release staging, all 2026-12-09 to 12-11.
