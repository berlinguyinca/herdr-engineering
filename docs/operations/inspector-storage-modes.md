# Inspector storage modes

The web process reads `control_plane.inspector_write_mode` at startup. Leave the
setting absent for journal-only operation. The two optional modes require a
PostgreSQL sink and migrations 0057 and 0061. Changing modes requires a restart.

| Mode | New durable detail | History reads |
| --- | --- | --- |
| `journal` | Journal only | Journal and archive |
| `dual` | Journal, detail table and usage rollup | Detail, journal and archive |
| `tables` | Detail, rollup and the journal for every replay-required kind | Same as dual |

**All current durable kinds are required for replay.** Until a separate cutover
demonstrates equivalent snapshot recovery, `tables` retains the same journal rows
as `dual`. Neither mode deletes existing history. Preferences stay in the journal
and the memory-only reasoning stream never enters the new tables.

A required write is acknowledged only after its transaction commits. Failure to
write any destination rolls back the whole transaction. The rollup identity is
the actor and durable journal event ID. The partition timestamp alone cannot
distinguish a retry.

The history endpoint preserves the existing cursor and role-based rendering.
It takes at most one extra row per page from each source, merges by ingest time,
sequence and event ID, and shows overlapping entries once. Rows without the
original timestamp or sequence in detail storage still require the journal.
Snapshot restoration continues to use the journal and archive.

No change to a running deployment, data backfill, deletion or retention schedule
is part of enabling these code paths in the repository. Verify each step against
an isolated restore before approving any cutover.
