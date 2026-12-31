### Add: the hourly `tmp` disk-hygiene job can remove idle pytest basetemps

- Why: `pytest --basetemp=DIR` directories are never cleaned up; one such root gained about 40 GB in a day.
- What users and agents see now: opt in with `disk_hygiene.tmp.basetemp_roots` (user config). Only directories
  whose content is that of a pytest basetemp are removed, after `tmp.basetemp_idle_hours` (24) without a change
  and when no process uses them. Scripts, logs and git checkouts around them stay. The report has a
  `basetemp` list.
