### Add: host launchers can be set to refuse while Emergency STOP is engaged

- Why: STOP did not reach the launchers that run on hosts (issue #1257).
- New host setting `~/.config/herdr-engineering/stop-gate.json`, `stop_gate: off | required`, default off. When required, the supervisor, handoffs, Pi rollout, the fleet watcher's self-restart, collab spawns and helpers, and assistant runtimes read STOP right before each launch and start nothing unless it is clearly released.
- New API key role `stop_reader`: it can read the STOP state and nothing else.
- `herdr-eng console status` lists each launcher as covered only when a host has reported a check in the last 7 days. Migration 0082.
- Operator action: add `stop_reader` keys, turn the gate on per host, and re-run `collab-sync.sh install`.
