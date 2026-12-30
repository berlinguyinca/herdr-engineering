# Project and timeline reads

The authenticated control-plane API serves the development fleet. Apply
migration 0067 on an isolated restore first. A viewer or operator API key is
required. Open listeners do not expose these endpoints to unauthenticated
callers. The server selects the tenant. Clients cannot change it in the URL.

- `GET /api/v1/projects` returns project status, derived status, budget, estimated
  spend, activity counts and the last event time for explicitly linked sessions.
- `GET /api/v1/projects/{project_id}` returns the same summary plus milestone
  titles, issue numbers and the current session, host and pane references.
  Sessions linked directly to a project appear in `unassigned_sessions`.
  The `href` opens the web session. Native clients must resolve the session ID
  against their authorized host inventory before opening a pane.
- `GET /api/v1/timeline?granularity=week` returns this UTC week, starting Monday.
  Use `month` for the calendar month. `start` and `end` accept ISO dates or
  timezone-aware timestamps. The end is exclusive. Dated entries are ordered
  by overdue status, risk, due time and stable identifiers. An entry with
  `kind: project_deadline` has a null milestone ID and uses the project status
  for its state. A `milestone` entry uses its own open or done state.
  A past project target raises the derived risk even without a dated milestone.
  Operator status overrides remain visible alongside the derived status.

The database snapshot and rollups are cached for 30 seconds. Compare `as_of`
before combining responses. A missing date keeps a milestone in project detail
and out of the timeline. The seed issues have no verified target dates. Project
IDs do not establish that any particular session belongs to a project. A link
requires an explicit `console_session_link` record for that session.

Budgets are USD limits recorded on the project. Spend uses retained proxy-only hourly
and raw records matching both project and session ID and the configured usage
prices. Transcript duplicates are excluded. A missing price or missing linked usage gives an unknown total. This
is a planning estimate. It does not enforce a provider quota.

See the source issues for the initial records in HerdR (#1255, #1032),
Pi Engineering (#810, #811), AGAR (#267, #392) and InferWeave (#1596, #1569).
The migration seeds once. It does not synchronize GitHub or write to a device.
