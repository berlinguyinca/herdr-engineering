### Fix: the handoff-reap launchd agent gets a PATH so it can reach herdr

- Why: launchd starts agents with a minimal environment, so the reaper could not find `herdr` and did nothing.
- `scripts/com.herdr-engineering.handoff-reap.plist` now sets `PATH`, and `scripts/install-handoff-reap.sh` fills it in at install time.
