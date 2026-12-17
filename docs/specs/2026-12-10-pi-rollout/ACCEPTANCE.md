# Acceptance contract: pi-engineering rollout through herdr

**Source:** owner request on 2026-12-10, in the "Final_context_overflow error on chat.metabolomics.us" session. The owner asked to adopt the manual flow used that evening, which updated pi-engineering, restarted the herdr pi panes and continued them, as a repeatable approach in herdr-engineering. They approved the proposal: "please do".

**Owner:** berlinguyinca

**Target:**
- PR 1, repo berlinguyinca/pi-engineering, branch `feat/herdr-build-revision-token`
- PR 2, repo metabolomics-us/herdr-engineering, branch `feat/pi-rollout`

**Reference to match:** the manual run on 2026-12-10, roughly 20:00–20:10 PST, on bigmac.
1. A deploy branch was made from the current `deploy/*` plus `origin/main`.
2. Lint, typecheck and `npm test` ran.
3. The branch was pushed and staged with `ansible/files/stage-release.py --kind pi --revision <sha>`.
4. `herdr agent list` found the pi panes.
5. For each idle pane: `/quit`, confirm the old process exited, then `pi --session <id>` in the same pane.
6. Confirm the new build, then `herdr agent prompt` with a continue message.

## Design (fixed)

- **Session identity** comes from herdr's own pi integration (`herdr integration install pi`, which writes `~/.pi/agent/extensions/herdr-agent-state.ts`). It calls `pane.report_agent_session`, and the result is read back from `AgentInfo.agent_session` in `herdr agent get/list`.
  - **Fallback** when a pane has no `agent_session`: after `/quit`, pi prints `To resume this session:` followed by `pi --session <id>` on the next line. Parse that from `herdr pane read`.
- **Build identity** comes from PR 1. On session start, pi-engineering reports its build revision to herdr with `pane.report_metadata`, using `source: "pi-engineering"` and token `pi_eng_rev` set to the full 40-hex revision. It is read back from `AgentInfo.tokens.pi_eng_rev`.
  - It does this only when `HERDR_PANE_ID` and the herdr socket are present. Otherwise it does nothing and never fails, because pi must stay usable without herdr.
- **The rollout command** is `herdr-eng pi-rollout`, in herdr-engineering. It reuses `stage-release.py` for staging and the `herdr` CLI (local, or `--machine <label>` for remote hosts) for discovery and control. It does not use `fleet-watch`, which is a separate rollout path.

## Criteria

| # | Criterion | How it is verified | Status |
|---|---|---|---|
| P1 | pi-engineering reports `pi_eng_rev` (40-hex build revision) to herdr through `pane.report_metadata` on session start and on resume | Unit test against a real Unix-socket server that records the request; then live: restart one bigmac pi pane on a build with PR 1 and check `herdr agent get <pane>` shows `tokens.pi_eng_rev` | open |
| P2 | Without herdr (no `HERDR_PANE_ID`, no socket, or socket refusing), pi starts normally and reports nothing | Unit tests for each case; no throw, no blocking beyond a short timeout | open |
| P3 | The revision reported is the same one the status bar shows (`Pi Engineering 0.2.0-<rev12>`) | Unit test that both come from the same source | open |
| R1 | `pi-rollout plan` (dry run) lists every pi pane on the target machine(s) with pane id, session id (with source: `agent_session` or `unknown`), current `pi_eng_rev` and status, plus the target revision, and changes nothing | Run against the live local herdr; compare with `herdr agent list` | open |
| R2 | `pi-rollout stage --revision <sha>` stages through `stage-release.py --kind pi` and confirms `installed.json` and `~/.pi/agent/settings.json` packages point at the revision | Test with a temp `--home`; live run on bigmac with an already-staged revision (no-op, `changed: false`) | open |
| R3 | `pi-rollout build` creates `deploy/<date>-<topic>` from the current deploy branch (read from `installed.json`) plus `origin/main`, stops on merge conflict, runs lint, typecheck and `npm test`, and pushes only if all pass | Tests with a real temp git repo for branch and merge logic, including the conflict case; live dry run against pi-engineering | open |
| R4 | `pi-rollout restart` restarts only idle panes, and one canary first. Each restart: `/quit`, wait for the old pid to exit, `pi --session <id>` in the same pane, then check `pi_eng_rev` equals the target (or, if a pane does not report it, that the new pid started after staging) | Live on bigmac: restart the 4 pi panes onto the release built for this work; verify with `herdr agent get` | open |
| R5 | A working (non-idle) pane is never interrupted. It is queued and restarted when it goes idle, up to a timeout, after which it is reported as skipped | Test with a fake-free state source (recorded herdr JSON fixtures from the live server) plus a live check that a busy pane is skipped | open |
| R6 | If the canary does not come back on the target revision, the rollout stops, restages the previous revision and restarts the canary on it | Test of the decision logic; a live check is not required (destructive), documented in the runbook | open |
| R7 | `--continue` sends the standard continue message with `herdr agent prompt` to each restarted pane. The message names the new build and says to ask again about any pending decision rather than assume yes | Live: the panes receive it (`herdr pane read`) | open |
| R8 | Every rollout writes a JSON record (revision, previous revision, panes, per-pane result, rollback) under the herdr-engineering state directory | Test plus inspection of the live record | open |
| R9 | `pi-rollout doctor` reports whether the herdr pi integration is installed; `--install-integration` installs it via `herdr integration install pi` | Live `doctor` on bigmac | open |
| R10 | Runbook `docs/operations/pi-rollout.md` and an update to the pi release memory note | Files exist; memory updated | open |
| D1 | Both build | pi-engineering: `npm run lint && npm run typecheck`. herdr-engineering: the repo's lint and type commands (from `pyproject.toml`) | open |
| D2 | All local tests pass | pi-engineering: `npm test` (with pytest available). herdr-engineering: `uv run pytest` for the new tests and the suites they touch | open |
| D3 | CI green on both PRs | `gh pr checks` on the last pushed commit (Woodpecker) | open |

## Invariants

- Never interrupt a working agent. The continue message never counts as owner approval of anything a session was waiting on.
- Never commit to `main`. Work in worktrees under `~/.local/share/worktrees/`, never force-push, and never push `main`.
- herdr-engineering has `.herdr/pipeline.yaml` at `mode: on`. Ship through `herdr-eng ship`. Never run `gh pr merge` or arm auto-merge; CI merges.
- CI is Woodpecker only; no GitHub Actions. Never use or write Woodpecker tokens. While the CI freeze (2026-12-09) lasts, CI-infrastructure problems go to the "CI coordination across agent sessions" session.
- Real dependencies in tests, no mocks, stubs or fakes. Use real temp git repos and real Unix sockets, and recorded live herdr JSON as fixtures for parsing.
- Never install bare pi-engineering `main`. The installed pi always runs a `deploy/*` branch (main plus unmerged PRs).
- Do not use `herdr-eng fleet-watch` for a pi-only release.
- Never guess herdr interfaces. Take them from `herdr api schema --json` (herdr 0.9.5) and `herdr <cmd> --help`.
- pi core must stay usable without herdr (pi-engineering AGENTS.md: core must not require InferWeave or AutoSpec, and herdr is optional).
- Nothing under `/tmp` or the scratchpad in the repos; use a gitignored repo directory.

## Out of scope

- Claude Code or Codex panes. v1 handles pi only; the design allows `claude --resume` later.
- Wiring into `fleet-watch`; that is a follow-up.
- Changing the CI infrastructure.
