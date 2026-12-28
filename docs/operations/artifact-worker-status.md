# Diagnosing queued report jobs

Start with `reports status`. A queued report includes `queued_for_seconds` measured on the database clock.
`no_worker_claim` means the job is still queued and has no start timestamp. It does not by itself prove a stall.

For the deployed worker, inspect the general heartbeat and the more specific record together.

```sh
docker exec herdr-cp-worker sh -c 'ls -l "$HERDR_WORKER_HEARTBEAT" && cat "$HERDR_WORKER_HEARTBEAT.artifacts.json"'
```

Each completed pass records a UTC `checked_at` and a state. An idle worker found no available job.
A disabled worker lacks its runner, connection, worker ID or job allowance. Check RustFS configuration first.
An error means the artifact step raised an exception. Check worker logs.
A claimed pass picked up work even if rendering then failed. The last claim records the completion time of the most
recent pass that claimed work in this process. Restarting resets it. The sidecar contains no job identifiers.

If the general heartbeat advances while this record stops, inspect slow steps and an active render before restarting.
The loop and one-shot modes use the same claim query. The loop also runs periodic work, so a successful one-shot
alone cannot prove the loop is progressing. Avoid running a second worker solely to test queue health.
