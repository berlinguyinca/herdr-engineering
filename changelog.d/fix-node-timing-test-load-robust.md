### Fix: node performance tests no longer fail on a loaded CI host

- Why: unit-gates shard 1 failed intermittently (PRs #1106, #1118, #1119) because several client tests asserted raw wall-clock budgets (for example `team-map-model` at 1500 ms); under CPU load the same code took 1.7-2.0 s and failed.
- Those tests now measure process CPU time, and the team-map and lineage layout tests assert near-linear scaling (4x nodes must cost under 9x CPU time), which still fails on a quadratic implementation. Shared helper: `packages/test-cpu-time.js`.
