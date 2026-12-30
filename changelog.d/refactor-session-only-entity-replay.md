### Changed: Recover sessions directly from current entity streams

Recovery preserves archived database rows while rebuilding sessions, hosts, services and artifacts without the retired parent store. Schema 7 needs a fresh checkpoint before a checkpoint-required rollout. Checkpoint reads now limit decompression allocations per chunk.
