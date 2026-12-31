### Removed: missions, from ingestion, storage, replay and checkpoints

- Why: missions are retired, with no compatibility storage.
- A `mission` event is refused with 400 before anything is stored, for v1 bodies and v2 envelopes.
- Session events that still carry `mission_id`, `mission_key`, `mission_source`, `instance_id` or `room_id` (and a v2 envelope `mission_id`) are recorded without them.
- Old journals, checkpoints and mission rows are skipped on recovery. No row is deleted and there is no migration.
- The repository's mission, stage analytics and mission timeline methods are gone, as is the Pi discipline panel they stored.
- Projection schema 7 requires a fresh checkpoint before a checkpoint-required deployment.
- Not changed yet: raw event history still returns mission events recorded before this change, and old session events keep the mission fields they were stored with.
- Reading a checkpoint now decompresses it in bounded chunks, which keeps peak memory close to the checkpoint's own size.
