# Projection schema version guard

`PROJECTION_SCHEMA_VERSION` in `herdr_engineering/control_plane/projection_checkpoint.py`
is the stable build identity for projection checkpoints (W3 of the control-plane
memory design, `docs/specs/2026-12-05-control-plane-memory-design.md`).

## Rules

- The version is an integer constant. Bump it **only** when code that shapes the
  captured or restored checkpoint state changes in a way that alters restored state.
- The watched set is **derived, not hand-kept**: it is the transitive closure of
  control_plane imports over the projection machinery and `repo.py`
  (`projection_checkpoint`, `projection_recovery`, `projection_refresh`,
  `projection_store`, `projection_history`, `projection_replay`,
  `recovery_checkpoint`, `bridge`, `repo`), plus the parent-package modules
  folded into restored state (`host_policy`, `llm_session_id`, `cli`) and
  `redact`. The closure is a strict subset of the old `code_fingerprint()`
  coverage, which hashed every control_plane module: modules that only serve
  the HTTP API (e.g. `api.py`, `access_api.py`) are not reachable from the
  projection seeds and do not shape restored state, so they are not watched.
  The drift guard `test_watch_set_covers_import_closure` compares the walker
  against an independently written second walker; the two must agree, so a
  walker bug cannot pass silently.
- If you change a watched file **without** changing restored state (comments,
  logging, type annotations, refactors), add a `NO_STATE_CHANGE` marker line
  next to the constant, e.g.:
  `NO_STATE_CHANGE: refactor of _event_streams only; restored state unchanged`.
  The marker is the explicit "no state change" record the design spec requires
  so the manual bump step cannot be forgotten silently.
- The guard test `tests/control_plane/test_projection_schema_version.py` fails
  when a watched file changes without a version bump or a `NO_STATE_CHANGE`
  marker added next to the constant in the same diff. It skips when there is no
  `origin/main` ref to compare against (shallow or single-branch checkouts); CI
  runs a full clone.

## Why a constant replaces code_fingerprint()

The old `code_fingerprint()` hashed the reducer source files, so every deploy —
even a pure docstring edit — invalidated the stored checkpoint and forced a
full replay. The version constant makes the checkpoint identity explicit and
reviewed: state-compatible deploys reuse the checkpoint; state-changing deploys
must bump the version in the same reviewed PR. The rebuild-then-cutover policy
(a background rebuild job while the old version keeps serving, and an operator
override flag for emergencies) is design text in the memory design spec and is
not implemented here; this change only makes the identity explicit.

## Switch behaviour on the first deploy

Checkpoints stored by earlier builds carry the old hex `code_fingerprint`.
The first deploy of this build therefore finds no candidate and does a full
replay (or legacy row selection); subsequent deploys reuse the checkpoint
published under the new identity. This one-time replay is expected.

The hand-edited compatibility aliases in
`herdr_engineering/control_plane/projection_compatibility.json` are subsumed
by this mechanism and are no longer consulted.

## Version 6

Version 6 omits the retired Pi activity cache. Existing private journal rows
are excluded from public history and remain in storage. Before deploying a
checkpoint-required reader, rebuild its checkpoint under the writer fence
with the matching release. Restore the corresponding release and checkpoint
together on rollback. No data deletion accompanies this change.
