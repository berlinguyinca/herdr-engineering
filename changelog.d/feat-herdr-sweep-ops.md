### Add: `herdr-eng sweep watch`, `sweep schedule print` and `sweep capacity`

- Why: the sweep only ran when asked; people want an alert when a pane waits too long, and a view of context load before a session degrades.
- `sweep watch` is a one-shot check for cron or a timer: alerts for new needs-help, long waits, idle panes holding work, security signals, unreachable hosts and too many panes, deduplicated in the store with a cool-down. `--notify` uses an existing local notifier only.
- `sweep schedule print` prints example crontab, systemd and launchd snippets. Nothing is installed, enabled or autostarted.
- `sweep capacity` reports panes per host and harness, model and context use, and handoff candidates. Advice only.
