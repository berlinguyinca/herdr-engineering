"""`herdr-eng pipeline record` run as a real process against a real PostgreSQL."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from herdr_engineering.control_plane import cluster_reservations as cr
from herdr_engineering.control_plane import pipeline_accounting as ledger
from tests.control_plane.test_inspector_write_modes import database as private_database
from tests.control_plane.test_pipeline_accounting import START, worker

database = private_database
ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "hunter2-dsn-password"
REJECTED = "owner@rejected.example.org"


def config(tmp_path, dsn, name="fleet.yaml"):
    path = tmp_path / name
    values = {} if dsn is None else {"pg_dsn": dsn}
    path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "sections": {"control_plane": {"roles": ["control-plane"], "values": values}},
                "hosts": {},
            }
        )
    )
    path.chmod(0o600)
    return path


def socket_dsn(conn, run):
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    return f"postgresql://t:{PASSWORD}@/postgres?host={socket}"


@pytest.fixture
def cli(database, tmp_path):
    _, conn, run = database
    path = config(tmp_path, socket_dsn(conn, run))
    return lambda receipt: record(path, receipt)


def record(path, receipt):
    data = receipt if isinstance(receipt, bytes) else json.dumps(receipt).encode()
    done = subprocess.run(
        [sys.executable, "-m", "herdr_engineering.cli", "pipeline", "record", "--fleet-config", str(path)],
        input=data,
        capture_output=True,
        timeout=90,
        cwd=ROOT,
    )
    output = done.stdout.decode() + done.stderr.decode()
    assert PASSWORD not in output and REJECTED not in output and "Traceback" not in output, output
    return done.returncode, json.loads(done.stdout)


def start(**changes):
    session = replace(worker(), **changes)
    fields = {name: getattr(session, name) for name in ledger._SESSION_COLUMNS}
    fields["started_at"] = session.started_at.isoformat()
    return {"type": "start", **fields}


def event(kind, hour, **payload):
    return {
        "type": "event",
        "session_id": "worker-1",
        "event_id": f"receipt-{hour}",
        "kind": kind,
        "at": (START + timedelta(hours=hour)).isoformat(),
        **payload,
    }


def done(recorded):
    return 0, {"ok": True, "recorded": recorded}


def hold(conn, run, operation, cluster="compute"):
    if not run(conn.fetchval("SELECT count(*) FROM console_capacity_policy")):
        run(
            conn.execute(
                "INSERT INTO console_capacity_policy(tenant,revision,actor,previous,policy) "
                "VALUES($1,1,'test','{}','{}')",
                ledger.TENANT,
            )
        )
    run(
        conn.execute(
            "INSERT INTO console_cluster_hold(tenant,operation,cluster,revision,cpus,gpus,memory_mib) "
            "VALUES($1,$2,$3,1,1,0,1)",
            ledger.TENANT,
            operation,
            cluster,
        )
    )


def count(conn, run, table="pipeline_sessions"):
    return run(conn.fetchval(f"SELECT count(*) FROM {table}"))


def test_every_event_path_replays_and_reconstructs_the_session(database, cli):
    _, conn, run = database
    hold(conn, run, "hold_1")
    begun = start(reservation="hold_1")
    assert cli(begun) == done(True)
    assert cli(begun) == done(False)
    receipts = [
        event("claim", 1),
        event("heartbeat_lost", 2),
        event("respawn", 3),
        event("usage", 4, provider="claude", tokens=12),
        event("proof_posted", 5, artifact_ref="art-3"),
        event("verdict", 6, verdict="PASS"),
        event("merge", 7),
        event("end", 8, state="completed"),
        event("revert", 9),
    ]
    for receipt in receipts:
        assert cli(receipt) == done(True), receipt
        assert cli(receipt) == done(False), receipt
    detail = run(ledger.history(conn, "worker-1"))
    assert detail["session"] == {
        **{name: getattr(worker(), name) for name in ledger._SESSION_COLUMNS},
        "reservation": "hold_1",
        "ended_at": START + timedelta(hours=8),
        "end_state": "completed",
    }
    assert [row["kind"] for row in detail["events"]] == ["spawn", *(r["kind"] for r in receipts)]
    by_kind = {row["kind"]: row for row in detail["events"]}
    assert by_kind["usage"]["provider"] == "claude" and by_kind["usage"]["tokens"] == 12
    assert by_kind["proof_posted"]["artifact_ref"] == "art-3"
    assert by_kind["verdict"]["verdict"] == "PASS"
    assert by_kind["end"]["state"] == "completed"
    [found] = run(ledger.for_issue(conn, "org/app", 42))
    assert found["reservation"] == "hold_1"


@pytest.mark.parametrize(
    "kind,payload,state",
    [
        ("reap", {"cause": "heartbeat_timeout"}, "reaped"),
        ("end", {"state": "failed", "cause": "oom"}, "failed"),
        ("end", {"state": "cancelled"}, "cancelled"),
    ],
)
def test_terminal_events(database, cli, kind, payload, state):
    _, conn, run = database
    assert cli(start()) == done(True)
    assert cli(event(kind, 1, **payload)) == done(True)
    assert run(ledger.history(conn, "worker-1"))["session"]["end_state"] == state
    code, result = cli(event("claim", 2))
    assert code == 3 and result["ok"] is False


def test_nullable_fields_may_be_omitted(database, cli):
    _, conn, run = database
    begun = start(cluster=None, job_id=None, room_ref=None, herdr_session=None, worktree_ref=None,
                  branch=None, issue=None, task_ref=None)
    short = {key: value for key, value in begun.items() if value is not None}
    assert "cluster" not in short and "reservation" not in short
    assert cli(short) == done(True)
    assert cli(begun) == done(False)
    assert run(ledger.history(conn, "worker-1"))["session"]["reservation"] is None


def test_contradictions_exit_3(database, cli):
    _, conn, run = database
    hold(conn, run, "hold_1")
    hold(conn, run, "hold_2")
    assert cli(start(reservation="hold_1")) == done(True)
    hold(conn, run, "elsewhere", cluster="other")
    unusable = (start(reservation="missing"), start(reservation="elsewhere"))
    for changed in (start(reservation="hold_2"), start(), start(reservation="hold_1", agent_id="other"), *unusable):
        assert cli(changed) == (3, {"ok": False, "error": "session is already recorded with other details"})
    assert cli(event("merge", 1)) == done(True)
    code, result = cli({**event("merge", 1), "at": (START + timedelta(hours=2)).isoformat()})
    assert code == 3 and result["ok"] is False
    assert count(conn, run) == 1 and count(conn, run, "pipeline_session_events") == 2


INVALID = {
    "empty": b"",
    "not json": b"start",
    "array": b"[]",
    "string": b'"start"',
    "trailing data": json.dumps(start()).encode() + b" {}",
    "duplicate key": json.dumps(start()).encode()[:-1] + b', "role": "reviewer"}',
    "not utf-8": b"\xff\xfe",
    "too large": json.dumps(start()).encode() + b" " * 65536,
    "too deep": b"[" * 60000,
    "no type": {k: v for k, v in start().items() if k != "type"},
    "unknown type": {**start(), "type": REJECTED},
    "unknown key": {**start(), REJECTED: 1},
    "missing field": {k: v for k, v in start().items() if k != "run_id"},
    "null field": {**start(), "run_id": None},
    "number for text": {**start(), "run_id": 7},
    "text for number": {**start(), "issue": "42"},
    "float for number": {**start(), "issue": 42.0},
    "boolean for number": {**start(), "issue": True},
    "address": {**start(), "room_ref": REJECTED},
    "time without offset": {**start(), "started_at": "2026-11-01T06:00:00"},
    "date only": {**start(), "started_at": "2026-11-01"},
    "not a time": {**start(), "started_at": REJECTED},
    "epoch time": {**start(), "started_at": 1793512800},
    "time out of range": {**start(), "started_at": "0001-01-01T00:00:00+01:00"},
    "reservation format": {**start(), "reservation": "hold 1"},
    "reservation address": {**start(), "reservation": REJECTED},
    "reservation type": {**start(), "reservation": 1},
    "unknown hold": {**start(), "reservation": "hold_missing"},
    "unknown session": {**event("claim", 1), "session_id": "missing"},
    "unknown kind": {**event("claim", 1), "kind": REJECTED},
    "spawn event": event("spawn", 1),
    "payload of another kind": event("claim", 1, tokens=1),
    "event without session": {k: v for k, v in event("claim", 1).items() if k != "session_id"},
    "session field on an event": {**event("claim", 1), "role": "reviewer"},
}


def test_invalid_input_exits_2_and_records_nothing(database, cli):
    _, conn, run = database
    with ThreadPoolExecutor(3) as pool:
        for name, (code, result) in zip(INVALID, pool.map(cli, INVALID.values()), strict=True):
            assert code == 2 and result["ok"] is False and result["error"], (name, code, result)
    assert count(conn, run) == 0 and count(conn, run, "pipeline_session_events") == 0


def test_a_reservation_is_a_hold_on_the_same_cluster(database, cli):
    _, conn, run = database
    hold(conn, run, "elsewhere", cluster="other")
    hold(conn, run, "hold_1")
    for refused in (start(reservation="elsewhere"), start(reservation="hold_1", cluster=None, job_id=None)):
        code, result = cli(refused)
        assert code == 2 and result["ok"] is False
    assert count(conn, run) == 0


def test_a_released_hold_still_takes_a_late_receipt(database, cli):
    _, conn, run = database
    hold(conn, run, "hold_1")
    assert run(cr.release(conn, "hold_1"))
    assert cli(start(reservation="hold_1")) == done(True)
    assert run(ledger.history(conn, "worker-1"))["session"]["reservation"] == "hold_1"


def test_two_identical_writers_record_once(database, cli):
    _, conn, run = database
    for receipt in (start(), event("merge", 1)):
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(cli, [receipt, receipt]))
        assert sorted(results, key=lambda found: found[1]["recorded"]) == [done(False), done(True)]
    assert count(conn, run, "pipeline_session_events") == 2


@pytest.mark.parametrize(
    "dsn",
    [
        f"postgresql://t:{PASSWORD}@127.0.0.1:1/postgres",
        f"postgresql://t:{PASSWORD}@/postgres?host=/nonexistent",
        f"not-a-dsn-{PASSWORD}",
        None,
    ],
)
def test_unreachable_storage_exits_1(tmp_path, dsn):
    code, result = record(config(tmp_path, dsn), start())
    assert code == 1 and result["ok"] is False and result["error"]


def test_unusable_fleet_config_exits_1(tmp_path):
    assert record(tmp_path / "absent.yaml", start())[0] == 1
    open_to_others = config(tmp_path, "postgresql://t@/postgres")
    open_to_others.chmod(0o644)
    assert record(open_to_others, start())[0] == 1
    broken = config(tmp_path, None, "broken.yaml")
    broken.write_text(f"pg_dsn: [{PASSWORD}")
    assert record(broken, start())[0] == 1


def test_unmigrated_database_exits_1_and_a_later_retry_records(database, cli):
    _, conn, run = database
    # A database migrated only up to 0079 lacks the column.
    run(conn.execute("ALTER TABLE pipeline_sessions DROP COLUMN reservation"))
    missing = (1, {"ok": False, "error": "accounting storage is not migrated"})
    assert cli(start()) == missing
    run(conn.execute("DROP TABLE pipeline_session_events, pipeline_sessions"))
    assert cli(start()) == missing
    assert cli(event("claim", 1)) == missing
    for name in ("0079_pipeline_accounting.sql", "0080_pipeline_reservation.sql"):
        sql = (ROOT / "deploy/control-plane/migrations" / name).read_text()
        run(conn.execute(sql))
    run(conn.execute(sql))  # 0080 is safe to repeat
    assert cli(start()) == done(True)
    assert run(
        conn.fetchval(
            "SELECT count(*) FROM pg_constraint WHERE conrelid='pipeline_sessions'::regclass "
            "AND confrelid='console_cluster_hold'::regclass"
        )
    ) == 1
