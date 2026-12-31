# Work Command Center: operator guide

This guide describes the current code. The [README](README.md) links the original design package, which still describes parts that were removed later. No observation from production is recorded here.

The pages involved are `/overview`, `/herd` and `/herd/session/:id`. The card is built in [overview-view.js](../../../packages/overview-view.js) and its counts in [work-week.js](../../../packages/work-week.js).

## Two-minute walkthrough
1. Open the dashboard Overview (`#/overview`). Below Attention is the **This week** card: five counts (Started, Finished, Open, Quota-paused, Needs attention) and rows in up to six groups: Active, Paused by quota, Other pauses, Completed this week, Ended without a finish recorded this week, Unconfirmed. "Ended without a finish recorded this week" appears only while the Started filter is on.
2. Click a row. Each row is one agent and opens its session page (`#/herd/session/<id>`). A row has no link when two hosts report the same session ID.
3. If the session has a terminal to attach to, its page has a **Terminal** button that shows commands to copy. The browser never opens or focuses a terminal.
4. On **Projects** (`#/github/projects`), each card links to GitHub. No card shows **Open in Herdr**, because nothing supplies recorded references to the board today.

## Enable, disable, roll back
- Capability name: `work_center_v1`, listed in `capabilities` of `GET /api/v1/health`.
- Enable: set `control_plane.work_center.enabled: true` in the control-plane YAML and restart the control plane. Only the boolean `true` counts (`"true"`, `1` and a missing key all mean off). The default is **off**.
- Disable (no redeploy): set it to `false` or remove the block, then restart the control plane. Open dashboards pick it up on the next page load, because the capability is checked once per load.
- When off, there is no This week card (saved layouts ignore it), no Open in Herdr link, no task lineage card in Agent Operations (it needs `agent_ops_v1` as well), and `GET /api/v1/work/weekly-events` answers 404. A failed or slow (over 3 s) capability check also means off. Covered by `tests/playwright/work-center-e2e.test.mjs` and `work-center-real-server.test.mjs`.
- The flag changes no permission: the card uses the same credentials and only reads.

## What the numbers mean
- **Started / Finished**: `GET /api/v1/work/weekly-events` supplies the stored start and finish events of agents. The card reads it when the page opens and again whenever its numbers may be out of date, for example after a new finish, failure or quota pause, a gap in the activity feed, a failed read, a return to the browser tab, or a change of time zone or week start. The badge reads "at least N (partial) · history from <date>", where the date is the earliest stored lifecycle event. "complete" appears only if the server reports complete coverage, which this build never does (see Known gaps).
- **If that read fails**, the card retries. Meanwhile it keeps counting from the last events it read and says "History refresh failed. Showing the last available events while retrying." If it holds no events, because the first read failed or the time zone or week start has just changed, it counts only agents with recorded timestamps in the current snapshot and says so. Both counts are lower bounds. A dash with "unknown" means there are no timestamps at all; it is never shown as 0.
- **Open / Quota-paused / Needs attention**: snapshots of right now. Needs attention counts agents that are blocked, stalled or in review, and agents that failed this week.
- **Coverage words**: *complete* means every source loaded and nothing was ambiguous. *partial* means a source is missing or something was ambiguous, so the number is a lower bound. *unknown* means there is no evidence, so no number is shown.
- **Unconfirmed**: the last report is too old or too incomplete to prove the current state.
- **Rows**: at most 5 per group. **Show all N** lists the rest and **Show fewer** restores the limit.
- **Filter buttons**: Started, Finished, Open, Quota-paused, Needs attention; press again to clear. A filter only chooses which rows are listed. It never changes the counts or the coverage badges, and it never hides the Unconfirmed group. It can list fewer rows than the count, because stored history also covers agents that are no longer in the snapshot.
- **Details**: each row can show its status, coverage, recorded times in the chosen time zone, evidence and session link.
- **Time zone and week start**: two selects on the card (default: the browser's zone and Monday; Sunday and Saturday are also offered). The choice is stored in this browser only, under `herdr.overview.week.v1`. If storage is blocked, it lasts until the page is reloaded. An unknown zone falls back to the browser's zone and an unknown week start to Monday.

## Known gaps
- Weekly history cannot prove that it is complete. A start event is written when the control plane first sees an agent, not when the agent really started; a failed write to the durable event store is not retried; and an agent that never reports an end has no finish event. `coverage.complete` is therefore always false, Started and Finished stay "at least N (partial)", and the partial-data banner stays visible.
- `GET /api/v1/work/weekly-events?since=&until=&limit=&after=` accepts a window of at most 31 days and returns at most 500 events per page. The card reads one page. If more events match, the counts miss the rest and stay partial.
- The card has no repository filter, because the rows carry no repository.
- Filters, expanded groups and open details last until the page is reloaded.
- In an Overview layout that was saved before the card existed, This week comes last until the user moves it.
- Pi activity snapshots are retired. The server refuses new ones and does not load the stored ones. Their rows stay in the database, hidden from `/events` and the feeds; nothing deletes them.
