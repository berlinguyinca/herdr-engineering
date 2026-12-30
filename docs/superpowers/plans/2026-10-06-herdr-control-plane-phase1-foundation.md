# HerdR Control Plane — Phase 1 (Foundation) Implementation Plan

> Historical design. Retired examples and routes have been removed from this copy. [Original document](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md). The interface sketches below show selected parameters only. Use the linked originals for the complete signatures and migration SQL.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stand up the durable foundation of the `dev.lan` control plane: PostgreSQL schema + migrations, RustFS object store client, stable entity IDs, an ordered/idempotent event protocol, session/service models, state snapshots, the artifact model, and a background-worker scaffold — as a new `herdr_engineering/control_plane/` subpackage in the existing `herdr-engineering` repo.

**Architecture:** A new Python subpackage (`herdr_engineering/control_plane/`) with small, focused modules. PostgreSQL is the store of structured state; RustFS (S3-compatible) is the store of artifact bytes; a versioned SQL migration runner brings the schema up from day one. All modules are designed around dependency injection so tests run against in-memory/fake doubles — no live Postgres or RustFS needed in CI. Compose integration (adding `postgres` + `rustfs` + `control-plane-worker` services to `deploy/fabric-stack/compose.yaml`) is included but the live stack is **not** torn down.

**Tech Stack:** Python 3.12, `asyncpg` (Postgres), `boto3` (S3/RustFS), stdlib (no web framework this phase). New deps: `asyncpg>=0.29`, `boto3>=1.34`.

**Spec:** `docs/specs/0190-herdr-control-plane-program.md` (roadmap) and the user-supplied 116-section control-plane spec (§4, §49–58, §90, §95, §108, §114, §115).

## Global Constraints

- No SQLite anywhere. No large binaries in PostgreSQL (bytes go to RustFS).
- No Redis/NATS/Kafka. Prefer existing HerdR fabric/event mechanisms.
- Identity is stable; location is dynamic. Never identify entities by hostname, PID, container ID, filesystem path, or Slurm job ID.
- Events: globally-unique `event_id`, `schema_version`, `source_timestamp` + `ingest_timestamp` (UTC), `entity_type/id`, optional `session_id`, `sequence`, `event_type`, `payload`. Idempotent ingestion. Deterministic ordering per logical stream.
- Artifacts: `artifact_id` is the application identity; RustFS key is content-addressed `sha256/ab/cd/<full-sha256>`; canonical bucket `herdr-artifacts`; SHA-256 integrity verified before `available`.
- Do not expose permanent RustFS/S3 credentials to agents (Phase 8 concern; Phase 1 just keeps them out of model/event payloads).
- Do not delete entities on lost connectivity (lease/heartbeat semantics, `healthy|degraded|unavailable|unknown` + reason).
- Migrations from day one. UTC time. Versioned API prefix `/api/v1/...` reserved for Phase 3.
- Follow repo conventions: `ruff` clean (line-length 100), `pytest` in `tests/`, no SQLite, `from __future__ import annotations`, type hints, `docs/specs/` numbering (this is 0190).

---

## File Structure

[Original sample, lines 29–56](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L29-L56). This example used a retired data model.

`control_plane` modules never import one another's internals except through
the `interfaces` documented in each task below; tests use fakes.

---

### Task 1: Package scaffolding, dependencies, config

**Files:**
- Modify: `pyproject.toml` (add `asyncpg>=0.29`, `boto3>=1.34`)
- Create: `herdr_engineering/control_plane/__init__.py`
- Create: `herdr_engineering/control_plane/db.py`
- Test: `tests/control_plane/test_db.py` (config + dsn parsing only)

**Interfaces:**
- Produces: `control_plane/db.py` exposes `control_plane_config(cfg: dict) -> dict` returning a normalized `{"postgres_dsn": str, "rustfs_endpoint": str, "rustfs_bucket": str, "rustfs_region": str}` with sensible defaults.

- [ ] **Step 1: Write the failing test**

```python
# tests/control_plane/test_db.py
from herdr_engineering.control_plane import db

def test_control_plane_config_defaults():
    c = db.control_plane_config({})
    assert c["postgres_dsn"].startswith("postgresql://")
    assert c["rustfs_bucket"] == "herdr-artifacts"
    assert c["rustfs_region"] == "us-east-1"

def test_control_plane_config_overrides():
    c = db.control_plane_config({"control_plane": {
        "postgres_dsn": "postgresql://x:y@h:5432/db",
        "rustfs_endpoint": "http://127.0.0.1:9000",
        "rustfs_bucket": "artifacts",
    }})
    assert c["postgres_dsn"] == "postgresql://x:y@h:5432/db"
    assert c["rustfs_endpoint"] == "http://127.0.0.1:9000"
    assert c["rustfs_bucket"] == "artifacts"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /home/user/IdeaProjects/herdr-engineering && .venv/bin/python -m pytest tests/control_plane/test_db.py -q`
