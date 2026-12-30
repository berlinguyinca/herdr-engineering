"""Retention policy (Spec §96, §99). Expire high-volume, low-value history.

Telemetry samples and raw events are high-volume and are pruned after a TTL.
Structured entity records (missions, sessions, services, hosts, artifacts
metadata) and their event *streams* are durable and are never auto-deleted —
only telemetry and old raw event frames are aged out. Artifact *bytes* (the
in-memory RustFS stand-in) are pruned after a longer TTL.

The broad apply_retention helper is for offline use. Production may opt into
sweep_history to expire only 24-hour telemetry, 30-day resource usage and
365-day in-memory artifact bytes. The durable delete targets resource_usage
only. Durable object retention follows the artifact lifecycle and legal holds.
"""
from __future__ import annotations

import datetime as _dt
import logging
from collections import deque

log = logging.getLogger(__name__)


def _parse(iso: str) -> _dt.datetime:
    return _dt.datetime.fromisoformat(iso)


def _when(value):
    """An ISO timestamp as an aware datetime, or None when it is missing or unreadable."""
    try:
        stamp = _parse(value)
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=_dt.UTC)


def resource_time(value, fallback):
    """Never interpret a zone-less or malformed resource timestamp as UTC."""
    from .repo import _normalize_occurred_at

    valid = _normalize_occurred_at(value)
    return _parse(valid.replace("Z", "+00:00")) if valid else fallback


def _prune_usage_projection(repo, cutoff, entity_type):
    """Drop mission-scoped usage projection records whose occurred_at predates the
    retention cutoff, so usage_analytics() never reports swept totals."""
    if entity_type == "token_usage":
        projection = getattr(repo, "_token_usage", None)
        if projection is None:
            return
        stale = [rid for rid, rec in projection.items()
                 if (_when(rec.get("occurred_at")) or cutoff) < cutoff]
        for rid in stale:
            projection.pop(rid, None)
        return
    if entity_type == "resource_usage":
        projection = getattr(repo, "_resource_usage", None)
        if projection is None:
            return
        for (mission_id, kind), records in list(projection.items()):
            kept = [r for r in records
                    if not (_when(r.get("occurred_at")) or cutoff) < cutoff]
            if kept:
                projection[(mission_id, kind)] = kept
            else:
                projection.pop((mission_id, kind), None)


def apply_retention(repo, *, telemetry_ttl_hours=24, events_ttl_days=30,
                    artifact_ttl_days=365, now=None):
    """Prune telemetry / old raw events / artifact bytes past their TTL.

    Returns a dict of counts removed. Uses the repo's wall clock unless `now`
    (an ISO timestamp) is given (for deterministic tests).
    """
    now_dt = _parse(now) if now else _dt.datetime.now(_dt.UTC)
    removed = {"telemetry": 0, "events": 0, "artifacts": 0}

    cutoff_tel = now_dt - _dt.timedelta(hours=telemetry_ttl_hours)
    for host_id, samples in list(repo._telemetry.items()):
        kept = [s for s in samples if _parse(s["at"]) >= cutoff_tel]
        removed["telemetry"] += len(samples) - len(kept)
        if kept:
            repo._telemetry[host_id] = kept
        else:
            repo._telemetry.pop(host_id, None)

    cutoff_ev = now_dt - _dt.timedelta(days=events_ttl_days)
    with repo._event_lock:
        survivors = {}
        for key, stream in list(repo._events.items()):
            kept = []
            for event in stream:
                keep = _parse(event["source_timestamp"]) >= cutoff_ev
                # Match occurrences, not offsets: two distinct durable events
                # may share a sequence and only one may have expired.
                survivors.setdefault((*key, event["sequence"]), deque()).append(keep)
                if keep:
                    kept.append(event)
            removed["events"] += len(stream) - len(kept)
            if kept:
                repo._events[key] = kept
            else:
                repo._events.pop(key, None)
            repo._reindex_sequence(key)
        order = []
        for reference in repo._event_order:
            occurrences = survivors.get(reference)
            if occurrences and occurrences.popleft():
                order.append(reference)
        repo._event_order = order
    # The mission-scoped resource_usage projection (issue #36) is swept by the
    # general event policy above; age its in-memory records at the same cutoff so
    # usage_analytics() never reports resource totals the events already expired.
    _prune_usage_projection(repo, cutoff_ev, "resource_usage")

    cutoff_art = now_dt - _dt.timedelta(days=artifact_ttl_days)
    for aid in list(repo._blobs.keys()):
        a = repo._artifacts.get(aid)
        if a is None or _parse(a["created_at"]) < cutoff_art:
            repo._blobs.pop(aid, None)
            removed["artifacts"] += 1

    return removed


