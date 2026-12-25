### Fix: disk-hygiene alerts on job errors, and reaps finished worktrees with unusual names

- `herdr-eng disk-hygiene run` exits 1 with `status: error` when any of its jobs reports an error; it used to exit 0, so a scheduled job that could not work left no failure marker. The worktrees job reports an error when git could not run for any repository (for example, it is not on PATH), finished roots included. An unavailable docker or a skipped job is not an error.
- `finished_roots`: HEAD and running processes are checked again after the archive comparison, which can take minutes; worktree directories such as `.wt-foo` or `a..b` can be pinned and removed.
- The docs name what is deleted without a copy.
