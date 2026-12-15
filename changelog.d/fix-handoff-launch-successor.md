### Fixed: Confirm the successor during handoff

Standalone handoffs use takeover with the queued briefing ID and require
confirmation. Controller-managed sessions explicitly delegate launch to the
controller, which checkpoints the source before handing the worktree over.
