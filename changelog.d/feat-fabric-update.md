### Add: `herdr-eng update`, one command that updates every fabric system without killing a running session

- Why: `herdr-eng fleet update` read a hand-kept inventory that missed fabric machines (futurama) and tried to SSH to the
  controller's own name, and its `fleet-sync.yml` restarted every fabric agent even on busy hosts; the busy-aware nightly
  play deferred any host with agents running, so a fabric that always has agents running was never updated.
- `herdr-eng update [--check] [--os] [--host H] [--json] [--wait]` (`herdr_engineering/fabric_update.py`): hosts from
  `herdr machine list` plus `local` (connection local); runs `fleet-update.yml` in a new live mode
  (`fleet_update_live`): a busy host gets herdr-eng staged, skills, gh shim and the pi build-gate, while the
  fabric-agent restart keeps its busy re-check and OS packages (now `fleet_update_os_packages`, and the platform roles'
  package installs, `herdr_platform_packages`) run only with `--os`. Never restarts herdr, closes a pane or kills an
  agent (a test scans the command, play, includes and host scripts). One table per host: updated / staged / planned /
  deferred / unreachable / failed, `⟳agent`, `⟳herdr` (pinned-version drift, reported only).
- `--check` now works through the play: the gh shim and build-gate copies and a new enroll-sync unit's restart/start are
  skipped in check mode (their source is only staged by a real run).
- `prefix+u` opens it in a herdr popup (`--wait`), installed with the pane finder keys; the `herdr-update` skill
  (`/herdr::update`) reaches Claude, Codex, pi and OpenCode. Docs: `docs/operations/fabric-update.md`.
- Busy is read from the control plane, else from herdr on each host (panes whose agent is `working`; only the count
  leaves the host), so idle hosts are updated and restarted in the same run and busy ones are staged.
- Live mode also converges fleet-sync's safe task files (skills incl. herdr-update, agent rules, ai-sync status reporter,
  handoff reap, pi session hook) and shows each host's ai-sync state via the reporter's own collector.
- After the play, `herdr-eng update` enforces the ai-sync policy on every non-publisher host (`ai-sync pull --force +
  verify`); the publisher is skipped by its marker file, and hosts where ai-sync is not installed or the play failed are
  skipped too. `--check` never enforces. The policy result is shown per host in the report and affects the exit code.
