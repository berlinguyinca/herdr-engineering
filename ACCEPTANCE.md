# Acceptance contract - one command to update every fabric system without killing running sessions

Source: owner messages 2026-12-11 ("a command in herdr to update all systems in the fabric without killing running
sessions"; "also available as skill in pi, just like /pie update, we want /herdr update").   Owner: berlinguyinca
Target: repo berlinguyinca/herdr-engineering, branch `feat/fabric-update` (this PR); companion PR in
berlinguyinca/pi-engineering for the pi `/herdr` command. Deploy: the normal fleet install on bigmac (controller), then
one real run across the fabric.
Reference to match: `/pie update` in pi-engineering (`src/runtime/host/extension.ts` `update()`: flags, status line
progress, one final notify, completions via `toAutocompleteItems`); `/room` for a plain command that runs a binary.

## Criteria
| # | Criterion | How it is verified | Status |
|---|---|---|---|
| A1 | `herdr-eng update` updates every fabric system: this machine plus every enabled `herdr machine list` machine (SSH target as `ansible_host`); `--host` narrows it | test: inventory built from a real `herdr machine list --json` shape; live: report lists local, beast, bender, macbook-pro, futurama | open |
| A2 | This machine is updated locally (`ansible_connection: local`), never over SSH to its own name | test on the generated inventory; live: no "Could not resolve hostname bigmac" | open |
| A3 | Never kills a running session: no herdr server restart/stop, no pane or agent close, no pi/claude process kill, anywhere in the command or the playbook path it runs | test that scans the CLI module and every role/task file it includes for herdr server stop/restart, pane.close, pkill/kill of agents; live: pane count per host unchanged before/after | open |
| A4 | A busy host (agents running) still gets every non-disruptive step: herdr-eng release staged, skills, gh shim, pi build-gate, pi-engineering runtime staged (pi swaps at its own safe point); disruptive steps (fabric-agent restart, OS packages) wait and are reported `restart pending` | role test of the decision ("live" action on busy); live: a busy host reports `staged (restart pending)` | open |
| A5 | OS packages (apt/brew) are off unless `--os` | test on the extra vars; live report shows `os: skipped` | open |
| A6 | `--check` changes nothing and shows the plan per host | test: `--check` runs ansible in check mode and the controller is not pulled; live dry run | open |
| A7 | One clear report: a row per host with updated / staged (restart pending) / deferred / unreachable / failed, revision, and a herdr binary that differs from the pinned version as `herdr restart pending` (never restarted for you); `--json` gives the same data | test on the report renderer from a real ansible JSON callback sample; live run output | open |
| A8 | An unreachable host does not stop the rest | test with an unreachable inventory host; live (if one is down) | open |
| A9 | herdr key `prefix+u` opens the update in a herdr popup (`--install-keys` path, reload-config only, never moves user bindings) | test via `pane_finder_keys` merge; live: binding present after `herdr server reload-config` status applied | open |
| A10 | Claude: a `herdr-update` skill shipped from `herdr_engineering/skill_data/` that runs `herdr-eng update` | test that the skill installs and names the command; installed under ~/.claude/skills after fleet install | open |
| A11 | pi: `/herdr update [--check] [--os] [--host h]` in pi-engineering, plain command like `/room`, progress via `ctx.ui.setStatus`, one final `notify`, completions via `toAutocompleteItems`, listed in smoke-commands/smoke-load and docs/usage.md | pi-engineering integration test with a real pi session and a real `herdr-eng` stand-in binary on PATH that records argv; `npm run test:e2e` | open |
| D1 | Compiles | herdr-engineering: `ruff check` on changed files + import; pi-engineering: `npm run typecheck` | open |
| D2 | All local tests pass | the changed test files and the repo's own suites for the touched areas (fleet, pane_finder_keys, skills); pi: `npm test` | open |
| D3 | CI green | Woodpecker pipelines on both PRs' last commits, merged by CI | open |

## Invariants
- Never restart herdr; never lose a pane ("We cannot loose any of them"). Only `herdr server reload-config`.
- Never block agents, guide them; a busy host is updated without disruption, not skipped forever.
- Real dependencies in tests; no mocks/stubs/fakes (a recording stand-in binary on PATH is a real process, used only
  where the real one would change the fleet).
- Ship with `herdr-eng ship`; CI merges at mode on; never merge by hand, never force-push.
- Changelog via `changelog.d/<branch>.md`, not `CHANGELOG.md`.
- Secrets stay in their files; never printed (the control-plane API key is no_log already).
- Don't touch CI infra (owned by the CI orchestrator).

## Out of scope
- Upgrading the herdr binary in place (only reported as pending).
- Hosts that are not fabric machines and not in the private inventory.
