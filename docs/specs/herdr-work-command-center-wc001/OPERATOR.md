# Weekly agent activity

Open **Overview** at `/overview` and find **This week**. Use **Started** or **Finished** to narrow the list. Select the same filter again to clear it. Filters change the rows and leave the headline counts intact. **Details** shows recorded evidence and **Show all** expands a group beyond its first five rows.

Follow a verified agent link to `/herd/session/:id`. When an identity is ambiguous, use **Agents** at `/herd` to check the host and session. A workspace label alone cannot establish which agent worked on a pull request.

## Reading the counts

**Started** and **Finished** count distinct sessions independently within the chosen week. The interval includes the first local midnight and excludes the next week's first midnight. A start can reflect when the control plane first saw the session. A final status alone cannot establish the time of completion.

**Open**, **Paused** and **Needs attention** describe the current snapshot. Paused requires evidence of a quota pause. A stale report stays unconfirmed. Unconfirmed rows remain visible when a metric filter is active.

A partial total is a lower bound. An unknown total means evidence is missing. A session that has left the current snapshot can still contribute a recorded event without providing a row to open. Time zone and week-start preferences are local to the browser.

## Availability

The dashboard checks `work_center_v1` in the health response. The operator can enable the card with the boolean setting `control_plane.work_center.enabled` and a control-plane restart. Reload the dashboard after a configuration change. With the setting disabled, the weekly endpoint returns 404 and the card is absent.

The [weekly endpoint](../../../herdr_engineering/control_plane/work_weekly.py) reads recorded lifecycle events. The [overview](../../../packages/overview-view.js) uses the [session summary](../../../packages/work-summary.js) and [weekly counts](../../../packages/work-week.js). The [real-server checks](../../../tests/playwright/work-center-real-server.test.mjs) cover enabled and disabled configurations.
