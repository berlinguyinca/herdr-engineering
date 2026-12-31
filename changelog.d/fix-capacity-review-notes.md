### Fix: holds of a cluster removed from the reservations stay visible (#1125)

- Why: removing a cluster from the reservation policy keeps its open holds, and they still use up the global job limit, but **Scheduling → Slurm capacity** did not show where they were.
- Such a cluster now shows **Still held** with its jobs, CPUs, GPUs and memory. `GET /api/v1/scheduler/capacity/report` returns them as `unreserved_holds`, which is `null` for every other cluster.
- The guide says that a cluster `id` longer than 32 characters can never match a reservation alias.
