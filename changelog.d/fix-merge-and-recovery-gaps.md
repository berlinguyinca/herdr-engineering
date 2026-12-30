### Fix: Detect missing auto-merge and incomplete runtime inventories

- Why: review notes on #1221, and the same gap #1220 closed in the fleet rollout.
- `supervisor ci` recommends `herdr-eng ship` for a green pull request at mode on whose auto-merge is not armed. It used to report nothing to do.
- `ship` says to tell the owner when auto-merge keeps failing to arm.
- The recovery check skipped older runtimes that advertised support for restoring owned work but failed to return their inventory.
- The pipeline doc says what else `fleet retire-pollers` stops.
