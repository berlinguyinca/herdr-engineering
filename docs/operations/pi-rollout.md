# pi-rollout: roll pi-engineering out to running pi panes

`herdr-eng pi-rollout` automates the manual rollout of 2026-12-10: build a deploy branch, stage it, restart the idle pi panes in place, optionally tell them to continue. It does not use `fleet-watch`. Acceptance contract: `docs/specs/2026-12-10-pi-rollout/ACCEPTANCE.md`.

## Commands

```
herdr-eng pi-rollout [plan]                  # default; dry run, changes nothing
herdr-eng pi-rollout build   --topic ctx     # deploy/<date>-ctx from the installed deploy branch + origin/main
herdr-eng pi-rollout stage   --revision SHA  # stage-release.py --kind pi, then verify installed.json + settings.json
herdr-eng pi-rollout restart --revision SHA --previous OLD [--continue]
herdr-eng pi-rollout run     --topic ctx [--continue] [--dry-run]   # build -> stage -> restart
herdr-eng pi-rollout doctor  [--install-integration]
```

Common options: `--machine LABEL` (repeatable, uses `herdr --machine LABEL ...`; default local), `--checkout` (default `~/src/pi-engineering`), `--canary PANE`, `--pane PANE`, `--idle-timeout SECONDS` (default 600), `--home`, `--state-dir`, `--json`.

## What each step does

1. **build**: reads `revision` from `~/.local/share/herdr-engineering/pi/installed.json`, finds the `origin/deploy/*` branch whose tip is that commit, and creates `deploy/<date>-<topic>` from it in a separate git worktree (`~/.local/share/worktrees/pi-engineering-rollout/`; your checkout's working tree is never touched). It merges `origin/main`; on conflict it aborts the merge, lists the files and stops. Then `npm ci`, `npm run lint`, `npm run typecheck`, `npm test`; the branch is pushed only if all pass (`--no-push` to skip).
2. **stage**: `python3 -I ansible/files/stage-release.py --kind pi --revision SHA --home H`; prints its JSON (`revision`, `sourceRoot`, `changed`) and confirms `installed.json` and `~/.pi/agent/settings.json` `packages` point at the release. Re-staging an already staged revision is a no-op (`changed: false`).
3. **discover**: `herdr agent list`; panes with `agent == "pi"`. Session id from `AgentInfo.agent_session` (needs `herdr integration install pi`), build from `AgentInfo.tokens.pi_eng_rev` (reported by pi-engineering; absent on older builds).
4. **restart**, canary first (`--canary` or the first idle pane): only idle panes. `/quit`, wait until the old foreground pid is gone (`pane process-info`), then `pi --session <id>` in the same pane. If the pane has no `agent_session`, the id is parsed from `pane read` (the line after `To resume this session:`); if it cannot be found the pane is left at its shell and reported `failed`. Verification: if the pane reports a session id (`agent_session`) that differs from the one resumed, the restart (or rollback) fails. Otherwise `tokens.pi_eng_rev == target`, else (no reporting) a new pid started after staging (local panes only).
   - A pane that is not idle is never interrupted: `herdr agent wait --until idle --timeout` runs up to `--idle-timeout`, status is re-read, and the pane is `skipped` if still not idle.
   - **Canary failure**: the rollout stops, the previous revision (`--previous`, or the installed one for `run`) is restaged and the canary restarted on it; remaining panes are `not_started`. This path is exercised against a real herdr in an isolated named session (`tests/test_pi_rollout_herdr_session.py::test_canary_failure_rolls_back_to_previous`), never against live panes.
5. **continue** (`--continue`): `herdr agent prompt <pane> "<msg>"` to each restarted pane. The message names the revision, says to continue where it left off, and tells it to ask the owner again about any pending decision, never to assume yes. It is not approval of anything.
6. **record**: one JSON file per rollout in `$XDG_STATE_HOME/herdr-engineering/pi-rollout/` (default `~/.local/state/...`), mode 0600: revision, previous revision, per-pane result, rollback, stop reason.
7. **doctor**: prints `herdr integration status` for pi; exit 1 if missing. `--install-integration` runs `herdr integration install pi`. Without it, session ids come from the pane-read fallback.

## Typical run

```
herdr-eng pi-rollout doctor
herdr-eng pi-rollout plan
herdr-eng pi-rollout run --topic context-cache --canary w4:p1 --continue
```

Per-pane results: `restarted`, `current` (already on target), `skipped` (busy past timeout), `failed`, `not_started`.
Never run `build` against `main`: the installed pi always runs a `deploy/*` branch.

## Known limits

- `pi --session <id>` runs in the pane's own shell, so it loads whatever `~/.pi` that shell sees. Use `--home` only when the rollout's home is the panes' home.
- Staging is local: `run` refuses `--machine`; for a remote host stage there, then `restart --machine LABEL --remote-staged`.
- herdr has no conditional send, so a pane can become busy between the idle check and `/quit`; the window is a few hundred milliseconds. `pi_eng_rev` is pane metadata and herdr does not say which process published it, so a build check pairs it with a new foreground pid.
- Pane ids are unique per machine only; use `--canary` with a single machine.
- The resume-hint fallback compares counts of `To resume this session:` in two bounded scrollback reads; a hint scrolling an older one out of the window can be missed (the pane is then reported `failed` and left at its shell, never guessed).
- The pane executor (`restart_pane`, `run_restart`, `rollback_canary`) is tested against a real herdr in isolated named sessions with a stand-in `pi` (`tests/test_pi_rollout_herdr_session.py`): happy restart, busy pane never quit, canary failure and rollback, shell wait and per-pid settle window. The session-mismatch branch inside the executor is not exercised there, because herdr 0.9.5 never exposes `agent_session` for a stand-in (see below); that test skips with this reason, and the branch is covered through `verify_new_build`. It is checked live when the real herdr pi integration is installed.
- Observed against herdr 0.9.5 in an isolated session (`tests/test_pi_rollout_herdr_session.py`): a token or agent state reported by a custom source is accepted, but `herdr:pi` is reserved for the installed integration (its `report-agent` state was ignored) and `agent_session` never appeared for a reported session, so only the real integration can fill it. A `pi_eng_rev` reported within about a second of the process appearing was lost; pi-engineering should report after startup, not at process start.
- `build` removes its own worktree and local branch when the merge conflicts (`status: conflict`, files listed), fails for another reason (`status: merge_failed`) or a check fails (`status: check_failed`); the same `--topic` can then be retried. A built branch is kept (and pushed unless `--no-push`).
- Once the restart phase has begun, the JSON record is always written. A failed restage during the canary rollback (for example a hung `stage-release.py`, turned into a `RolloutError`) is recorded as `rollback: {"result": "failed", "reason": ...}`, with `stopped` naming the failed canary; any other unexpected error is recorded as `stopped: "aborted: ..."` and re-raised. A failure before that (the initial `stage` in `run`, which times out into a `RolloutError`, or `build`) touches no pane and writes no record: the command exits non-zero with the error, and nothing needs undoing.
