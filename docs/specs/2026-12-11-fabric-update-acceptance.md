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
| A1 | `herdr-eng update` updates every fabric system: this machine plus every enabled `herdr machine list` machine (SSH target as `ansible_host`); `--host` narrows it | test: inventory built from a real `herdr machine list --json` shape; live: report lists local, beast, bender, macbook-pro, futurama | pass (test_this_machine_runs_locally…, test_the_fabric_is_every_enabled…; live --check listed local, beast, bender, macbook-pro, futurama) — live run after merge |
| A2 | This machine is updated locally (`ansible_connection: local`), never over SSH to its own name | test on the generated inventory; live: no "Could not resolve hostname bigmac" | pass (inventory test; live --check reached local with no SSH) |
| A3 | Never kills a running session: no herdr server restart/stop, no pane or agent close, no pi/claude process kill, anywhere in the command or the playbook path it runs | test that scans the CLI module and every role/task file it includes for herdr server stop/restart, pane.close, pkill/kill of agents; live: pane count per host unchanged before/after | pass (scan of command + 12 play files + 3 host scripts; negative samples caught) — live pane counts after merge |
| A4 | A busy host (agents running) still gets every non-disruptive step: herdr-eng release staged, skills, gh shim, pi build-gate (pi-engineering's runtime is not touched: it ships through its own release branches and `/pie update`); disruptive steps (fabric-agent restart, OS packages) wait and are reported `restart pending` | role test of the decision ("live" action on busy); live: a busy host reports `staged (restart pending)` | pass in --check (all 5 hosts busy → planned, not deferred); real staged run after merge |
| A5 | OS packages (apt/brew) are off unless `--os` | test on the extra vars; live report shows `os: skipped` | pass (play_vars test; os-packages and platform package installs gated) |
| A6 | `--check` changes nothing and shows the plan per host | test_check_mode_runs_the_play_with_check… (real clone, recording ansible-playbook): `--check` appended, roles path set, controller untouched; live dry run | pass (live --check on all 5 hosts, controller not pulled) |
| A7 | One clear report: a row per host with updated / staged (restart pending) / deferred / unreachable / failed, revision, and a herdr binary that differs from the pinned version as `herdr restart pending` (never restarted for you); `--json` gives the same data | test on the report renderer from a real ansible JSON callback sample; live run output | pass (renderer/host_row tests on a real captured play run) |
| A8 | An unreachable host does not stop the rest | test with an unreachable inventory host; live (if one is down) | pass (real unreachable host in the captured fixture) |
| A9 | herdr key `prefix+u` opens the update in a herdr popup (`--install-keys` path, reload-config only, never moves user bindings) | test via `pane_finder_keys` merge; live: binding present after `herdr server reload-config` status applied | pass (pane_finder_keys tests) — live install after merge |
| A10 | Claude: a `herdr-update` skill shipped from `herdr_engineering/skill_data/` that runs `herdr-eng update` | test that the skill installs and names the command; installed under ~/.claude/skills after fleet install | pass (test_herdr_update_skill) — installed after merge |
| A11 | pi: `/herdr update [--check] [--os] [--host h]` in pi-engineering, plain command like `/room`, progress via `ctx.ui.setStatus`, one final `notify`, completions via `toAutocompleteItems`, listed in smoke-commands/smoke-load and docs/usage.md | pi-engineering integration test with a real pi session and a real `herdr-eng` stand-in binary on PATH that records argv; `npm run test:e2e` | pi-engineering PR: 18 tests, typecheck, lint, e2e pass |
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
