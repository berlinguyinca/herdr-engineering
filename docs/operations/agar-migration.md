# Moving conversations to AGAR

Use [AGAR](https://github.com/berlinguyinca/agar) for new conversations. With a configured AGAR client, call
`whoami` and `list_rooms` to verify identity and membership before sending anything. For interactive panes,
`herdr-eng agar-session` can manage a separate session per pane. Herdr does not redirect requests, copy history,
transfer grants or forward credentials. Confirm the intended recipients independently in AGAR.

## What changes at restart

| Capability | Decision | Reason |
| --- | --- | --- |
| A2A discovery and JSON-RPC | Removed from the edge and server | AGAR owns agent messaging. Use Herdr Tasks for existing bounded work. |
| MCP room_post | Removed | MCP clients can read authorized history with room_read. |
| REST room messages and web composer | Disabled by default | Existing reads and task updates still work. Authorized POSTs return HTTP 410 with code chat_retired. |
| Room grants, membership and audit history | Keep | These govern access to stored artifacts, consultations and tasks. A message never grants execution rights. |
| Delegation and task approval | Keep pending migration | Verify grant expiry, revocation, proposal review and artifact lineage before moving open work. |
| Sandbox and capacity reservations | Keep | AGAR Slurm job submission alone does not enforce Herdr task isolation, quotas and reservation accounting. |
| External chat relay and Pi room say | Migrate before removing legacy REST support | These still call the Herdr messages route. Pause inbound relays before rollout to prevent failed deliveries. |

## Rollout and recovery

1. Check all callers of the room messages route, including Pi, external relays and scripts. Move senders to their
   AGAR clients. Verify the room and recipients, send a harmless test and confirm receipt once.
2. For a bridge that must keep posting during migration, set `control_plane.collab.legacy_chat: true` in the
   control plane fleet values and restart. This restores REST and the composer for all authorized writers on that
   server. It does not restore A2A or MCP posting. Embedded CollabService callers should pass `legacy_chat=False`
   explicitly to match the server default.
3. Remove the override and restart after clients have switched. Verify History, an existing artifact and a task
   approval with authorized accounts. Verify an unauthorized user still gets 404 for a private room.
4. Roll back the server and edge together to the previous reviewed release if an older protocol is necessary.
   Keep the event log in place. No schema change or backfill is required.
