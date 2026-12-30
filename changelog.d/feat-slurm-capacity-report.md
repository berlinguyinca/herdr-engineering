### Add: free Slurm capacity next to each reservation (#1125)

- Why: a cluster that could not be reached looked the same as a full one, and nodes shared by partitions could be counted twice.
- **Scheduling → Slurm capacity** and `GET /api/v1/scheduler/capacity/report` show free CPUs, GPUs and memory with the window, limits, holds and remainder of the reservation.
- An unreachable cluster is reported as stale or unavailable with the time of its last answer, never as zero.
- Read-only. Nothing is submitted, held or released.