# ------------------------------------------------------------ token usage
# LLM page design (docs/superpowers/specs/2026-10-23-llm-page-design.md): raw usage
# records are kept ``raw_retention_days``; hourly rollups (slice 2) are kept
# ``rollup_retention_days``. Both live in ``control_plane.llm_proxy`` (YAML).

DEFAULT_RAW_RETENTION_DAYS = 14
DEFAULT_ROLLUP_RETENTION_DAYS = 400
USAGE_ENTITY_TYPE = "token_usage"


def usage_retention_config(mapping) -> dict:
    """Validated retention settings from ``control_plane.llm_proxy`` (None = defaults).

    Raises ValueError naming the bad key; days must be whole numbers >= 1.
    """
    if mapping is None:
        mapping = {}
    if not isinstance(mapping, dict):
        raise ValueError("control_plane.llm_proxy must be a mapping")
    out = {}
    for key, default in (("raw_retention_days", DEFAULT_RAW_RETENTION_DAYS),
                         ("rollup_retention_days", DEFAULT_ROLLUP_RETENTION_DAYS)):
        value = mapping.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"control_plane.llm_proxy.{key} must be a whole number of days >= 1")
        out[key] = value
    return out


def _event_time(event):
    """The event's source time as an aware datetime, or None when it is missing or unreadable."""
    try:
        return _when(event["source_timestamp"])
    except KeyError:
        return None


def trim_token_usage(repo, cutoff) -> int:
    """Drop token_usage events and projection records older than ``cutoff`` from memory only.

    The in-memory half of :func:`sweep_token_usage`, also used so a projection capsule never carries events the
    retention window has already expired, whether or not the durable rows have been swept yet. An event whose time
    cannot be read is kept. Returns the events removed."""
    return _trim_usage(repo, cutoff, USAGE_ENTITY_TYPE)


def _trim_usage(repo, cutoff, entity_type):
    removed = 0
    with repo._event_lock:
        survivors = {}
        for key in [k for k in repo._events if k[0] == entity_type]:
            stream = repo._events[key]
            kept = []
            for event in stream:
                stamp = _event_time(event)
                if entity_type == "resource_usage" and isinstance(event.get("payload"), dict):
                    stamp = resource_time(event["payload"].get("occurred_at"), stamp)
                keep = stamp is None or stamp >= cutoff
                survivors.setdefault((*key, event["sequence"]), deque()).append(keep)
                if keep:
                    kept.append(event)
            removed += len(stream) - len(kept)
            if kept:
                repo._events[key] = kept
            else:
                repo._events.pop(key, None)
            repo._reindex_sequence(key)
        if removed:
            order = []
            for reference in repo._event_order:
                if reference[0] != entity_type:
                    order.append(reference)
                    continue
                occurrences = survivors.get(tuple(reference))
                if occurrences and occurrences.popleft():
                    order.append(reference)
            repo._event_order = order
    # The mission-scoped usage projection (issue #36) is keyed by request_id, so
    # its records are not the same rows just swept; prune them by occurred_at so
    # usage_analytics() never reports totals the retention window already dropped.
    with repo._event_lock:
        _prune_usage_projection(repo, cutoff, entity_type)
    return removed


