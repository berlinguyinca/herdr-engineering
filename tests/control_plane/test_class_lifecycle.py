"""End-to-end policy operations with a throwaway database and loopback operator API."""

import hashlib
import json
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.bridge import PostgresSource, load_into
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_inspector_write_modes import database as private_database

database = private_database
RULE = {
    "name": "read-status",
    "action_types": ["fleet.read"],
    "scope": {"services": ["builder"]},
    "spend_ceiling": 4,
    "currency": "USD",
    "window_seconds": 3600,
    "project": "herdr-platform",
}


@pytest.fixture
def controls(database, request, tmp_path):
    _, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    source = PostgresSource(dsn=f"postgresql://t@/postgres?host={socket}")
    repo = ControlPlaneRepo()
    load_into(repo, source)
    keys = {role: secrets.token_hex(32) for role in ("owner", "operator", "viewer")}
    actor = "key:" + hashlib.sha256(keys["owner"].encode()).hexdigest()[:12]
    if getattr(request, "param", None) == "no-owner":
        actor = None
        keys["empty"] = ""
    from herdr_engineering.fleet_config import FleetConfigStore

    keys["viewer"] = "v" + secrets.token_hex(20)
    agent = "a" + secrets.token_hex(20)
    host = secrets.token_urlsafe(32)
    path = tmp_path / "fleet.yaml"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "sections": {},
                "hosts": {
                    "test": {"roles": [], "token_sha256": hashlib.sha256(host.encode()).hexdigest()}
                },
            }
        )
    )
    path.chmod(0o600)
    server = ControlPlaneServer(
        ci_fix={"enabled": True, "hosts": ["test"], "agent_api_key": agent},
        repo=repo,
        fleet_config=FleetConfigStore(path),
        api_keys={k: ("viewer" if r == "viewer" else "operator") for r, k in keys.items()},
        policy_class_owner=actor,
        port=0,
    )
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    server.wait_until_ready()

    def call(path="", body=None, role="owner"):
        if callable(body):
            body = body({**keys, "agent": agent, "host": host})
        request = Request(
            f"http://127.0.0.1:{server.port}/api/v1/policy-classes" + path,
            headers={"Content-Type": "application/json", "X-API-Key": keys[role]},
            data=json.dumps(body).encode() if body is not None else None,
        )
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            return exc.code, json.load(exc)

    try:
        yield call, conn, run, actor
    finally:
        server.shutdown()
        thread.join(timeout=4)
        source.close()


def test_activation_requires_exact_owner_confirmation_and_audits_every_change(controls):
    call, conn, run, owner = controls
    assert call("", RULE, "viewer")[0] == 403
    assert call("", dict(RULE, state="active"))[0] == 400
    status, proposal = call("", RULE, "operator")
    assert status == 201 and proposal["state"] == "proposed" and not proposal["active"]
    assert call("", RULE)[0] == 409
    assert call("/read-status/approve", {"version": 1}, "operator")[0] == 403
    assert call("/read-status/approve", {"version": 1, "confirmed": True}, "operator")[0] == 403
    assert call("/read-status/approve", {"version": 1})[0] == 400
    assert call("/read-status/approve", {"version": 1, "confirmed": True})[1]["active"]
    assert call("/read-status/suspend", {"version": 1})[0] == 409
    assert not call("/read-status/suspend", {"version": 2})[1]["active"]
    assert call("/read-status/resume", {"version": 3, "confirmed": True})[1]["active"]
    wide = {
        "version": 4,
        "confirmed": True,
        "field": "ceiling",
        "value": 6,
        "reason": "extra checks",
    }
    assert call("/read-status/widen", wide)[1]["ceiling"] == 6
    assert call("/read-status/revoke", {"version": 5})[1]["state"] == "revoked"
    assert call("/read-status/resume", {"version": 6, "confirmed": True})[0] == 400
    [row] = call()[1]["classes"]
    assert row["version"] == 6 and not row["active"]
    records = run(conn.fetch("SELECT actor,operation FROM console_policy_change ORDER BY version"))
    assert [r["operation"] for r in records] == [
        "propose",
        "approve",
        "suspend",
        "resume",
        "widen",
        "revoke",
    ]
    assert all(r["actor"] == owner for r in records[1:])


