---
name: herdr-update
description: Update every herdr fabric system (this machine plus every enabled `herdr machine list` machine) without killing a running session, with `herdr-eng update`. Use when asked to "update herdr", "update all systems", "update the fabric", "/herdr update" or "/herdr::update", or to check what an update would do.
---

# /herdr::update — update the whole fabric, never interrupt a session

Run `herdr-eng update` and report its table to the user. It updates this machine (locally) and every enabled saved
herdr machine (over its saved SSH target), one host at a time:

- herdr-eng is staged as a new release, plus skills, the gh shim and the pi build-gate extension;
- a **busy** host (agents running) still gets all of that; only the fabric-agent restart waits until it is idle
  (`staged`, `⟳agent`), and OS packages never run on a busy host;
- the herdr server is never restarted, no pane is closed and no agent is killed (the only pane-closing piece is the
  existing handoff pane-reap timer, which stays on whatever each host's own config says, off by default); a herdr binary that is not the pinned
  version is reported (`⟳herdr`), never replaced;
- the pi runtime is updated separately with `/pie update` in pi (the `~/pi-engineering` source clone is fast-forwarded,
  as the nightly play does; pi does not load from it);
- each row also shows the host's ai-sync state (in sync / behind / drifted / load errors / publisher); `ai-sync pull
  --force` is never run by this command.

## Commands

```bash
herdr-eng update --check        # the plan per host; changes nothing (start here when unsure)
herdr-eng update                # do it
herdr-eng update --host beast   # one machine (repeatable; `local` = this machine)
herdr-eng update --os           # also OS packages (apt security / brew), never on a busy host
herdr-eng update --json         # one JSON object: {ok, check, revision, error, hosts: [{host, status, ...}]}
```

In herdr, `prefix+u` opens the same command in a popup (installed by `herdr-eng panes --install-keys`).

## Reading the result

| status | meaning |
|---|---|
| `updated` | new release in place, agent restarted if it needed one |
| `staged` | agents were running: new code is staged, the agent restart waits (next run once idle) |
| `planned` | `--check` only: what would happen |
| `deferred` | the host was left for later (reason shown) |
| `unreachable` | SSH could not reach it; the rest still ran |
| `failed` | a step failed (its name is shown); other hosts still ran |

Exit code 0 means every host is updated, staged or planned. Quote the table as printed; do not claim a host was updated
when its row says otherwise. Do not run `herdr server restart`, close panes or restart agents to "finish" an update.
