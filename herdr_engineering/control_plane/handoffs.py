"""Durable handoff projection shared by local outboxes and the control plane."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from datetime import UTC, datetime, timedelta

_HARNESS = {"pi", "claude", "codex", "opencode"}
_TRANSITIONS = {
    "queued": {"claimed", "cancelled", "expired", "failed"},
    "claimed": {"accepted", "rejected", "queued", "cancelled", "expired", "failed"},
    "accepted": {"in_progress", "rejected", "cancelled", "failed"},
    "in_progress": {"completed", "failed", "cancelled"},
    "failed": {"queued", "cancelled"},
}
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,160}$")
# A handoff needs a human when it ended badly, or when nobody has picked it up for this long.
ATTENTION_STATES = {"failed", "expired", "rejected"}
_PENDING = {"queued", "claimed"}
STALL_AFTER = timedelta(minutes=15)
PAGE_MAX = 200
OVERVIEW_WORKSPACES = 100
OVERVIEW_ATTENTION = 20
CHAIN_MAX = 10
UNASSIGNED = "Unassigned"


_MEM_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$")
_DIGEST = re.compile(r"^sha256:[a-f0-9]{64}$")
MEMORY_REFS_MAX = 100


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def validate_memory_context(block):
    """Strictly validate the optional additive ``memory_context`` block; ids and counts only, never memory text.

    Returns a normalized copy or raises ValueError. Callers skip this entirely when the block is absent.
    """
    if not isinstance(block, dict) or set(block) - {"version", "refs", "snapshot_digest", "checkpoint"}:
        raise ValueError("memory_context must be an object with only version, refs, snapshot_digest, checkpoint")
    if not _is_int(block.get("version")) or block["version"] != 1:
        raise ValueError("memory_context.version must be 1")
    refs = block.get("refs")
    if not isinstance(refs, list) or len(refs) > MEMORY_REFS_MAX:
        raise ValueError("memory_context.refs must be a bounded list")
    clean = []
    for ref in refs:
        if not isinstance(ref, dict) or set(ref) != {"memory_id", "bank_id", "revision"}:
            raise ValueError("memory_context ref must have exactly memory_id, bank_id, revision")
        if not all(isinstance(ref[k], str) and _MEM_ID.fullmatch(ref[k]) for k in ("memory_id", "bank_id")):
            raise ValueError("memory_context ref ids must be safe identifier strings")
        # herdr-memory CLI emits revision as an integer; producers may also send a safe string.
        rev = ref["revision"]
        if not ((isinstance(rev, str) and _MEM_ID.fullmatch(rev)) or (_is_int(rev) and rev >= 0)):
            raise ValueError("memory_context ref revision must be a safe string or non-negative integer")
        clean.append({k: ref[k] for k in ("memory_id", "bank_id", "revision")})
    digest = block.get("snapshot_digest")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise ValueError("memory_context.snapshot_digest must be sha256:<64 hex>")
    cp = block.get("checkpoint")
    if not isinstance(cp, dict) or set(cp) != {"state", "outbox_pending", "at"}:
        raise ValueError("memory_context.checkpoint must have exactly state, outbox_pending, at")
    if cp["state"] not in {"synced", "pending"}:
        raise ValueError("memory_context.checkpoint.state must be synced or pending")
    if not _is_int(cp["outbox_pending"]) or cp["outbox_pending"] < 0:
        raise ValueError("memory_context.checkpoint.outbox_pending must be a non-negative integer")
    if _when(cp["at"]) is None if isinstance(cp["at"], str) else True:
        raise ValueError("memory_context.checkpoint.at must be an ISO timestamp")
    return {"version": 1, "refs": clean, "snapshot_digest": digest,
            "checkpoint": {"state": cp["state"], "outbox_pending": cp["outbox_pending"], "at": cp["at"]}}


def _when(text):
    try:
        value = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _is_vision(row):
    """A Pi vision-delegation row (out or back): it carries the vision summary."""
    return isinstance(row.get("vision"), dict)


_QUEUED_FIELDS = frozenset(
    "handoff_id schema_version state created_at updated_at created_by source target goal completed "
    "remaining decisions risks validation provenance artifact_refs room_id idempotency_key fingerprint "
    "history memory_context".split()
)


def handoff_fingerprint(body):
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class HandoffRegistry:
    def __init__(self, repo, *, now=None):
        self.repo = repo
        self.now = now or repo._stamp
        self._rows = {}
        self._restore()

    def _restore(self):
        """Replay complete handoff streams without copying global event history."""
        rows = {}
        with self.repo._event_lock:
            for (entity_type, hid), stream in self.repo._events.items():
                if entity_type != "handoff":
                    continue
                for event in sorted(stream, key=lambda item: item.get("sequence", 0)):
                    payload = event.get("payload") or {}
                    if event.get("event_type") == "HandoffQueued":
                        row = copy.deepcopy({k: v for k, v in payload.items() if k in _QUEUED_FIELDS})
                        # Older queued payloads could alias the mutable live row.
                        # Seed only creation; persisted transitions rebuild history.
                        row["state"] = "queued"
                        row["updated_at"] = row.get("created_at") or event.get("source_timestamp")
                        row["history"] = [{"state": "queued", "actor": row.get("created_by"),
                                           "at": row["updated_at"]}]
                        rows[hid] = row
                    elif event.get("event_type") == "HandoffStateChanged" and hid in rows:
                        row = rows[hid]
                        row["state"] = payload.get("to", row["state"])
                        row["updated_at"] = event.get("source_timestamp", row.get("updated_at"))
                        row["history"].append({"state": row["state"],
                                               "actor": copy.deepcopy(payload.get("actor")),
                                               "at": row["updated_at"]})
            self._rows = rows

    def create(self, body, actor):
        with self.repo._event_lock:
            if not isinstance(body, dict):
                raise ValueError("handoff body must be an object")
            hid = str(body.get("handoff_id") or "")
            if not _ID.fullmatch(hid):
                raise ValueError("handoff_id is required and must be safe")
            fingerprint = handoff_fingerprint(body)
            if hid in self._rows:
                if self._rows[hid].get("fingerprint") == fingerprint:
                    return copy.deepcopy(self._rows[hid]), True
                raise ValueError("handoff_id already exists with different content")
            source = str(body.get("source_harness") or "")
            target = str(body.get("target_harness") or "")
            if source not in _HARNESS or target not in _HARNESS:
                raise ValueError("source_harness and target_harness must be supported harnesses")
            goal = body.get("goal")
            if not isinstance(goal, str) or not goal.strip() or len(goal) > 12000:
                raise ValueError("goal must be a non-empty bounded string")
            memory_context = None
            if body.get("memory_context") is not None:
                memory_context = validate_memory_context(body["memory_context"])
            now = self.now()
            row = {
                "handoff_id": hid, "schema_version": 1, "state": "queued",
                "created_at": now, "updated_at": now, "created_by": actor,
                "source": {"harness": source, "agent_id": body.get("source_agent_id"),
                           "session_id": body.get("source_session_id")},
                "target": {"harness": target, "agent_id": body.get("target_agent_id"),
                           "session_id": body.get("target_session_id"),
                           "model_hint": body.get("model_hint")},
                "goal": goal, "completed": list(body.get("completed") or [])[:200],
                "remaining": list(body.get("remaining") or [])[:200],
                "decisions": list(body.get("decisions") or [])[:200],
                "risks": list(body.get("risks") or [])[:200],
                "validation": list(body.get("validation") or [])[:200],
                "provenance": dict(body.get("provenance") or {}),
                "artifact_refs": list(body.get("artifact_refs") or [])[:100],
                "room_id": body.get("room_id"),
                "idempotency_key": body.get("idempotency_key"),
                "fingerprint": fingerprint,
                "history": [{"state": "queued", "actor": actor, "at": now}],
            }
            if memory_context is not None:
                row["memory_context"] = memory_context
            row = copy.deepcopy(row)
            self.repo.record_event("handoff", hid, "HandoffQueued", copy.deepcopy(row),
                                   session_id=row["source"].get("session_id"),
                                   require_durable=self.repo._sink is not None)
            self._rows[hid] = row
            return copy.deepcopy(row), False

    def get(self, handoff_id):
        with self.repo._event_lock:
            return copy.deepcopy(self._rows.get(handoff_id))

    def list(self, *, state=None, limit=200):
        with self.repo._event_lock:
            rows = [row for row in self._rows.values() if state is None or row["state"] == state]
            return copy.deepcopy(sorted(rows, key=lambda row: row["updated_at"], reverse=True)[:limit])

    def transition(self, handoff_id, state, actor):
        with self.repo._event_lock:
            row = copy.deepcopy(self._rows.get(handoff_id))
            if row is None:
                raise KeyError(handoff_id)
            old = row["state"]
            if state not in _TRANSITIONS.get(old, set()):
                raise ValueError(f"invalid transition: {old} -> {state}")
            now = self.now()
            row["state"] = state
            row["updated_at"] = now
            row["history"].append({"state": state, "actor": copy.deepcopy(actor), "at": now})
            self.repo.record_event("handoff", handoff_id, "HandoffStateChanged", {
                "from": old, "to": state, "actor": copy.deepcopy(actor),
            }, session_id=row["source"].get("session_id"),
                require_durable=self.repo._sink is not None)
            self._rows[handoff_id] = row
            return copy.deepcopy(row)

    def tree(self, session_id=None):
        """Every handoff as nodes and edges; with ``session_id`` only those touching that session, newest ``PAGE_MAX``."""
        with self.repo._event_lock:
            nodes = {}
            edges = []
            rows = self._rows.values()
            if session_id:
                rows = sorted((r for r in rows if session_id in ((r.get("source") or {}).get("session_id"), (r.get("target") or {}).get("session_id"))),
                              key=lambda r: (r.get("updated_at") or "", r["handoff_id"]), reverse=True)[:PAGE_MAX]
            for row in rows:
                source = self._node(nodes, row["source"], "source")
                target = self._node(nodes, row["target"], "target")
                edges.append({"handoff_id": row["handoff_id"], "from": source["id"],
                              "to": target["id"], "state": row["state"],
                              "goal": row["goal"][:240], "updated_at": row["updated_at"]})
            return {"nodes": list(nodes.values()), "edges": edges, "untrusted_text": True}

    @staticmethod
    def _node(nodes, descriptor, role):
        # A harness can reuse one agent identity across several sessions.
        # Missing and whitespace-bearing IDs are distinct, including on replay.
        key = json.dumps([descriptor.get(name) for name in ("harness","agent_id","session_id","model_hint")],
                         separators=(",",":"), sort_keys=True).encode()
        node_id = f"handoff:{role}:{hashlib.sha256(key).hexdigest()}"
        nodes.setdefault(node_id, {"id": node_id, "role": role,
                                   "agent_id": descriptor.get("agent_id"),
                                   "session_id": descriptor.get("session_id"),
                                   "harness": descriptor.get("harness"),
                                   "model_hint": descriptor.get("model_hint")})
        return nodes[node_id]

    # ---- read side for dashboards: bounded by construction, so hundreds of agents stay one screen -------------------

    def _with(self, extra):
        """Registry rows plus the lineage rows the caller may read; a registry row wins on an id clash."""
        if not extra:
            return self._rows
        merged = {r["handoff_id"]: r for r in extra if r.get("handoff_id")}
        merged.update(self._rows)
        return merged

    def _workspace(self, row):
        """The group a handoff belongs to: its source session's repository, else workspace or working directory.
        A vision BACK row runs from the new vision session to the text session, so it groups by its target (the text session)
        to share a workspace with its out row; with no target (the pane never started) its source is the text session (H10)."""
        sid = (row.get("source") or {}).get("session_id")
        vision = row.get("vision")
        if isinstance(vision, dict) and vision.get("phase") == "back":
            sid = (row.get("target") or {}).get("session_id") or sid
        session = self.repo.get_session(sid) if sid else None
        if session:
            if session.get("repository_id"):
                return str(session["repository_id"])
            if session.get("workspace_name") or session.get("workspace_id"):
                return str(session.get("workspace_name") or session["workspace_id"])
            if session.get("cwd"):
                return os.path.basename(str(session["cwd"]).rstrip("/")) or UNASSIGNED
        return UNASSIGNED

    def _stalled(self, row, now):
        updated = _when(row.get("updated_at"))
        return row["state"] in _PENDING and updated is not None and now - updated > STALL_AFTER

    def _attention_reason(self, row, now):
        if row["state"] in ATTENTION_STATES:
            return row["state"]
        if self._stalled(row, now):
            return "stalled"
        vision = row.get("vision")
        if vision:      # a vision delegation switches models on purpose: only a result that is not whole is worth a look
            return {"partial": "vision result partial", "failed": "vision delegation failed",
                    "timeout": "vision delegation timed out", "unknown": "vision result unknown"}.get(vision.get("outcome"))
        if row.get("origin") == "lineage" and row.get("cause") == "context_pressure" and row.get("model_change") == "not_pinned":
            return "successor not pinned to the same model"
        if row.get("origin") == "lineage" and row.get("model_change") == "switched":
            return "model changed"
        return None

    def _needs_attention(self, row, now):
        return self._attention_reason(row, now) is not None

    def _summary(self, row, workspace, now):
        source, target = row.get("source") or {}, row.get("target") or {}
        return {"handoff_id": row["handoff_id"], "state": row["state"], "workspace": workspace,
                "source": {k: source.get(k) for k in ("harness", "agent_id", "session_id")},
                "target": {k: target.get(k) for k in ("harness", "agent_id", "session_id", "model_hint")},
                "goal": str(row.get("goal") or "")[:240],
                "updated_at": row.get("updated_at"), "created_at": row.get("created_at"),
                "completed": len(row.get("completed") or []), "remaining": len(row.get("remaining") or []),
                "attention": self._needs_attention(row, now), "stalled": self._stalled(row, now),
                "attention_reason": self._attention_reason(row, now),
                **({"memory_context": row["memory_context"]} if row.get("memory_context") else {}),
                **({k: row.get(k) for k in ("origin", "cause", "from_model", "to_model", "model_change", "checkpoint")} if row.get("origin") == "lineage" else {"origin": "registry"}),
                # the page pairs vision round trips from these rows, so the summary carries the vision summary too (vision rows only)
                **({"vision": row["vision"]} if row.get("origin") == "lineage" and isinstance(row.get("vision"), dict) else {})}

    def overview(self, extra=None):
        """Counts by workspace and the few handoffs that need a human; no rows beyond OVERVIEW_ATTENTION."""
        with self.repo._event_lock:
            rows = self._with(extra)
            now = _when(self.now()) or datetime.now(UTC)
            groups, attention, states = {}, [], {}
            for row in rows.values():
                ws = self._workspace(row)
                g = groups.setdefault(ws, {"workspace": ws, "total": 0, "states": {}, "attention": 0, "stalled": 0, "latest_at": ""})
                g["total"] += 1
                g["states"][row["state"]] = g["states"].get(row["state"], 0) + 1
                states[row["state"]] = states.get(row["state"], 0) + 1
                g["latest_at"] = max(g["latest_at"], row.get("updated_at") or "")
                if self._stalled(row, now):
                    g["stalled"] += 1
                if self._needs_attention(row, now):
                    g["attention"] += 1
                    attention.append((row.get("updated_at") or "", row["handoff_id"], ws, row))
            ordered = sorted(groups.values(), key=lambda g: (g["attention"], g["latest_at"]), reverse=True)
            attention.sort(key=lambda t: (t[0], t[1]), reverse=True)
            return {"total": len(rows), "states": states,
                    "attention_total": sum(g["attention"] for g in groups.values()),
                    "workspaces": ordered[:OVERVIEW_WORKSPACES],
                    "workspaces_omitted": max(0, len(ordered) - OVERVIEW_WORKSPACES),
                    "attention": [self._summary(r, ws, now) for _, _, ws, r in attention[:OVERVIEW_ATTENTION]],
                    "untrusted_text": True}

    def page(self, *, state=None, workspace=None, attention=False, cursor=None, limit=50, extra=None):
        """Newest first, keyed on (updated_at, handoff_id) so equal timestamps never skip or repeat a row."""
        limit = max(1, min(int(limit), PAGE_MAX))
        with self.repo._event_lock:
            rows = self._with(extra)
            now = _when(self.now()) or datetime.now(UTC)
            after = None
            if cursor:
                stamp, _, hid = str(cursor).partition("|")
                after = (stamp, hid)
            keyed = []
            for row in rows.values():
                if state and row["state"] != state:
                    continue
                if attention and not self._needs_attention(row, now):
                    continue
                key = (row.get("updated_at") or "", row["handoff_id"])
                if after is not None and key >= after:
                    continue
                keyed.append((key, row))
            keyed.sort(key=lambda t: t[0], reverse=True)
            out, more = [], False
            for key, row in keyed:
                ws = self._workspace(row)
                if workspace and ws != workspace:
                    continue
                if len(out) == limit:
                    more = True
                    break
                out.append((key, self._summary(row, ws, now)))
            return {"handoffs": [r for _, r in out],
                    "next_cursor": f"{out[-1][0][0]}|{out[-1][0][1]}" if more and out else None,
                    "untrusted_text": True}

    def chain(self, handoff_id, extra=None):
        """The single path of handoffs through this one: backwards to the handoff that delivered the work to its source session,
        forwards to the one that took it on from its target session (the same session ids the Usage tab joins on). A session that
        received or gave many handoffs contributes only the nearest one in time, so the chain stays a path, not a blob.
        Vision delegations are side trips, not hops of the work: a walk from a real handoff skips them, and the chain of a vision
        row is just its out and back pair (the rows sharing its request id, out first) (H8)."""
        with self.repo._event_lock:
            rows = self._with(extra)
            row = rows.get(handoff_id)
            if row is None:
                raise KeyError(handoff_id)
            now = _when(self.now()) or datetime.now(UTC)
            def key(r):
                return r.get("created_at") or "", r["handoff_id"]
            if _is_vision(row):
                rid = row["vision"].get("request_id")
                pair = [row]
                if isinstance(rid, str) and rid:          # an unparseable id (request_id "") pairs with nothing (H3)
                    pair = sorted((r for r in rows.values() if _is_vision(r) and r["vision"].get("request_id") == rid
                                   and r.get("room_id") == row.get("room_id")),
                                  key=lambda r: (r["vision"].get("phase") != "out", key(r)))
                return {"handoff_id": handoff_id, "position": [r["handoff_id"] for r in pair].index(handoff_id),
                        "more_before": False, "more_after": False,
                        "chain": [self._summary(r, self._workspace(r), now) for r in pair], "untrusted_text": True}
            by_target, by_source = {}, {}
            for r in rows.values():
                if _is_vision(r):
                    continue
                t, sr = (r.get("target") or {}).get("session_id"), (r.get("source") or {}).get("session_id")
                if t:
                    by_target.setdefault(t, []).append(r)
                if sr:
                    by_source.setdefault(sr, []).append(r)

            def timed(r, current):
                return bool(r.get("created_at")) and bool(current.get("created_at"))

            def step(current, index, side, later):
                # Time picks the nearest hop when both have a time; a lineage handoff carries none, so the session join stands alone.
                sid = (current.get(side) or {}).get("session_id")
                pool = [r for r in index.get(sid, []) if r["handoff_id"] != current["handoff_id"]
                        and (not timed(r, current) or (key(r) > key(current)) == later)
                        and r.get("room_id") == current.get("room_id")] if sid else []
                return (min if later else max)(pool, key=key) if pool else None

            def walk(index, side, later, taken):
                found, current, more = [], row, False
                while True:
                    nxt = step(current, index, side, later)
                    if nxt is None or nxt["handoff_id"] in taken:
                        break
                    if len(found) == CHAIN_MAX:
                        more = True
                        break
                    taken.add(nxt["handoff_id"])
                    found.append(nxt)
                    current = nxt
                return found, more

            taken = {handoff_id}
            before, before_more = walk(by_target, "source", False, taken)
            after, after_more = walk(by_source, "target", True, taken)
            ordered = list(reversed(before)) + [row] + after
            return {"handoff_id": handoff_id, "position": len(before), "more_before": before_more, "more_after": after_more,
                    "chain": [self._summary(r, self._workspace(r), now) for r in ordered], "untrusted_text": True}
