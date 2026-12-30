"""Agent inspector store (spec 0200): bounded, redacted, access-controlled.

A *projection* of observable per-agent activity (conversation, tools, files,
tests, usage, associations) layered on the existing ingest transport and roles.
It is not a second event bus:

* transport  = ``POST /api/v1/ingest`` with ``entity_type="inspector"``;
* redaction  = :mod:`.redact` at the ingest boundary;
* durability = the existing sink for bounded, redacted conversation, tool
  activity, file diffs, usage and summaries; reasoning remains memory-only;
* roles      = the server's viewer / operator / ingest roles.

Reasoning is capability-dependent: it is accepted only when the emitter declared
a reasoning capability, and it is never synthesised.
"""
from __future__ import annotations

import json
import math
import re
import secrets
import threading
import time
from collections import OrderedDict, deque
from datetime import UTC, datetime
from typing import Any

from .admission import AdmissionContext
from .envelope import (
    _checkpoint_header,
    _checkpoint_int,
    _checkpoint_json,
    _checkpoint_object,
    _checkpoint_require,
    _checkpoint_stamp,
    _checkpoint_time,
)
from .redact import redact_payload, redact_text, rules_fingerprint

#: Bump when the replayed projection changes shape or meaning, so older snapshots are replayed from events instead.
SNAPSHOT_VERSION = 2


def _replayed_admission(payload, session_id):
    private = payload.get("_inspector_context")
    if (type(private) is not dict or set(private) != {"version", "admission"}
            or type(private["version"]) is not int or private["version"] != 2):
        return None
    context = AdmissionContext.from_private(private["admission"])
    return context if context is not None and context.entity_id == session_id else None


class SnapshotStale(Exception):
    """A stored snapshot cannot be used; the caller must replay the full event log instead."""

KINDS = frozenset({
    "capabilities", "message", "reasoning", "tool", "file", "test", "usage",
    "association", "model", "lifecycle",
})
#: Capture must be committed before acknowledging emitter checkpoints.
REQUIRED_DURABLE_KINDS = frozenset({"message", "tool", "file", "usage"})
_TOOL_ENDING_PHASES = ("restarted", "interrupted", "ended")   # lifecycle phases that close every running tool call
DURABLE_KINDS = REQUIRED_DURABLE_KINDS | frozenset({"capabilities", "association", "model", "lifecycle", "test"})
VIEWS = ("all", "conversation", "reasoning", "tools", "files", "tests", "usage")
_VIEW_KINDS = {
    "conversation": {"message"},
    "reasoning": {"reasoning"},
    "tools": {"tool"},
    "files": {"file"},
    "tests": {"test"},
    "usage": {"usage", "model"},
}
REASONING_LEVELS = ("none", "summary", "full")
ROLE_RANK = {"viewer": 0, "ingest": 0, "operator": 1}

# The total-bytes ceiling is owned by inspector_ceiling (issue #1061, control-plane memory design W2: 256 MB ->
# 128 MiB). Imported here so DEFAULT_LIMITS is the single place a store reads, and the number is defined once.
from .inspector_ceiling import INSPECTOR_STORE_DEFAULT_CEILING as _DEFAULT_TOTAL_BYTES  # noqa: E402

DEFAULT_LIMITS = {
    "max_events_per_session": 2000,
    "max_bytes_per_session": 4_000_000,
    "max_body_bytes": 65_536,
    "max_diff_bytes": 262_144,
    "max_sessions": 256,
    "max_total_bytes": _DEFAULT_TOTAL_BYTES,
    "retention_hours": 24,
}
#: Hard ceilings: preferences can tighten or loosen limits, never past these.
HARD_CEILINGS = {
    "max_events_per_session": 50_000,
    "max_bytes_per_session": 64_000_000,
    "max_body_bytes": 1_000_000,
    "max_diff_bytes": 4_000_000,
    "max_sessions": 1024,
    "max_total_bytes": 1_000_000_000,
    "retention_hours": 720,
}
PREF_LIMIT_KEYS = ("max_events_per_session", "max_bytes_per_session", "retention_hours")

DEFAULT_PREFS = {
    "layout": "auto",             # auto | split | stacked
    "default_view": "conversation",
    "show_reasoning": False,      # hidden until the viewer opts in
    "show_tool_output": True,
    "tool_output_lines": 20,
    "follow_tail": True,
    "density": "comfortable",     # comfortable | compact
    "max_events_per_session": DEFAULT_LIMITS["max_events_per_session"],
    "max_bytes_per_session": DEFAULT_LIMITS["max_bytes_per_session"],
    "retention_hours": DEFAULT_LIMITS["retention_hours"],
}
_PREF_ENUMS = {
    "layout": ("auto", "split", "stacked"),
    "default_view": tuple(v for v in VIEWS if v != "all") + ("all",),
    "density": ("comfortable", "compact"),
}
_PREF_BOOLS = ("show_reasoning", "show_tool_output", "follow_tail")
_PREF_INTS = {
    "tool_output_lines": (1, 500),
    "max_events_per_session": (50, HARD_CEILINGS["max_events_per_session"]),
    "max_bytes_per_session": (50_000, HARD_CEILINGS["max_bytes_per_session"]),
    "retention_hours": (1, HARD_CEILINGS["retention_hours"]),
}

_SENSITIVE_PATH = re.compile(
    r"(^|/)(\.env(\..*)?|\.netrc|\.npmrc|\.pypirc|id_(rsa|dsa|ecdsa|ed25519)|"
    r"credentials?(\.\w+)?|secrets?(\.\w+)?|\.aws/.*|\.ssh/.*|.*\.(pem|key|p12|pfx|kdbx))$",
    re.IGNORECASE)
_SENSITIVE_CMD = re.compile(
    r"(\bprintenv\b|\benv\b\s*($|\||;)|\bcat\s+\S*(\.env|id_rsa|\.pem|credentials)|"
    r"\.ssh/|\.aws/|\bsecrets?\b|\bpasswd\b|\bkeychain\b)", re.IGNORECASE)

_SESSION_ID = re.compile(r"[A-Za-z0-9_.:@\-]{1,128}")
# Native pane separators are escaped inside the canonical herdr identity.
_CANONICAL_SESSION_ID = re.compile(r"herdr:[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+:(?:[A-Za-z0-9_.-]|%3A)+")
_MAX_NUM = 2 ** 53
MAX_SUBS_PER_SESSION = 16
MAX_SUBS_TOTAL = 512
_MAX_SEEN_IDS = 1024
_MAX_BATCH = 100
_MARKER = "\n… [{n} bytes truncated] …\n"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _s(value: Any, limit: int = 512) -> str | None:
    """Bounded identifier-ish string: control characters stripped, secrets redacted."""
    if value is None:
        return None
    text = "".join(ch for ch in str(value)[:limit] if ch >= " " and ch != "\x7f")
    return redact_text(text)


def _ts(value: Any, now: float | None = None) -> str:
    """Strict timestamp: parseable ISO-8601 (UTC-normalised, clamped to a sane window) or 'now'.

    Display only: retention runs on the server's own receive clock, so a bogus
    client timestamp can neither pin nor shorten retention.
    """
    now = time.time() if now is None else now
    if isinstance(value, str) and len(value) <= 64:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            epoch = dt.timestamp()
            epoch = max(now - HARD_CEILINGS["retention_hours"] * 3600, min(now + 300, epoch))
            return datetime.fromtimestamp(epoch, UTC).isoformat()
        except (ValueError, OverflowError, OSError):
            pass
    return datetime.fromtimestamp(now, UTC).isoformat()


def _finite(v: Any) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v) and abs(v) <= _MAX_NUM)


def truncate_text(text: str, max_bytes: int) -> tuple[str, bool]:
    """Head+tail truncation on a UTF-8 byte budget; never splits a character."""
    raw = text.encode("utf-8", "replace")
    if len(raw) <= max_bytes:
        return text, False
    keep = max(max_bytes - 40, 16)
    head_n, tail_n = keep * 2 // 3, keep - keep * 2 // 3
    head = raw[:head_n].decode("utf-8", "ignore")
    tail = raw[len(raw) - tail_n:].decode("utf-8", "ignore")
    return head + _MARKER.format(n=len(raw) - head_n - tail_n) + tail, True


