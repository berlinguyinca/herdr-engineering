### Added: Inspector snapshot recovery from detail tables

In `tables` mode the worker rebuilds snapshots from inspector detail. Boot checks the snapshot against the same detail and can restore it with an empty journal or replay newer detail. Journal and dual modes continue to use the journal and archive.

Rehearse on a private restore first. The coverage check scans both journal sources and requires matching replayable detail for every retained inspector event. A 30-day backfill alone can leave older events uncovered. In that case table recovery refuses to proceed. Keep journal mode and the original rows until the remaining replay requirements are met.
