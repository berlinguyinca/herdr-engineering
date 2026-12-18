### Add: bounded retention for the per-pipeline CI exchange directories

- Why: `pipeline_exchange.py` writes `<root>/<owner>/<repo>/<N>/` (unit and ui scope records, shard verdicts) on the shared CI store and only the pipeline's own aggregate cleaned its files, so cancelled or superseded pipelines left their directories behind for good.
- The unit-gates aggregate now also runs `pipeline_exchange.py prune` after its own verification: it removes this repo's all-digit pipeline directories (never the current one, never a symlink, never another owner or repo) whose newest mtime inside is older than `HERDR_EXCHANGE_RETENTION_DAYS` (default 7, integer >= 1; anything else refuses), at most `HERDR_EXCHANGE_PRUNE_MAX` (default 200) per run. A problem only logs a warning and never changes the verdict.
- Tests: `tests/test_ci_pipeline_exchange.py`.
