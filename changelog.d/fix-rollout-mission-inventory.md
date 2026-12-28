### Fix: fleet rollout no longer loses track of a session's missions

- Why: review notes on #1217. A runtime that advertised `mission.resumeAfterMaintenance` but sent no mission list was accepted as having no missions, and missions reported before the reload were never compared with the inventory after it.
- A missing mission list with that capability blocks the session again (`missing owned mission inventory`).
- Missions dropped by an upgrade to a runtime without missions are recorded in the session's `retiredMissions`. A runtime that still has missions and loses one reports `owned_mission_missing`.
