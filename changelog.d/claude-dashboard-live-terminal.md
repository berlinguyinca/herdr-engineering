### Add: live terminal on agent pages (off by default)

- Why: the Terminal button only gave a command to copy, which is no use on a phone or iPad.
- With `control_plane.terminal_gateways` set, the button opens the agent's pane in the page, straight from the terminal gateway on its host (ADR-0009). It starts watch-only; typing is a separate step for approved devices. The attach command is still shown.
- The gateway gives watchers the whole pane when they name no size, and lists each pane's `terminal_id`. xterm.js 6.0.0 is vendored in `packages/vendor/xterm/`.