Expected: FAIL (`ModuleNotFoundError: No module named 'herdr_engineering.control_plane'`).

- [ ] **Step 3: Implement**

```python
# herdr_engineering/control_plane/__init__.py
__version__ = "0.1.0"
```

```python
# herdr_engineering/control_plane/db.py
"""Control-plane configuration normalization."""
from __future__ import annotations
from typing import Any

_DEFAULTS = {
    "postgres_dsn": "postgresql://herdr:herdr@127.0.0.1:5432/herdr",
    "rustfs_endpoint": "http://127.0.0.1:9000",
    "rustfs_bucket": "herdr-artifacts",
    "rustfs_region": "us-east-1",
}


def control_plane_config(cfg: dict[str, Any]) -> dict[str, str]:
    """Return normalized control-plane settings from a config dict."""
    cp = cfg.get("control_plane") or {}
    out = dict(_DEFAULTS)
    for key in _DEFAULTS:
        if key in cp and cp[key]:
            out[key] = str(cp[key])
    return out
```

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/control_plane/test_db.py -q`
Expected: PASS (2 passed).

- [ ] **Step 5: Commit**

```bash
git add pyproject.toml herdr_engineering/control_plane/ tests/control_plane/test_db.py
git commit -m "feat(control-plane): scaffold package, deps, and config normalization"
```

---

### Task 2: Stable entity IDs

**Files:**
- Create: `herdr_engineering/control_plane/ids.py`
- Test: `tests/control_plane/test_ids.py`

**Interfaces:**
- `new_id(kind: str) -> str` — returns `f"{kind}_{ulid}"` (26-char Crockford-base32 ULID, lowercase, sortable by time). `kind` in `{"session","service","artifact","host","agent","plan","worktree"}`.
- `is_valid_id(candidate: str, kind: str) -> bool` — checks the `kind_` prefix and a 26-char lowercase `[0-9a-z]` suffix.

- [ ] **Step 1: Write the failing test**

[Original sample, lines 159–182](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L159-L182). This example used a retired data model.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/control_plane/test_ids.py -q`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement**

[Original sample, lines 191–234](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L191-L234). This example used a retired data model.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/control_plane/test_ids.py -q`
Expected: PASS (4 passed).

- [ ] **Step 5: Commit**

```bash
git add herdr_engineering/control_plane/ids.py tests/control_plane/test_ids.py
git commit -m "feat(control-plane): stable time-ordered entity IDs"
```

---

### Task 3: Versioned SQL migration runner

**Files:**
- Create: `herdr_engineering/control_plane/db.py` (append)
- Test: `tests/control_plane/test_db.py` (append)

**Interfaces:**
- `class Migrator` with `__init__(self, conn: Any)` where `conn` is any object exposing `async execute(sql, *args)` and `async fetch(sql, *args) -> list[dict]` (a real `asyncpg.Connection` or a fake).
- `async Migrator.ensure_schema()` — creates `schema_migrations(version text primary key, applied_at timestamptz)` if absent.
- `async Migrator.applied() -> list[str]` — returns applied versions ascending.
- `async Migrator.apply(migrations_dir: str) -> list[str]` — applies each `NNNN_*.sql` file not yet applied, in filename order, recording each in `schema_migrations`; returns the applied version list. Uses a single transaction per file.

- [ ] **Step 1: Write the failing test**

```python
# tests/control_plane/test_db.py (append)
import asyncio

class _FakeConn:
    def __init__(self): self.log = []
    async def execute(self, sql, *a):
        self.log.append(("exec", sql, a))
    async def fetch(self, sql, *a):
        if "schema_migrations" in sql and "select" in sql:
            return [{"version": v} for v in self._applied]
        return []
    async def fetchrow(self, sql, *a): return None

def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)

