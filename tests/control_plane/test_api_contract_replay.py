"""Exercise the dashboard contract across a real private PostgreSQL dump and restore."""

import asyncio
import json
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import asyncpg
import pytest

from herdr_engineering.control_plane.db import Migrator
from scripts.record_api_contract import CALLS, differences, main, normalize
from tests.control_plane._private_pg import _bin, private_postgres


async def _seed(dsn):
    conn = await asyncpg.connect(dsn)
    try:
        await Migrator(conn).apply(
            str(Path(__file__).resolve().parents[2] / "deploy/control-plane/migrations")
        )
        await conn.execute(
            """INSERT INTO fabric_events
        (event_id,sequence,event_type,entity_type,entity_id,payload,source_timestamp,ingest_timestamp)
        VALUES ('contract-start',1,'SessionStarted','session','s1',$1,'2026-01-01Z','2026-01-01Z')""",
            json.dumps(
                {"host_id": "desk", "agent_role": "reviewer", "status": "working", "model": "local"}
            ),
        )
        await conn.executemany(
            """INSERT INTO fabric_events
        (event_id,sequence,event_type,entity_type,entity_id,payload,source_timestamp,ingest_timestamp)
        VALUES ($1,1,$2,$3,$4,$5,'2026-01-01Z','2026-01-01Z')""",
            [
                (
                    "service-start",
                    "ServiceRegistered",
                    "service",
                    "svc",
                    json.dumps({"service_name": "demo", "port": 8765, "host_id": "desk"}),
                ),
                (
                    "mission-start",
                    "MissionCreated",
                    "mission",
                    "m1",
                    json.dumps({"title": "Test work", "stage": "active"}),
                ),
                (
                    "metrics",
                    "HostStateObserved",
                    "host_metrics",
                    "desk",
                    json.dumps({"state": {}, "latest": {"cpu": 5.0, "at": "2026-01-01T00:00:00Z"}}),
                ),
                ("host-start", "HostRegistered", "host", "desk", json.dumps({"host_name": "desk"})),
                (
                    "usage-sample",
                    "token_usage.recorded",
                    "token_usage",
                    "request",
                    json.dumps(
                        {
                            "request_id": "request",
                            "model": "local",
                            "input_tokens": 13,
                            "occurred_at": "2026-01-01T00:00:00Z",
                        }
                    ),
                ),
            ],
        )
        await conn.execute("CREATE DATABASE contract_restored")
    finally:
        await conn.close()


def test_record_replay_and_drift(tmp_path, capsys):
    calls = json.loads(CALLS.read_text())
    assert len(set(calls)) == len(calls) >= 10
    with private_postgres() as dsn:
        if not dsn or not _bin("pg_dump") or not _bin("pg_restore"):
            pytest.skip("requires private PostgreSQL tools")
        asyncio.run(_seed(dsn))
        socket = parse_qs(urlsplit(dsn).query)["host"][0]
        dump = tmp_path / "backup"
        flags = ["-U", "t", "-h", socket]
        subprocess.run([_bin("pg_dump"), *flags, "-Fc", "-f", str(dump), "postgres"], check=True)
        subprocess.run(
            [_bin("pg_restore"), *flags, "--exit-on-error", "-d", "contract_restored", str(dump)],
            check=True,
        )
        output = tmp_path / "record.json"
        args = ["--restored-socket", socket, "--database", "contract_restored", "--user", "t"]
        assert main([*args, "--record", str(output), "--as-of", "1767312000"]) == 0
        baseline = json.loads(output.read_text())
        data = baseline["routes"]
        assert any(
            problem["message"] == "No report for 1440 min"
            for problem in data["/api/v1/hosts"]["body"]["hosts"][0]["problems"]
        )
        assert set(data) == set(calls)
        assert all(v["status"] == 200 for v in data.values())
        assert data["/api/v1/sessions"]["body"]["sessions"][0]["model"] == "local"
        assert (
            data["/api/v1/services"]["body"]["services"][0]["lifecycle"]["age_seconds"]
            == "<elapsed>"
        )
        assert data["/api/v1/missions"]["body"]["missions"][0]["title"] == "Test work"
        assert data["/api/v1/analytics/usage"]["body"]["tokens"]["total"]["input_tokens"] == 13
        assert output.stat().st_mode & 0o777 == 0o600
        assert main([*args, "--replay", str(output)]) == 0
        data["/api/v1/sessions"]["body"]["sessions"][0]["model"] = "unexpected-private-value"
        output.write_text(json.dumps(baseline))
        assert main([*args, "--replay", str(output)]) == 1
        logged = capsys.readouterr()
        assert "/api/v1/sessions" in logged.out
        assert "unexpected-private-value" not in logged.out + logged.err


def test_normalization_retains_evidence_and_missing_fields():
    assert normalize({"report_age_seconds": 1}) == normalize({"report_age_seconds": 99})
    assert normalize({"report_age_seconds": None}) != normalize({"report_age_seconds": 1})
    assert normalize({"report_age_seconds": 1}) != normalize({})
    assert normalize({"events": [{"timestamp": "then"}]}) != normalize(
        {"events": [{"timestamp": "now"}]}
    )
    assert differences({"a": 1, "b": 2}, {"a": 1, "c": 2}) == ["b", "c"]


@pytest.mark.parametrize(
    ("database", "socket"), [("production", "/"), ("contract_restored", "relative")]
)
def test_rejects_non_restore_inputs_before_connecting(tmp_path, database, socket):
    with pytest.raises(SystemExit) as failed:
        main(
            [
                "--restored-socket",
                socket,
                "--database",
                database,
                "--user",
                "t",
                "--record",
                str(tmp_path / "unused"),
            ]
        )
    assert failed.value.code == 2
    assert not (tmp_path / "unused").exists()