def test_conflicting_confirmations_cannot_both_win(controls):
    call, _, _, _ = controls
    assert call("", RULE)[0] == 201

    def approve(_):
        return call("/read-status/approve", {"version": 1, "confirmed": True})[0]

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(approve, range(2))) == [200, 409]
    assert call("?tenant_id=other")[0] == 400
    assert (
        call(
            "/read-status/widen",
            {
                "confirmed": True,
                "version": 2,
                "value": 40,
                "field": "ceiling",
                "reason": "not owner",
            },
            "operator",
        )[0]
        == 403
    )
    assert call()[1]["classes"][0]["ceiling"] == 4


def test_expired_class_cannot_be_revived_by_a_longer_window(controls):
    call, conn, run, _ = controls
    call("", RULE)
    assert call("/read-status/approve", {"version": 1, "confirmed": True})[0] == 200
    run(conn.execute("UPDATE console_policy_change SET changed_at=changed_at-interval '2 hours'"))
    assert (
        call(
            "/read-status/widen",
            {
                "version": 2,
                "confirmed": True,
                "reason": "expired class",
                "field": "window",
                "value": 14400,
            },
        )[0]
        == 400
    )
    assert not call()[1]["classes"][0]["active"]


def test_credentials_are_never_accepted_as_proposal_metadata(controls):
    call, conn, run, _ = controls
    value = "ghp_" + "A1a2B3b4" * 4
    assert call("", {**RULE, "description": value})[0] == 400
    assert run(conn.fetchval("SELECT count(*) FROM console_policy_change")) == 0


def test_waiting_proposal_has_no_running_budget_clock(controls):
    call, _, _, _ = controls
    _, draft = call("", RULE)
    assert draft["window"] == {"seconds": 3600, "started_at": None, "closed_at": None}
    _, active = call("/read-status/approve", {"version": 1, "confirmed": True})
    assert active["window"]["started_at"] >= draft["created_at"]
    assert active["window"]["closed_at"] == active["window"]["started_at"] + 3600


def test_revoked_and_expired_grants_do_not_fill_the_live_class_limit(controls):
    from herdr_engineering.control_plane.class_lifecycle import _operation
    from herdr_engineering.control_plane.policy_classes import MAX_ENTRIES

    call, conn, run, actor = controls

    async def fill():
        for n in range(MAX_ENTRIES):
            name = f"previous-{n}"
            await _operation(conn, "propose", name, actor, {**RULE, "name": name})
            await _operation(
                conn,
                "revoke" if n % 2 else "approve",
                name,
                actor,
                {"version": 1, "confirmed": True},
            )
        await conn.execute(
            "UPDATE console_policy_change SET changed_at=changed_at-interval '2 hours'"
        )

    run(fill())
    assert call("", RULE)[0] == 201


def test_a_full_catalog_tells_the_operator_to_revoke_a_class(controls):
    from herdr_engineering.control_plane.class_lifecycle import _operation
    from herdr_engineering.control_plane.policy_classes import MAX_ENTRIES

    call, conn, run, actor = controls

    async def fill():
        for n in range(MAX_ENTRIES):
            name = f"live-{n}"
            await _operation(conn, "propose", name, actor, {**RULE, "name": name})

    run(fill())
    status, refused = call("", RULE)
    assert status == 409
    assert refused["error"] == "the policy catalog is full; revoke a class first"


def test_unconfigured_or_invalid_owner_cannot_approve():
    from herdr_engineering.control_plane.class_lifecycle import check_owner

    assert check_owner(None, {}) is None
    with pytest.raises(ValueError):
        check_owner("key:invalid", {})