def test_migrator_applies_in_order_and_skips_applied(tmp_path):
    mdir = tmp_path / "m"
    mdir.mkdir()
    (mdir / "0001_a.sql").write_text("CREATE TABLE a (id int);")
    (mdir / "0002_b.sql").write_text("CREATE TABLE b (id int);")
    fc = _FakeConn(); fc._applied = ["0001_a.sql"]
    mig = db.Migrator(fc)
    done = _run(mig.apply(str(mdir)))
    assert done == ["0002_b.sql"]
    # schema created, migration recorded, files applied in order
    sqls = [s for k, s, _ in fc.log if k == "exec"]
    assert any("schema_migrations" in s for s in sqls)
    assert any("0002_b.sql" in s for s in sqls)
    assert not any("0001_a.sql" in s for s in sqls)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/control_plane/test_db.py::test_migrator_applies_in_order_and_skips_applied -q`
Expected: FAIL (`AttributeError: module '...db' has no attribute 'Migrator'`).

- [ ] **Step 3: Implement**

```python
# herdr_engineering/control_plane/db.py (append)
import os
from pathlib import Path

class Migrator:
    def __init__(self, conn: Any):
        self._conn = conn

    async def ensure_schema(self) -> None:
        await self._conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "  version text PRIMARY KEY,"
            "  applied_at timestamptz NOT NULL DEFAULT now()"
            ")"
        )

    async def applied(self) -> list[str]:
        rows = await self._conn.fetch(
            "SELECT version FROM schema_migrations ORDER BY version"
        )
        return [r["version"] for r in rows]

    async def apply(self, migrations_dir: str) -> list[str]:
        await self.ensure_schema()
        already = set(await self.applied())
        files = sorted(p.name for p in Path(migrations_dir).glob("*.sql"))
        applied: list[str] = []
        for name in files:
            if name in already:
                continue
            sql = Path(migrations_dir, name).read_text(encoding="utf-8")
            await self._conn.execute("BEGIN")
            try:
                await self._conn.execute(sql)
                await self._conn.execute(
                    "INSERT INTO schema_migrations (version) VALUES ($1)", name
                )
                await self._conn.execute("COMMIT")
            except Exception:
                await self._conn.execute("ROLLBACK")
                raise
            applied.append(name)
        return applied
```

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/control_plane/test_db.py -q`
Expected: PASS (3 passed).

- [ ] **Step 5: Commit**

```bash
git add herdr_engineering/control_plane/db.py tests/control_plane/test_db.py
git commit -m "feat(control-plane): versioned SQL migration runner"
```

---

### Task 4: Phase-1 schema migration

**Files:**
- Create: `deploy/control-plane/migrations/0001_control_plane.sql`
- Test: `tests/control_plane/test_db.py` (append — DDL sanity: every Spec §53 table name present)

**Interfaces:**
- Produces the DDL that later tasks' stores query. Table names (Spec §53): `hosts`, `host_samples`, `plans`, `plan_revisions`, `sessions`, `session_events`, `agents`, `agent_runs`, `services`, `service_events`, `artifacts`, `artifact_bindings`, `artifact_materializations`, `token_usage`, `resource_usage`, `test_runs`, `test_results`, `reviews`, `review_findings`, `pull_requests`, `audit_events`, `fabric_events`, `state_snapshots`.

- [ ] **Step 1: Write the failing test**

[Original sample, lines 375–398](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L375-L398). This example used a retired data model.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/control_plane/test_db.py::test_phase1_schema_contains_all_spec_tables -q`
Expected: FAIL (`FileNotFoundError`).

- [ ] **Step 3: Implement the migration SQL** — create every table with stable-ID PKs (`text`), JSONB payloads where appropriate, FKs, and indexes on `session_id`, `host_id`, `event_type`, `timestamp`, `status`, `repository`. Representative core tables:

[Original sample, lines 407–753](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L407-L753). This example used a retired data model.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/control_plane/test_db.py -q`
Expected: PASS (5 passed).

- [ ] **Step 5: Commit**

```bash
git add deploy/control-plane/migrations/0001_control_plane.sql tests/control_plane/test_db.py
git commit -m "feat(control-plane): Phase-1 schema (Spec §53 tables, indexes)"
```

---

### Task 5: Event envelope, sequencing, idempotent ingestion

**Files:**
- Create: `herdr_engineering/control_plane/events.py`
- Test: `tests/control_plane/test_events.py`

**Interfaces:**
- `class Event` — frozen dataclass: `event_id`, `schema_version: int = 1`, `source_timestamp: datetime`, `ingest_timestamp: datetime`, `entity_type`, `entity_id`, `session_id: str|None`, `sequence: int`, `event_type`, `payload: dict`.
- `make_event(entity_type, entity_id, event_type, *, payload=None, session_id=None, source=None) -> Event` — fills ids/timestamps/sequence=0 (sequence assigned by store).
- `class EventStore` with `__init__(self, conn: Any, *, table: str = "fabric_events")`.
  - `async next_sequence(entity_type: str, entity_id: str) -> int` — returns next sequence for the logical stream (max+1).
  - `async append(event: Event) -> bool` — INSERT; returns `False` if a row with that `event_id` already exists (idempotent), else `True`.
  - `async read_stream(entity_type: str, entity_id: str, after: int = 0) -> list[Event]` — ordered by `sequence`, skipping `<= after`.
