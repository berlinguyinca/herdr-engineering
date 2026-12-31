### Fixed: Plan the unit test shards the same way on every run

The shard planner added measured times in an order that varied between runs. About one run in ten then reported stale shard pins and failed the unit gate without a code change. The order is now fixed.
