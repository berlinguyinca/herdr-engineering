### Changed: CI unit gate rebalanced by measured duration; pushes to main are sharded

- `scripts/ci/unit-shard-weights.json` pins the heavy test files to shards by measured seconds, and four files longer than 7 minutes are split by test node id across all shards (`tests/conftest.py`), so no shard is held up by one 30-minute file. Pushes to main run the same three shards instead of the unsharded `unit-gates-main.yml`.
- Fixed shard collisions: each shard writes its own journal file, and the retry history keys its rows by pipeline and workflow so one shard no longer erases another's.
