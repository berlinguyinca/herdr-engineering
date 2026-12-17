# Acceptance contract - rebalance unit-gate shards, shard main pushes
Source: coordinator brief (BRIEF-COMMON) 2026-12-16. Target: berlinguyinca/herdr-engineering, branch ci/rebalance-shards, CI ci.metabolomics.us (repo 140).
| # | Criterion | Verification | Status |
|---|---|---|---|
| A1 | Slowest shard about 16-21 min (was 30.5 PR / 43 main) | pipeline numbers on the PR | open |
| A2 | Pushes to main use the same shards; unsharded main job removed unless documented | .woodpecker + test_ci_unit_shards | verified (no documented reason) |
| A3 | Test set across shards == unsharded baseline | collect-only union vs baseline, 27851 == 27851, 0 dup; test in suite | verified locally |
| A4 | Isolation audit; fixes for journal + retry-history collisions | code audit, tests | verified locally; concurrent pipelines open |
| A5 | Aggregate unit-gates keeps name | .woodpecker/unit-gates.yml | verified |
| A6 | cpus/mem right-sized from measured use | memory peak line printed by unit-gates.sh | open |
| D1-D3 | tests pass, CI green | local + PR CI | open |
