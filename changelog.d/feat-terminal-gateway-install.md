### Add: `herdr-eng terminal-gateway install`, `uninstall` and `status`

- Why: setting up the gateway (ADR-0009) meant hand-writing config and running it in the foreground, and it was gone after a reboot.
- One command makes it a service of the user, with systemd on Linux and launchd on macOS: watch-only unless `--allow-typing DEVICE`
  is given, with a config of its own, a confirmation before anything is exposed, `--dry-run`, and a `herdr://add` setup link.
- `--config FILE` takes the settings from a file, for tagged hosts, more users, TLS or a host over SSH; `--name` keeps a second
  gateway on the same computer apart.
