### Fix: record CI failures before the worker exits

Woodpecker records failed test names beside each shard journal as they happen. CI summary-read budgets measure CPU work and retain a wall-clock limit for stalls (#780, #781).
