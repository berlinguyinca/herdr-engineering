"""Control-only routes over HTTP with a real, isolated Herdr server."""

import asyncio
import json
from dataclasses import replace
from uuid import uuid4

import pytest

pytest.importorskip("aiohttp")

from herdr_engineering.terminal_gateway import GatewayConfigError, parse_config  # noqa: E402
from herdr_engineering.terminal_gateway_sessions import _session_key  # noqa: E402
from tests.test_session_checkpoint_routes import Setup, host, work  # noqa: E402,F401
from tests.test_terminal_gateway import IPAD, drive  # noqa: E402


@pytest.mark.herdr_server
def test_revocation_while_a_change_is_queued_prevents_execution(host, work, tmp_path):  # noqa: F811
    gateway = Setup(tmp_path, work, host[0]).gateway()

    async def scenario(client):
        before = await gateway._snapshot()
        async with gateway._changes:
            queued = asyncio.create_task(client.post("/v1/workspaces", json={}))
            async with asyncio.timeout(5):
                while not gateway._queued:
                    await asyncio.sleep(0.01)
            gateway.cfg = replace(gateway.cfg, control_nodes=frozenset())
        assert (await queued).status == 403
        assert gateway._queued == 0
        assert len((await gateway._snapshot())["panes"]) == len(before["panes"])
        assert not gateway.cfg.audit_log.exists()

    drive(gateway, scenario)


@pytest.mark.parametrize("name", ["review_roots", "worktree_roots"])
def test_checkout_roots_require_canonical_paths(tmp_path, name):
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    raw = {"bind": "100.64.0.8", "users": ["reader"], name: [str(alias / "repo")]}
    with pytest.raises(GatewayConfigError, match=name):
        parse_config(raw, state_dir=tmp_path)
    assert getattr(parse_config({**raw, name: [str(real)]}, state_dir=tmp_path), name) == (real,)


@pytest.mark.herdr_server
def test_control_routes_check_permissions_before_parsing_or_mutation(host, work, tmp_path):  # noqa: F811
    setup = Setup(tmp_path, work, host[0])

    async def scenario(client):
        for route in ("launch", "project-layout", "handovers", "handovers/other/dispatch"):
            assert (await client.post("/v1/" + route, data=b"bad")).status == 403
        for route in ("schedules", "usage", "handovers/other", f"panes/{setup.pane}/review"):
            assert (await client.get("/v1/" + route)).status == 403
        assert (await client.delete("/v1/handovers/other")).status == 403

    gateway = setup.gateway(native_handover=True)
    drive(gateway, scenario, source="127.0.0.3")
    assert not gateway.cfg.audit_log.exists()


@pytest.mark.herdr_server
def test_native_routes_refuse_conflicts_and_missing_audit_before_herdr(host, work, tmp_path):  # noqa: F811
    setup = Setup(tmp_path, work, host[0])
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps({"owner": IPAD.user, "projects": {}, "routines": [], "accounts": []})
    )
    report.chmod(0o600)
    gateway = setup.gateway(native_handover=True, native_report=report)
    gateway.cfg.audit_log.mkdir(parents=True)
    second = json.loads(
        setup.herdr._herdr("workspace", "create", "--cwd", str(work), "--no-focus").stdout
    )["result"]["root_pane"]["pane_id"]
    setup.herdr._herdr(
        "pane", "report-agent", second, "--source", "test", "--agent", "claude", "--state", "idle"
    )
    setup.herdr._herdr(
        "pane",
        "report-agent-session",
        second,
        "--source",
        "herdr:claude",
        "--agent",
        "claude",
        "--agent-session-id",
        str(uuid4()),
    )

    async def scenario(client):
        for route in ("launch", "project-layout", "handovers"):
            assert (await client.post("/v1/" + route, data=b"bad")).status == 415
        for route, key in (("usage", "accounts"), ("schedules", "schedules")):
            answer = await client.get("/v1/" + route)
            assert answer.status == 200 and await answer.json() == {key: []}
        report.chmod(0o644)
        assert (await client.get("/v1/usage")).status == 404
        before = await gateway._snapshot()

        def target(pane_id):
            pane = next(item for item in before["panes"] if item["pane_id"] == pane_id)
            return {
                **{key: pane[key + "_id"] for key in ("pane", "tab", "terminal", "workspace")},
                "agent": pane["agent"],
                "session": _session_key(pane),
            }

        source, destination = target(setup.pane), target(second)
        draft = await client.post(
            "/v1/handovers",
            json={
                "source": source,
                "destination": destination,
                "context": "Inspect the checkout",
                "request_id": str(uuid4()),
            },
        )
        assert draft.status == 200
        job = await draft.json()
        path = f"/v1/handovers/{job['id']}"
        assert (await client.get(path)).status == 200
        dispatch = {"confirmed": True, "prompt": job["prompt"]}
        previous = gateway.cfg
        async with gateway._changes:
            queued = asyncio.create_task(client.post(path + "/dispatch", json=dispatch))
            async with asyncio.timeout(5):
                while not gateway._changes._waiters:
                    await asyncio.sleep(0.01)
            gateway.cfg = replace(previous, control_nodes=frozenset())
        assert (await queued).status == 403
        gateway.cfg = previous
        assert (await client.post(path + "/dispatch", json=dispatch)).status == 503
        assert (await (await client.get(path)).json())["status"] == "ready"
        assert (await client.delete(path)).status == 200
        launch = {"from_pane": setup.pane, "agent": "claude"}
        layout = {"project": "Test", "confirmed": True, "panes": [{**source, "purpose": "Review"}]}
        for route, body in (("launch", launch), ("project-layout", layout)):
            async with gateway._changes:
                assert (await client.post("/v1/" + route, json=body)).status == 409
            assert (await client.post("/v1/" + route, json=body)).status == 503
        after = await gateway._snapshot()
        assert [p["pane_id"] for p in after["panes"]] == [p["pane_id"] for p in before["panes"]]

    drive(gateway, scenario)
