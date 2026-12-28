### Fix: ship, the agent rules and the supervisor say who merges at mode on

- Why: when auto-merge could not be armed, `herdr-eng ship` advised merging by hand, which `AGENTS.md` forbids, and several places still said that CI merges.
- `ship` now says to run it again. `AGENTS.md`, the workflow reminder, the coordinate skill and the supervisor say that `ship` arms auto-merge and GitHub merges once the required checks pass.
