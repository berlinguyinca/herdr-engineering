### Fixed: Wait for Woodpecker unit shards to finish

The required unit gate now waits for pending shards when Woodpecker starts the aggregator early. The gate still fails if a shard fails, is missing, or does not finish within the wait limit.