- `class StreamKey` helper: `stream_key(entity_type, entity_id) -> str`.

- [ ] **Step 1: Write the failing test**

[Original sample, lines 786–839](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L786-L839). This example used a retired data model.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/control_plane/test_events.py -q`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement**

[Original sample, lines 848–958](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L848-L958). This example used a retired data model.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/control_plane/test_events.py -q`
Expected: PASS (3 passed).

- [ ] **Step 5: Commit**

```bash
git add herdr_engineering/control_plane/events.py tests/control_plane/test_events.py
git commit -m "feat(control-plane): ordered, idempotent event ingestion"
```

---

### Task 6: Session / Service stores

**Files:**
- Create: `herdr_engineering/control_plane/models.py`
- Test: `tests/control_plane/test_models.py`

**Interfaces:**
- [Original parent store contract](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L981) (retired).
- `class SessionStore(conn)` — `async create(*, title=None, agent_role=None, model=None, host_id=None) -> str`; `async get(session_id) -> dict|None`; `async list(status=None) -> list[dict]`; `async touch(session_id) -> None` (updates `last_activity`).
- `class ServiceStore(conn)` — `async register(*, service_name, host_id, port, route=None, session_id=None, owner=None, purpose=None) -> str`; `async get(service_id) -> dict|None`; `async list(host_id=None) -> list[dict]`; `async update_health(service_id, health) -> None`; `async mark_stopped(service_id) -> None`.
- All stores accept a `conn` fake with `async fetchrow(sql,*a)->dict|None`, `async fetch(sql,*a)->list[dict]`, `async execute(sql,*a)`. Fakes record inserts/updates in-memory.

- [ ] **Step 1: Write the failing test**

[Original sample, lines 988–1043](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L988-L1043). This example used a retired data model.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/control_plane/test_models.py -q`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement** — each store is a thin parameterized-SQL accessor using `ids.new_id`, `fetchrow`/`fetch`/`execute`, with stable-ID PKs. Full implementation:

[Original sample, lines 1052–1154](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L1052-L1154). This example used a retired data model.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/control_plane/test_models.py -q`
Expected: PASS (2 passed).

- [ ] **Step 5: Commit**

[Original sample, lines 1163–1166](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L1163-L1166). This example used a retired data model.

---

### Task 7: State snapshots + replay-after

**Files:**
- Create: `herdr_engineering/control_plane/snapshots.py`
- Test: `tests/control_plane/test_snapshots.py`

**Interfaces:**
- `class SnapshotStore(conn)`:
  - `async save(entity_kind: str, entity_id: str, state: dict, sequence: int) -> None` — upsert into `state_snapshots` (replace if same `sequence`, else insert).
  - `async load_latest(entity_kind: str, entity_id: str) -> tuple[dict, int] | None` — returns `(state, sequence)` of the max-`sequence` snapshot for that entity.
  - `async replay(entity_kind, entity_id, event_store, after: int) -> list[Event]` — convenience: delegates to `event_store.read_stream(entity_kind, entity_id, after=after)`.
- `async recover(entity_kind, entity_id, snapshot_store, event_store) -> dict` — loads latest snapshot, replays later events, folds each `Event.payload` over the state, returns final state.

- [ ] **Step 1: Write the failing test**

[Original sample, lines 1185–1233](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L1185-L1233). This example used a retired data model.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/control_plane/test_snapshots.py -q`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement**

```python
# herdr_engineering/control_plane/snapshots.py
"""State snapshots + replay-after (Spec §55)."""
from __future__ import annotations
from typing import Any


class SnapshotStore:
    def __init__(self, conn: Any):
        self._conn = conn

    async def save(self, entity_kind: str, entity_id: str,
                   state: dict[str, Any], sequence: int) -> None:
        await self._conn.execute(
            "INSERT INTO state_snapshots (entity_kind, entity_id, sequence, state) "
            "VALUES ($1,$2,$3,$4) "
            "ON CONFLICT (entity_kind, entity_id, sequence) "
            "DO UPDATE SET state=EXCLUDED.state, created_at=now()",
            entity_kind, entity_id, sequence, state)

    async def load_latest(self, entity_kind: str, entity_id: str):
        row = await self._conn.fetchrow(
            "SELECT state, sequence FROM state_snapshots "
            "WHERE entity_kind=$1 AND entity_id=$2 "
            "ORDER BY sequence DESC LIMIT 1", entity_kind, entity_id)
        if row is None:
            return None
        return (row["state"], row["sequence"])

    async def replay(self, entity_kind: str, entity_id: str,
                     event_store: Any, after: int = 0):
        return await event_store.read_stream(entity_kind, entity_id, after=after)


