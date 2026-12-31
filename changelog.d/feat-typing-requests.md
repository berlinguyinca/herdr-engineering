### Add: approve a new device's typing from a device that may already type

- Why: letting a new device type meant running `terminal-gateway allow` on every computer, which restarts the gateway and ends open terminals.
- What users see: a watching device asks, a device that may type allows or declines it, and the approval counts at once. It is written only into a config that `install` wrote and nobody edited, and it is in the audit log.
