### Add: terminal gateway prototype (off by default, ADR-0009)

- Why: the dashboard could only show an attach command to copy, and a phone or iPad had no way to use an agent's terminal without a forked Herdr.
- `herdr-eng terminal-gateway check|serve` streams this host's panes over a WebSocket on the tailnet. Listed logins may watch; only listed devices may type. Opens and closes are audited without the typed content. It needs the new `terminal-gateway` extra and a `terminal_gateway` section in the machine config. No client uses it yet.