async def recover(entity_kind: str, entity_id: str,
                  snapshot_store: SnapshotStore, event_store: Any) -> dict[str, Any]:
    """Load latest snapshot, replay later events, fold payloads over state."""
    loaded = await snapshot_store.load_latest(entity_kind, entity_id)
    state: dict[str, Any] = {}
    after = 0
    if loaded is not None:
        state, after = loaded
    for event in await snapshot_store.replay(entity_kind, entity_id, event_store, after=after):
        for key, value in event.payload.items():
            state[key] = value
    return state
```

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/control_plane/test_snapshots.py -q`
Expected: PASS (2 passed).

- [ ] **Step 5: Commit**

```bash
git add herdr_engineering/control_plane/snapshots.py tests/control_plane/test_snapshots.py
git commit -m "feat(control-plane): state snapshots + replay-after recovery"
```

---

### Task 8: RustFS content-addressed client

**Files:**
- Create: `herdr_engineering/control_plane/rustfs.py`
- Test: `tests/control_plane/test_rustfs.py`

**Interfaces:**
- `content_key(data: bytes) -> str` — returns `f"sha256/{hex[0:2]}/{hex[2:4]}/{hex}"` (content-addressed, Spec §57).
- `class RustFSClient` with `__init__(self, *, endpoint: str, bucket: str, region: str = "us-east-1", s3: Any | None = None, sha: Any = hashlib.sha256)`:
  - `put(data: bytes) -> tuple[str, str]` — computes sha256, `put_object(Bucket, Key=content_key, Body=data)`, returns `(content_key, sha256_hex)`.
  - `get(content_key: str, expected_sha256: str) -> bytes` — `get_object` body; raises `IntegrityError` if `sha256(body) != expected_sha256` (Spec §69).
  - `head(content_key: str) -> bool` — exists check.
  - `delete(content_key: str) -> None`.
- `class IntegrityError(Exception)`.
- Tests use a fake `s3` recording `put_object`/`get_object`/`head_object`/`delete_object`.

- [ ] **Step 1: Write the failing test**

```python
# tests/control_plane/test_rustfs.py
import hashlib
from herdr_engineering.control_plane import rustfs

class _FakeS3:
    def __init__(self): self.objects = {}; self.calls = []
    def put_object(self, *, Bucket, Key, Body):
        self.calls.append(("put", Key)); self.objects[Key] = Body
    def get_object(self, *, Bucket, Key):
        self.calls.append(("get", Key))
        if Key not in self.objects: raise KeyError(Key)
        return {"Body": self.objects[Key]}
    def head_object(self, *, Bucket, Key):
        self.calls.append(("head", Key)); return Key in self.objects
    def delete_object(self, *, Bucket, Key):
        self.calls.append(("del", Key)); self.objects.pop(Key, None)

def _client():
    return rustfs.RustFSClient(endpoint="http://x", bucket="herdr-artifacts", s3=_FakeS3())

def test_content_key_layout():
    data = b"hello"
    hex_ = hashlib.sha256(data).hexdigest()
    assert rustfs.content_key(data) == f"sha256/{hex_[:2]}/{hex_[2:4]}/{hex_}"

def test_put_get_roundtrip_and_integrity():
    c = _client(); data = b"payload-bytes"
    key, sha = c.put(data)
    assert c.get(key, sha) == data
    assert c.head(key) is True

def test_get_rejects_corruption():
    c = _client(); data = b"payload-bytes"
    key, _ = c.put(data)
    c._s3.objects[key] = b"tampered"  # corrupt after store
    try:
        c.get(key, hashlib.sha256(data).hexdigest())
        raise AssertionError("expected IntegrityError")
    except rustfs.IntegrityError:
        pass
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/control_plane/test_rustfs.py -q`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement**

