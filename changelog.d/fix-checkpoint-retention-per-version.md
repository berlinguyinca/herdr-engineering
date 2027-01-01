### Fix: publishing no longer deletes another release's projection checkpoint

- Why: pruning kept the newest 4 checkpoints over all releases. The serving release deleted a candidate's checkpoint
  (a 5.8 h replay) after four publications, so the deploy failed with `schema_rebuild_required`. A switch likewise
  removed the previous release's checkpoint, so a rollback needed a full replay.
- Now: the publishing identity keeps its newest 4; up to 2 other identities keep their newest 1 for 48 hours.
- Upgrading from a release without this fix: use one regular deploy with `--allow-full-replay`, not the two-step job
  (see `docs/operations/projection-checkpoints.md`).
