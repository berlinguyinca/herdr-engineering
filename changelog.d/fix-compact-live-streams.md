### Fixed: Bound live scheduler and CI streams

Once PostgreSQL history is ready, each host observation and each CI stream retains one current event in the live cache. The history APIs still read older entries from PostgreSQL. Checkpoints keep the bounded replay window needed to rebuild telemetry.