```python
# herdr_engineering/control_plane/rustfs.py
"""RustFS / S3 content-addressed object store client (Spec §56-57, §69)."""
from __future__ import annotations
import hashlib
from typing import Any


class IntegrityError(Exception):
    """SHA-256 verification failed for an object retrieved from RustFS."""


def content_key(data: bytes) -> str:
    hex_ = hashlib.sha256(data).hexdigest()
    return f"sha256/{hex_[:2]}/{hex_[2:4]}/{hex_}"


class RustFSClient:
    """Thin S3-compatible client over RustFS. ``s3`` is a boto3 client or fake."""

    def __init__(self, *, endpoint: str, bucket: str,
                 region: str = "us-east-1", s3: Any | None = None,
                 sha: Any = hashlib.sha256):
        self._bucket = bucket
        self._sha = sha
        if s3 is not None:
            self._s3 = s3
        else:
            import boto3
            self._s3 = boto3.client(
                "s3", endpoint_url=endpoint,
                region_name=region,
                aws_access_key_id="herdr", aws_secret_access_key="herdr",
            )

    def put(self, data: bytes) -> tuple[str, str]:
        digest = self._sha(data).hexdigest()
        key = f"sha256/{digest[:2]}/{digest[2:4]}/{digest}"
        self._s3.put_object(Bucket=self._bucket, Key=key, Body=data)
        return key, digest

    def get(self, content_key: str, expected_sha256: str) -> bytes:
        body = self._s3.get_object(Bucket=self._bucket, Key=content_key)["Body"]
        data = body.read() if hasattr(body, "read") else bytes(body)
        if self._sha(data).hexdigest() != expected_sha256:
            raise IntegrityError(f"sha256 mismatch for {content_key}")
        return data

    def head(self, content_key: str) -> bool:
        try:
            self._s3.head_object(Bucket=self._bucket, Key=content_key)
            return True
        except Exception:
            return False

    def delete(self, content_key: str) -> None:
        self._s3.delete_object(Bucket=self._bucket, Key=content_key)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/control_plane/test_rustfs.py -q`
Expected: PASS (3 passed).

- [ ] **Step 5: Commit**

```bash
git add herdr_engineering/control_plane/rustfs.py tests/control_plane/test_rustfs.py
git commit -m "feat(control-plane): content-addressed RustFS client with integrity"
```

---

### Task 9: Artifact model + bindings + materialization

**Files:**
- Create: `herdr_engineering/control_plane/artifacts.py`
- Test: `tests/control_plane/test_artifacts.py`

**Interfaces:**
- `class ArtifactStore(conn, rustfs)`:
  - `async register(*, original_filename, mime_type, data: bytes, artifact_type="other", created_by=None, session_id=None, retention_class="temporary") -> str` — puts bytes to RustFS (content-addressed), inserts artifact row with `storage_key`, `sha256`, `size_bytes`, status `verifying`→`available`.
  - `async get(artifact_id) -> dict|None`
  - `async download(artifact_id) -> bytes` — reads `storage_key`, verifies sha256, raises `IntegrityError` on mismatch.
  - `async attach(artifact_id, *, session_id=None, stage=None, created_by=None) -> int` — insert into `artifact_bindings`.
  - `async materialize(artifact_id, host_id, session_id=None, local_path=None, verified=False) -> int` — insert into `artifact_materializations`.
  - `async mark_available(artifact_id) -> None`.
- `class ArtifactError(Exception)`.

- [ ] **Step 1: Write the failing test**

```python
# tests/control_plane/test_artifacts.py
import asyncio, hashlib
from herdr_engineering.control_plane import artifacts, rustfs as rustfs_mod

class _FakeS3:
    def __init__(self): self.objects = {}
    def put_object(self, *, Bucket, Key, Body): self.objects[Key] = Body
    def get_object(self, *, Bucket, Key):
        return {"Body": self.objects.get(Key, b"")}
    def head_object(self, *, Bucket, Key): return Key in self.objects
    def delete_object(self, *, Bucket, Key): self.objects.pop(Key, None)

class _Conn:
    def __init__(self): self.art = {}; self.bindings = []; self.mats = []
    async def execute(self, sql, *a):
        if "INSERT INTO artifacts" in sql:
            self.art[a[0]] = dict(artifact_id=a[0], original_filename=a[1])
        elif "INSERT INTO artifact_bindings" in sql:
            self.bindings.append(a)
        elif "INSERT INTO artifact_materializations" in sql:
            self.mats.append(a)
        elif "UPDATE artifacts SET status" in sql:
            self.art[a[0]] = {**self.art[a[0]], "status": a[1]}
        return 1
    async def fetchrow(self, sql, *a):
        return self.art.get(a[0])
    async def fetch(self, sql, *a): return list(self.art.values())

def _run(coro): return asyncio.get_event_loop().run_until_complete(coro)
def _store():
    rf = rustfs_mod.RustFSClient(endpoint="http://x", bucket="b", s3=_FakeS3())
    return artifacts.ArtifactStore(_Conn(), rf), rf

def test_register_makes_available_with_metadata():
    store, rf = _store()
    aid = _run(store.register(original_filename="shot.png", mime_type="image/png",
                              data=b"PNG", artifact_type="screenshot"))
    assert aid.startswith("artifact_")
    row = _run(store.get(aid))
    assert row["status"] == "available" and row["size_bytes"] == 3
    assert row["storage_key"].startswith("sha256/")
    assert _run(store.download(aid)) == b"PNG"

def test_download_rejects_tampered_bytes():
    store, rf = _store()
    aid = _run(store.register(original_filename="a.txt", mime_type="text/plain", data=b"safe"))
    rf._s3.objects[rf._s3.objects and list(rf._s3.objects.keys())[0]] = b"evil"
    try:
        _run(store.download(aid)); raise AssertionError("expected IntegrityError")
    except artifacts.IntegrityError:
        pass
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/control_plane/test_artifacts.py -q`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement**

