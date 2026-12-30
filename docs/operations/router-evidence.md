# Scoped handoff evidence

Migration 0073 adds private evidence tables and an availability deadline to
the operator inbox. Until a trusted integration supplies evidence the board
is empty. No worker, chat relay or GitHub mutation runs from this module.

## Producer contract

Resolve the current development-fleet grant and the intended recipient
before every operation. Never accept a grant, actor, or principal map from
an HTTP body. Only project work authorized for the whole operator group.
Use opaque references without room names, hosts, credentials or prompts.
Supply a separate PostgreSQL connection per concurrent producer and pass
the server broadcast callback as `notify`. Do not wrap writes in another
transaction.

1. Call `Router.send` before delivery. Only a true result permits first
   delivery. After an uncertain delivery, reconcile at the source before
   creating another attempt. For Muse, `dispatch_muse` commits the dispatch
   before registering the handoff. The host adapter owns actual delivery.
2. Call `sync_muse` with the current authorized registry and trusted principal
   map and the grant check time as `authorized_ms` in UTC milliseconds.
   For AGAR, call `record` with the directed handoff state or the work
   history state and the authenticated recipient. Scheduled counts as
   accepted. Reads, arbitrary messages, a wake and a claim do not. Use
   `autospec` only for execution receipts tied to the same worker and attempt.
3. For AGAR and Autospec, call `refresh` after a complete authorized source read.
   For Muse, only `sync_muse` can renew visibility.
   Pass the source's actual observation time in UTC milliseconds. Report
   loss of authorization immediately with `allowed=False`. Renew within 60
   seconds while authoritative observations continue. An expired grant hides
   the row and prevents a pending decision from being acted upon.
4. One unresolved overdue attempt creates one nonurgent operator decision.
   An acknowledgment, blocked or terminal result, or a replacement attempt
   withdraws the decision without recording an operator vote. A decision
   records a follow-up preference only. It never retries work.

## Client contract

Authenticated operators read `GET /api/v1/decisions/dispatches` and refresh
on `DispatchSnapshotChanged` from the existing event stream. Discard items
at `expires_at` even without a stream update. The latest 100 visible attempts
are returned. Missing or conflicting evidence is unknown. See
[router visibility](router-visibility.md) for the approved sources and thresholds.

Use a dedicated `PrivateMuseRegistry` for this adapter. It is isolated from
the web repository, viewer lists and generic activity streams. Only opaque
status references and the reviewed request fingerprint enter that registry.
Do not attach it to an HTTP listener. On loss of its history, reconcile the
original delivery from the authoritative owner before refreshing access.
