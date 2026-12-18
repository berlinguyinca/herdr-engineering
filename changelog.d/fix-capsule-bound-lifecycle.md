### Fixed: bound agent lifecycle events in the projection capsule

- Why: the projection checkpoint failed with "section exceeds the decoded byte limit" because `context.metric` and `tool.started/ended/failed` events grew without limit (about 770k events, roughly 600 MB).
- Those four kinds now follow the raw retention window (`llm_proxy.raw_retention_days`, 4 days) in memory, in the capsule and in the periodic sweep. `session.*` and all other kinds are kept.
- The newest 500 events of each stream (the part Agent Operations reads in full) are never touched. Older expired events of these kinds are dropped unless they are the newest context or state event of their key, so agents, tasks, context and drift signals are unchanged (one exception: in a stream longer than about 5,500 events, dropping history can bring an older kept `session.*`, `model.*` or `room.*` event into `carry_forward`'s 5,000-event scan, which then shows that key's real last-known value). History past the window shrinks: per stream at most 500 events plus those carried ones survive (`/events`, replay and the event count).
- The durable log is not pruned.
