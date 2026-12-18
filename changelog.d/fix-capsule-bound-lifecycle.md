### Fixed: bound agent lifecycle events in the projection capsule

- Why: the projection checkpoint failed with "section exceeds the decoded byte limit" because `context.metric` and `tool.started/ended/failed` events grew without limit (about 770k events, roughly 600 MB).
- Those four kinds now follow the raw retention window (`llm_proxy.raw_retention_days`, 4 days) in memory, in the capsule and in the periodic sweep. `session.*` and all other kinds are kept. The newest context and state event of each quiet session is kept, so Agent Operations state does not change. The durable log is not pruned.
