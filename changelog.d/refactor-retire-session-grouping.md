### Removed: the retired grouping above sessions, from ingestion, storage, replay and checkpoints

- Why: sessions, rooms and projects replaced it, and it is retired with no compatibility storage.
- An event of the retired entity type is refused with 400 before anything is stored, for v1 bodies and v2 envelopes.
- Session events that still carry its id, key or source, or an `instance_id`, are recorded without them. A `room_id` in a session payload still scopes the session to its room.
- Old journals, checkpoints and rows are skipped on recovery, and an old state export is imported without its fields. No row is deleted and there is no migration.
- The repository's methods for it, its stage analytics and its timeline are gone, as is the Pi discipline panel stored with it.
- Projection schema 7 requires a fresh checkpoint before a checkpoint-required deployment.
- Not changed yet: raw event history still returns its events recorded before this change, and old session events keep the fields they were stored with.
- Reading a checkpoint now decompresses it in bounded chunks, which keeps peak memory close to the checkpoint's own size.
