### Removed: the retired grouping id from delivery, usage and handoff records

- Why: the grouping above sessions is gone, and these records still carried and filtered by its id.
- Test runs, builds, reviews, findings, pull requests, token usage, resource usage, handoffs and events no longer have the field. Senders may still put it in a payload or envelope: the record is accepted and stored without it (a malformed or source-conflicting payload value included), and a redelivery stays a duplicate.
- Resource usage is grouped by kind alone. Totals are unchanged, retention sweeps by age as before, and hourly token rows stored with the old dimension are still counted once.
- The list and usage methods no longer filter by it, and handoff chains follow session links only.
- Old rows, journals, exports and checkpoints load with the field dropped. No row is deleted or rewritten and there is no migration.
- Projection schema 8 requires a fresh checkpoint before a checkpoint-required deployment.
- Not changed: raw event payloads recorded before this change keep the fields they were stored with, and stored graph rows keep the id because it is part of their visibility label.
