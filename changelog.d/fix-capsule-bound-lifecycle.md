### Fixed: bound agent lifecycle events in the projection capsule

- Why: the projection checkpoint failed with "section exceeds the decoded byte limit" because `context.metric` and `tool.started/ended/failed` events grew without limit (about 770k events, roughly 600 MB).
- Those four kinds now follow the raw retention window (`llm_proxy.raw_retention_days`, 4 days) in memory, in the capsule and in the periodic sweep. `session.*` and all other kinds are kept.
- Per stream and session, the newest context and state event and the trailing run of `tool.failed` (up to 10, within the newest 500 events of the stream) are kept, so agent state, context and the `repeated_tool_failures` drift signal are unchanged. Only the event history older than the window shrinks (`/events`, replay and the event count).
- The durable log is not pruned.
