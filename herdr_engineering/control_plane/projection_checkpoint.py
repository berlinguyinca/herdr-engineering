"""Complete durable projection capsules with database-backed historical streams.

Only high-volume core history is compacted here. Every effect remains in the
event-derived core, while raw rows stay in Postgres. Small reducer/graph streams
and private owner capsules retain the state needed by their existing reducers.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import UTC, datetime

from .envelope import SourceLedger
from .host_metrics_store import ENTITY_TYPE as HOST_METRICS_ENTITY
from .inspector import InspectorStore
from .projection_store import CheckpointInvalid
from .stream_policy import COMPACT_TYPES as COMPACT_TYPES
from .stream_policy import CORE_TYPES

# Projection schema version (W3). The stable build identity for projection
# NO_STATE_CHANGE: local artifact provenance and CLI options are outside journal replay.
# checkpoints: bump ONLY when the reducers or the capsule format change in a
# way that alters restored state. See
# docs/operations/projection-schema-version.md. A reducer-file change without a
# bump or an explicit NO_STATE_CHANGE marker fails the guard test.
# NO_STATE_CHANGE: board summaries are read-only and use existing session and host records.
# NO_STATE_CHANGE: isolated inspector cleanup skips additional rows without changing replay or checkpoints.
# NO_STATE_CHANGE: command receipt output changes only. Stored envelopes and replay are unchanged.
# NO_STATE_CHANGE: decision snapshots and resolutions have their own SQL tables outside journal replay.
# NO_STATE_CHANGE: architecture reads check workspace grants at request time. Link storage and replay are unchanged.
# NO_STATE_CHANGE: checkpoints keep the collaboration log rows unchanged. Retired room links are refused when read.
# NO_STATE_CHANGE: opt-in session graph writes affect future events only. Stored graph replay is unchanged.
# NO_STATE_CHANGE: offline quarantine preserves the original journal fields and leaves recovery logic unchanged.
# v4 preserves native workspace identity and label on session replay.
# NO_STATE_CHANGE: the sinfo reader serves placement and capacity views. No cluster reading enters the journal.
# NO_STATE_CHANGE: publishing in an isolated process uses the identical projection and codec.
# NO_STATE_CHANGE: the pipeline record command writes only the accounting SQL tables, never the journal.
# v5 restricts inspector associations to session, checkout, handoff and review context.
# v6 retires the transient Pi snapshot cache. Raw private history stays private.
# v7 drops mission state: replay and checkpoints rebuild no mission stores and skip old mission rows.
# v8 drops the same retired id from delivery, usage, handoff and event records; usage is bucketed by kind alone.
PROJECTION_SCHEMA_VERSION = 8
# NO_STATE_CHANGE: terminal-gateway and device add CLI entry points only. No projected rows or replay fields change.
# NO_STATE_CHANGE: the count that accepts or refuses an inspector snapshot comes from the sequence index. Both restore
# paths get the same number as before, and the count is never part of the restored state.
# NO_STATE_CHANGE: activity and event history pick approved entity types when read. The journal and restored order are unchanged.
# NO_STATE_CHANGE: handoff nodes show the room of their stored scope label when read. Stored labels and replay are unchanged.
# NO_STATE_CHANGE: a resent review finding is matched to its stored receipt at admission. Stored rows and replay are unchanged.
# NO_STATE_CHANGE: checkpoint pruning keeps other releases' recent checkpoints. Capsules and replay are unchanged.
# NO_STATE_CHANGE: the retired graph scope and node kind are refused on new events and gated at read time. Stored
# events replay to the same labels, and the envelope id no longer stored for new lineage is one their labels never use.
# NO_STATE_CHANGE: paired attempt counts read the admission ledger outside journal replay.
# NO_STATE_CHANGE: proposal terms are private decision snapshots outside projection replay.
# NO_STATE_CHANGE: recurring tracker receipts use a separate private table outside journal replay.
# NO_STATE_CHANGE: pause reviews use the existing console database separately from projection replay.
# NO_STATE_CHANGE: an empty forge host no longer marks a CI run as conflicting in CI views. Replay never annotates runs.
# NO_STATE_CHANGE: an empty forge host affects the admission of new session events only. Rejected events were never stored.
# NO_STATE_CHANGE: watcher cancellation and settlement reports use dedicated policy tables.
# NO_STATE_CHANGE: retiring the outcome writer and usage dimensions affects new events and reads only. Earlier events replay unchanged.
# NO_STATE_CHANGE: the weekly remediation report folds watcher receipts from SQL on request. Replay never calls it.
# NO_STATE_CHANGE: provider scope validation affects new admissions only. Stored events replay unchanged.
# NO_STATE_CHANGE: weekly history reads journal columns without changing replay or checkpoint state.
# NO_STATE_CHANGE: candidate comparisons are read-only fork views. Tool classification and process discovery run outside replay.
# NO_STATE_CHANGE: new artifact uploads use session bindings only. Historical replay and storage remain intact.
# NO_STATE_CHANGE: rollout help and local Pi recovery plans do not affect server replay.
# NO_STATE_CHANGE: scope checks constrain memory reads without modifying checkpoint data.
# NO_STATE_CHANGE: forge identity checks run on admission and CI evidence on view. Replay copies stored repository IDs.
# NO_STATE_CHANGE: removing the standalone Pi collector command leaves all recovery paths unchanged.
# NO_STATE_CHANGE: approval class changes live in dedicated SQL storage outside fabric event replay.
# NO_STATE_CHANGE: assistant tool grants and proposal visibility do not participate in journal replay.
# NO_STATE_CHANGE: watcher permissions are stored separately and never enter the journal replay.
# NO_STATE_CHANGE: the local JSONL journal is independent of database projection recovery.
# NO_STATE_CHANGE: Removing a CLI snapshot publisher changes no ingested event format or replay code.
# NO_STATE_CHANGE: calendar deadline and drill-down reads do not alter the stored session projection.
# NO_STATE_CHANGE: private replay rows are released after recovery. Export reconstructs the same private history.
# NO_STATE_CHANGE: the standalone snapshot helper and unused worker step are outside projection checkpoints.
# NO_STATE_CHANGE: session analytics counts the existing session records without changing stored state.
# NO_STATE_CHANGE: the usage filter reads existing session IDs without changing records or reducers.
# NO_STATE_CHANGE: optional account exports read existing events without changing replay.
# NO_STATE_CHANGE: live pruning follows recovery and leaves the checkpoint replay windows intact.
# NO_STATE_CHANGE: Build tracing uses its own local SQLite registry and is outside control-plane replay.
# NO_STATE_CHANGE: the effective inspector limit already keys both policy fingerprints. Equal limits replay identically.
# NO_STATE_CHANGE: planning reads separate tables and never enters the capsule.
# NO_STATE_CHANGE: session hints and names leave replay unchanged. Demo events use the existing session format and reducer.
# NO_STATE_CHANGE: optional inspector mirror writes leave the journal and restored state unchanged.
# NO_STATE_CHANGE: Trails are read projections. Event serialization accepts absent optional context that replay already reads with get().
# NO_STATE_CHANGE: cli.py checks for legacy artifact ownership on keyed startup without changing projection state.
# NO_STATE_CHANGE: cli.py builds only the invoked command's argument parser and groups --help. No reducer or captured value changes.
# NO_STATE_CHANGE: post-drain publication uses the existing projection writer. Its format and policy stay unchanged.
# NO_STATE_CHANGE: The collaboration log finalizer only releases file descriptors. Replay data and projection state are unchanged.
# NO_STATE_CHANGE: The Migrator skips comment-only held-back migration files (0059) before they
# reach the driver. Migration bookkeeping only; no reducer, captured value or restored state changes.
# NO_STATE_CHANGE: fleet fingerprints add a CLI-only handoff status.
# NO_STATE_CHANGE: table snapshots change only the full replay input. The checkpoint format and reducers are unchanged.
# NO_STATE_CHANGE: stream counters are derived from restored rows and never enter the capsule.
# NO_STATE_CHANGE: hourly usage history lives in PostgreSQL. Retained raw events and capsule fields are unchanged.
# NO_STATE_CHANGE: agent-pane registers a local CLI command only.
# NO_STATE_CHANGE: artifact SQL read connections in cli.py do not change projected state.
# NO_STATE_CHANGE: Legacy chat gates new writes at startup. Stored messages and replay are unchanged.
# NO_STATE_CHANGE: optional resource expiry keeps stream keys opaque and the same checkpoint fields.
# NO_STATE_CHANGE: Gate deployment replay without changing checkpoint contents.
# NO_STATE_CHANGE: Read the same verified checkpoint values one section at a time.
# NO_STATE_CHANGE: Transfer decoded checkpoint ownership while preserving restored state.
# NO_STATE_CHANGE: cli.py only registers the agar-badge subcommand; no restored state changes.
# NO_STATE_CHANGE: cli.py only registers the agar-session subcommand; no restored state changes.
# NO_STATE_CHANGE: cli.py only registers the sweep subcommand; no restored state changes.
# NO_STATE_CHANGE: cli.py only adds the sweep inbox/ack/done/reopen subcommands and store options; the sweep store is separate from projection state, so no restored state changes.
# NO_STATE_CHANGE: cli.py only renames the sweep close-stale --host dest; no restored state changes.
# NO_STATE_CHANGE: cli.py only adds the sweep close-stale, scan and conflicts subcommands; they read pane state and write the sweep store, never projection state, so no restored state changes.
# NO_STATE_CHANGE: cli.py only adds the sweep capacity, watch and schedule subcommands; they read pane state and write the sweep store, never projection state, so no restored state changes.
# NO_STATE_CHANGE: projection_store only names the oversized section in CheckpointInvalid and logs each section's decoded size; restored state is unchanged.

# NO_STATE_CHANGE: the projection checkpoint is now written as a sectioned stream
# (one checksummed section per top-level key, SECTION_MAGIC-prefixed) instead of a
# single zlib blob, and the redundant decode-after-encode self-check in publish()
# is gone. This changes the on-disk transport encoding only: decode_checkpoint
# returns the identical capsule for both formats, legacy single-blob checkpoints
# remain readable, and the reducers and captured state are unchanged, so restored
# state is identical. Rollback caveat: a checkpoint written by this build carries
# the sectioned format and is not readable by a pre-sectioning build, so a deploy
# that publishes a new checkpoint must not be rolled back to a pre-sectioning
# build without a full replay; the checkpoint identity (PROJECTION_SCHEMA_VERSION)
# is unchanged because restored state is not.

# NO_STATE_CHANGE: this PR replaces the all-files code_fingerprint() hash with
# the explicit PROJECTION_SCHEMA_VERSION constant and drops the hand-edited
# compatibility aliases; the reducers themselves and the capsule format are
# unchanged, so restored state is identical across the switch.

PRIVATE_REPLAY_TYPES = frozenset({'deployment', 'deployment_plan', 'deployment_request',
                                  'deployment_escalation'})

# Streams whose checkpointed rows are kept verbatim in the capsule and consumed only by a reducer that
# rebuilds from the full row set on every restore (``_rebuild_delivery_from_events``: token and resource
# usage). New rows can therefore be appended, and retention deletes removed, without re-reading the
# stream: the restored row set equals the full replay's. Everything else is refolded from the database.
#   * ci_report/ci_observation/ci_telemetry/ci_logtests: ``_trim_ci_history`` evicts across streams.
#   * inspector/host_metrics/collab/deployment*/agent_*: private owners, not kept in the capsule streams.
#   * host/artifact: ordered reducers over partial fields (``dirty_core`` refolds them).
#   * service/session (CORE_TYPES): own append path with the ingest-clock cursor.
FOLDABLE_TYPES = frozenset({'token_usage', 'resource_usage'})
CORE_FIELDS = ('sessions', 'hosts', 'services', 'artifacts')


def actor_id(row):
    actor = row.get('actor') or {}
    if isinstance(actor, str):
        actor = json.loads(actor)
    return actor.get('id') or ''


def event_time(row):
    stamp = row.get('ingest_timestamp')
    if isinstance(stamp, str):
        stamp = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    if not isinstance(stamp, datetime):
        raise CheckpointInvalid('missing core replay clock')
    delta = stamp.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def operator_policies(rows, initial=None):
    result = copy.deepcopy(initial or {})
    for row in sorted(rows, key=lambda row: (row.get('sequence') or 0,
                    row.get('ingest_timestamp') or '', row.get('event_id') or '')):
        payload = row.get('payload') or {}
        if (row.get('entity_type') == 'host' and row.get('event_type') == 'HostPolicyChanged'
                and row.get('source_sequence') is None and '_envelope' not in payload):
            identity = row['entity_id']
            if payload.get('revision', -1) >= result.get(identity, {}).get('revision', -1):
                result[identity] = copy.deepcopy(payload)
    return result


def checkpoint_identity():
    """The single source of the checkpoint code identity (W3).

    Both the publish and lookup paths must use this so the identity cannot
    drift apart. It returns the stable PROJECTION_SCHEMA_VERSION as a string.
    """
    return str(PROJECTION_SCHEMA_VERSION)


# Deprecated alias for checkpoint_identity(); kept for external callers.
def code_fingerprint():
    return checkpoint_identity()


def policy_fingerprint(repo):
    value = {'inspector_limits': repo.inspector.limits,
             'reasoning': repo.inspector._min_reasoning,
             'sensitive': repo.inspector._min_sensitive,
             'store_reasoning': repo.inspector.store_reasoning,
             'archive_days': repo._service_archive_days,
             'host_aliases': repo._host_aliases}
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def capture_projection(repo, event_core, *, coverage):
    """Capture only explicit data; no subscribers, locks, transports or commands."""
    # Whatever the journal held, the capsule carries at most the newest N scheduler observations per host and the
    # token_usage events inside the configured raw retention (the 1 GiB section limit is a failure, not a policy).
    repo.bound_projection_streams()
    state = repo.export_state(include_history=False)
    for name in CORE_FIELDS:
        state[name] = copy.deepcopy(event_core[name])
    state['source_ledger'] = repo.ledger.export_checkpoint()
    # Delivery and stage projections are recomputed from the small complete
    # reducer capsules, never from the compacted service/session/host history.
    state.pop('delivery', None)
    return {'schema': 1, 'coverage': copy.deepcopy(coverage), 'repo': state,
            'inspector': repo.inspector.export_checkpoint(),
            'host_metrics': repo.host_metrics.export_checkpoint(),
            'host_projection': copy.deepcopy(getattr(repo, '_checkpoint_host_projection', {})),
            'inspector_preferences': copy.deepcopy(getattr(repo, '_checkpoint_inspector_preferences', [])),
            'core_cursors': copy.deepcopy(getattr(repo, '_checkpoint_core_cursors', {})),
            'operator_policies': copy.deepcopy(getattr(repo, '_checkpoint_operator_policies', {})),
            'private_streams': copy.deepcopy(getattr(repo, '_checkpoint_private_streams', {})),
            'collab': copy.deepcopy(list(repo._pending_collab_replay or repo._collab_replay) + repo.collab_quarantine)}


def _event_streams(rows):
    from .bridge import _rebuild_events
    return _rebuild_events(rows)[0]


def _inspector_after_tail(repo, state, full_streams, tail_rows, preferences):
    dirty = {identity for kind, identity in full_streams if kind == 'inspector'}
    if not dirty:
        owner = InspectorStore(limits=repo.inspector.limits, clock=repo.inspector._clock,
                               store_reasoning=repo.inspector.store_reasoning)
        owner.restore_checkpoint(state)
        owner.hydrate_delta([row for row in tail_rows if row.get('entity_type') == 'inspector'])
        return owner.export_checkpoint()
    raw = [row for (kind, _), rows in full_streams.items() if kind == 'inspector' for row in rows]
    raw.extend(row for row in preferences if row.get('entity_id') not in dirty)
    scratch = InspectorStore(limits=repo.inspector.limits, clock=repo.inspector._clock,
                             store_reasoning=repo.inspector.store_reasoning)
    scratch.hydrate(raw)
    fresh = scratch.export_checkpoint()
    merged = copy.deepcopy(state)
    sessions = {row['session_id']: row for row in merged['sessions'] if row['session_id'] not in dirty}
    sessions.update({row['session_id']: row for row in fresh['sessions']})
    # The domain's actual retention/role policy is reapplied on restore.
    merged['sessions'] = sorted(sessions.values(), key=lambda row: (row['last_ingest'], row['session_id']))
    if len(merged['sessions']) > repo.inspector.limits['max_sessions']:
        cutoff = len(merged['sessions']) - repo.inspector.limits['max_sessions']
        if merged['sessions'][cutoff-1]['last_ingest'] == merged['sessions'][cutoff]['last_ingest']:
            raise CheckpointInvalid('ambiguous inspector eviction boundary requires complete replay')
        merged['sessions'] = merged['sessions'][cutoff:]
    # Counters describe hydration work, not a second execution of historical
    # commands. Apply only actual tail receipts to the existing diagnostic state.
    counters = InspectorStore(limits=repo.inspector.limits, clock=repo.inspector._clock,
                              store_reasoning=repo.inspector.store_reasoning)
    counters.restore_checkpoint(state)
    counters.hydrate([row for row in tail_rows if row.get('entity_type') == 'inspector'])
    counter_state = counters.export_checkpoint()
    merged['stats'] = counter_state['stats']
    merged['stats']['evicted_events'] += (sum(s['dropped_ring'] for s in merged['sessions'])
        - sum(s['dropped_ring'] for s in counter_state['sessions']))
    merged['replay'] = counter_state['replay']
    if any(row.get('event_type') == 'inspector.preferences' and
           (row.get('payload') or {}).get('scope') == 'global' for row in raw):
        merged['global_prefs'] = fresh['global_prefs']
    return merged


def _host_metrics_after_tail(repo, state, host_projection, full_streams):
    dirty = {identity for kind, identity in full_streams if kind == HOST_METRICS_ENTITY}
    if not dirty:
        return copy.deepcopy(state), copy.deepcopy(host_projection)
    scratch = repo._new_host_metrics()
    projected = scratch.hydrate([row for (kind, _), rows in full_streams.items()
                                 if kind == HOST_METRICS_ENTITY for row in rows])
    fresh = scratch.export_checkpoint()
    merged, views = copy.deepcopy(state), copy.deepcopy(host_projection)
    for key in ('raw', 'rollups', 'open', 'state'):
        for identity in dirty:
            merged[key].pop(identity, None)
        merged[key].update(fresh[key])
    for identity in dirty:
        views.pop(identity, None)
    views.update(projected)
    merged['sequence'] = max(merged['sequence'], fresh['sequence'])
    return merged, views


def restore_projection(repo, checkpoint, *, full_streams, tail_rows, structured, coverage, fold_removed=None):
    """Prepare a fresh repository. It is not published until every owner restores.

    **Ownership contract**: this function takes ownership of ``checkpoint`` and its
    contents (repo, core_cursors, operator_policies, private_streams). The caller must
    not reuse or mutate ``checkpoint`` after calling this function. A sectioned
    checkpoint supplies a freshly decoded object on each access.
    """
    from .bridge import _load_full_into, _reconstruct_from_events

    repo_state = checkpoint.get('repo')
    if checkpoint.get('schema') != 1 or not isinstance(repo_state, dict):
        raise CheckpointInvalid('invalid complete projection capsule')
    state = repo_state  # Ownership transfer: restore owns the decoded repo dict
    # These domains retain their complete reducer capsules. Rebuild them on
    # every restore; carrying the prefix dictionaries would suppress tail replay.
    state.pop('scheduler_reservations', None)
    state.pop('scheduler_leases', None)
    # Observation capsules regenerate their telemetry. Importing both the
    # derived prefix and its latest observation would append a duplicate sample.
    state.pop('scheduler_observations', None)
    state['telemetry'] = {}
    event_core = {name: state[name] for name in CORE_FIELDS}
    cursors = checkpoint.get('core_cursors', {})  # Ownership transfer
    policies = checkpoint.get('operator_policies', {})  # Ownership transfer
    # Late/backdated rows can carry partial fields; recompute the entire affected
    # core stream instead of incorrectly overlaying only the last tail payload.
    dirty_core = {key: rows for key, rows in full_streams.items() if key[0] in CORE_TYPES or key[0] in {'host', 'artifact'}}
    if dirty_core:
        rebuilt = _reconstruct_from_events({f'{kind}|{identity}': rows for (kind, identity), rows in dirty_core.items()})
        by_type = {'session': 'sessions', 'host': 'hosts', 'service': 'services', 'artifact': 'artifacts'}
        for (kind, identity) in dirty_core:
            event_core[by_type[kind]].pop(identity, None)
        for name, records in zip(CORE_FIELDS, rebuilt):
            event_core[name].update(records)

    append_rows = [row for row in tail_rows if row.get('entity_type') in CORE_TYPES
                   and (row['entity_type'], row['entity_id']) not in full_streams]
    appended = _event_streams(append_rows)
    for key, stream in appended.items():
        previous = cursors.get(key)
        if previous is None and key in state['events']:
            raise CheckpointInvalid('core append lacks a verified prefix cursor')
        if previous is not None and min(event_time(row) for row in stream) <= previous:
            raise CheckpointInvalid('core append orders before its prefix')
    for kind, identity in dirty_core:
        if kind == 'host':
            policies.pop(identity, None)
    policy_rows = [row for (kind, _), rows in dirty_core.items() if kind == 'host' for row in rows]
    policies = operator_policies(policy_rows + append_rows, policies)
    if append_rows:
        rebuilt = _reconstruct_from_events(appended, initial_core=event_core,
                                           initial_operator_policies=policies)
        event_core = dict(zip(CORE_FIELDS, rebuilt))

    streams = state['events']
    streams.update(checkpoint.get('private_streams', {}))  # Ownership transfer
    # Foldable streams keep their checkpointed rows: drop what retention deleted, append what arrived.
    folded = fold_removed or {}
    for (kind, identity), removed in folded.items():
        key = f'{kind}|{identity}'
        streams[key] = [row for row in streams.get(key, []) if (row.get('event_id'), actor_id(row)) not in removed]
    for row in tail_rows:
        pair = (row.get('entity_type'), row.get('entity_id'))
        if pair in folded:
            streams.setdefault(f'{pair[0]}|{pair[1]}', []).append(copy.deepcopy(row))
    for kind, identity in folded:
        if not streams.get(f'{kind}|{identity}'):
            streams.pop(f'{kind}|{identity}', None)
    for key, rows in appended.items():
        streams[key] = sorted(streams.get(key, []) + rows, key=lambda row: row['sequence'])[-1:]
    for (kind, identity), rows in full_streams.items():
        key = f'{kind}|{identity}'
        if kind in {'inspector', HOST_METRICS_ENTITY}:
            continue
        if rows:
            if kind in CORE_TYPES:
                latest = max(rows, key=lambda row: (row.get('sequence') or 0,
                             row.get('ingest_timestamp') or '', row.get('event_id') or '',
                             str((row.get('actor') or {}).get('id') or '')))
                streams[key] = [copy.deepcopy(latest)]
            else:
                streams[key] = copy.deepcopy(rows)
        else:
            streams.pop(key, None)
        if kind in CORE_TYPES:
            if rows:
                cursors[key] = max(event_time(row) for row in rows)
            else:
                cursors.pop(key, None)
    for key, rows in appended.items():
        cursors[key] = max(event_time(row) for row in rows)
    # These private owner streams are not in the shared event cache. Reassemble
    # them explicitly so the existing classifier handles every row identically.
    collab = _event_streams(checkpoint.get('collab', []))
    for (kind, identity), rows in full_streams.items():
        if kind == 'collab':
            collab[f'{kind}|{identity}'] = rows
    streams.update(collab)

    ledger = SourceLedger(now=repo._now)
    ledger.restore_checkpoint(state['source_ledger'])
    ledger.replay_tail(tail_rows)
    state['source_ledger'] = ledger.export_checkpoint()
    preferences = [copy.deepcopy(row) for row in checkpoint.get('inspector_preferences', [])
                   if ('inspector', row.get('entity_id')) not in full_streams]
    preference_rows = [row for (kind, _), stream in full_streams.items() if kind == 'inspector' for row in stream]
    preference_rows.extend(row for row in tail_rows if row.get('entity_type') == 'inspector'
                           and ('inspector', row.get('entity_id')) not in full_streams)
    preferences.extend(copy.deepcopy(row) for row in preference_rows
                       if row.get('event_type') == 'inspector.preferences'
                       and (row.get('payload') or {}).get('scope') == 'global')
    inspector = _inspector_after_tail(repo, checkpoint['inspector'], full_streams, tail_rows, preferences)
    metrics, host_projection = _host_metrics_after_tail(repo, checkpoint['host_metrics'],
                                                       checkpoint['host_projection'], full_streams)
    rows = [row for stream in streams.values() for row in stream]
    rows.sort(key=lambda row: (row.get('ingest_timestamp') or '', row.get('sequence') or 0,
                              row.get('event_id') or ''))
    source = PreparedSource(structured, rows, source_ledger=state['source_ledger'])
    # Carry explicit non-event core ownership such as scheduler state. Full
    # reducer capsules rebuild delivery/stages without executing commands.
    counts = _load_full_into(repo, source, core_override=event_core,
                            projection_state=state, capture_event_core=True)
    repo.inspector.restore_checkpoint(inspector)
    repo._checkpoint_inspector_preferences = preferences
    repo._checkpoint_core_cursors = cursors
    repo._checkpoint_operator_policies = policies
    repo.host_metrics.restore_checkpoint(metrics)
    repo._checkpoint_host_projection = host_projection
    for identity, view in host_projection.items():
        if identity in repo._hosts:
            repo._hosts[identity].update({key: copy.deepcopy(value) for key, value in view.items() if value is not None})
    repo._checkpoint_coverage = copy.deepcopy(coverage)
    return counts


class PreparedSource:
    """Transferred snapshot rows; no subsequent database query is implicit."""
    def __init__(self, structured, rows, *, source_ledger=None, inspector_snapshot=None):
        self.structured = structured
        self.rows = rows
        self.source_ledger = source_ledger
        self._inspector_snapshot = inspector_snapshot

    def inspector_snapshot(self):
        """The stored inspector replay snapshot, or None. Every row is loaded, so the repo verifies it by count."""
        return self._inspector_snapshot

    def sessions(self):
        return self.structured['sessions']

    def services(self):
        return self.structured['services']

    def hosts(self):
        return self.structured['hosts']

    def events(self):
        return self.rows

    def take_events(self):
        rows, self.rows = self.rows, []
        return rows
