# Updating the fabric without interrupting anyone: `herdr-eng update`

One command updates this machine and every enabled `herdr machine list` machine:

```bash
herdr-eng update --check      # plan per host, changes nothing
herdr-eng update              # do it
herdr-eng update --host beast # one machine (repeatable; `local` = this machine)
herdr-eng update --os         # also OS packages (apt security / brew); never on a busy host
herdr-eng update --json       # {ok, check, revision, error, hosts: [{host, status, restart_pending, herdr_restart_pending, detail}]}
```

Also: `prefix+u` in herdr (a popup, installed by `herdr-eng panes --install-keys`), `/herdr update` in pi, and the
`herdr-update` skill (`/herdr::update`) in Claude, Codex and OpenCode.

## What it does

1. **Controller first.** Any fabric machine can run it: it drives its own `herdr machine list` plus itself. The checkout
   that drives the run is `HERDR_ENGINEERING_REPO`, else the fleet install's `~/.local/share/herdr-engineering/fleet-checkout`,
   and only when that is missing the checkout around the working directory (a developer checkout never drives the fleet
   just because the command started inside it). It must be clean and on `main`; it is
   fast-forwarded to `origin/main` and reinstalled, exactly as `herdr-eng fleet update` does. `--check` skips this.
2. **The fabric is the inventory.** Hosts come from `herdr machine list --json` (enabled machines; the saved SSH target
   becomes `ansible_host`) plus `local`, which runs with `ansible_connection: local`. The private
   `ansible/inventory/hosts.yml` is not used, so a machine added to herdr is updated with no inventory edit.
3. **The busy-aware play in live mode.** `ansible/playbooks/fleet-update.yml` with `fleet_update_live: true`, one host at
   a time, an unreachable host skipped:
   - herdr-eng is staged as a new release at the controller's revision, with the gh shim and the pi build-gate
     extension, and the same task files fleet-sync.yml uses for the skills (summary, handoff, herdr-join, ship,
     herdr-update), the pinned agent rules, the ai-sync status reporter, the handoff pane-reap timer and the pi session
     hook;
   - **ai-sync is used as is**: each row shows the host's ai-sync state from the status reporter's own collector
     (`ai_sync_feed.collect_status`: in sync / behind / drifted / load errors / publisher / not installed). Enforcement
     (`ai-sync pull --force`) is not run here: it depends on the private inventory's `ai_sync_enforce` and
     `ai_sync_publisher`, and `fleet-sync.yml` keeps owning it;
   - a host with agents running is **not** deferred (the nightly cron defers it): it gets every step above, and only
     the fabric-agent restart waits — it keeps the role's busy re-check, so it happens on a later run once the host is
     idle (`staged`, `⟳agent`);
   - OS packages and the platform roles' package installs run only with `--os` (then with sudo), never on a busy host.
     Without `--os` the only sudo is a one-time `loginctl enable-linger` on a Linux host that does not linger yet
     (lingering is read without sudo first);
   - the herdr binary is only checked against the pinned version (`⟳herdr`); it is never replaced or restarted.
   - "busy" comes from the control plane when it can be read; otherwise from herdr itself: each host counts its panes
     whose agent is `working` (`herdr pane list`, read on the host, no sudo; only the number leaves the host). A host
     with a working agent is staged and its agent restart waits; an idle host is updated and restarted now. When
     neither can be read the host shows `busy state unknown` and is treated as busy. herdr's count only sees agents running in
     herdr panes: a session started outside herdr (plain ssh, tmux) is invisible to it.

## What it never does

No herdr server stop or restart, no `pane.close`, no `pkill`/`killall`/`kill`, no restart of anything but the fabric
background services (`herdr-eng-fabric-agent`, `herdr-eng-fabric-enroll-sync`, and the ai-sync status reporter
`herdr-eng-ai-sync-feed`); none of them is an agent session. One opt-in exception touches panes, and it is the existing
fleet feature, unchanged: the handoff pane-reap timer (`handoff-reap.yml`) closes panes that a confirmed handoff
replaced, only on hosts whose own config enables it (off by default); the update converges the timer to that policy and
never turns it on. The pane that started the update (an agent running the skill, the prefix+u popup) is not counted
as a working agent on this machine. `tests/test_fabric_update.py` scans the command, the
play, every task file and role it includes and the scripts it runs on hosts for those, and fails if one appears.

pi-engineering's runtime (the release pi loads) is not touched: it ships through its own release branches; run
`/pie update` in pi. The platform roles still fast-forward the `~/pi-engineering` and `~/autospec` source clones to
`main`, exactly as the nightly play does; pi does not load from that clone.

`--check` changes nothing except one thing it cannot avoid: the ai-sync collector runs `ai-sync status`, which does a
`git fetch` of remote-tracking refs in `~/.ai-sync` (the status reporter does the same every few minutes).

A busy host that was staged is recorded as `updated` with `restart_pending` kept (shown as `staged` / `⟳agent`, and
retried by every later run, including the nightly one); it does not count as "deferred", so the nightly play's
max-defer escalation and the control plane's "updates deferred" Problem do not fire for it. Watch `⟳agent` instead.

## Statuses

`updated` · `staged` (busy: staged, agent restart waits) · `planned` (`--check`) · `deferred` · `unreachable` ·
`failed` (the failed step's name is shown). Exit 0 when every host is updated, staged or planned.
