# Project planning contract

The console plans work at the project level. A milestone gives a project a
measurable target. A session records execution. These identifiers travel
between the control plane, the website and the native clients.

| Identifier | Meaning | Scope |
| --- | --- | --- |
| `tenant_id` | Programme whose data the authenticated caller may read | Set by server policy |
| `project_id` | Stable planning root with an owner, status and optional budget | Within a tenant |
| `milestone_id` | Target with a title, optional due date and explicit completion state | Within a project |
| `session_id` | Native session identifier used to inspect a run or open its pane | Within the authorized session inventory |

## Identity and access

Use the complete parent scope for every lookup, join, cache key and event
subscription. Equal project IDs in two tenants represent distinct projects.
Validate access before computing counts, budgets or attention badges.
A GitHub project, repository, workspace or pane may supply an external link.
Its label cannot substitute for a planning ID. Keep unassigned sessions
visible in the session inventory without inventing a project.

## Progress and navigation

- A blocked session blocks its project. Otherwise an overdue open milestone
  or a failed judge review puts it at risk. Preserve the reasons for an
  operator override alongside the computed state.
- Use UTC timestamps and half-open windows for week and month views. Exclude
  undated milestones from dated results and retain them in project detail.
- Show unavailable spending or limits as unknown. Keep zero for measured zero.
- Resolve a session's current host and pane when opening it. A stale link must
  never silently select a different session.
- Workspace closure, focus changes, lost connections and stale telemetry
  never establish completion. Completion needs an explicit recorded outcome.

## Ownership and rollout

The control plane owns the planning read model. Pi owns execution and repair.
AutoSpec and GitHub supply issue evidence. A console action must pass the
server's authorization and current policy checks independently of how it
was initiated. Opening an enrollment link grants no access.

This contract defines the target model. Enable each feature only after
the corresponding API and client tests pass. Use a private restore to prove
that historical links, ownership, access rules and event counts survive a
schema change before switching any live writers.
