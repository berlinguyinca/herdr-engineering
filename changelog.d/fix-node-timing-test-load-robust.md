### Fix: node performance tests no longer fail on a loaded CI host

- Why: unit-gates shard 1 failed intermittently (PRs #1106, #1118, #1119) because several client tests asserted raw wall-clock budgets (for example `team-map-model` at 1500 ms); under CPU load the same code took 1.7-2.0 s and failed.
- Those tests now keep the same budgets but measure process CPU time (`packages/test-cpu-time.js`), which does not grow with other processes on the host; a quadratic blowup still fails them.
