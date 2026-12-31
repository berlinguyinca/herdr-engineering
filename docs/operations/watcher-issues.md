# Watcher issue receipts

Use this internal handoff only from an authorized operator integration. It does
not contact a tracker or start a worker. A target needs a reviewed mapping to
its project and owning repository. A missing or mismatched owner produces no
draft. Never accept this mapping from a worker or request body.

1. Read the unresolved escalation in the same control-plane database used by
   the watcher. Check for an existing open issue with the same diagnosis and
   target in the authorized repository.
2. Call `watcher_issues.claim` once with a dedicated connection, escalation
   ID and trusted mapping. Only a committed claim returns a draft. Verify
   destination and authorization again before delivery. If an existing issue
   covers this incident, record its number with `linked` and skip creation.
3. The draft contains the reason, up to five UTC attempt times, action types,
   outcomes and a unique tracker marker. Raw logs and private identities stay
   in the control plane. On successful delivery, record the confirmed number
   with `linked`. Conflicting numbers are rejected.
4. If the result is uncertain, stop. Look up the marker from the matching
   `watcher_issue_receipt` row in the authorized repository. Reconcile the
   existing issue. An absent receipt does not prove a network request failed.
   A retry, a restart or a second worker cannot reclaim that draft.

## Operational limits

- A Pi launcher failure requires scheduler evidence. An unreachable scheduler
  is inconclusive. The [AGAR executor](https://github.com/berlinguyinca/agar/blob/main/docs/dev/slurm-executor.md)
  consumes its launch token once. Never resubmit the same script or requeue
  that job. A fresh launch needs fresh authority from its owner.
- The CI monitor classifies HTTP 401 as an authentication error. Keep that
  watcher observational until the operator supplies a supported credential
  renewal procedure. Do not copy credentials into a report.
- A stale backup requires checking both the latest verified archive and the
  backup scheduler. Follow the [backup guide](control-plane-backup-restore.md).
  This reader does not authorize restore, deletion or an unscheduled backup.

The receipt table prevents repeated publication for a single escalation.
Migration 0075, which creates it, also adds the `watcher_settled_target` index.
That index serves `WatcherGate.finish`, which reads the two latest settled
attempts of a target to detect a repeated failure. The issue handoff does not
use it.
The next section covers open issues of earlier incidents. Delivering to GitHub
still requires the authorized tracker integration.

## Recurring incidents

After migration 0078, a local pause release does not close an external issue.
Before preparing a new draft, call `outstanding` with the current escalation
and reviewed ownership map. The query matches repository, project, target,
reason and failure code. A marker without a number requires reconciliation.
A linked issue remains a blocker until an authorized tracker integration
verifies closure and calls `confirm_closed` with the exact original escalation,
repository and issue number. For a reopened incident, check the tracker again
before delivery. An unrelated issue created outside this receipt system will
only be found by that tracker check.

If reconciliation shows that a draft never reached the tracker, its receipt still
blocks every later incident with the same diagnosis. Create the issue by hand in
the receipt's repository with its marker in the body, and record the number with
`linked`. When that issue is closed, call `confirm_closed`. Do not delete the
receipt, because the original delivery may still arrive.

The claim operation repeats the local check under the escalation lock.
A second call for the same escalation never creates a second draft, even
after closure. No tracker credentials are read by this module.
