### Fix: Expose report queue age and artifact worker progress

Queued reports include elapsed seconds and whether a worker has claimed them. A separate worker activity file distinguishes idle, disabled, claimed and failed passes without recording job contents (#753).
