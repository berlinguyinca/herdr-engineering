"""Private PostgreSQL replay handles for an already restored web repository."""

from __future__ import annotations

import hashlib
import json
from collections import Counter


def _fingerprint(events):
    digest = hashlib.sha256()
    for event in events:
        digest.update(json.dumps(event, sort_keys=True, separators=(",", ":")).encode())
        digest.update(b"\n")
    return digest.digest()


class CollabReplay:
    """Re-read the verified prefix only when collaboration consumes it, inside its degradation guard."""

    def __init__(self, history, position: int, rows: list[dict]):
        self.history = history
        self.position = position
        self.count = len(rows)
        self.fingerprint = _fingerprint(rows)

    def __iter__(self):
        from .collab_repair import classify

        rows, _ = classify(self.history._private_events("collab", self.position))
        if len(rows) != self.count or _fingerprint(rows) != self.fingerprint:
            raise ValueError("collaboration replay changed after recovery")
        return iter(rows)


def release_private_history(repo, history, position: int):
    """Use SQL only with a matching durable writer. Standalone imports retain their own backup."""
    from .sink import DurableEventSink

    if (
        not isinstance(repo._sink, DurableEventSink)
        or repo._sink._dsn != history.dsn
        or not history.dsn
    ):
        return
    repo._agent_identity_counts = Counter(row["entity_id"] for row in repo._agent_identity_history)
    repo._identity_prefix = _identity_digest(repo._agent_identity_history)
    repo._agent_identity_history = []
    repo._identity_audit = history
    repo._collab_count = len(repo._collab_replay)
    if repo._collab_count:
        repo._pending_collab_replay = CollabReplay(history, position, repo._collab_replay)
        repo._collab_replay = repo._collab_replay[-1:]


def _identity_digest(rows):
    # The source groups identities by stream. Order within each stream is
    # significant for quarantine, while unrelated streams may interleave.
    chains = {}
    for row in rows:
        key = row["entity_id"]
        chains[key] = next_digest(chains.get(key, b""), row)
    return chains


def next_digest(previous, row):
    return hashlib.sha256(previous + _fingerprint([row])).digest()


def identity_export(repo):
    """Reject incomplete audit backups rather than returning only latest identities."""
    from copy import deepcopy

    if repo._identity_audit is None:
        return deepcopy(repo._agent_identity_history)
    with repo._agent_projection_lock:
        rows = repo._identity_audit._private_events("agent_identity")
        remaining = repo._agent_identity_counts.copy()
        expected = repo._identity_prefix.copy()
    prefix = []
    for row in rows:
        key = row["entity_id"]
        if remaining[key] > 0:
            prefix.append(row)
            remaining[key] -= 1
    if _identity_digest(prefix) != expected:
        raise ValueError("agent identity history changed after recovery")
    return rows
