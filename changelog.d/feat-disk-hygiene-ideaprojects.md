### Add: opt-in reaping of finished worktrees in your own directories, and alerts for crashing cleanup jobs

- Why: finished worktrees directly under a user's project directory piled up (the reaper only acts in agent roots, and git-ignored files made them unremovable), and the scheduled cleanup jobs crashed for two weeks unnoticed because their venv was broken.
- `disk_hygiene.finished_roots` (default empty): the `worktrees` job reaps finished linked worktrees directly inside those directories. Ignored files are archived and verified, HEAD is pinned, and a manifest records how to restore. `cleanup` and the other jobs get no rights there.
- Scheduled disk-hygiene and handoff-reap jobs run through `herdr-job-run`, which records a failure marker (shown by `herdr-eng disk-hygiene status`) and notifies on macOS, even when `herdr-eng` cannot start.
- The job installers prefer `~/.local/bin/herdr-eng` and refuse a binary that cannot run. Re-run them to update existing jobs.
