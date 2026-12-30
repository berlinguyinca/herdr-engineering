### Added: Work graph evidence retention

A disabled, dry-run-first maintenance helper can move expired assertions to a separate table in batches. The work graph reads both tables to reconstruct permissions, relationships and history. This preserves evidence and does not guarantee a reduction in total database size.

Apply migration 0065 and upgrade every graph reader before enabling a move. Older readers cannot see moved evidence. Before reverting to an older reader, pause graph updates and restore the baseline rows to the original table in one transaction.
