### Add: `herdr-eng agar-badge` badges every AGAR-enrolled agent pane with its session name and rooms

- Why: panes of one agent were indistinguishable in herdr; AGAR sessions (agar#334) give each client its own identity.
- `herdr-eng agar-badge` scans all panes. A pane whose herdr-detected agent has an AGAR credential (the pane's `AGAR_SESSION_TOKEN`, else the harness's own AGAR MCP config for pi, claude or codex) gets `⬢ AGAR · <session> (<agent>) · N rooms: a, b, +K`; plain shells get nothing. Rooms come from `GET /api/v1/whoami` and are polled (default 2 minutes). A broken credential shows `cannot reach AGAR` and no rooms. A static per-agent token shows `(no session)`.
- Display only, through `pane.report_metadata` (pane title and `$agar_session`, `$agar_agent`, `$agar_rooms`, `$agar_room_count`, `$agar_state` sidebar tokens). herdr 0.9.5 cannot draw in a pane's bottom-right corner.