[Original sample, lines 1524–1597](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L1524-L1597). This example used a retired data model.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/control_plane/test_artifacts.py -q`
Expected: PASS (2 passed).

- [ ] **Step 5: Commit**

```bash
git add herdr_engineering/control_plane/artifacts.py tests/control_plane/test_artifacts.py
git commit -m "feat(control-plane): artifact model, bindings, materialization"
```

---

### Task 10: Background worker scaffold

**Files:**
- Create: `herdr_engineering/control_plane/worker.py`
- Test: `tests/control_plane/test_worker.py`

**Interfaces:**
- `async def run_one_pass(conn, *, session_store=None, service_store=None, snapshot_store=None, artifact_store=None) -> dict` — performs one bounded reconciliation pass:
  - **stale leases**: services with `last_seen` older than `lease_ttl` (default 90s) and not stopped → `update_health(service_id, "unavailable")` (never delete).
  - **host health**: hosts with `last_heartbeat` older than `host_ttl` (default 300s) → mark `unavailable` (never delete).
  - **snapshots**: the [original worker design](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L1620-L1625) saved each active parent record and its latest event sequence. That parent model is retired.
  - **artifact GC**: delete RustFS objects whose `retention_class` is `temporary` and that have no bindings and are older than `artifact_ttl` (default 3600s) — reference/reachability-based (Spec §72).
  - returns a summary dict of what it did.
- `async def run_worker(conn, *, interval: float = 30.0, stop: asyncio.Event | None = None, **stores) -> None` — infinite loop calling `run_one_pass`, sleeping `interval`, bounded (never raises out; logs and continues), exits when `stop` set.
- Stores are the classes from `models.py` / `snapshots.py` / `artifacts.py`, each defaulting to a no-op if not supplied (so `run_one_pass` is testable with a subset).

- [ ] **Step 1: Write the failing test**

[Original sample, lines 1631–1672](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L1631-L1672). This example used a retired data model.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/control_plane/test_worker.py -q`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement**

