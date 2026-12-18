"""The projection capsule stays bounded: scheduler observations keep the newest N per host, token_usage honours the
configured raw retention, whatever the journal holds. Derived state must not change.

Real repo, real capsule codec, real throwaway PostgreSQL for the durable parts (no mocks)."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
from pathlib import Path

import yaml

from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.projection_checkpoint import CORE_FIELDS, capture_projection
from herdr_engineering.control_plane.projection_recovery import RETENTION_TYPES
from herdr_engineering.control_plane.repo import (
    SCHEDULER_OBSERVATIONS_PER_HOST,
    SCHEDULER_TRIM_SLACK,
    ControlPlaneRepo,
)
from herdr_engineering.control_plane.retention import usage_retention_config

DAY = 86400.0
NOW = dt.datetime(2026, 12, 17, 12, tzinfo=dt.UTC).timestamp()
N = SCHEDULER_OBSERVATIONS_PER_HOST


def _iso(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.UTC).isoformat()


def observation(host, n):
    return {"host": {"host_id": host, "host_name": host, "status": "healthy", "scheduler_owned": True},
            "sample": {"at": _iso(NOW), "sequence": n, "confidence": "known", "freshness_seconds": 0}}


def sched_event(host, n):
    return {"event_id": f"so-{host}-{n}", "schema_version": 1, "source_timestamp": _iso(NOW),
            "ingest_timestamp": _iso(NOW), "entity_type": "scheduler_observation", "entity_id": host,
            "mission_id": None, "session_id": None, "sequence": n, "event_type": "SchedulerHostObserved",
            "payload": observation(host, n)}


def token_event(n, age_days):
    stamp = _iso(NOW - age_days * DAY)
    return {"event_id": f"tu-{n}", "schema_version": 1, "source_timestamp": stamp, "ingest_timestamp": stamp,
            "entity_type": "token_usage", "entity_id": "proj", "mission_id": None, "session_id": None,
            "sequence": n, "event_type": "token_usage.recorded",
            "payload": {"request_id": f"req-{n}", "model": "m", "input_tokens": 1, "output_tokens": 1,
                        "occurred_at": stamp}}


def state_of(*streams):
    events, order = {}, []
    for stream in streams:
        for event in stream:
            events.setdefault(f"{event['entity_type']}|{event['entity_id']}", []).append(event)
            order.append([event["entity_type"], event["entity_id"], event["sequence"]])
    return {"events": events, "event_order": order}


def capsule_of(repo):
    core = {name: {} for name in CORE_FIELDS}
    return capture_projection(repo, core, coverage={})


def count(capsule, entity_type):
    return {key.split("|", 1)[1]: len(stream) for key, stream in capsule["repo"]["events"].items()
            if key.startswith(entity_type + "|")}


def observed_state(repo, host):
    telemetry = [{k: v for k, v in s.items() if k != "at"} for s in repo.list_telemetry(host, limit=10_000)]
    return repo.scheduler_observation(host), repo.get_host(host), telemetry


def test_scheduler_observation_is_a_retention_type():
    assert "scheduler_observation" in RETENTION_TYPES


def test_save_bounds_the_stream_and_export_is_exactly_n():
    repo = ControlPlaneRepo(now=lambda: NOW)
    for n in range(N + 250):
        repo.save_scheduler_observation("h1", observation("h1", n))
    stream = repo._events[("scheduler_observation", "h1")]
    assert len(stream) <= N + SCHEDULER_TRIM_SLACK
    assert stream[-1]["sequence"] == N + 249
    capsule = capsule_of(repo)
    assert count(capsule, "scheduler_observation") == {"h1": N}
    kept = capsule["repo"]["events"]["scheduler_observation|h1"]
    assert [e["sequence"] for e in kept] == list(range(250, N + 250))
    order = [row for row in capsule["repo"]["event_order"] if row[0] == "scheduler_observation"]
    assert [row[2] for row in order] == list(range(250, N + 250))


def test_import_state_keeps_the_newest_n_and_derived_state_is_unchanged():
    total = 10_000
    events = [sched_event("h1", n) for n in range(total)] + [sched_event("h2", n) for n in range(40)]
    bounded = ControlPlaneRepo(now=lambda: NOW)
    bounded.import_state(state_of(events))
    assert len(bounded._events[("scheduler_observation", "h1")]) == N
    assert len(bounded._events[("scheduler_observation", "h2")]) == 40
    reference = ControlPlaneRepo(now=lambda: NOW)       # applies every observation, no bounding
    for event in events:
        reference._apply_scheduler_observation(event["entity_id"], event["payload"])
    for host in ("h1", "h2"):
        assert observed_state(bounded, host) == observed_state(reference, host)


def test_capsule_from_10k_observations_and_10_days_of_tokens_is_bounded():
    events = [sched_event("h1", n) for n in range(10_000)]
    tokens = [token_event(n, age_days=n % 10) for n in range(2_000)]       # ages 0..9 days
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    repo.import_state(state_of(events, tokens))
    capsule = capsule_of(repo)
    assert count(capsule, "scheduler_observation") == {"h1": N}
    kept = capsule["repo"]["events"]["token_usage|proj"]
    cutoff = _iso(NOW - 4 * DAY)
    assert kept and all(e["source_timestamp"] >= cutoff for e in kept)
    assert len(kept) == sum(1 for n in range(2_000) if n % 10 <= 4)   # the cutoff itself is kept
    order = [row for row in capsule["repo"]["event_order"] if row[0] == "token_usage"]
    assert len(order) == len(kept)
    assert repo.token_analytics()["total"]["requests"] == len(kept)


def test_capture_bounds_a_repo_whose_streams_grew_after_load():
    repo = ControlPlaneRepo(now=lambda: NOW, usage_raw_retention_days=4)
    repo._events[("token_usage", "proj")] = [token_event(n, age_days=9) for n in range(5)]
    repo._event_order = [("token_usage", "proj", n) for n in range(5)]
    capsule = capsule_of(repo)
    assert "token_usage|proj" not in capsule["repo"]["events"]
    assert not [row for row in capsule["repo"]["event_order"] if row[0] == "token_usage"]


def test_without_configured_retention_token_usage_is_untouched():
    repo = ControlPlaneRepo(now=lambda: NOW)
    repo.import_state(state_of([token_event(n, age_days=30) for n in range(5)]))
    assert count(capsule_of(repo), "token_usage") == {"proj": 5}


def test_sweep_once_trims_scheduler_streams_exactly():
    repo = ControlPlaneRepo(now=lambda: NOW)
    for n in range(N + 50):
        repo.save_scheduler_observation("h1", observation("h1", n))
    svr = ControlPlaneServer(repo, host="127.0.0.1", port=0, allow_open=True)
    try:
        svr.sweep_once()
        assert len(repo._events[("scheduler_observation", "h1")]) == N
    finally:
        svr.shutdown()


def test_deploy_config_keeps_four_days_of_raw_token_usage():
    config = yaml.safe_load((Path(__file__).parents[2] / "deploy/control-plane/config.yaml").read_text())
    settings = usage_retention_config(config["control_plane"]["llm_proxy"])
    assert settings["raw_retention_days"] == 4


# ------------------------------------------------------------------ durable rows, real PostgreSQL

from tests.control_plane.test_prewarm_tail_only import dsn_for  # noqa: E402
from tests.control_plane.test_projection_store_read import database  # noqa: E402
from tests.control_plane.test_projection_store_read import pg_dsn as pg_dsn  # noqa: E402

INSERT = ("INSERT INTO fabric_events(event_id,sequence,event_type,entity_type,entity_id,payload,source_timestamp,"
          "ingest_timestamp) SELECT $1||g, g, $2, $3, $4, $5::jsonb, to_timestamp($6), to_timestamp($6) "
          "FROM generate_series(0, $7::int - 1) g")


async def seed_observations(conn, host, rows):
    await conn.execute(INSERT, f"so-{host}-", "SchedulerHostObserved", "scheduler_observation", host,
                       json.dumps(observation(host, 1)), NOW, rows)


def test_sink_prunes_older_observation_rows_per_host(pg_dsn):
    from herdr_engineering.control_plane.sink import DurableEventSink

    async def scenario():
        async with database(pg_dsn) as (name, conn):
            await seed_observations(conn, "h1", 30)
            await seed_observations(conn, "h2", 4)
            await conn.execute(INSERT, "tu-", "token_usage.recorded", "token_usage", "proj", "{}", NOW, 9)
            sink = DurableEventSink(dsn=dsn_for(pg_dsn, name))
            await asyncio.get_running_loop().run_in_executor(None, sink.prune_scheduler_observations, 10)
            rows = await conn.fetch("SELECT entity_type, entity_id, min(sequence) lo, count(*) n FROM fabric_events "
                                    "GROUP BY 1,2 ORDER BY 1,2")
            return {(r["entity_type"], r["entity_id"]): (r["lo"], r["n"]) for r in rows}

    got = asyncio.run(scenario())
    assert got[("scheduler_observation", "h1")] == (20, 10)      # newest 10 sequences survive
    assert got[("scheduler_observation", "h2")] == (0, 4)        # under the limit: untouched
    assert got[("token_usage", "proj")] == (0, 9)                # other types untouched


def test_prewarm_publishes_a_bounded_capsule_from_an_unbounded_journal(pg_dsn):
    from herdr_engineering.control_plane.projection_refresh import refresh_checkpoint
    from herdr_engineering.control_plane.projection_store import decode_checkpoint

    async def seed(conn):
        await seed_observations(conn, "h1", 10_000)
        for age in range(10):                                   # 10 days of usage, 20 rows a day
            await conn.execute(
                "INSERT INTO fabric_events(event_id,sequence,event_type,entity_type,entity_id,payload,"
                "source_timestamp,ingest_timestamp) SELECT $1||g, $2*100+g, 'token_usage.recorded','token_usage','proj',"
                "jsonb_build_object('request_id', $1||g, 'model','m'), to_timestamp($3), to_timestamp($3) "
                "FROM generate_series(1,20) g", f"tu{age}-", age, NOW - age * DAY - 60)

    async def read(conn):
        row = await conn.fetchrow("SELECT state, checksum FROM projection_checkpoints ORDER BY created_at DESC LIMIT 1")
        return decode_checkpoint(row["state"], row["checksum"])

    async def scenario():
        async with database(pg_dsn) as (name, conn):
            await seed(conn)
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, lambda: refresh_checkpoint(
                dsn_for(pg_dsn, name), usage_raw_retention_days=4, now=lambda: NOW))
            return await read(conn)

    capsule = asyncio.run(scenario())
    assert count(capsule, "scheduler_observation") == {"h1": N}
    kept = capsule["repo"]["events"]["token_usage|proj"]
    assert len(kept) == 4 * 20
    assert min(e["source_timestamp"] for e in kept) >= _iso(NOW - 4 * DAY)
