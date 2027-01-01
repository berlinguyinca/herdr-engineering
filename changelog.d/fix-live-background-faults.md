### Fix: the Access page and the handoff cleanup work on a deployed host

- Why: the dashboard read the collaboration listener through a command-line check that refuses plain http to any address
  but loopback. The shipped compose setup uses the host's private address, so the Access page answered 502 and the
  operator was never told that someone was waiting. Separately, the scheduled `handoff-reap` job could not find `herdr`
  under systemd and failed on every run.
- The dashboard now uses its configured listener address as it is. `herdr-eng collab agents` and `herdr-eng access` keep
  the loopback-or-https rule.
- `handoff-reap` passes `~/.local/bin` to `herdr-handoff`, so panes replaced by confirmed handoffs are closed again.
