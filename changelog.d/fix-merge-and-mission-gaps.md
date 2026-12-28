### Fix: a green pull request without auto-merge and a missing mission list are no longer overlooked

- Why: review notes on #1221, and the same gap #1220 closed in the fleet rollout.
- `supervisor ci` recommends `herdr-eng ship` for a green pull request at mode on whose auto-merge is not armed. It used to report nothing to do.
- `ship` says to tell the owner when auto-merge keeps failing to arm.
- `fleet recover` skips a session whose runtime supports missions but sends no mission list, instead of treating it as having none.
- The pipeline doc says what else `fleet retire-pollers` stops.