def _clamp_int(value: Any, lo: int, hi: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return max(lo, min(hi, int(value)))


def validate_prefs(raw: Any) -> dict:
    """Return only valid, clamped preference keys; raise ValueError on non-dicts."""
    if not isinstance(raw, dict):
        raise ValueError("preferences must be a JSON object")
    out: dict = {}
    for key, allowed in _PREF_ENUMS.items():
        if key in raw:
            if raw[key] not in allowed:
                raise ValueError(f"{key} must be one of {list(allowed)}")
            out[key] = raw[key]
    for key in _PREF_BOOLS:
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ValueError(f"{key} must be a boolean")
            out[key] = raw[key]
    for key, (lo, hi) in _PREF_INTS.items():
        if key in raw:
            v = _clamp_int(raw[key], lo, hi)
            if v is None:
                raise ValueError(f"{key} must be a number")
            out[key] = v
    return out


class _Session:
    __slots__ = ("session_id", "events", "by_seq", "bytes", "next_seq", "rev",
                 "dropped_ring", "client_dropped", "seen", "capabilities",
                 "assoc", "models", "usage_totals", "usage_latest", "last_event",
                 "last_ingest", "ended", "prefs", "tools", "tests", "subs",
                 "evicted_to", "tool_pending", "tool_carry", "last_durable")

    def __init__(self, session_id: str):
        self.session_id = session_id
        self.events: deque = deque()
        self.by_seq: dict[int, dict] = {}
        self.bytes = 0
        self.next_seq = 0
        self.rev = 0
        self.dropped_ring = 0
        self.client_dropped = 0
        self.seen: OrderedDict = OrderedDict()
        self.capabilities: dict | None = None
        self.assoc: dict = {}
        self.models: deque = deque(maxlen=20)
        self.usage_totals = {"input_tokens": 0, "output_tokens": 0,
                             "reasoning_tokens": 0, "cache_read_tokens": 0}
        self.usage_latest: dict | None = None
        self.last_event: float = 0.0
        self.last_ingest: str | None = None
        self.ended = False
        self.prefs: dict = {}
        self.tools: dict[str, dict] = {}   # call_id -> live ring entry
        self.tests: dict[str, dict] = {}   # run_id  -> live ring entry
        self.subs: set = set()
        self.evicted_to = -1
        # Journal suppression (journal_suppression.py): per live call_id, the latest tool update not yet journaled, and what
        # the journaled rows of the call already established. Process-local; never part of a snapshot.
        self.tool_pending: dict[str, dict] = {}
        self.last_durable: tuple[float, int, int] | None = None   # (_received_at, _sequence, ingest number) last journaled
        self.tool_carry: dict[str, dict] = {}


class Subscriber:
    """Bounded per-session stream queue. A slow client loses frames, not the server."""

    def __init__(self, maxsize: int = 256):
        self._items: deque = deque()
        self._max = maxsize
        self._cv = threading.Condition()
        self.dropped = 0
        self.closed = False

    def push(self, item: dict) -> None:
        with self._cv:
            if len(self._items) >= self._max:
                # Drop the whole backlog: the client resyncs via since_rev.
                self.dropped += len(self._items) + 1
                self._items.clear()
            else:
                self._items.append(item)
            self._cv.notify()

    def get(self, timeout: float) -> dict | None:
        with self._cv:
            if not self._items and not self.dropped and not self.closed:
                self._cv.wait(timeout)
            if self.dropped:
                n, self.dropped = self.dropped, 0
                return {"type": "gap", "dropped": n}
            if self._items:
                return self._items.popleft()
            return None

    def close(self) -> None:
        with self._cv:
            self.closed = True
            self._cv.notify_all()


# Bump when a change alters what hydrating stored rows produces (the ingest/hydrate/eviction/redaction code, the row-to-event
# step in bridge.py, V2_COLUMNS). A stored snapshot is the fold of the code that wrote it, so a snapshot from another fold version
# is refused and every row is hydrated. ``tests/control_plane/test_inspector_fold_version.py`` pins a digest of that code and
# fails, naming this constant, when the digest moves.
FOLD_VERSION = 2

_ASSOCIATION_TEXT = ("handoff_id", "handoff_from", "parent_session_id", "worktree", "branch")
_ASSOCIATION_KEYS = frozenset((*_ASSOCIATION_TEXT, "pr", "issue", "_flags"))


def association_fields(ev: dict) -> dict:
    """Use the same bounded scalar projection for live and historic associations."""
    data = {}
    for key in _ASSOCIATION_TEXT:
        if isinstance(ev.get(key), str):
            value = _s(ev[key], 512)
            if value is not None:
                data[key] = redact_text(value)
    for key in ("pr","issue"):
        ref = ev.get(key)
        if isinstance(ref,dict):
            data[key] = {
                "number": ref["number"] if type(ref.get("number")) is int and _finite(ref["number"]) else None,
                "url": redact_text(_s(ref["url"],1024) or "") if isinstance(ref.get("url"),str) else "",
                "repo": _s(ref["repo"],256) if isinstance(ref.get("repo"),str) else None,
            }
    return data


def _check_association(row):
    _checkpoint_require(type(row) is dict and row.keys() <= _ASSOCIATION_KEYS)
    if "_flags" in row:
        _checkpoint_require(type(row["_flags"]) is dict and row["_flags"].keys() <= {"redacted","truncated"}
                            and all(type(v) is bool for v in row["_flags"].values()))
    for ref in ("pr", "issue"):
        if ref in row:
            item = row[ref]
            _checkpoint_require(type(item) is dict and item.keys() == {"number", "url", "repo"}
                                and (item["number"] is None or type(item["number"]) is int)
                                and type(item["url"]) is str
                                and (item["repo"] is None or type(item["repo"]) is str))
    for key in _ASSOCIATION_TEXT:
        if key in row:
            _checkpoint_require(type(row[key]) is str)



class InspectorStore:
    def __init__(self, *, limits: dict | None = None, persist=None,
                 reasoning_roles: str = "operator",
                 sensitive_roles: str = "operator", store_reasoning: bool = True,
                 clock=time.time, journal_suppression=None):
        from .journal_suppression import JournalSuppression
        self._journal = journal_suppression if journal_suppression is not None else JournalSuppression()
        self.limits = dict(DEFAULT_LIMITS)
        for k, v in (limits or {}).items():
            if k in DEFAULT_LIMITS and isinstance(v, (int, float)) and v > 0:
                self.limits[k] = min(int(v), HARD_CEILINGS[k])
        self._persist = persist
        # Unknown role names fail closed (operator).
        self._min_reasoning = ROLE_RANK.get(reasoning_roles, 1)
        self._min_sensitive = ROLE_RANK.get(sensitive_roles, 1)
        self.store_reasoning = store_reasoning
        self._clock = clock
        # Whole-session evictions (session cap or total bytes) and the oldest receive time ever folded. What those pick depends
        # on what retention had already dropped, i.e. on the clock, so a snapshot with any of either that retention could now
        # act on cannot be proven equal to a replay run later; see clock_sensitive().
        self.global_evictions = 0
        self._oldest_recv: float | None = None
        self._sessions: OrderedDict[str, _Session] = OrderedDict()
        # Sum of ``sess.bytes`` over ``_sessions``, kept as events come and go so the global limit is a comparison, not a
        # scan of every session per event. ``None`` = not known (a swap of ``_sessions``): ``_enforce_global`` sums once.
        self._total_bytes: int | None = None
        self._global_prefs: dict = {}
        #: Changes on every process start; clients resync when it differs (seq/rev restart).
        self.epoch = secrets.token_hex(6)
        self._lock = threading.RLock()
        # Serialises ingest writers. ``_lock`` is released while a durable write waits on the database, so this keeps
        # two ingests from interleaving in that window; readers only ever need ``_lock``.
        self._ingest_lock = threading.RLock()
        self.stats = {"accepted": 0, "duplicates": 0, "rejected": 0,
                      "evicted_events": 0, "evicted_sessions": 0}
        # Replay cursor: the largest replay order key, fabric sequence and event count that hydrate() has consumed.
        self._replay_key: tuple | None = None
        self._replay_watermark = -1
        self._replay_count = 0
        self._ingest_n = 0      # counts ingest() calls, so a flush can tell whether the row that caused it was just journaled

    def export_checkpoint(self) -> dict:
        """Explicit JSON state; indexes encode references, never duplicate entries.

        This is a private projection capsule, not a public inspector response.
        Runtime authorization, subscribers and the process epoch are excluded.
        """
        with self._lock:
            sessions = []
            for sess in self._sessions.values():
                sessions.append({
                    "session_id": sess.session_id, "events": list(sess.events),
                    "next_seq": sess.next_seq, "rev": sess.rev,
                    "dropped_ring": sess.dropped_ring, "client_dropped": sess.client_dropped,
                    "seen": list(sess.seen), "capabilities": sess.capabilities,
                    "assoc": sess.assoc, "models": list(sess.models),
                    "usage_totals": sess.usage_totals, "usage_latest": sess.usage_latest,
                    "last_event": sess.last_event, "last_ingest": sess.last_ingest,
                    "ended": sess.ended, "prefs": sess.prefs, "evicted_to": sess.evicted_to,
                    "tools": {key: entry["seq"] for key, entry in sess.tools.items()},
                    "tests": {key: entry["seq"] for key, entry in sess.tests.items()},
                })
            return _checkpoint_json({"version": 1, "domain": "inspector", "inspector_private_schema": 2, "sessions": sessions,
                                     "global_prefs": self._global_prefs, "stats": self.stats,
                                     "replay": {"key": list(self._replay_key) if self._replay_key is not None else None,
                                                "watermark": self._replay_watermark,
                                                "count": self._replay_count}})

    def restore_checkpoint(self, state) -> None:
        state = _checkpoint_json(state)
        _checkpoint_require(type(state) is dict)
        private_schema = state.pop("inspector_private_schema", 1)
        _checkpoint_require(type(private_schema) is int and private_schema in (1, 2))
        state = _checkpoint_header(state, "inspector", ("sessions", "global_prefs", "stats", "replay"))
        replay = state['replay']
        _checkpoint_object(replay, ('key', 'watermark', 'count'))
        _checkpoint_require(type(replay['watermark']) is int and replay['watermark'] >= -1)
        _checkpoint_int(replay['count'])
        if replay['key'] is not None:
            _checkpoint_require(type(replay['key']) is list and len(replay['key']) == 2)
            for value in replay['key']:
                _checkpoint_require(type(value) in (int, float) and math.isfinite(value))
        _checkpoint_require(type(state["sessions"]) is list)
        _checkpoint_object(state["stats"], ("accepted", "duplicates", "rejected", "evicted_events", "evicted_sessions"))
        for value in state["stats"].values():
            _checkpoint_int(value)

        def prefs(value):
            _checkpoint_require(type(value) is dict and validate_prefs(value) == value)

        prefs(state["global_prefs"])
        restored = InspectorStore(limits=self.limits, clock=self._clock,
                                  store_reasoning=self.store_reasoning)
        restored._global_prefs, restored.stats = state["global_prefs"], state["stats"]
        session_fields = ("session_id", "events", "next_seq", "rev", "dropped_ring", "client_dropped",
                          "seen", "capabilities", "assoc", "models", "usage_totals", "usage_latest",
                          "last_event", "last_ingest", "ended", "prefs", "evicted_to", "tools", "tests")
        entry_fields = ("seq", "rev", "kind", "agent_id", "parent_agent_id", "event_id", "ts",
                        "recv", "sensitive", "redacted", "truncated", "data", "size", "admission")
        usage_keys = ("input_tokens", "output_tokens", "reasoning_tokens", "cache_read_tokens")
        for row in state["sessions"]:
            _checkpoint_object(row, session_fields)
            sid = row["session_id"]
            _checkpoint_require(type(sid) is str and len(sid) <= 128
                                and (_SESSION_ID.fullmatch(sid) or _CANONICAL_SESSION_ID.fullmatch(sid))
                                and sid not in restored._sessions)
            sess = _Session(sid)
            for key in ("next_seq", "rev", "dropped_ring", "client_dropped"):
                _checkpoint_int(row[key])
                setattr(sess, key, row[key])
            _checkpoint_int(row["evicted_to"], -1)
            _checkpoint_require(row["evicted_to"] < row["next_seq"] and type(row["ended"]) is bool)
            sess.evicted_to, sess.ended = row["evicted_to"], row["ended"]
            _checkpoint_time(row["last_event"])
            sess.last_event = row["last_event"]
            if row["last_ingest"] is not None:
                _checkpoint_stamp(row["last_ingest"])
            sess.last_ingest = row["last_ingest"]
            prefs(row["prefs"])
            sess.prefs = row["prefs"]
            _checkpoint_require(type(row["seen"]) is list
                                and all(type(eid) is str and bool(eid) and len(eid) <= 128 for eid in row["seen"])
                                and len(set(row["seen"])) == len(row["seen"]))
            sess.seen = OrderedDict((eid, True) for eid in row["seen"])
            while len(sess.seen) > max(_MAX_SEEN_IDS, restored._limits_for(sess)[0]):
                sess.seen.popitem(last=False)
            _checkpoint_require(row["capabilities"] is None or type(row["capabilities"]) is dict)
            _checkpoint_require(type(row["assoc"]) is dict and type(row["models"]) is list
                                and len(row["models"]) <= 20 and all(type(v) is dict for v in row["models"])
                                and (row["usage_latest"] is None or type(row["usage_latest"]) is dict))
            _check_association(row["assoc"])
            sess.capabilities, sess.assoc = row["capabilities"], row["assoc"]
            sess.models = deque(row["models"], maxlen=20)
            _checkpoint_object(row["usage_totals"], usage_keys)
            for value in row["usage_totals"].values():
                _checkpoint_int(value)
                _checkpoint_require(value <= _MAX_NUM)
            sess.usage_totals, sess.usage_latest = row["usage_totals"], row["usage_latest"]
            _checkpoint_require(type(row["events"]) is list)
            previous = -1
            for entry in row["events"]:
                if private_schema == 1:
                    entry.pop("admission", None)
                    entry["admission"] = None
                _checkpoint_object(entry, entry_fields, ("t0",))
                context = AdmissionContext.from_private(entry["admission"])
                _checkpoint_require(entry["admission"] is None or (
                    context is not None and context.entity_id == sid))
                _checkpoint_int(entry["seq"])
                _checkpoint_int(entry["rev"])
                _checkpoint_int(entry["size"])
                _checkpoint_require(previous < entry["seq"] < sess.next_seq
                                    and entry["rev"] <= sess.rev and type(entry["kind"]) is str
                                    and entry["kind"] in KINDS
                                    and type(entry["data"]) is dict)
                if entry["kind"] == "association":
                    _check_association(entry["data"])
                previous = entry["seq"]
                _checkpoint_time(entry["recv"])
                _checkpoint_stamp(entry["ts"])
                for key in ("agent_id", "parent_agent_id", "event_id"):
                    _checkpoint_require(entry[key] is None or type(entry[key]) is str)
                for key in ("sensitive", "redacted", "truncated"):
                    _checkpoint_require(type(entry[key]) is bool)
                if "t0" in entry:
                    _checkpoint_time(entry["t0"])
                if entry["kind"] in ("tool", "test"):
                    identity = "call_id" if entry["kind"] == "tool" else "run_id"
                    _checkpoint_require(type(entry["data"].get(identity)) is str
                                        and type(entry["data"].get("status")) is str)
                # Current policy may disable reasoning capture entirely.
                if entry["kind"] == "reasoning" and not self.store_reasoning:
                    continue
                entry["size"] = self._entry_size(entry)
                sess.events.append(entry)
                sess.by_seq[entry["seq"]] = entry
                sess.bytes += entry["size"]
            for name, kind, identity in (("tools", "tool", "call_id"), ("tests", "test", "run_id")):
                _checkpoint_require(type(row[name]) is dict)
                for key, seq in row[name].items():
                    _checkpoint_int(seq)
                    entry = sess.by_seq.get(seq)
                    _checkpoint_require(entry is not None and entry["kind"] == kind
                                        and entry["data"].get(identity) == key)
                    getattr(sess, name)[key] = entry
            restored._sessions[sid] = sess
            restored._enforce(sess)
        restored._enforce_global()
        with self._ingest_lock, self._lock:   # swaps the projection: no ingest may sit in an unlocked durable write (startup/recovery only)
            for sess in self._sessions.values():
                for sub in sess.subs:
                    sub.close()
            self._sessions, self._global_prefs = restored._sessions, restored._global_prefs
            self._total_bytes = None
            self.stats = restored.stats
            self._replay_key = tuple(replay['key']) if replay['key'] is not None else None
            self._replay_watermark, self._replay_count = replay['watermark'], replay['count']
            self.epoch = restored.epoch
            self._lock = threading.RLock()

    def usage_events(self) -> list[tuple[str, str, dict]]:
        """``(session_id, ts, data)`` for every usage event still in a session's ring. The
        ring is bounded, so a long-running session may have older usage already evicted."""
        with self._lock:
            return [(sess.session_id, e["ts"], dict(e["data"]))
                    for sess in self._sessions.values() for e in sess.events if e["kind"] == "usage"]

    @classmethod
    def from_config(cls, config=None, **kw) -> InspectorStore:
        """Operator configuration, the fleet file's ``control_plane.inspector_limits``
        mapping (every key optional)::

            reasoning_role    minimum role to read reasoning (viewer|operator, default operator)
            sensitive_role    minimum role to read sensitive output/diffs (default operator)
            store_reasoning   false = never accept/store reasoning (default true)
            max_events / max_bytes / max_sessions / max_total_bytes / retention_hours
        """
        config = config if isinstance(config, dict) else {}
        limits = {}
        for key, name in (("max_events_per_session", "max_events"), ("max_bytes_per_session", "max_bytes"),
                          ("max_sessions", "max_sessions"), ("max_total_bytes", "max_total_bytes"),
                          ("retention_hours", "retention_hours")):
            raw = config.get(name)
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                limits[key] = raw
        return cls(
            limits=limits,
            reasoning_roles=str(config.get("reasoning_role", "operator")),
            sensitive_roles=str(config.get("sensitive_role", "operator")),
            store_reasoning=config.get("store_reasoning", True) is not False, **kw)

    def empty_like(self) -> InspectorStore:
        """A new empty store with this one's limits, roles, reasoning policy and clock (what a replay builds into)."""
        store = InspectorStore(limits=self.limits, clock=self._clock, store_reasoning=self.store_reasoning)
        store._min_reasoning, store._min_sensitive = self._min_reasoning, self._min_sensitive
        return store

    # ----------------------------------------------------------- preferences
    def get_prefs(self, session_id: str | None = None) -> dict:
        with self._lock:
            merged = {**DEFAULT_PREFS, **self._global_prefs}
            if session_id and session_id in self._sessions:
                merged.update(self._sessions[session_id].prefs)
            return merged

    def raw_prefs(self, session_id: str | None = None) -> dict:
        with self._lock:
            if session_id is None:
                return dict(self._global_prefs)
            s = self._sessions.get(session_id)
            return dict(s.prefs) if s else {}

    def set_prefs(self, raw: Any, session_id: str | None = None, *,
                  persist: bool = True) -> dict:
        clean = validate_prefs(raw)
        with self._ingest_lock, self._lock:
            if session_id is None:
                self._global_prefs.update(clean)
            else:
                self._session(session_id).prefs.update(clean)
                self._enforce(self._sessions[session_id])
            if persist and self._persist:
                self._safe_persist({
                    "entity_type": "inspector",
                    "entity_id": session_id or "_global",
                    "event_type": "inspector.preferences",
                    "payload": {"scope": "session" if session_id else "global",
                                "prefs": clean},
                    "source_timestamp": _now_iso(),
                })
            return self.get_prefs(session_id)

    # --------------------------------------------------------------- ingest
    def ingest(self, session_id: str, payload: dict, *, persist: bool = True,
               admission: AdmissionContext | None = None) -> dict:
        """Ingest one envelope payload (``{"events": [...]}`` or a single event)."""
        if (not isinstance(session_id, str) or len(session_id) > 128 or
                not (_SESSION_ID.fullmatch(session_id) or _CANONICAL_SESSION_ID.fullmatch(session_id))):
            raise ValueError("entity_id must be a valid session id (1-128 chars; canonical pane %3A escapes allowed)")
        if admission is not None:
            if type(admission) is not AdmissionContext:
                raise TypeError("admission must be a private AdmissionContext")
            if admission.entity_id != session_id:
                raise ValueError("admission session mismatch")
        self._ingest_n += 1
        events = payload.get("events") if isinstance(payload, dict) else None
        if events is None:
            events = [payload]
        if not isinstance(events, list):
            raise ValueError("events must be a list")
        if len(events) > _MAX_BATCH:
            raise ValueError(f"batch too large (max {_MAX_BATCH})")
        result = {"accepted": 0, "duplicates": 0, "rejected": [], "session_id": session_id}
        with self._ingest_lock, self._lock:
            sess = self._session(session_id)
            for i, ev in enumerate(events):
                try:
                    status = self._ingest_one(sess, ev, persist,
                        admission.for_child(i) if admission is not None and persist else admission)
                except RuntimeError:
                    # A partially persisted batch is retried by the emitter. Keep
                    # successful entries bounded while leaving the failed id unseen.
                    self._enforce(sess)
                    self._enforce_global(keep=session_id)
                    raise
                except ValueError as exc:
                    self.stats["rejected"] += 1
                    result["rejected"].append({"index": i, "error": str(exc)})
                    continue
                if status == "dup":
                    result["duplicates"] += 1
                    self.stats["duplicates"] += 1
                else:
                    result["accepted"] += 1
                    self.stats["accepted"] += 1
            self._enforce(sess)
            self._enforce_global(keep=session_id)
        return result

    def _ingest_one(self, sess: _Session, ev: Any, persist: bool, admission: AdmissionContext | None) -> str:
        if not isinstance(ev, dict):
            raise ValueError("event must be an object")
        kind = ev.get("kind")
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        eid = _s(ev.get("event_id"), 128) or None
        if eid and eid in sess.seen:
            return "dup"
        try:
            status = self._apply(sess, kind, ev, persist, admission)
        except ValueError:
            raise
        except (TypeError, AttributeError, KeyError, OverflowError, IndexError) as exc:
            raise ValueError(f"malformed {kind} event") from exc
        if eid:  # only remember ids of events that were actually accepted
            sess.seen[eid] = True
            while len(sess.seen) > max(_MAX_SEEN_IDS, self._limits_for(sess)[0]):
                sess.seen.popitem(last=False)
        return status

    def _apply(self, sess: _Session, kind: str, ev: dict, persist: bool, admission: AdmissionContext | None) -> str:
        data = self._sanitize(kind, ev)
        base = {
            "admission": admission.to_private() if admission is not None else None,
            "agent_id": _s(ev.get("agent_id"), 128) or "main",
            "parent_agent_id": _s(ev.get("parent_agent_id"), 128),
            "event_id": _s(ev.get("event_id"), 128),
            "ts": _ts(ev.get("ts"), self._clock()),
        }
        flagged = bool(ev.get("sensitive"))
        if kind == "file":
            flagged = flagged or bool(_SENSITIVE_PATH.search(data.get("path") or ""))
        elif kind == "tool":
            live = sess.tools.get(data["call_id"])
            flagged = flagged or self._cmd_sensitive(data) or bool(live and live["sensitive"])
            if data["phase"] == "end" and "duration_ms" not in data and live and live.get("t0") is not None:
                data["duration_ms"] = int((self._clock() - live["t0"]) * 1000)
        if persist and kind == "lifecycle" and data.get("phase") in _TOOL_ENDING_PHASES:
            self._flush_tool_updates(sess)          # the interrupted call keeps its last update, ahead of the lifecycle row
        if persist and kind in REQUIRED_DURABLE_KINDS and (
                kind != "message" or data["role"] in ("user", "assistant")):
            # Commit before any projection mutation, publication or retry-id update.
            self._persist_detail(sess, kind, base, data, flagged, data["_flags"])
        sess.last_event = self._clock()
        sess.last_ingest = _now_iso()
        if sess.ended and kind == "lifecycle" and data.get("phase") in ("started", "restored", "restarted"):
            sess.ended = False

        if kind == "capabilities":
            sess.capabilities = data
            self._store(sess, kind, base, data, flagged, persist)
            return "ok"
        if kind == "reasoning":
            cap = (sess.capabilities or {}).get("reasoning", "none")
            if cap not in ("summary", "full") or not self.store_reasoning:
                raise ValueError("reasoning not exposed by this agent/runtime (capability none)")
        if kind == "tool":
            return self._tool(sess, base, data, flagged)
        if kind == "test":
            return self._test(sess, base, data, flagged, persist)
        if kind == "usage":
            for k in sess.usage_totals:
                v = data.get(k)
                if isinstance(v, int) and v > 0:
                    sess.usage_totals[k] = min(sess.usage_totals[k] + v, _MAX_NUM)
            sess.usage_latest = data
        elif kind == "association":
            sess.assoc.update({k: v for k, v in data.items() if v not in (None, "", {})})
        elif kind == "model":
            sess.models.append({**data, "ts": base["ts"]})
        elif kind == "lifecycle":
            phase = data.get("phase")
            if phase in _TOOL_ENDING_PHASES:
                # Never claim success for work whose telemetry was cut off.
                for t in sess.tools.values():
                    if t["data"].get("status") == "running":
                        t["data"]["status"] = "interrupted"
                        t["data"]["incomplete"] = True
                        t["admission"] = base["admission"]
                        self._touch(sess, t)
                sess.tools = {k: t for k, t in sess.tools.items() if t["data"]["status"] == "running"}
                sess.tool_pending.clear()       # already journaled by _flush_tool_updates before the lifecycle row
                sess.tool_carry.clear()
            if phase == "ended":
                sess.ended = True
            dropped = data.get("dropped")
            if isinstance(dropped, int) and dropped > 0:
                sess.client_dropped += dropped
        self._store(sess, kind, base, data, flagged, persist)
        return "ok"

    # --- sanitising -------------------------------------------------------
    def _text(self, value: Any, max_bytes: int | None = None) -> tuple[str | None, bool, bool]:
        """Return (redacted+truncated text, truncated, redacted)."""
        if value is None:
            return None, False, False
        raw = (value if isinstance(value, str) else str(value)).replace("\x00", "")     # Postgres jsonb refuses \u0000
        cap = max_bytes or self.limits["max_body_bytes"]
        # Bound the work redaction does (and the lock hold time) before scanning.
        pre, pre_trunc = truncate_text(raw, cap * 2)
        red = redact_text(pre)
        text, trunc = truncate_text(red, cap)
        return text, trunc or pre_trunc, red != pre

    def _sanitize(self, kind: str, ev: dict) -> dict:
        d: dict = {}
        flags = {"redacted": bool(ev.get("redacted")), "truncated": bool(ev.get("truncated"))}

        def text(key: str, src: str | None = None, limit: int | None = None):
            val, trunc, red = self._text(ev.get(src or key), limit)
            if val is not None:
                d[key] = val
            flags["redacted"] |= red
            flags["truncated"] |= trunc or bool(ev.get("truncated"))

        def num(key: str):
            v = ev.get(key)
            if _finite(v):
                d[key] = v

        def sstr(key: str, limit: int = 512):
            v = _s(ev.get(key), limit)
            if v is not None:
                d[key] = redact_text(v)

        if kind == "capabilities":
            r = ev.get("reasoning", "none")
            d["reasoning"] = r if r in REASONING_LEVELS else "none"
            for k in ("streaming_tools", "diffs", "usage"):
                d[k] = bool(ev.get(k))
            sstr("model", 256)
        elif kind == "message":
            sstr("message_id", 128)
            role = ev.get("role")
            if role not in (None, "user", "assistant", "system"):
                raise ValueError("message.role must be user|assistant|system")
            d["role"] = role if role in ("user", "assistant", "system") else "assistant"
            text("text")
        elif kind == "reasoning":
            sstr("message_id", 128)
            src = ev.get("source")
            d["source"] = src if src in ("provider_summary", "provider_raw") else "provider_summary"
            text("text")
        elif kind == "tool":
            cid = _s(ev.get("call_id"), 256)
            if not cid:
                raise ValueError("tool.call_id is required")
            d["call_id"] = cid
            sstr("tool", 128)
            phase = ev.get("phase")
            if phase not in ("start", "update", "end"):
                raise ValueError("tool.phase must be start|update|end")
            d["phase"] = phase
            args = ev.get("args_preview")
            if isinstance(args, (dict, list)):
                args = str(redact_payload(args))
            if args is not None:
                val, trunc, red = self._text(args, 2048)
                d["args_preview"] = val
                flags["redacted"] |= red
                flags["truncated"] |= trunc
            text("output")
            if "is_error" in ev:
                d["is_error"] = bool(ev["is_error"])
            num("exit_code")
            num("duration_ms")
        elif kind == "file":
            p = _s(ev.get("path"), 1024)
            if not p:
                raise ValueError("file.path is required")
            d["path"] = redact_text(p)
            op = ev.get("op")
            d["op"] = op if op in ("read", "write", "edit", "delete") else "read"
            sstr("call_id", 256)
            text("diff", limit=self.limits["max_diff_bytes"])
            num("additions")
            num("deletions")
            if "diff" in d and "additions" not in d:
                lines = d["diff"].splitlines()
                d["additions"] = sum(1 for ln in lines if ln.startswith("+") and not ln.startswith("+++"))
                d["deletions"] = sum(1 for ln in lines if ln.startswith("-") and not ln.startswith("---"))
        elif kind == "test":
            rid = _s(ev.get("run_id"), 256)
            if not rid:
                raise ValueError("test.run_id is required")
            d["run_id"] = rid
            sstr("command", 1024)
            phase = ev.get("phase")
            d["phase"] = phase if phase in ("start", "end") else "end"
            for k in ("passed", "failed", "skipped", "duration_ms"):
                num(k)
            fails = []
            raw_failures = ev.get("failures") or []
            if not isinstance(raw_failures, list):
                raise ValueError("test.failures must be a list")
            for f in raw_failures[:50]:
                if not isinstance(f, dict):
                    continue
                msg, tr, red = self._text(f.get("message"), 4096)
                flags["redacted"] |= red
                flags["truncated"] |= tr
                fails.append({"name": redact_text(_s(f.get("name"), 512) or ""),
                              "message": msg or "",
                              "file": _s(f.get("file"), 512),
                              "line": f["line"] if _finite(f.get("line")) and isinstance(f.get("line"), int) else None})
            if fails:
                d["failures"] = fails
        elif kind == "usage":
            for k in ("input_tokens", "output_tokens", "reasoning_tokens",
                      "cache_read_tokens", "context_tokens", "context_window"):
                v = ev.get(k)
                if _finite(v) and isinstance(v, int) and v >= 0:
                    d[k] = v
            sstr("model", 256)
        elif kind == "association":
            d.update(association_fields(ev))
        elif kind == "model":
            for k in ("model", "provider", "previous_model"):
                sstr(k, 256)
            r = ev.get("reason")
            d["reason"] = r if r in ("switch", "handoff", "fallback") else "switch"
        elif kind == "lifecycle":
            ph = ev.get("phase")
            d["phase"] = ph if ph in ("started", "restored", "restarted", "interrupted", "ended") else "started"
            for k in ("restored_from_seq", "dropped"):
                num(k)
        d["_flags"] = flags
        return d

    # --- storage ----------------------------------------------------------
    def _session(self, session_id: str) -> _Session:
        sess = self._sessions.get(session_id)
        if sess is None:
            sess = _Session(session_id)
            self._sessions[session_id] = sess
        else:
            self._sessions.move_to_end(session_id)
        return sess

    @staticmethod
    def _size(data: dict) -> int:
        n = 96
        for v in data.values():
            if isinstance(v, str):
                n += len(v.encode("utf-8", "replace"))
            elif isinstance(v, (list, dict)):
                n += len(str(v))
            else:
                n += 8
        return n

    @classmethod
    def _entry_size(cls, entry: dict) -> int:
        """Ring cost of an entry: its data plus the private admission context it carries."""
        admission = entry.get("admission")
        return cls._size(entry["data"]) + (len(json.dumps(admission).encode("utf-8")) if admission else 0)

    def _store(self, sess: _Session, kind: str, base: dict, data: dict, flagged: bool,
               persist: bool) -> dict:
        flags = data.pop("_flags", {"redacted": False, "truncated": False})
        entry = {
            "seq": sess.next_seq, "rev": 0, "kind": kind, **base, "recv": self._clock(),
            "sensitive": flagged, "redacted": flags["redacted"],
            "truncated": flags["truncated"], "data": data, "size": 0,
        }
        if persist and kind in DURABLE_KINDS - REQUIRED_DURABLE_KINDS:
            self._persist_detail(sess, kind, base, data, flagged, flags)
        sess.next_seq += 1
        entry["size"] = self._entry_size(entry)
        sess.bytes += entry["size"]
        if self._total_bytes is not None:
            self._total_bytes += entry["size"]
        sess.events.append(entry)
        sess.by_seq[entry["seq"]] = entry
        self._touch(sess, entry, account=False)
        return entry

    def _persist_detail(self, sess: _Session, kind: str, base: dict, data: dict,
                        flagged: bool, flags: dict) -> None:
        if not self._persist:
            return
        durable = {
            "entity_type": "inspector", "entity_id": sess.session_id,
            "event_type": f"inspector.{kind}", "session_id": sess.session_id,
            "source_timestamp": base["ts"],
            "payload": {"_inspector_context": {"version": 2, "admission": base["admission"]},
                        **{k: v for k, v in data.items() if k not in ("failures", "_flags")},
                        "agent_id": base["agent_id"], "parent_agent_id": base["parent_agent_id"],
                        "event_id": base["event_id"], "kind": kind, "sensitive": flagged,
                        **flags, "_received_at": self._clock(), "_sequence": sess.rev},
        }
        sess.last_durable = (durable["payload"]["_received_at"], durable["payload"]["_sequence"], self._ingest_n)
        if kind == "tool" and self._journal.inspector_tool_updates:
            if not self._defer_tool_update(sess, durable):
                self._write_durable(sess, durable)
            return
        if kind == "usage" and self._journal.inspector_zero_usage and self._repeats_zero_usage(sess, data):
            return
        if kind in REQUIRED_DURABLE_KINDS:
            try:
                self._persist_unlocked(durable)
            except Exception as exc:
                raise RuntimeError("inspector persistence unavailable") from exc
        else:
            self._safe_persist(durable)

    # --- journal suppression -----------------------------------------------
    # A tool call journals start, update... and end rows, and each update repeats the whole output so far. Replay only
    # needs the end row when it carries the output, so updates are held back (latest only) until the call ends: dropped
    # when the end row covers everything they carried, journaled just before it when it does not, and journaled when the
    # session is interrupted/ended/restarted or the call leaves the ring. The remaining gap: if the process dies with a
    # call still running and no such row ever follows, that call's last update is lost and a replay shows its start only.
    _VALID_TOOL = staticmethod(lambda v: bool(v) and v != "unknown")

    def _write_durable(self, sess: _Session, durable: dict, *, safe: bool = False) -> None:
        """Journal one tool row and fold what it establishes into the call's carry."""
        p = durable["payload"]
        carry = sess.tool_carry.setdefault(p.get("call_id"), {"tool": None, "args_preview": None, "sensitive": False,
                                                              "redacted": False, "truncated": False})
        if not self._VALID_TOOL(carry["tool"]) and self._VALID_TOOL(p.get("tool")):
            carry["tool"] = p["tool"]
        if not carry["args_preview"] and p.get("args_preview"):
            carry["args_preview"] = p["args_preview"]
        for key in ("sensitive", "redacted", "truncated"):
            carry[key] = carry[key] or bool(p.get(key))
        if p.get("phase") == "end":
            sess.tool_carry.pop(p.get("call_id"), None)
        if safe:
            self._safe_persist(durable)
            return
        try:
            self._persist_unlocked(durable)
        except Exception as exc:
            raise RuntimeError("inspector persistence unavailable") from exc

    def _defer_tool_update(self, sess: _Session, durable: dict) -> bool:
        """Hold back an update row (True), or settle what is held for the call and let the row through (False)."""
        p = durable["payload"]
        cid, phase = p.get("call_id"), p.get("phase")
        held = sess.tool_pending.get(cid)
        if phase == "update":
            if held is not None:        # fold the earlier update into this one: output is the latest, the rest accumulates
                q = held["payload"]
                for key in ("tool", "args_preview"):
                    if (self._VALID_TOOL if key == "tool" else bool)(q.get(key)) and not (
                            self._VALID_TOOL if key == "tool" else bool)(p.get(key)):
                        p[key] = q[key]
                for key in ("sensitive", "redacted", "truncated"):
                    p[key] = bool(p.get(key)) or bool(q.get(key))
            sess.tool_pending[cid] = durable
            return True
        if held is None:
            return False
        if phase == "end" and "output" in p and self._covers(sess.tool_carry.get(cid), held["payload"], p):
            del sess.tool_pending[cid]                      # the end row replays to the same entry
            return False
        del sess.tool_pending[cid]
        self._stamp_held(held, p["_received_at"], p["_sequence"])      # replays in the slot it is written in
        self._write_durable(sess, held)                     # before the row that follows it
        return False

    def _covers(self, carry: dict | None, update: dict, end: dict) -> bool:
        """True when replaying ``update`` between the journaled rows of the call and ``end`` changes nothing ``end`` and
        those rows do not already settle: the first valid tool and args_preview, and the sensitive/redacted/truncated flags."""
        carry = carry or {"tool": None, "args_preview": None, "sensitive": False, "redacted": False, "truncated": False}

        def first(valid, key, *rows):
            return next((r[key] for r in rows if valid(r.get(key))), None)
        if first(self._VALID_TOOL, "tool", carry, end) != first(self._VALID_TOOL, "tool", carry, update, end):
            return False
        if first(bool, "args_preview", carry, end) != first(bool, "args_preview", carry, update, end):
            return False
        return all(not update.get(k) or carry[k] or end.get(k) for k in ("sensitive", "redacted", "truncated"))

    @staticmethod
    def _stamp_held(held: dict, received_at: float, sequence: int) -> None:
        """Give a held-back update the replay key of the moment it is journaled. It was stamped when the update arrived,
        possibly long before other sessions' rows; written late with that old key it orders before a snapshot cursor that
        has since moved on, and every such row forced a full snapshot rebuild. Replay order for the call is unchanged
        (the update still replays after its start row and before the row that released it); only its place among
        unrelated rows of the same session between those two moves."""
        held["payload"]["_received_at"], held["payload"]["_sequence"] = received_at, sequence

    def _flush_tool_updates(self, sess: _Session, *, safe: bool = False) -> None:
        pending, sess.tool_pending = sess.tool_pending, {}
        for held in pending.values():
            self._stamp_held(held, self._clock(), sess.rev)     # the lifecycle row that follows is stamped later or equal
            self._write_durable(sess, held, safe=safe)

    def _repeats_zero_usage(self, sess: _Session, data: dict) -> bool:
        """An all-zero usage report (no token or context number above zero, no model) that equals the session's latest one
        changes neither the totals nor the latest report, so its row is not journaled. (An all-zero report that would
        replace a different latest one is journaled: dropping it would change ``usage.latest`` after a replay.)"""
        body = {k: v for k, v in data.items() if k != "_flags"}
        if body.get("model") or any(isinstance(v, int) and v > 0 for v in body.values()):
            return False
        latest = sess.usage_latest
        return latest is not None and {k: v for k, v in latest.items() if k != "_flags"} == body

    def _touch(self, sess: _Session, entry: dict, *, account: bool = True) -> None:
        if account:
            new = self._entry_size(entry)
            sess.bytes += new - entry["size"]
            if self._total_bytes is not None:
                self._total_bytes += new - entry["size"]
            entry["size"] = new
        sess.rev += 1
        entry["rev"] = sess.rev
        for sub in list(sess.subs):
            sub.push({"type": "event", "entry": entry["seq"], "rev": entry["rev"]})

    def _tool(self, sess: _Session, base: dict, data: dict, flagged: bool) -> str:
        cid = data["call_id"]
        phase = data.pop("phase")
        flags = data.get("_flags", {})
        live = sess.tools.get(cid)
        if live is None or live["seq"] not in sess.by_seq:
            sess.tools.pop(cid, None)
            live = self._store(sess, "tool", base, {
                "call_id": cid, "tool": data.get("tool") or "unknown", "status": "running",
                "args_preview": data.get("args_preview"), "output": "",
                "incomplete": phase != "start", "_flags": {"redacted": False, "truncated": False}},
                flagged or self._cmd_sensitive(data), False)
            sess.tools[cid] = live
            live["t0"] = self._clock()
        live["admission"] = base["admission"]
        d = live["data"]
        if data.get("tool") and d.get("tool") in (None, "unknown"):
            d["tool"] = data["tool"]
        if data.get("args_preview") and not d.get("args_preview"):
            d["args_preview"] = data["args_preview"]
            live["sensitive"] = live["sensitive"] or self._cmd_sensitive(d)
        live["sensitive"] = live["sensitive"] or flagged
        live["redacted"] |= bool(flags.get("redacted"))
        live["truncated"] |= bool(flags.get("truncated"))
        if "output" in data:
            d["output"] = data["output"]
        if phase == "end":
            d["status"] = "error" if data.get("is_error") else "ok"
            for k in ("exit_code", "duration_ms"):
                if k in data:
                    d[k] = data[k]
            if "duration_ms" not in d and live.get("t0") is not None:
                d["duration_ms"] = int((self._clock() - live["t0"]) * 1000)
            sess.tools.pop(cid, None)
            live.pop("t0", None)
        self._touch(sess, live)
        return "ok"

    @staticmethod
    def _cmd_sensitive(data: dict) -> bool:
        return bool(_SENSITIVE_CMD.search(data.get("args_preview") or ""))

    def _test(self, sess: _Session, base: dict, data: dict, flagged: bool, persist: bool) -> str:
        rid = data["run_id"]
        live = sess.tests.get(rid)
        flags = data.pop("_flags", {})
        if live is None or live["seq"] not in sess.by_seq:
            live = self._store(sess, "test", base, {
                "run_id": rid, "command": data.get("command"), "status": "running",
                "_flags": {"redacted": False, "truncated": False}}, flagged, False)
            sess.tests[rid] = live
        live["admission"] = base["admission"]
        d = live["data"]
        for k in ("command", "passed", "failed", "skipped", "duration_ms", "failures"):
            if k in data:
                d[k] = data[k]
        live["sensitive"] = live["sensitive"] or flagged or self._cmd_sensitive(
            {"args_preview": d.get("command")})
        live["redacted"] |= bool(flags.get("redacted"))
        live["truncated"] |= bool(flags.get("truncated"))
        if data["phase"] == "end":
            d["status"] = "failed" if (d.get("failed") or 0) > 0 else "passed"
            sess.tests.pop(rid, None)
            if persist and self._persist:
                self._safe_persist({
                    "entity_type": "inspector", "entity_id": sess.session_id,
                    "event_type": "inspector.test", "session_id": sess.session_id,
                    "source_timestamp": base["ts"],
                    "payload": {"_inspector_context": {"version": 2, "admission": base["admission"]},
                                "kind": "test", **{k: v for k, v in d.items() if k != "failures"},
                                # Sensitive runs persist counts/status only, never bodies.
                                "failures": [] if live["sensitive"] else (d.get("failures") or [])[:20],
                                "sensitive": live["sensitive"],
                                **({"command": None} if live["sensitive"] else {}),
                                "agent_id": base["agent_id"]}})
        self._touch(sess, live)
        return "ok"

    def _persist_unlocked(self, ev: dict) -> None:
        """Run the durable write without holding ``_lock``. The write can wait seconds behind the sink's single
        database connection; holding the store lock meanwhile stalled every reader (agents/list, health, has_session).
        Callers are ingest, which still holds ``_ingest_lock``, so ordering between writers is unchanged and the
        commit-before-projection rule holds: readers see the state from before the event until it is durable."""
        lock = self._lock
        if not lock._is_owned():                    # type: ignore[attr-defined]  # not under the store lock: nothing to release
            self._persist(ev)
            return
        state = lock._release_save()                # type: ignore[attr-defined]  # every re-entrant level, as Condition.wait does
        try:
            self._persist(ev)
        finally:
            lock._acquire_restore(state)            # type: ignore[attr-defined]

    def _safe_persist(self, ev: dict) -> None:
        try:
            self._persist_unlocked(ev)
        except Exception:  # durability is best-effort and never breaks ingest
            pass

    # --- bounds -----------------------------------------------------------
    def _limits_for(self, sess: _Session) -> tuple[int, int, int]:
        p = {**DEFAULT_PREFS, **self._global_prefs, **sess.prefs}
        return (min(p["max_events_per_session"], self.limits["max_events_per_session"]),
                min(p["max_bytes_per_session"], self.limits["max_bytes_per_session"]),
                min(p["retention_hours"], self.limits["retention_hours"]))

    def _drop_oldest(self, sess: _Session) -> None:
        old = sess.events.popleft()
        sess.by_seq.pop(old["seq"], None)
        sess.bytes -= old["size"]
        if self._total_bytes is not None:
            self._total_bytes -= old["size"]
        sess.dropped_ring += 1
        sess.evicted_to = old["seq"]
        self.stats["evicted_events"] += 1
        # Only unlink the live map if it still points at the evicted entry (ids can be reused).
        if old["kind"] == "tool" and sess.tools.get(old["data"].get("call_id")) is old:
            cid = old["data"]["call_id"]
            held = sess.tool_pending.pop(cid, None)
            if held is not None:
                last = sess.last_durable
                if last is not None and last[2] == self._ingest_n:     # the row that evicted it was just journaled: replay before it
                    self._stamp_held(held, last[0] - 1e-6, last[1])
                else:
                    self._stamp_held(held, self._clock(), sess.rev)
                self._write_durable(sess, held, safe=True)      # a call leaving the ring keeps its last update
            sess.tool_carry.pop(cid, None)
            del sess.tools[cid]
        elif old["kind"] == "test" and sess.tests.get(old["data"].get("run_id")) is old:
            del sess.tests[old["data"]["run_id"]]

    def _enforce(self, sess: _Session) -> None:
        max_events, max_bytes, hours = self._limits_for(sess)
        cutoff = self._clock() - hours * 3600
        while sess.events and (len(sess.events) > max_events or
                               (sess.bytes > max_bytes and len(sess.events) > 1)):
            self._drop_oldest(sess)
        while sess.events and sess.events[0]["recv"] < cutoff:   # recv is monotonic
            self._drop_oldest(sess)

    def _enforce_global(self, keep: str | None = None) -> None:
        if self._total_bytes is None:
            self._total_bytes = sum(s.bytes for s in self._sessions.values())
        while (len(self._sessions) > self.limits["max_sessions"] or
               self._total_bytes > self.limits["max_total_bytes"]) and len(self._sessions) > 1:
            victim = first = None             # the oldest ended session, else the oldest one nobody watches
            for s in self._sessions.values():
                if s.subs or s.session_id == keep:
                    continue
                if s.ended:
                    victim = s
                    break
                first = first or s
            victim = victim or first
            if victim is None:
                break
            self.global_evictions += 1
            self._total_bytes -= victim.bytes
            del self._sessions[victim.session_id]
            self.stats["evicted_sessions"] += 1

    def sweep(self) -> int:
        """Apply retention to every session (called periodically / on demand)."""
        with self._ingest_lock, self._lock:
            before = self.stats["evicted_events"]
            for s in list(self._sessions.values()):
                self._enforce(s)
            return self.stats["evicted_events"] - before

    # ----------------------------------------------------------------- read
    def _allowed(self, entry: dict, role: str) -> bool:
        rank = ROLE_RANK.get(role, 0)
        if entry["kind"] == "reasoning":
            return rank >= self._min_reasoning
        if entry["sensitive"]:
            return rank >= self._min_sensitive
        return True

    def _render(self, entry: dict, role: str, *, full: bool) -> dict:
        out = {k: entry[k] for k in ("seq", "rev", "kind", "agent_id", "parent_agent_id", "ts",
                                     "sensitive", "redacted", "truncated", "size")}
        data = dict(entry["data"])
        if not self._allowed(entry, role):
            for k in ("text", "output", "diff", "failures", "args_preview", "command"):
                if k in data:
                    data[k] = None
            if "path" in data:
                data["path"] = "[withheld]"
            data["withheld"] = True
            data["withheld_reason"] = ("reasoning requires a higher role"
                                       if entry["kind"] == "reasoning"
                                       else "sensitive output requires a higher role")
        else:
            if not full:
                for key in ("output", "diff", "text"):
                    v = data.get(key)
                    if isinstance(v, str) and len(v) > 2000:
                        data[key] = v[:2000]
                        data[key + "_more"] = True
        out["data"] = data
        return out

    def _searchable(self, entry: dict) -> str:
        d = entry["data"]
        return " ".join(str(d.get(k) or "") for k in (
            "text", "tool", "args_preview", "output", "path", "diff", "command",
            "model", "message", "call_id", "run_id", "branch", "worktree")) + " " + " ".join(
            f"{f.get('name')} {f.get('message')}" for f in d.get("failures", []))

    def newest_seq(self, session_id: str) -> int | None:
        """Sequence number of the newest recorded event, or None when nothing is recorded."""
        with self._lock:
            sess = self._sessions.get(session_id)
            return sess.next_seq - 1 if sess is not None and sess.next_seq > 0 else None

    def query(self, session_id: str, role: str = "viewer", *, view: str = "all",
              q: str | None = None, agent_id: str | None = None, status: str | None = None,
              since_rev: int = 0, limit: int = 200, before_seq: int | None = None) -> dict:
        if view not in VIEWS:
            raise ValueError(f"view must be one of {list(VIEWS)}")
        limit = max(1, min(int(limit), 1000))
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                raise KeyError(session_id)
            kinds = _VIEW_KINDS.get(view)
            needle = (q or "").lower().strip()
            rows = []
            for e in reversed(sess.events):   # newest first
                if e["rev"] <= since_rev:
                    continue
                if kinds is not None and e["kind"] not in kinds:
                    continue
                if before_seq is not None and e["seq"] >= before_seq:
                    continue
                if agent_id and e["agent_id"] != agent_id:
                    continue
                if status and e["data"].get("status") != status:
                    continue
                if needle:
                    # Never search content the caller is not allowed to read.
                    if not self._allowed(e, role) or needle not in self._searchable(e).lower():
                        continue
                rows.append(e)
                if len(rows) > limit:
                    break
            has_more = len(rows) > limit
            rows = rows[:limit]
            return {
                "session_id": session_id, "view": view, "epoch": self.epoch,
                "events": [self._render(e, role, full=False) for e in rows],
                "has_more": has_more, "rev": sess.rev,
                "dropped": sess.dropped_ring, "oldest_available_seq":
                    sess.events[0]["seq"] if sess.events else None,
                "summary": self._summary(sess, role),
                "capabilities": self._caps(sess),
                "prefs": self.get_prefs(session_id),
            }

    def activity_metadata(self, session_id: str, role: str = "viewer", *, limit: int = 200):
        """Private metadata-only projection for explicit digest preview, never bodies.

        No producer identity is inferred here: callers supply independent bindings
        to the pure extractor. Raw revisions are freshness data, not digest input.
        """
        from .activity_digest import ActivityMetadata

        if role != "operator":
            raise PermissionError("private operator metadata access required")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("metadata limit must be an integer in 1..1000")
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                raise KeyError(session_id)
            rows = []
            for entry in reversed(sess.events):
                kind = entry["kind"]
                if kind not in ("file", "test"):
                    continue
                data = entry["data"]
                rows.append(ActivityMetadata(
                    entry["seq"], entry["rev"], kind,
                    path=data.get("path") if kind == "file" else None,
                    operation=data.get("op") if kind == "file" else None,
                    run_id=data.get("run_id") if kind == "test" else None,
                    status=data.get("status") if kind == "test" else None,
                    passed=data.get("passed") if kind == "test" else None,
                    failed=data.get("failed") if kind == "test" else None,
                    skipped=data.get("skipped") if kind == "test" else None,
                    sensitive=entry.get("sensitive") is not False,
                    withheld=entry.get("withheld", False) is not False or data.get("withheld", False) is not False))
                if len(rows) == limit:
                    break
            return tuple(reversed(rows))

    def oldest_recv(self, session_id: str) -> float | None:
        """Receive time of the oldest event still in the ring; durable rows older than it are only in Postgres."""
        with self._lock:
            sess = self._sessions.get(session_id)
            return sess.events[0]["recv"] if sess is not None and sess.events else None

    @staticmethod
    def view_kinds(view: str) -> frozenset[str] | None:
        if view not in VIEWS:
            raise ValueError(f"view must be one of {list(VIEWS)}")
        kinds = _VIEW_KINDS.get(view)
        return frozenset(kinds) if kinds else None

    def render_history(self, entries: list[dict], role: str = "viewer") -> list[dict]:
        """Render durable-history entries for ``role`` with the ring's own redaction. Nothing enters the ring."""
        out = []
        for e in entries:
            e = {**e, "size": self._size(e["data"])}
            rendered = self._render(e, role, full=False)
            rendered["history_id"] = e.get("history_id")
            out.append(rendered)
        return out

    def events_after(self, session_id: str, after_rev: int, role: str = "viewer",
                     limit: int = 200) -> list[dict]:
        """Events whose revision is newer than ``after_rev``, ascending by revision, rendered for ``role``.

        Tool and test events are updated in place (same ``seq``, higher ``rev``), so the revision, not the
        sequence number, is the cursor that delivers a finished tool call after its running frame."""
        limit = max(1, min(int(limit), 200))
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                raise KeyError(session_id)
            newer = sorted((e for e in sess.events if e["rev"] > after_rev), key=lambda e: e["rev"])
            return [self._render(e, role, full=False) for e in newer[:limit]]

    def phone_digest(self, session_ids, role: str = "viewer") -> dict[str, tuple[int | None, str | None]]:
        """``(newest_seq, last_message)`` for each id, taking the lock once for all of them."""
        out: dict[str, tuple[int | None, str | None]] = {}
        with self._lock:
            for sid in session_ids:
                sess = self._sessions.get(sid)
                if sess is None:
                    out[sid] = (None, None)
                    continue
                newest = sess.next_seq - 1 if sess.next_seq > 0 else None
                out[sid] = (newest, self._last_message_locked(sess, role))
        return out

    def _last_message_locked(self, sess: _Session, role: str) -> str | None:
        for e in reversed(sess.events):
            if e["kind"] != "message" or e["data"].get("role") != "assistant":
                continue
            if not self._allowed(e, role):
                continue
            text = self._render(e, role, full=False)["data"].get("text")
            if isinstance(text, str):
                return redact_text(text)[:160]
        return None

    def last_message(self, session_id: str, role: str = "viewer") -> str | None:
        """Newest assistant message text the role may read, redacted and cut to 160 chars."""
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                raise KeyError(session_id)
            return self._last_message_locked(sess, role)

    def get_event(self, session_id: str, seq: int, role: str = "viewer") -> dict:
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None or seq not in sess.by_seq:
                raise KeyError(f"{session_id}/{seq}")
            return self._render(sess.by_seq[seq], role, full=True)

    def _caps(self, sess: _Session) -> dict:
        c = sess.capabilities
        if c is None:
            return {"declared": False, "reasoning": "unknown"}
        return {"declared": True, **c}

    def _summary(self, sess: _Session, role: str) -> dict:
        counts: dict[str, int] = {}
        agents: dict[str, dict] = {}
        files: OrderedDict = OrderedDict()
        running = []
        tests = []
        for e in sess.events:
            ok = self._allowed(e, role)   # withheld entries contribute counts only
            counts[e["kind"]] = counts.get(e["kind"], 0) + 1
            a = agents.setdefault(e["agent_id"], {"agent_id": e["agent_id"], "events": 0,
                                                   "tools": 0, "parent_agent_id": e["parent_agent_id"],
                                                   "last_ts": e["ts"]})
            a["events"] += 1
            a["last_ts"] = e["ts"]
            d = e["data"]
            if e["kind"] == "tool":
                a["tools"] += 1
                if d.get("status") == "running":
                    running.append({"seq": e["seq"], "tool": d.get("tool"), "agent_id": e["agent_id"],
                                    "call_id": d.get("call_id") if ok else None})
            elif e["kind"] == "file":
                pth = d["path"] if ok else "[withheld]"
                f = files.setdefault(pth, {"path": pth, "ops": [], "additions": 0,
                                                  "deletions": 0, "last_seq": e["seq"],
                                                  "sensitive": False, "agents": []})
                if d["op"] not in f["ops"]:
                    f["ops"].append(d["op"])
                f["additions"] += d.get("additions") or 0
                f["deletions"] += d.get("deletions") or 0
                f["last_seq"] = e["seq"]
                f["sensitive"] = f["sensitive"] or e["sensitive"]
                if e["agent_id"] not in f["agents"]:
                    f["agents"].append(e["agent_id"])
            elif e["kind"] == "test":
                tests.append({"seq": e["seq"], "run_id": d["run_id"], "status": d.get("status"),
                              "passed": d.get("passed"), "failed": d.get("failed"),
                              "skipped": d.get("skipped"),
                              "command": d.get("command") if ok else None,
                              "agent_id": e["agent_id"],
                              "failures": [f["name"] for f in d.get("failures", [])][:10] if ok else []})
        ul = sess.usage_latest or {}
        ctx, win = ul.get("context_tokens"), ul.get("context_window")
        age = (self._clock() - sess.last_event) if sess.last_event else None
        return {
            "counts": counts,
            "agents": sorted(agents.values(), key=lambda a: a["agent_id"]),
            "running_tools": running,
            "files": list(files.values())[-200:],
            "tests": tests[-20:],
            "usage": {**sess.usage_totals, "latest": ul or None,
                      "context_pct": round(100 * ctx / win, 1) if ctx and win and win > 0 else None},
            "models": list(sess.models),
            "association": dict(sess.assoc),
            "reasoning_withheld": ROLE_RANK.get(role, 0) < self._min_reasoning,
            "last_event_age_s": round(age, 1) if age is not None else None,
            "ended": sess.ended,
            "client_dropped": sess.client_dropped,
            "ring": {"events": len(sess.events), "bytes": sess.bytes, "evicted": sess.dropped_ring},
        }

    # --------------------------------------------------------------- stream
    def subscribe(self, session_id: str) -> Subscriber:
        with self._lock:
            if not self.can_subscribe(session_id):
                raise ValueError("too many streams")
            sess = self._session(session_id)
            sub = Subscriber()
            sess.subs.add(sub)
            return sub

    def can_subscribe(self, session_id: str) -> bool:
        with self._lock:
            total = sum(len(x.subs) for x in self._sessions.values())
            cur = self._sessions.get(session_id)
            return total < MAX_SUBS_TOTAL and (cur is None or len(cur.subs) < MAX_SUBS_PER_SESSION)

    def unsubscribe(self, session_id: str, sub: Subscriber) -> None:
        with self._lock:
            s = self._sessions.get(session_id)
            if s:
                s.subs.discard(sub)
        sub.close()

    def stream_entry(self, session_id: str, seq: int, role: str) -> dict | None:
        with self._lock:
            s = self._sessions.get(session_id)
            if s is None or seq not in s.by_seq:
                return None
            return self._render(s.by_seq[seq], role, full=False)

    # --------------------------------------------------------------- health
    def health(self) -> dict:
        with self._lock:
            return {
                "sessions": len(self._sessions),
                "events": sum(len(s.events) for s in self._sessions.values()),
                "bytes": sum(s.bytes for s in self._sessions.values()),
                "subscribers": sum(len(s.subs) for s in self._sessions.values()),
                "limits": dict(self.limits), **self.stats,
            }

    def has_session(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._sessions

    # ------------------------------------------------------------- hydrate
    def _received_at(self, ev: dict) -> float:
        p = ev.get("payload")
        value = p.get("_received_at") if isinstance(p, dict) else None
        if _finite(value):
            return min(value, self._clock())
        for key in ("ingest_timestamp", "source_timestamp"):
            raw = _iso_of(ev.get(key))
            if raw:
                try:
                    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    return min(dt.replace(tzinfo=dt.tzinfo or UTC).timestamp(), self._clock())
                except (ValueError, OverflowError, OSError):
                    pass
        return self._clock()

    def _replay_order(self, ev: dict) -> tuple:
        p = ev.get("payload")
        seq = p.get("_sequence") if isinstance(p, dict) else None
        if not _finite(seq):
            seq = ev.get("sequence")
        return self._received_at(ev), seq if _finite(seq) else 0

    # --- replay snapshots ---------------------------------------------------
    def snapshot_fingerprint(self) -> str:
        """Everything besides the events that decides what replay produces. A different value means the snapshot
        was built under other limits, roles, redaction rules or fold version and must not be reused."""
        import hashlib
        import json
        doc = {"version": SNAPSHOT_VERSION, "limits": self.limits, "min_reasoning": self._min_reasoning,
               "min_sensitive": self._min_sensitive, "store_reasoning": self.store_reasoning,
               "redaction": rules_fingerprint(), "fold_version": FOLD_VERSION}
        return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()

    @property
    def replay_watermark(self) -> int:
        """Largest fabric sequence among the events hydrate() consumed (-1 = none)."""
        return self._replay_watermark

    @property
    def replay_count(self) -> int:
        return self._replay_count

    def export_state(self) -> dict:
        """JSON-safe copy of what replay built. Only call on a store fed by hydrate(): a live store also holds
        kinds that are deliberately not durable (reasoning), and those must never reach a snapshot."""
        import copy
        with self._lock:
            sessions = []
            for sess in self._sessions.values():
                sessions.append({
                    "session_id": sess.session_id,
                    "events": copy.deepcopy(list(sess.events)),
                    "bytes": sess.bytes, "next_seq": sess.next_seq, "rev": sess.rev,
                    "dropped_ring": sess.dropped_ring, "client_dropped": sess.client_dropped,
                    "seen": list(sess.seen), "capabilities": copy.deepcopy(sess.capabilities),
                    "assoc": copy.deepcopy(sess.assoc), "models": copy.deepcopy(list(sess.models)),
                    "usage_totals": dict(sess.usage_totals), "usage_latest": copy.deepcopy(sess.usage_latest),
                    "last_event": sess.last_event, "last_ingest": sess.last_ingest, "ended": sess.ended,
                    "prefs": copy.deepcopy(sess.prefs), "evicted_to": sess.evicted_to,
                    "tools": {cid: e["seq"] for cid, e in sess.tools.items()},
                    "tests": {rid: e["seq"] for rid, e in sess.tests.items()},
                })
            return {"version": SNAPSHOT_VERSION, "fingerprint": self.snapshot_fingerprint(),
                    "watermark": self._replay_watermark, "count": self._replay_count,
                    "key": list(self._replay_key) if self._replay_key is not None else None,
                    "global_evictions": self.global_evictions,
                    "oldest_recv": self._oldest_recv,
                    "global_prefs": copy.deepcopy(self._global_prefs), "stats": dict(self.stats),
                    "sessions": sessions}

    def load_state(self, state: dict) -> None:
        """Replace this store's projection with a snapshot. Raises :class:`SnapshotStale` and leaves the store
        untouched when the snapshot is unusable."""
        try:
            if state.get("version") != SNAPSHOT_VERSION:
                raise SnapshotStale("snapshot version differs")
            if state.get("fingerprint") != self.snapshot_fingerprint():
                raise SnapshotStale("limits, roles, redaction rules or fold version (FOLD_VERSION) changed since the snapshot")
            sessions: OrderedDict[str, _Session] = OrderedDict()
            for row in state["sessions"]:
                sess = _Session(row["session_id"])
                _check_association(row["assoc"])
                sess.events = deque(row["events"])
                for entry in sess.events:
                    if entry["kind"] == "association":
                        _check_association(entry["data"])
                    context = AdmissionContext.from_private(entry.get("admission"))
                    if "admission" not in entry or (entry["admission"] is not None and (
                            context is None or context.entity_id != sess.session_id)):
                        raise SnapshotStale("invalid private admission context")
                sess.by_seq = {e["seq"]: e for e in sess.events}
                sess.bytes, sess.next_seq, sess.rev = int(row["bytes"]), int(row["next_seq"]), int(row["rev"])
                sess.dropped_ring, sess.client_dropped = int(row["dropped_ring"]), int(row["client_dropped"])
                sess.seen = OrderedDict((k, True) for k in row["seen"])
                sess.capabilities, sess.assoc = row["capabilities"], dict(row["assoc"])
                sess.models = deque(row["models"], maxlen=20)
                sess.usage_totals = {k: int(v) for k, v in row["usage_totals"].items()}
                sess.usage_latest = row["usage_latest"]
                sess.last_event, sess.last_ingest, sess.ended = row["last_event"], row["last_ingest"], bool(row["ended"])
                sess.prefs, sess.evicted_to = dict(row["prefs"]), int(row["evicted_to"])
                sess.tools = {cid: sess.by_seq[seq] for cid, seq in row["tools"].items()}   # KeyError = corrupt
                sess.tests = {rid: sess.by_seq[seq] for rid, seq in row["tests"].items()}
                sessions[sess.session_id] = sess
            key = state.get("key")
            global_evictions = int(state["global_evictions"])
            oldest_recv = None if state["oldest_recv"] is None else float(state["oldest_recv"])
            watermark, count = int(state["watermark"]), int(state["count"])
            global_prefs, stats = dict(state["global_prefs"]), dict(state["stats"])
        except SnapshotStale:
            raise
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise SnapshotStale(f"snapshot is malformed ({type(exc).__name__}: {exc})") from exc
        with self._ingest_lock, self._lock:
            self._sessions, self._global_prefs, self.stats = sessions, global_prefs, {**self.stats, **stats}
            self._total_bytes = None
            self._replay_key = tuple(key) if key is not None else None
            self.global_evictions, self._oldest_recv = global_evictions, oldest_recv
            self._replay_watermark, self._replay_count = watermark, count
            self.sweep()          # retention is relative to now, exactly as a full replay at this moment would apply it

    def reset_replay(self) -> None:
        """Back to an empty projection, for a boot that decided not to trust a snapshot."""
        with self._ingest_lock, self._lock:
            self._sessions = OrderedDict()
            self._total_bytes = None
            self._global_prefs = {}
            self.stats = {"accepted": 0, "duplicates": 0, "rejected": 0, "evicted_events": 0, "evicted_sessions": 0}
            self._replay_key, self._replay_watermark, self._replay_count = None, -1, 0
            self.global_evictions, self._oldest_recv = 0, None

    def clock_sensitive(self) -> str | None:
        """Why this store's content could differ from a full replay run at the current clock, else None.

        A snapshot is a fold at the time it was written. Retention drops events relative to now, so a replay run later
        drops events the snapshot kept (and counts them differently); a whole-session eviction picks its victims by what
        retention had left. Both are exact only when retention can drop nothing: no event older than the shortest
        retention in force, and no session ever evicted."""
        if self.global_evictions:
            return f"{self.global_evictions} sessions were evicted for the session or byte limit"
        if self._oldest_recv is None:
            return None
        hours = min([self.limits["retention_hours"], DEFAULT_PREFS["retention_hours"],
                     *(p["retention_hours"] for p in (self._global_prefs, *(s.prefs for s in self._sessions.values()))
                       if "retention_hours" in p)])
        if self._oldest_recv < self._clock() - hours * 3600:
            return f"events older than the {hours}h retention exist"
        return None

    def hydrate_delta(self, events: list[dict]) -> int:
        """Replay events that came AFTER the loaded snapshot. Equivalent to a full replay only when none of them
        orders before what the snapshot already consumed, so anything else is refused."""
        if events and self._replay_key is not None and min(self._replay_order(e) for e in events) < self._replay_key:
            raise SnapshotStale("an event orders before the snapshot's cursor")
        return self.hydrate(events)

    def hydrate(self, events: list[dict]) -> int:
        """Restore bounded capture and summaries in original receive/mutation order."""
        keys = [self._replay_order(ev) for ev in events]      # once per event: the sort, the cursor and the receive time
        n = 0
        for i in sorted(range(len(events)), key=keys.__getitem__):
            ev, key = events[i], keys[i]
            if self._replay_key is None or key > self._replay_key:
                self._replay_key = key
            fabric_seq = ev.get("sequence")
            if isinstance(fabric_seq, int) and fabric_seq > self._replay_watermark:
                self._replay_watermark = fabric_seq
            self._replay_count += 1
            if self._oldest_recv is None or key[0] < self._oldest_recv:
                self._oldest_recv = key[0]
            p = ev.get("payload") or {}
            if not isinstance(p, dict):
                continue
            sid = ev.get("entity_id")
            et = ev.get("event_type", "")
            try:
                if et == "inspector.preferences":
                    self.set_prefs(p.get("prefs") or {}, None if p.get("scope") == "global" else sid,
                                   persist=False)
                elif isinstance(et, str) and et.startswith("inspector.") and p.get("kind") in DURABLE_KINDS:
                    if p["kind"] == "message" and p.get("role") not in ("user", "assistant"):
                        continue
                    with self._ingest_lock, self._lock:
                        before_seq = (self._sessions[sid].next_seq
                                      if isinstance(sid, str) and sid in self._sessions else 0)
                        result = self.ingest(sid, {**p, "ts": _iso_of(ev.get("source_timestamp")),
                                                  **({"phase": "end"} if p["kind"] == "test" else {})},
                                             persist=False,
                                             admission=_replayed_admission(p, sid))
                        if not result["accepted"]:
                            continue
                        sess = self._sessions[sid]
                        # Replay keeps the server receive clock, never the untrusted source time.
                        recv = key[0]
                        # Mutated tools retain their original creation age, even
                        # with newer messages behind them. Flags are sanitized above.
                        if sess.events and sess.next_seq > before_seq:
                            sess.events[-1]["recv"] = recv
                        sess.last_event = recv
                        self._enforce(sess)
                else:
                    continue
                n += 1
            except (ValueError, KeyError):
                continue
        return n


def _iso_of(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return value if isinstance(value, str) else None