def sweep_history(repo):
    """Run only after the operator has verified backups and reviewed the dry run."""
    now = _dt.datetime.fromtimestamp(repo._now(), _dt.UTC)
    cutoff = now - _dt.timedelta(days=30)
    telemetry = now - _dt.timedelta(hours=24)
    artifacts = now - _dt.timedelta(days=365)
    with repo._event_lock:
        for host, samples in list(repo._telemetry.items()):
            samples[:] = [s for s in samples if (_when(s.get("at")) or telemetry) >= telemetry]
            if not samples:
                repo._telemetry.pop(host, None)
        for aid in list(repo._blobs):
            record = repo._artifacts.get(aid) or {}
            if not record.get("legal_hold") and (_when(record.get("created_at")) or artifacts) < artifacts:
                repo._blobs.pop(aid, None)
        _trim_usage(repo, cutoff, "resource_usage")
    prune = getattr(getattr(repo, "_sink", None), "prune_events_before", None)
    if callable(prune):
        removed = prune("resource_usage", cutoff)
        if removed:
            with repo._event_lock:
                repo._durable_row_count = max(0, repo._durable_row_count - removed)
                repo._durable_public_count = max(0, repo._durable_public_count - removed)


def sweep_token_usage(repo, *, raw_retention_days, now=None, rollup_retention_days=DEFAULT_ROLLUP_RETENTION_DAYS) -> int:
    """Drop token_usage records older than ``raw_retention_days``, in memory and in
    the durable event log; no other entity type is touched. Returns records removed."""
    if isinstance(raw_retention_days, bool) or not isinstance(raw_retention_days, int) \
            or raw_retention_days < 1:
        raise ValueError("raw_retention_days must be a whole number of days >= 1")
    now_dt = _parse(now) if now else _dt.datetime.fromtimestamp(repo._now(), _dt.UTC)
    cutoff = now_dt - _dt.timedelta(days=raw_retention_days)
    history = getattr(getattr(repo, "_sink", None), "hourly_usage", None)
    if history is not None:
        if type(rollup_retention_days) is not int or rollup_retention_days < 1:
            raise ValueError("rollup_retention_days must be a positive integer")
        expires = (now_dt - _dt.timedelta(days=rollup_retention_days)).replace(minute=0, second=0, microsecond=0)
        history.sweep(cutoff, expires)
        return trim_token_usage(repo, cutoff)
    removed = trim_token_usage(repo, cutoff)
    # Durable I/O outside the event lock; without it a restart would re-hydrate them.
    prune = getattr(getattr(repo, "_sink", None), "prune_events_before", None)
    if callable(prune):
        try:
            prune(USAGE_ENTITY_TYPE, cutoff)
        except Exception as exc:  # retried on the next sweep; never breaks serving
            log.warning("durable token_usage prune failed: %s", type(exc).__name__)
    return removed


def sweep_scheduler_observations(repo) -> int:
    """Keep the newest ``SCHEDULER_OBSERVATIONS_PER_HOST`` scheduler observations per host, in memory and in the
    durable log. Readers only need the latest per host; the rest is history nothing reads. Returns events removed."""
    from .repo import SCHEDULER_OBSERVATIONS_PER_HOST
    removed = repo.trim_scheduler_observations()
    prune = getattr(getattr(repo, "_sink", None), "prune_scheduler_observations", None)
    if callable(prune):
        try:
            prune(SCHEDULER_OBSERVATIONS_PER_HOST)
        except Exception as exc:  # retried on the next sweep; never breaks serving
            log.warning("durable scheduler_observation prune failed: %s", type(exc).__name__)
    return removed


def sweep_lifecycle_events(repo, *, raw_retention_days, now=None) -> int:
    """Apply the raw retention window to the high-volume agent lifecycle kinds (context.metric, tool.*), in memory
    only, and only beyond each stream's newest ``_ENVELOPE_TAIL`` events (see ``agent_ops.lifecycle_events_to_drop``). Unlike token_usage there is no durable prune: those events share entity types (session, lifecycle, host, ...)
    with session.started/ended and other kinds that are kept forever, and ``prune_events_before`` deletes a whole
    entity type. A restart re-hydrates them and the next sweep (or capsule capture) trims them again.
    Returns events removed."""
    if isinstance(raw_retention_days, bool) or not isinstance(raw_retention_days, int) or raw_retention_days < 1:
        raise ValueError("raw_retention_days must be a whole number of days >= 1")
    now_dt = _parse(now) if now else _dt.datetime.fromtimestamp(repo._now(), _dt.UTC)
    return repo.trim_lifecycle_events(now_dt - _dt.timedelta(days=raw_retention_days))
