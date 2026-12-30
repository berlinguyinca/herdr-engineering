"""Exercise the standalone safety dump against a brand new Unix-socket PostgreSQL cluster."""

import os
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.control_plane._private_pg import _bin, private_postgres

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/predrop-legacy-dump.sh"
TABLES = {"recovery_checkpoint_" + suffix for suffix in ("manifests", "rows", "covered", "active")}


def test_private_dump_can_be_restored_and_never_clobbers_an_existing_file(tmp_path):
    with private_postgres() as dsn:
        if not dsn or not _bin("pg_dump") or not _bin("pg_restore"):
            pytest.skip("PostgreSQL client and server tools required")
        env = {
            "PATH": str(Path(_bin("pg_dump")).parent) + ":" + os.environ["PATH"],
            "PGUSER": "t",
            "PGDATABASE": "postgres",
            "PGHOST": parse_qs(urlsplit(dsn).query)["host"][0],
        }

        def sql(statement, db="postgres"):
            return subprocess.check_output(
                [_bin("psql"), "-X", "-At", "-d", db, "-v", "ON_ERROR_STOP=1", "-c", statement],
                text=True,
                env=env,
            ).strip()

        output = tmp_path / "backup file.dump"

        def dump():
            return subprocess.run(
                ["bash", str(SCRIPT), str(output)], env=env, capture_output=True, timeout=30
            )

        assert dump().returncode != 0 and not output.exists()
        migration = (
            ROOT / "deploy/control-plane/migrations/0015_recovery_checkpoints.sql"
        ).read_text()
        sql(
            migration[
                migration.index("CREATE TABLE") : migration.index("CREATE INDEX IF NOT EXISTS")
            ]
        )
        sql("CREATE TABLE recovery_checkpoint_other(id text)")
        sql(
            "INSERT INTO recovery_checkpoint_manifests(checkpoint_id,format_version) VALUES ('private',1)"
        )
        sql("INSERT INTO recovery_checkpoint_active(checkpoint_id) VALUES ('private')")
        result = dump()
        assert result.returncode == 0, result.stderr
        assert output.stat().st_size > 0 and output.stat().st_mode & 0o777 == 0o600
        original = output.read_bytes()
        assert dump().returncode != 0 and output.read_bytes() == original
        sql("CREATE DATABASE verified")
        subprocess.run(
            [_bin("pg_restore"), "--exit-on-error", "-d", "verified", str(output)],
            env=env,
            check=True,
        )
        assert (
            set(
                sql(
                    "SELECT tablename FROM pg_tables WHERE schemaname='public'", "verified"
                ).splitlines()
            )
            == TABLES
        )
        assert sql("SELECT checkpoint_id FROM recovery_checkpoint_active", "verified") == "private"
        assert sql("SELECT checkpoint_id FROM recovery_checkpoint_active") == "private"
        assert list(tmp_path.iterdir()) == [output]


def test_dump_never_accepts_a_missing_database_binding(tmp_path):
    target = tmp_path / "report.dump"
    result = subprocess.run(
        ["bash", str(SCRIPT), str(target)], env={"PATH": os.environ["PATH"]}, capture_output=True
    )
    assert result.returncode == 2
    assert b"PGDATABASE" in result.stderr
    assert not target.exists()
