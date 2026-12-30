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

Journal and dual snapshots read the journal and archive. Table snapshots read
detail plus preferences and redacted source receipts from the journal and archive.
Keep those preference and receipt rows. Switching sources requires a new snapshot even when the
two sources happen to have the same count.

Before using tables, rehearse a full replay against an isolated restore. A cold
writer, complete replay or legacy boot (even with a valid snapshot) checks for missing journal detail and ambiguous replay
keys. It refuses incomplete coverage. A 30-day backfill can still leave older
events without detail. Keep journal mode in that case. The check scans historical
rows, so budget for the extra database work. Build the replay index before bulk
loading detail to avoid blocking writes while indexing populated partitions.

No change to a running deployment, data backfill, deletion or retention schedule
is part of enabling these code paths in the repository. Verify each step against
an isolated restore before approving any cutover.
