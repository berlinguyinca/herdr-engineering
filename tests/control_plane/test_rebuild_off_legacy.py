"""Both maintenance jobs publish a W3 checkpoint without rewriting old generations."""

import pytest

from herdr_engineering.control_plane.fabric_compaction import CompactionSettings, FabricCompactor
from herdr_engineering.control_plane.inspector_archive import (
    InspectorArchiver,
    InspectorArchiveSettings,
)
from herdr_engineering.control_plane.projection_refresh import refresh_checkpoint
from tests.control_plane import test_fabric_compaction as services
from tests.control_plane import test_inspector_archive as inspector

pg, db = services.pg, services.db


@pytest.mark.parametrize("archive", [True, False])
@pytest.mark.parametrize("publish", [True, False])
def test_rebuild_flag_publishes_once_without_legacy_changes(db, archive, publish):
    if archive:
        inspector._seed(db)
    else:
        services._seed(db)
    services._build(db)
    refresh_checkpoint(db.dsn)
    legacy = db.query("SELECT count(*) AS n FROM recovery_checkpoint_rows")
    old = db.query("SELECT max(checkpoint_id) AS n FROM projection_checkpoints")[0]["n"]
    options = dict(
        enabled=True, dry_run=False, rebuild_checkpoint=True, publish_projection_checkpoint=publish
    )

    def publisher(wait):
        return refresh_checkpoint(db.dsn, lock_wait=wait)

    if archive:
        job = InspectorArchiver(InspectorArchiveSettings(**options), projection_publisher=publisher)
        [outcome] = inspector._run(db, archiver=job)
    else:
        job = FabricCompactor(CompactionSettings(**options), projection_publisher=publisher)
        [outcome] = services._run(db, job.settings, compactor=job)
    assert "projection checkpoint published" in outcome
    assert db.query("SELECT count(*) AS n FROM recovery_checkpoint_rows") == legacy
    rows = db.query(f"SELECT frontier FROM projection_checkpoints WHERE checkpoint_id > {int(old)}")
    assert len(rows) == 1
    assert (
        rows[0]["frontier"]
        >= db.query("SELECT max(position) AS n FROM projection_event_changes WHERE operation='D'")[
            0
        ]["n"]
    )


@pytest.mark.parametrize("archive", [False, True])
def test_worker_wires_rebuild_only_publication(db, tmp_path, archive):
    import yaml

    from herdr_engineering.cli import _worker_fabric_compactor, _worker_inspector_archiver

    section = "inspector_archive" if archive else "fabric_compaction"
    path = inspector._fleet(tmp_path, {})
    config = yaml.safe_load(path.read_text())
    config["sections"]["control_plane"]["values"] = {
        "pg_dsn": db.dsn,
        section: {
            "enabled": True,
            "dry_run": False,
            "rebuild_checkpoint": True,
            "publish_projection_checkpoint": False,
        },
    }
    path.write_text(yaml.safe_dump(config))
    if archive:
        inspector._seed(db)
        job = _worker_inspector_archiver(path)
        [outcome] = inspector._run(db, archiver=job)
    else:
        services._seed(db)
        job = _worker_fabric_compactor(path)
        [outcome] = services._run(db, job.settings, compactor=job)
    assert "projection checkpoint published" in outcome


def test_missing_publisher_defers_until_next_scheduled_pass(db):
    services._seed(db)
    settings = CompactionSettings(enabled=True, dry_run=False)
    job = FabricCompactor(settings)
    first, second = services._run(db, settings, compactor=job, ticks=2)
    assert "deferred (no publisher)" in first
    assert second == "waiting"