@pytest.mark.parametrize("controls", ["no-owner"], indirect=True)
def test_empty_credentials_and_operator_without_owner_cannot_grant(controls):
    call, _, _, _ = controls
    assert call("", RULE, "empty")[0] in (401, 403)
    assert call("", RULE, "operator")[0] == 201
    assert call("/read-status/approve", {"version": 1, "confirmed": True}, "operator")[0] == 403
    assert call("/read-status/revoke", {"version": 1}, "operator")[0] == 403


@pytest.mark.parametrize("credential", ["", "  "])
def test_blank_operator_is_never_an_owner(credential):
    from herdr_engineering.control_plane.class_lifecycle import check_owner

    owner = "key:" + hashlib.sha256(credential.encode()).hexdigest()[:12]
    with pytest.raises(ValueError):
        check_owner(owner, {credential: "operator"})


def test_operator_metadata_cannot_contain_configured_credentials(controls):
    call, conn, run, _ = controls
    assert (
        call("", lambda keys: dict(RULE, description="report " + keys["owner"]), "operator")[0]
        == 400
    )
    assert call("", lambda keys: dict(RULE, scope={"services": [keys["viewer"]]}))[0] == 400
    assert run(conn.fetchval("SELECT count(*) FROM console_policy_change")) == 0


def test_independent_database_clients_serialize_approval(controls):
    import asyncio

    import asyncpg

    from herdr_engineering.control_plane.class_lifecycle import VersionConflict, _operation

    call, conn, run, owner = controls
    assert call("", RULE)[0] == 201
    socket = run(conn.fetchval("SHOW unix_socket_directories"))

    async def race():
        async def approve():
            peer = await asyncpg.connect(f"postgresql://t@/postgres?host={socket}")
            try:
                result = await _operation(
                    peer, "approve", "read-status", owner, {"version": 1, "confirmed": True}
                )
                return result["version"]
            except VersionConflict:
                return 0
            finally:
                await peer.close()

        return await asyncio.gather(approve(), approve())

    assert sorted(run(race())) == [0, 2]


def test_fixed_protocol_fields_do_not_block_emergency_actions():
    from herdr_engineering.control_plane.class_lifecycle import _validate

    _validate("suspend", {"version": 1}, {"version": "viewer"})
    _validate("revoke", {"version": 2}, {"ver": "operator"})


def test_changed_owner_requires_a_restart():
    from herdr_engineering.cli import RESTART_REQUIRED_KEYS

    assert "policy_class_owner" in RESTART_REQUIRED_KEYS


def test_dedicated_runner_key_cannot_enter_metadata(controls):
    call, conn, run, _ = controls
    assert call("", lambda keys: dict(RULE, description="run " + keys["agent"]))[0] == 400
    assert run(conn.fetchval("SELECT count(*) FROM console_policy_change")) == 0


def test_host_access_never_enters_policy_descriptions(controls):
    call, conn, run, _ = controls
    assert call("", lambda keys: dict(RULE, description="note: " + keys["host"] + "."))[0] == 400
    assert run(conn.fetchval("SELECT count(*) FROM console_policy_change")) == 0


def test_native_host_credentials_cannot_be_embedded_in_longer_aliases(controls):
    call, conn, run, _ = controls
    assert (
        call("", lambda keys: dict(RULE, description="prefix" + keys["host"] + "suffix"))[0] == 400
    )
    assert run(conn.fetchval("SELECT count(*) FROM console_policy_change")) == 0


@pytest.mark.parametrize("prefix,length", [("hca_", 32), ("hcn_", 24), ("hcj_", 24), ("hcr_", 32)])
def test_collaboration_authentication_material_cannot_enter_class_history(prefix, length):
    from herdr_engineering.control_plane.class_lifecycle import _validate

    with pytest.raises(ValueError):
        _validate(
            "propose",
            dict(RULE, description="reference " + prefix + secrets.token_urlsafe(length)),
            {},
        )
