# Explicit issue dispatch receipts

The internal `IssueLedger` in `control_plane/issue_dispatch.py` implements
the GitHub path of the [router event contract](../contracts/router-event.schema.json).
Migration 0072 creates three private tables. No external request, issue edit or
worker launch occurs in this module.

An adapter must authenticate every request, resolve the current tenant,
opaque actor and readable repositories server-side, and construct a fresh
`Access`. Never deserialize that object from a request. The dispatching
service also needs explicit send authority. This library has no public route.

1. Record a real dispatch with `send`. Use a canonical GitHub repository ID,
   issue number, intended worker, stable source event, epoch milliseconds and
   an acceptance threshold in seconds. The first attempt is 1. An issue
   comment, ordinary closure or an open pull request cannot supply a receipt.
2. Use `receipt` only for events from the named worker. Pass the dispatch ID
   and the original attempt number. Duplicate evidence returns the current
   state. Reject conflicting replays and investigate them at the source.
3. A reassignment or reopening requires a new send with the next attempt
   number and a fresh event ID. Previous attempts remain readable for their
   participants when they still have repository access. Superseded attempts
   reject new evidence.
4. Use `read` for an authorized summary and `events` for opaque observations.
   Senders and recipients can see only attempts they participated in.
   A missing acceptance time remains unknown even when there is separate
   evidence of execution.

The caller owns the connection. Use one connection per concurrent operation.
GitHub event subscription and publication into the board are separate steps.
