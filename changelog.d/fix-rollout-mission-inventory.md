### Fix: fleet rollout no longer loses track of a session's missions

- Why: review notes on #1217. A runtime that advertised `mission.resumeAfterMaintenance` but sent no mission list was accepted as having no missions, and missions reported before the reload were never compared with the inventory after it.
- A missing mission list with that capability blocks the session again (`missing owned mission inventory`).
- Missions dropped by an upgrade to a runtime without missions are recorded in the session's `retiredMissions`. A runtime that still has missions and loses one reports `owned_mission_missing`.
- `docs/operations/unified-pipeline.md` now says what happens: `herdr-eng ship` arms native auto-merge, which waits only for the checks branch protection requires. The CI re-review and merge sweep are described only as removed code that a host runs until it is retired.
