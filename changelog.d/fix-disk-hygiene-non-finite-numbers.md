### Fix: disk-hygiene rejects `.nan` and `.inf` in its config

- Why: `ai_sync: {max_age_days: .nan}` was accepted, and because every comparison with NaN is false, the job treated all snapshots beyond the newest `keep` as expired.
- What users and agents see now: a non-finite number in any `disk_hygiene` age or size setting is a config error, so no destructive job runs until it is corrected.
- Tests: `tests/test_ai_sync_hygiene.py`.
