"""Checkpoint publisher integration against real disposable PostgreSQL and worker processes."""

import asyncio
import json
import os
import subprocess
import sys
import time

import pytest

from herdr_engineering.control_plane import projection_refresh
from herdr_engineering.control_plane.projection_recovery import checkpoint_budgets
from herdr_engineering.control_plane.projection_store import ProjectionStore
from tests.control_plane.test_inspector_write_modes import database as private_database

database = private_database


def socket_dsn(conn, run):
    return "postgresql://t@/postgres?host=" + run(conn.fetchval("SHOW unix_socket_directories"))


def config(path, dsn, mode):
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "hosts": {},
                "sections": {
                    "control_plane": {
                        "roles": ["control-plane"],
                        "values": {"pg_dsn": dsn, "checkpoint_publisher": mode},
                    }
                },
            }
        )
    )
    path.chmod(0o600)
    return path


def test_publisher_mode_is_explicit():
    from herdr_engineering.control_plane.checkpoint_job import publisher_mode

    assert publisher_mode({}) == "worker"
    assert publisher_mode({"checkpoint_publisher": "job", "pg_dsn": "postgresql:///db"}) == "job"
    for mode in ("web", "", None, False, [], {}):
        with pytest.raises(ValueError, match="checkpoint_publisher"):
            publisher_mode({"checkpoint_publisher": mode})


def test_job_exits_and_only_republishes_after_writes(database):
    from herdr_engineering.control_plane.checkpoint_job import run_job

    _, conn, run = database
    dsn = socket_dsn(conn, run)
    policy = dict(
        host_aliases={"before": "after"},
        checkpoint_budgets=checkpoint_budgets(),
        inspector_limits={},
        usage_raw_retention_days=14,
    )
    first = run(run_job(dsn, skip_current=True, **policy))
    assert first["pid"] != os.getpid()
    with pytest.raises(ProcessLookupError):
        os.kill(first["pid"], 0)
    assert first["outcome"] == "published"
    assert run(run_job(dsn, skip_current=True, **policy))["outcome"] == "skipped"
    run(
        conn.execute("""INSERT INTO fabric_events(event_id,sequence,event_type,entity_type,entity_id,payload,source_timestamp)
                        VALUES('new',0,'SessionStarted','session','s','{"status":"active"}',now())""")
    )
    last = run(run_job(dsn, skip_current=True, **policy))
    assert last["outcome"] == "published" and last["frontier"] > first["frontier"]
    assert projection_refresh.checkpoint_is_current(dsn, host_aliases=policy["host_aliases"])


def test_child_respects_another_publisher_and_does_not_leak_dsn(database):
    from herdr_engineering.control_plane.checkpoint_job import run_job

    _, conn, run = database
    dsn = socket_dsn(conn, run)

    async def contend():
        async with ProjectionStore(conn).publisher():
            with pytest.raises(RuntimeError, match="CheckpointInvalid") as error:
                await run_job(dsn)
            assert dsn not in str(error.value)

    run(contend())
    assert run(conn.fetchval("SELECT count(*) FROM projection_checkpoints")) == 0


def test_real_worker_uses_an_isolated_job_and_keeps_servicing_heartbeats(database, tmp_path):
    _, conn, run = database
    dsn = socket_dsn(conn, run)
    fleet = config(tmp_path / "fleet.yaml", dsn, "job")
    heartbeat = tmp_path / "heartbeat"
    with (tmp_path / "log").open("w+") as log:
        worker = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "herdr_engineering.cli",
                "control-plane",
                "worker",
                "--interval",
                "0.2",
                "--fleet-config",
                str(fleet),
                "--heartbeat-file",
                str(heartbeat),
            ],
            stdout=log,
            stderr=log,
            env={**os.environ, "HOME": str(tmp_path)},
        )
        try:
            deadline = time.monotonic() + 25
            while worker.poll() is None and time.monotonic() < deadline:
                if (
                    heartbeat.exists()
                    and "checkpoint job published" in (tmp_path / "log").read_text()
                ):
                    break
                time.sleep(0.2)
            assert worker.poll() is None
            assert heartbeat.exists()
            assert run(conn.fetchval("SELECT count(*) FROM projection_checkpoints")) == 1
        finally:
            if worker.poll() is None:
                worker.terminate()
            try:
                worker.wait(timeout=10)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait()
                raise
    assert worker.returncode == 0
    output = (tmp_path / "log").read_text()
    assert "checkpoint job published" in output and "projection refresh:" not in output
    assert dsn not in output


def test_writer_fence_covers_concurrent_commits_and_replays_at_the_same_position(database):
    from herdr_engineering.control_plane.bridge import _rebuild_events, _reconstruct_from_events
    from herdr_engineering.control_plane.checkpoint_job import run_job
    from herdr_engineering.control_plane.projection_store import decode_checkpoint

    _, conn, run = database
    dsn = socket_dsn(conn, run)

    async def observe():
        async with conn.transaction():
            await conn.execute("""INSERT INTO fabric_events(event_id,sequence,event_type,entity_type,entity_id,payload,source_timestamp)
              VALUES('first',0,'SessionStarted','session','s','{"status":"working"}',now())""")
            task = asyncio.create_task(run_job(dsn))
            async with asyncio.timeout(10):
                while not await conn.fetchval("""SELECT EXISTS(SELECT FROM pg_locks WHERE locktype='advisory'
                        AND classid=1213355076 AND NOT granted AND database=(SELECT oid FROM pg_database WHERE datname=current_database()))"""):
                    if task.done():
                        pytest.fail(f"publisher completed before writer commit: {task.result()}")
                    await asyncio.sleep(0.05)
            await conn.execute("""INSERT INTO fabric_events(event_id,sequence,event_type,entity_type,entity_id,payload,source_timestamp)
              VALUES('last',1,'SessionUpdated','session','s','{"status":"idle"}',now())""")
        receipt = await asyncio.wait_for(task, 20)
        checkpoint = await conn.fetchrow(
            "SELECT * FROM projection_checkpoints WHERE frontier=$1", receipt["frontier"]
        )
        assert checkpoint
        capsule = decode_checkpoint(checkpoint["state"], checkpoint["checksum"])
        rows = await conn.fetch(
            "SELECT * FROM fabric_events WHERE projection_position <= $1 ORDER BY projection_position",
            receipt["frontier"],
        )
        assert len(rows) == 2
        streams, _ = _rebuild_events([dict(row) for row in rows])
        _, sessions, *_ = _reconstruct_from_events(streams)
        assert sessions["s"]["status"] == "idle"
        assert capsule["repo"]["sessions"] == sessions

    run(observe())


def test_failed_job_never_returns_connection_details():
    from herdr_engineering.control_plane.checkpoint_job import run_job

    with pytest.raises(RuntimeError) as problem:
        asyncio.run(run_job("postgresql://user:private-value@127.0.0.1:1/unreachable"))
    assert "private-value" not in str(problem.value)


def test_job_requires_restart_and_rejects_missing_fleet_database():
    from herdr_engineering import cli
    from herdr_engineering.control_plane.checkpoint_job import publisher_mode

    assert "checkpoint_publisher" in cli.RESTART_REQUIRED_KEYS
    with pytest.raises(ValueError, match="pg_dsn"):
        publisher_mode({"checkpoint_publisher": "job"})
