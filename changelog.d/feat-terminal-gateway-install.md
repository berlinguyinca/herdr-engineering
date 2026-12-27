### Add: `herdr-eng terminal-gateway install`, `uninstall` and `status`

- Why: setting up the gateway (ADR-0009) meant hand-writing config and running it in the foreground.
- One command makes it a systemd user service on Linux: watch-only unless `--allow-typing DEVICE` is given, with a
  config of its own, a confirmation before anything is exposed, `--dry-run`, and a `herdr://add` setup link.
