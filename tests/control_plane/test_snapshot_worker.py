"""A locked snapshot must not hold the worker between claim passes."""

import asyncio
import json
from functools import partial
from pathlib import Path

import asyncpg
import pytest

from herdr_engineering.control_plane.artifact_render_runner import ArtifactRenderRunner
from herdr_engineering.control_plane.artifact_renderers import RendererRegistry
from herdr_engineering.control_plane.artifacts import ArtifactStore
from herdr_engineering.control_plane.db import Migrator
from herdr_engineering.control_plane.inspector import InspectorStore
from herdr_engineering.control_plane.inspector_snapshot import SnapshotWriter
from herdr_engineering.control_plane.rustfs import RustFSClient
from herdr_engineering.control_plane.worker import run_worker
from tests.control_plane._private_pg import private_postgres


def test_worker_keeps_checking_queue_during_snapshot(tmp_path):
    async def exercise(dsn):
        connect = partial(asyncpg.connect, dsn)
        db = await connect()
        stop = asyncio.Event()
        activity = tmp_path / "beat.artifacts.json"
        try:
            await Migrator(db).apply(
                str(Path(__file__).resolve().parents[2] / "deploy/control-plane/migrations")
            )
            async with db.transaction():
                await db.execute("LOCK TABLE inspector_snapshots IN ACCESS EXCLUSIVE MODE")
                jobs = await connect()
                store = ArtifactStore(
                    jobs, RustFSClient(endpoint="http://127.0.0.1:9000", bucket="empty")
                )
                task = asyncio.create_task(
                    run_worker(
                        jobs,
                        connect=connect,
                        worker_id="queue-check",
                        artifact_job_runner=ArtifactRenderRunner(store, RendererRegistry()),
                        stop=stop,
                        heartbeat=tmp_path / "beat",
                        interval=0.02,
                        pass_grace=0.05,
                        inspector_snapshotter=SnapshotWriter(InspectorStore),
                    )
                )
                try:
                    async with asyncio.timeout(4):
                        while not await db.fetchval(
                            "SELECT count(*) FROM pg_locks WHERE relation='inspector_snapshots'::regclass AND NOT granted"
                        ):
                            await asyncio.sleep(0.02)
                        first = activity.read_bytes() if activity.exists() else None
                        while not activity.exists() or activity.read_bytes() == first:
                            await asyncio.sleep(0.02)
                        assert json.loads(activity.read_bytes())["state"] == "idle"
                finally:
                    stop.set()
                    await asyncio.wait_for(task, 3)
                assert not await db.fetchval("SELECT count(*) FROM pg_locks WHERE NOT granted")
        finally:
            await db.close()

    with private_postgres() as dsn:
        if not dsn:
            pytest.skip("requires local PostgreSQL tools")
        asyncio.run(exercise(dsn))