[Original sample, lines 1681–1764](https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md#L1681-L1764). This example used a retired data model.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/control_plane/test_worker.py -q`
Expected: PASS (2 passed).

- [ ] **Step 5: Commit**

```bash
git add herdr_engineering/control_plane/worker.py tests/control_plane/test_worker.py
git commit -m "feat(control-plane): bounded background worker scaffold"
```

---

### Task 11: Compose integration + full-suite validation + docs

**Files:**
- Modify: `deploy/fabric-stack/compose.yaml` (add `postgres`, `rustfs`, `control-plane-worker` services; keep `coredns`/`fabric-gateway`/`herdr-web` unchanged)
- Modify: `deploy/fabric-stack/README.md` (document new services + that the live stack is not torn down)
- Modify: `CHANGELOG.md`
- Test: full suite

**Interfaces:**
- New compose services (Phase 1 scaffolding; the live stack on bender is left untouched until an explicit deploy):
  - `postgres`: `postgres:16-alpine`, named volume `postgres-data`, healthcheck `pg_isready`.
  - `rustfs`: S3-compatible object store image serving `herdr-artifacts` on an internal port, named volume `rustfs-data`.
  - `control-plane-worker`: `herdr-engineering:0.1.0`, `network_mode: host`, runs `herdr-eng control-plane worker` (new CLI subcommand added in Task 10's commit), env DSN pointing at postgres.

- [ ] **Step 1: Add the new compose services** (append to `compose.yaml`)

```yaml
  postgres:
    image: postgres:16-alpine
    container_name: herdr-control-postgres
    restart: unless-stopped
    network_mode: host
    environment:
      POSTGRES_USER: herdr
      POSTGRES_PASSWORD: herdr
      POSTGRES_DB: herdr
    volumes:
      - postgres-data:/var/lib/postgresql/data
      - ../control-plane/migrations:/docker-entrypoint-initdb.d:ro
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U herdr"]
      interval: 10s
      timeout: 3s
      retries: 5

  rustfs:
    image: rustfs:latest
    container_name: herdr-control-rustfs
    restart: unless-stopped
    network_mode: host
    environment:
      RUSTFS_BUCKET: herdr-artifacts
    volumes:
      - rustfs-data:/data
    command: ["serve", "s3://:9000"]

  control-plane-worker:
    image: herdr-engineering:0.1.0
    container_name: herdr-control-plane-worker
    restart: unless-stopped
    network_mode: host
    depends_on:
      postgres:
        condition: service_healthy
    environment:
      HERDR_ENGINEERING_CONFIG: /app/config.yaml
    command: ["control-plane", "worker"]

volumes:
  herdr-state:
  postgres-data:
  rustfs-data:
```

- [ ] **Step 2: Add the `control-plane worker` CLI entrypoint** in `herdr_engineering/cli.py` (a thin subcommand calling `control_plane.worker.run_worker` against a configured DSN). Wire `control_plane_config` for the DSN.

- [ ] **Step 3: Run the full suite + ruff**

Run: `.venv/bin/python -m pytest -q` and `.venv/bin/ruff check herdr_engineering tests`
Expected: all tests pass (existing 136 + new ~24), ruff clean.

- [ ] **Step 4: Update `CHANGELOG.md`** with a Phase 1 entry, and `deploy/fabric-stack/README.md` noting the new services and that the live fleet stack was not torn down.

- [ ] **Step 5: Commit**

```bash
git add deploy/fabric-stack/compose.yaml deploy/fabric-stack/README.md \
        CHANGELOG.md herdr_engineering/cli.py
git commit -m "feat(control-plane): compose services + worker CLI entrypoint (Phase 1)"
```

- [ ] **Step 6: Push**

```bash
git push origin main
```

---

## Self-Review

**1. Spec coverage — Phase 1 scope.** Every Phase-1 requirement has a task:
- Docker Compose additions (postgres, rustfs, worker) → Task 11.
- PostgreSQL + migrations from day one, all §53 tables, JSONB/FK/indexes → Tasks 3, 4.
- Entity IDs (stable identity) → Task 2.
- Event envelope / sequencing / idempotent ingestion / UTC → Task 5.
- Session/service models + provenance → Task 6.
- State snapshots + replay-after → Task 7.
- RustFS content-addressed + integrity → Task 8.
- Artifact model / bindings / materialization → Task 9.
- Background worker (leases, health reconcile, snapshots, GC) → Task 10.

**2. Placeholder scan.** No TBD/TODO stubs in test or implementation code. The only intentional scaffold hook is `artifact_gc` in the worker, which is explicitly deferred to Phase 5 (documented, not a placeholder for a required behavior). The `rustfs` compose image tag is a placeholder pending validation — flagged as a known open item for the deploy task.

**3. Type consistency.** `new_id` returns `f"{kind}_<26-char>"`; `is_valid_id` validates the same shape — used consistently in Task 6 and Task 9 (`session_`, `service_`, `artifact_` prefixes). `RustFSClient.put` returns `(content_key, sha256_hex)` and `get(key, expected_sha256)` — Task 9 consumes them consistently. `EventStore.append` returns `bool`; `read_stream(after)` returns ordered `list[Event]`; `SnapshotStore.load_latest` returns `(state, sequence)`; `recover` folds `event.payload` keys over state — consistent across Tasks 5–7.

## Known open items (resolve in execution)
- **RustFS container image**: verify the exact `rustfs` image/tag and its S3 endpoint entrypoint before deploying (Task 11 Step 1). If RustFS has no maintained image, use a drop-in S3-compatible store (e.g. `minio/minio`) for Phase 1 and note the swap — the client is image-agnostic (boto3/S3).
- **CLI entrypoint for the worker** (Task 11 Step 2): the new subcommand must wire the DSN from `control_plane_config`; keep it consistent with the existing `cli.py` argparse pattern.

## Execution Handoff

Plan complete and saved to `docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md`. Two execution options:

**1. Subagent-Driven (recommended)** — I dispatch a fresh subagent per task, review between tasks, fast iteration.

**2. Inline Execution** — Execute tasks in this session using executing-plans, batch execution with checkpoints.

Which approach?
