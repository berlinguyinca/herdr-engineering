# Fleet supervisor

`herdr-eng supervisor` lets one dedicated agent pane watch every agent pane in the fleet (local plus the
saved machines bender, beast, bigmac and futurama), see which ones wait on a human and what the answer is.
v1 is **read-only by default**: nothing is sent to a pane unless you pass `--apply` and the policy says
APPROVE.

## Running the supervisor pane

1. Open a pane with the supervisor agent (claude, codex or pi) and give it `templates/supervisor-agent-prompt.md`.
2. The agent drives these commands:

| Command | What it does |
|---|---|
| `herdr-eng supervisor run --once --json` | one pass: scan, classify, policy, act-or-escalate (dry-run unless `--apply`) |
| `herdr-eng supervisor scan [--machine L] [--json] [--all]` | table or JSON of findings; never sends keys |
| `herdr-eng supervisor digest [--json]` | compact digest: counts by machine, who waits, approved vs escalated, session goals |
| `herdr-eng supervisor context <pane>` | big-picture record for `<pane id>` or `<machine>/<pane id>` |
| `herdr-eng supervisor policy check\|show [--policy F]` | validate or print the policy |
| `herdr-eng supervisor run --interval 60 --apply` | loop forever and really send approved keys |

Exit codes: `0` ok; `2` invalid policy or usage; `3` no machine could be queried; `4` pane not found.

## How a pass works

1. **Scan**: `herdr agent list` locally and with `--machine <label>` per enabled saved machine. A pane whose
   status is `working` is skipped unless its `state_change_seq` has not moved for `--stall-minutes` (default 20).
   An unreachable machine is reported under `errors`, the rest are still scanned.
2. **Classify** (`classify.py`, pure): the visible screen becomes a `PromptKind` (permission, continue_confirm,
   question_choice, question_freeform, error_stall, done_idle, none), an excerpt, the keys that would answer it
   and the requested command or action.
3. **Context** (`context.py`): for every pane that is waiting, the session's objective, repo, branch, PR links,
   handoff origin, last assistant sentence and a drift note, from the session transcript (read-only), cached
   under the state directory for 15 minutes. Remote machines' transcripts are not readable from this host, so
   their records carry a note and no branch; branch-gated approvals therefore escalate there.
4. **Policy** (`policy.py`): first matching rule wins; no match is ESCALATE.
5. **Act** (`act.py`): ESCALATE raises one deduplicated attention item per pane and prompt. APPROVE without
   `--apply` is only reported. APPROVE with `--apply` re-reads the screen, aborts when the prompt changed
   (excerpt hash), sends only allowlisted keys (`enter`, `y`, `1`), then checks that the pane left the prompt.

## Policy

Default file: `~/.config/herdr-eng/supervisor-policy.yaml` (override with `--policy`); when absent the shipped
`config/supervisor-policy.default.yaml` applies. Keys per rule: `id`, `verdict` (approve|escalate|ignore), `reason`,
`harness[]`, `kind[]`, `action` (regex on the requested command), `cwd_glob[]`, `machine[]`, `branch` (regex that
must match the session's git branch; unknown branch never matches). Unknown keys are an error.

The default approves read-only commands, test/lint/build, `herdr-eng ship`, git work and edits on non-main
branches, and removing worktrees under `~/.local/share/worktrees`. It always escalates force push, push or merge
to main, recursive deletes elsewhere, docker removal, credential or secret handling, deploys and production,
anything mentioning bender, rollout or herdr-deploy, payments, sudo, questions, errors and every unrecognised
prompt. An APPROVE whose action has a second line that is not a plain sentence is downgraded to ESCALATE
(`guard-multiline`), because a second line could be another shell command.

## Safety model

* Dry-run by default; `--apply` is required to send anything.
* Fail closed: unknown prompt, unknown branch, changed screen or unlisted key means no send.
* Screens are never sent anywhere; the audit log keeps a 400 character excerpt and its hash.
* The supervisor must not edit its own permission settings or the policy without human approval.

## Audit log

`$HERDR_ENGINEERING_STATE/supervisor/audit.jsonl` (default `~/.local/share/herdr-engineering/state/supervisor/`),
append-only JSONL: one `finding` row per non-ignored finding and one `action` row per action with `ts`, `pane`,
`excerpt_hash`, `rule_id`, `verdict`, `keys` and `result`
(`dry_run`, `escalated`, `aborted_screen_changed`, `sent_verified`, `sent_unverified`, `send_failed`, ...).
The same directory holds the context cache and `stall.json`.

## Known gaps (v1)

* Permission prompt fixtures for claude and codex are synthetic (`synthetic_*.txt`); no live prompt was on any screen when they were captured. Pi has no known permission dialog; only `(y/n)` style confirms are recognised.
* Attention items live in the in-process attention center, so they are visible to a long-running `run --interval`, not across processes.
* The default policy file is not part of the installed wheel; an install without the repo checkout has no default policy and fails with a policy error (exit 2) until it is copied to the user policy path.
