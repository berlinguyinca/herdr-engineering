"""Private database, live API keys and independent planner connections."""

import asyncio
import json
import secrets
from datetime import datetime
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import asyncpg
import pytest

from herdr_engineering.control_plane import cluster_reservations as cr
from tests.control_plane.test_decision_routes import database, decisions  # noqa: F401

POLICY = {
    "global_jobs": 2,
    "clusters": {"compute": {"cpus": 4, "gpus": 1, "memory_mib": 8192, "window": "always"}},
}


def api(server, role="operator", body=None):
    key = next(k for k, v in server._keys.items() if v == role)
    req = Request(
        f"http://127.0.0.1:{server.port}/api/v1/scheduler/capacity",
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", "X-API-Key": key},
    )
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.load(resp)
    except HTTPError as exc:
        return exc.code, json.load(exc)


def test_saved_capacity_is_audited_and_zero_stops_the_next_cycle(decisions):  # noqa: F811
    server, _, conn, run = decisions
    assert api(server, "viewer")[1]["policy"] == {"global_jobs": 0, "clusters": {}}
    command = {"expected_revision": 0, "policy": POLICY, "confirmed": True}
    assert api(server, "viewer", command)[0] == 403
    assert api(server, body={**command, "actor": "other"})[0] == 400
    assert api(server, body=command)[0] == 200
    assert api(server, body=command)[0] == 409
    assert run(cr.reserve(conn, "compute", "one", cpus=1, gpus=0, memory_mib=1024))
    paused = {**POLICY, "clusters": {"compute": {**POLICY["clusters"]["compute"], "cpus": 0}}}
    assert api(server, body={**command, "expected_revision": 1, "policy": paused})[0] == 200
    assert not run(cr.reserve(conn, "compute", "next", cpus=1, gpus=0, memory_mib=1024))
    result = api(server)[1]
    assert result["usage"]["compute"]["jobs"] == 1
    assert result["audit"][0]["before"] == POLICY and result["audit"][0]["after"] == paused
    assert result["audit"][0]["actor"].startswith("key:")
    assert not any(k in json.dumps(result) for k in server._keys)
    assert "audit" not in api(server, "viewer")[1]
    assert run(cr.release(conn, "one"))
    assert not run(cr.release(conn, "one"))


def test_independent_planners_cannot_oversubscribe_or_replay(decisions):  # noqa: F811
    server, _, conn, run = decisions
    api(server, body={"expected_revision": 0, "policy": POLICY, "confirmed": True})
    socket = run(conn.fetchval("SHOW unix_socket_directories"))

    async def attempt():
        client = await asyncpg.connect(f"postgresql://t@/postgres?host={socket}")
        try:
            return await cr.reserve(
                client, "compute", secrets.token_hex(12), cpus=2, gpus=0, memory_mib=1000
            )
        finally:
            await client.close()

    async def race():
        return await asyncio.gather(*(attempt() for _ in range(6)))

    assert sum(run(race())) == 2


def test_each_dimension_and_replay_fails_closed(decisions):  # noqa: F811
    server, _, conn, run = decisions

    def hold(key, cluster="compute", cpus=1, gpus=0, memory_mib=1):
        return run(cr.reserve(conn, cluster, key, cpus=cpus, gpus=gpus, memory_mib=memory_mib))

    assert not hold("disabled")
    api(server, body={"expected_revision": 0, "policy": POLICY, "confirmed": True})
    assert not hold("unknown", "other")
    assert not hold("ram", memory_mib=9000)
    assert not hold("gpu", gpus=2)
    assert not hold("cpu", cpus=5)
    assert hold("unique") and not hold("unique")
    assert run(cr.release(conn, "unique"))
    assert not hold("unique")


@pytest.mark.parametrize("value", [-1, 1.5, None, True, "0", 2**32])
def test_limits_are_bounded_integers(value):
    with pytest.raises(ValueError):
        cr.validate({**POLICY, "global_jobs": value})


def test_pacific_night_window_is_half_open_across_daylight_saving():
    for when in (
        "2026-03-08T09:00:00+00:00",
        "2026-11-01T08:00:00+00:00",
        "2026-11-01T09:00:00+00:00",
    ):
        assert cr.open_at("night", datetime.fromisoformat(when))
    assert not cr.open_at("night", datetime.fromisoformat("2026-03-08T12:00:00+00:00"))


def test_real_capacity_editor(decisions):  # noqa: F811
    import os
    import subprocess
    from pathlib import Path

    server, _, _, _ = decisions
    if not Path("node_modules/.bin/playwright").exists():
        pytest.skip("requires installed Playwright")
    key = next(k for k, v in server._keys.items() if v == "operator")
    subprocess.run(
        ["npx", "--no-install", "playwright", "test", "--config", "playwright.capacity.config.ts"],
        env={
            **os.environ,
            "CAPACITY_TEST_URL": f"http://127.0.0.1:{server.port}",
            "CAPACITY_TEST_CREDENTIAL": key,
        },
        check=True,
        timeout=75,
    )


def test_reservations_never_accept_credentials_as_cluster_aliases(decisions):  # noqa: F811
    server, _, _, _ = decisions
    for alias in ("hca_" + "a" * 43, "hcj_" + "a" * 32, "a" * 43):
        request = {
            "expected_revision": 0,
            "confirmed": True,
            "policy": {"global_jobs": 3, "clusters": {alias: POLICY["clusters"]["compute"]}},
        }
        assert api(server, body=request)[0] == 400
    assert api(server)[1]["revision"] == 0
