### Fix: the handoff controller closes the source pane instead of keeping it open

- Why: the controller ran `herdr-handoff takeover --keep-source`, which left the source pane open for
  questions after the handoff. When the source was busy, `herdr-handoff confirm` refused to close it
  (`source_working`) and the takeover retried, so the source never exited and the confirmation never
  completed: a deadlock that left the same-turn handoff with both panes running (issue #1081). A second
  defect sat on the same path: past the briefing timeout the last resort typed the exit text into a pane the
  module's own contract says is never acted on, and skipped the readiness read entirely.
- What users and agents see now: the controller's takeover runs without `--keep-source` and sends the exit
  text and keys, so the source pane exits at the end of the turn that asked for the handoff and the chain ends
  green with the source closed (`handoff.succeeded`, no `source_kept` reason). A chain whose session is still
  working past the briefing timeout is never typed into and never checkpointed under its own files: it ends red
  with `handoff.stuck` reason `source_still_working` and the operator is notified. The pane is re-read as ready
  before every takeover call, the last resort included. The kept-source Q&A lifecycle (`herdr-eng handoff ask`,
  `release`, the idle timeout) remains in the codebase for a possible future manual-keep path, but nothing
  currently writes the kept records that would drive it.