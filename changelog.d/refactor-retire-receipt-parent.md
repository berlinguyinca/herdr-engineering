### Changed: Reject retries against pre-upgrade event receipts

The v2 envelope and federation clamp no longer carry a parent identifier. A stored event with an earlier or missing digest produces HTTP 409 on retry, including after ledger eviction. Current identical deliveries remain idempotent. Operators should reconcile a conflict against the original event before resubmitting work.
