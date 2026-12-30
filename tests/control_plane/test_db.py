import asyncio
import hashlib
from pathlib import Path

from herdr_engineering.control_plane import db

REQUIRED_TABLES = {
    "hosts", "host_samples",
    "plans", "plan_revisions", "sessions", "session_events", "agents", "agent_runs",
    "services", "service_events", "artifacts", "artifact_bindings",
    "artifact_materializations", "token_usage", "resource_usage", "test_runs",
    "test_results", "reviews", "review_findings", "pull_requests", "audit_events",
    "fabric_events", "state_snapshots",
}


_MIGRATION = Path(__file__).parents[2] / "deploy" / "control-plane" / "migrations" / "0001_control_plane.sql"


def test_phase1_schema_contains_all_spec_tables():
    sql = _MIGRATION.read_text()
    # Pin the complete immutable baseline, including historical tables.
    assert hashlib.sha256(_MIGRATION.read_bytes()).hexdigest() == "c0fe28ae8d78e3493000b3259deb75ff4117f0de74f2d102146b92f04c9d257d"
    for table in REQUIRED_TABLES:
        assert f"CREATE TABLE {table}" in sql, f"missing table {table}"


def test_phase1_schema_indexes_heavily_queried_fields():
    sql = _MIGRATION.read_text()
    assert "CREATE INDEX" in sql
    for col in ("session_id", "host_id", "event_type"):
        assert col in sql


class _FakeConn:
    def __init__(self):
        self.log = []
        self._applied = []

    async def execute(self, sql, *a):
        self.log.append(("exec", sql, a))

    async def fetch(self, sql, *a):
        if "FROM schema_migrations" in sql:
            return [{"version": v} for v in self._applied]
        return []

    async def fetchrow(self, sql, *a):
        return None


def _run(coro):
    return asyncio.run(coro)


def test_control_plane_config_defaults(monkeypatch):
    monkeypatch.delenv("HERDR_CP_PG_USER", raising=False)
    monkeypatch.delenv("HERDR_CP_PG_PASSWORD", raising=False)
    c = db.control_plane_config({})
    assert c["postgres_dsn"].startswith("postgresql://")
    assert c["rustfs_bucket"] == "herdr-artifacts"
    assert c["rustfs_region"] == "us-east-1"


def test_control_plane_config_overrides(monkeypatch):
    monkeypatch.delenv("HERDR_CP_PG_USER", raising=False)
    monkeypatch.delenv("HERDR_CP_PG_PASSWORD", raising=False)
    c = db.control_plane_config({"control_plane": {
        "postgres_dsn": "postgresql://x:y@h:5432/db",
        "rustfs_endpoint": "http://127.0.0.1:9000",
        "rustfs_bucket": "artifacts",
    }})
    assert c["postgres_dsn"] == "postgresql://x:y@h:5432/db"
    assert c["rustfs_endpoint"] == "http://127.0.0.1:9000"
    assert c["rustfs_bucket"] == "artifacts"


def test_migrator_applies_in_order_and_skips_applied(tmp_path):
    mdir = tmp_path / "m"
    mdir.mkdir()
    (mdir / "0001_a.sql").write_text("CREATE TABLE a (id int);")
    (mdir / "0002_b.sql").write_text("CREATE TABLE b (id int);")
    fc = _FakeConn()
    fc._applied = ["0001_a.sql"]
    mig = db.Migrator(fc)
    done = _run(mig.apply(str(mdir)))
    assert done == ["0002_b.sql"]
    sqls = [s for k, s, _ in fc.log if k == "exec"]
    assert any("CREATE TABLE IF NOT EXISTS schema_migrations" in s for s in sqls)
    inserted = [
        a[0]
        for k, s, a in fc.log
        if k == "exec" and "INSERT INTO schema_migrations" in s
    ]
    assert inserted == ["0002_b.sql"]
    assert "0001_a.sql" not in inserted


def test_migrator_adopts_renumbered_artifact_receipts_without_recreating_tables(tmp_path):
    migration = tmp_path / '0008_artifact_registry.sql'
    migration.write_text('CREATE TABLE artifact_blobs (id int);')
    conn = _FakeConn()
    conn._applied = ['0003_artifact_registry.sql']
    assert _run(db.Migrator(conn).apply(str(tmp_path))) == ['0008_artifact_registry.sql']
    assert not any(sql == migration.read_text() for _, sql, _ in conn.log)
    assert any(args == ('0008_artifact_registry.sql',) for _, _, args in conn.log)


def test_migrator_skips_comment_only_migrations(tmp_path):
    """A held-back migration file with no executable SQL is never sent to the driver.

    asyncpg raises AttributeError on a statement that returns no rows, and 0059 ships as a
    comment-only hold-back note; the Migrator must skip it without recording a version so the
    operator can later replace it with real DROP statements.
    """
    mdir = tmp_path / "m"
    mdir.mkdir()
    (mdir / "0059_drop_duplicate_actor_event_indexes.sql").write_text(
        "-- held back: template only, no executable statements\n-- DROP INDEX IF EXISTS x;\n"
    )
    (mdir / "0060_real.sql").write_text("CREATE TABLE a (id int);")
    conn = _FakeConn()
    assert _run(db.Migrator(conn).apply(str(mdir))) == ["0060_real.sql"]
    executed = [s for k, s, _ in conn.log if k == "exec"]
    assert not any("held back" in s for s in executed)
    inserted = [a[0] for k, s, a in conn.log if k == "exec" and "INSERT INTO schema_migrations" in s]
    assert inserted == ["0060_real.sql"]


def test_migrator_skips_block_comment_and_semicolon_only_migrations(tmp_path):
    """Block comments and lone semicolons are not executable SQL either."""
    mdir = tmp_path / "m"
    mdir.mkdir()
    (mdir / "0001_block.sql").write_text("/* held back\n   still held back */\n")
    (mdir / "0002_semicolon.sql").write_text(";  ;\n")
    (mdir / "0003_real.sql").write_text("CREATE TABLE a (id int);\n")
    conn = _FakeConn()
    assert _run(db.Migrator(conn).apply(str(mdir))) == ["0003_real.sql"]
    executed = [s for k, s, _ in conn.log if k == "exec"]
    assert not any("held back" in s or s.strip() == ";" for s in executed)


def test_real_held_back_migration_file_is_skippable(tmp_path):
    """The shipped 0059 hold-back file must apply cleanly through the real Migrator path."""
    shipped = (
        Path(__file__).parents[2] / "deploy" / "control-plane" / "migrations"
        / "0059_drop_duplicate_actor_event_indexes.sql"
    )
    mdir = tmp_path / "m"
    mdir.mkdir()
    target = mdir / shipped.name
    target.write_text(shipped.read_text())
    conn = _FakeConn()
    assert _run(db.Migrator(conn).apply(str(mdir))) == []
    executed = [s for k, s, _ in conn.log if k == "exec"]
    assert not any(s.strip().startswith("--") and "DROP INDEX" in s for s in executed)
