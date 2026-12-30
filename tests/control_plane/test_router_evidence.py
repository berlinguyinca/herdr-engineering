"""Trusted adapter inputs on the real operator database and loopback inbox."""

import time

import pytest

from herdr_engineering.control_plane.router_evidence import (
    Attempt,
    PrivateMuseRegistry,
    Router,
    normalize,
)
from tests.control_plane.test_decision_routes import database, decisions  # noqa: F401


@pytest.mark.parametrize(
    "path,raw,expected",
    [
        ("agar", "scheduled", "accepted"),
        ("agar", "started", "running"),
        ("agar", "refused", "declined"),
        ("agar", "read", None),
        ("agar", "answered", None),
        ("agar", "run_failed", None),
        ("muse", "claimed", None),
        ("muse", "completed", "done"),
        ("muse", "rejected", "declined"),
        ("autospec", "conformance", None),
        ("autospec", "running", "running"),
        ("agar", "blocked", "blocked"),
        ("agar", "cancelled", "cancelled"),
        ("agar", "expired", "expired"),
    ],
)
def test_only_execution_evidence_counts(path, raw, expected):
    assert normalize(path, raw) == expected


def attempt(path="agar", number=1, recipient="worker"):
    return Attempt(path, "dispatch", number, "task", "sender", recipient, "agar", "router", 60)


def test_one_overdue_item_replay_and_acceptance(decisions):  # noqa: F811
    server, call, conn, run = decisions
    router = Router(conn)
    sent = int(time.time() * 1000) - 120_000
    key = attempt()
    run(router.send(key, "send", sent))
    assert call("/count")[1]["count"] == 0
    for _ in range(2):
        result = run(router.refresh(key, allowed=True, as_of_ms=int(time.time() * 1000)))
        assert result["state"] == "sent"
    [item] = call()[1]["items"]
    assert run(conn.fetchval("SELECT count(*) FROM console_decision")) == 1
    run(router.record(key, "scheduled", "scheduled", sent + 5000, actor="worker"))
    assert call("/count")[1]["count"] == 0
    assert (
        call("/" + item["decision_id"] + "/resolve", {"via": "tap", "resolution": "approve"})[0]
        == 404
    )
    assert run(router.read(key, allowed=True))["state"] == "accepted"
    assert run(conn.fetchval("SELECT count(*) FROM console_resolution")) == 0


def test_out_of_order_receipts_revocation_and_freshness(decisions):  # noqa: F811
    _, call, conn, run = decisions
    router = Router(conn)
    key = attempt("agar")
    now = int(time.time() * 1000)
    run(router.send(key, "dispatch", now - 300_000))
    assert run(router.refresh(key, allowed=True, as_of_ms=now - 150_000))["state"] == "unknown"
    assert call("/count")[1]["count"] == 0
    run(router.refresh(key, allowed=True, as_of_ms=now))
    assert call("/count")[1]["count"] == 1
    run(router.refresh(key, allowed=False, as_of_ms=now))
    assert call("/count")[1]["count"] == 0
    with pytest.raises(PermissionError):
        run(router.read(key, allowed=False))
    run(conn.execute("SELECT pg_sleep(0.002)"))
    run(router.refresh(key, allowed=True, as_of_ms=int(time.time() * 1000)))
    assert call("/count")[1]["count"] == 1
    with pytest.raises(PermissionError):
        run(router.record(key, "result", "done", now - 1000, actor="other"))
    for _ in range(2):
        run(router.record(key, "result", "done", now - 1000, actor="worker"))
    run(router.record(key, "accept", "accepted", now - 2000, actor="worker"))
    assert run(router.read(key, allowed=True))["state"] == "done"
    with pytest.raises(ValueError):
        run(router.record(key, "result", "failed", now - 1000, actor="worker"))
    assert call("/count")[1]["count"] == 0


def test_superseded_attempt_cannot_alert_or_consume_new_receipts(decisions):  # noqa: F811
    _, call, conn, run = decisions
    router = Router(conn)
    first, second = attempt(), attempt(number=2, recipient="replacement")
    now = int(time.time() * 1000)
    run(router.send(first, "first", now - 120_000))
    run(router.refresh(first, allowed=True, as_of_ms=now))
    assert call("/count")[1]["count"] == 1
    run(router.send(second, "next", now))
    assert call("/count")[1]["count"] == 0
    with pytest.raises(ValueError):
        run(router.record(first, "event", "accepted", now, actor="worker"))
    assert (
        run(router.refresh(second, allowed=True, as_of_ms=int(time.time() * 1000)))["state"]
        == "sent"
    )
    assert call("/count")[1]["count"] == 0


def test_current_operator_dispatch_snapshot_and_stream_have_the_same_authority(decisions):  # noqa: F811
    from urllib.request import Request, urlopen

    server, call, conn, run = decisions
    router = Router(conn, notify=server._broadcast)
    key = attempt("agar")
    now = int(time.time() * 1000)
    assert run(router.send(key, "new", now))
    assert not run(router.send(key, "new", now))
    assert call("/dispatches", who="viewer")[0] == 403
    assert call("/dispatches")[1]["items"] == []
    url = f"http://127.0.0.1:{server.port}/api/v1/events/stream"
    owner = next(k for k, r in server._keys.items() if r == "operator")
    with urlopen(Request(url, headers={"X-API-Key": owner}), timeout=4) as stream:
        assert b"StreamConnected" in stream.readline()
        stream.readline()
        run(router.refresh(key, allowed=True, as_of_ms=now))
        assert b"DispatchSnapshotChanged" in stream.readline()
    [row] = call("/dispatches")[1]["items"]
    assert row["state"] == "sent" and row["attempt"] == 1
    run(router.record(key, "work", "running", now, actor="worker"))
    assert call("/dispatches")[1]["items"][0]["state"] == "running"
    run(router.refresh(key, allowed=False, as_of_ms=now))
    assert call("/dispatches")[1]["items"] == []


def test_muse_registry_evidence_requires_an_exact_worker_and_attempt(decisions):  # noqa: F811
    server, _, conn, run = decisions
    router = Router(conn)
    key = attempt("muse")
    sender = {"kind": "operator", "id": "sender", "authenticated_by": "api_key"}
    actor = {**sender, "id": "worker"}
    registry = PrivateMuseRegistry()
    name = router.handoff_id(key)
    assert run(
        router.dispatch_muse(
            key,
            "registry-2",
            int(time.time() * 1000) - 5000,
            registry,
            {"source_harness": "pi", "target_harness": "codex", "goal": "private"},
            sender,
            {"sender": "sender", "worker": "worker"},
        )
    )
    registry.transition(name, "claimed", actor)
    run(
        router.sync_muse(
            key,
            registry,
            principals={"sender": "sender", "worker": "worker"},
            allowed=True,
            authorized_ms=int(time.time() * 1000),
        )
    )
    assert run(router.read(key, allowed=True))["state"] == "sent"
    registry.transition(name, "accepted", actor)
    run(
        router.sync_muse(
            key,
            registry,
            principals={"sender": "sender", "worker": "worker"},
            allowed=True,
            authorized_ms=int(time.time() * 1000),
        )
    )
    assert run(router.read(key, allowed=True))["state"] == "accepted"


def test_muse_send_commits_before_registry_and_correlates_api_principals(decisions):  # noqa: F811
    server, _, conn, run = decisions
    registry = PrivateMuseRegistry()
    router = Router(conn)
    key = attempt("muse")
    now = int(time.time() * 1000)
    source = {"kind": "operator", "id": "key:123456789abc", "authenticated_by": "api_key"}
    target = {"kind": "agent", "id": "key:0123456789ab", "authenticated_by": "api_key"}
    binding = {"sender": source["id"], "worker": target["id"]}
    request = {"source_harness": "pi", "target_harness": "codex", "goal": "private"}
    run(router.dispatch_muse(key, "m1", now, registry, request, source, binding))
    assert run(conn.fetchval("SELECT count(*) FROM console_router_attempt")) == 1
    registry_id = router.handoff_id(key)
    assert registry.get(registry_id)["state"] == "queued"
    registry.transition(registry_id, "claimed", target)
    registry.transition(registry_id, "accepted", target)
    run(
        router.sync_muse(
            key,
            registry,
            allowed=True,
            authorized_ms=int(time.time() * 1000),
            principals=binding,
        )
    )
    assert run(router.read(key, allowed=True))["state"] == "accepted"
    assert "private" not in str(run(router.read(key, allowed=True)))


def test_access_revocation_is_not_undone_by_same_generation_refresh(decisions):  # noqa: F811
    _, call, conn, run = decisions
    router = Router(conn)
    key = attempt()
    now = int(time.time() * 1000)
    run(router.send(key, "d1", now - 90000))
    run(router.refresh(key, allowed=False, as_of_ms=now))
    stamp = run(conn.fetchval("SELECT checked_ms FROM console_router_attempt"))
    with pytest.raises(ValueError):
        run(router.refresh(key, allowed=True, as_of_ms=stamp))
    assert call("/count")[1]["count"] == 0


def test_conflict_quarantines_both_snapshots(decisions):  # noqa: F811
    _, call, conn, run = decisions
    router = Router(conn)
    key = attempt()
    now = int(time.time() * 1000)
    run(router.send(key, "first", now - 120_000))
    run(router.refresh(key, allowed=True, as_of_ms=now))
    run(router.record(key, "r", "started", now, actor="worker"))
    with pytest.raises(ValueError):
        run(router.record(key, "r", "failed", now, actor="worker"))
    assert run(router.read(key, allowed=True))["state"] == "unknown"
    assert call("/dispatches")[1]["items"][0]["state"] == "unknown"


def test_long_dispatch_and_expired_snapshot_are_not_actionable(decisions):  # noqa: F811
    from dataclasses import replace

    _, call, conn, run = decisions
    router = Router(conn)
    key = replace(attempt(), dispatch="x" * 128)
    now = int(time.time() * 1000)
    run(router.send(key, "first", now - 120_000))
    run(router.refresh(key, allowed=True, as_of_ms=now))
    [item] = call()[1]["items"]
    assert len(item["title"]) <= 160
    run(
        conn.execute(
            "UPDATE console_router_attempt SET visible_until=clock_timestamp()-interval '1 second'; UPDATE console_decision SET visible_until=clock_timestamp()-interval '1 second'"
        )
    )
    assert call("/count")[1]["count"] == 0
    assert not call()[1]["items"]
    assert not call("/dispatches")[1]["items"]
    assert (
        call("/" + item["decision_id"] + "/resolve", {"via": "tap", "resolution": "approve"})[0]
        == 404
    )


def test_registry_replay_uses_the_same_event_clock(decisions):  # noqa: F811

    server, _, conn, run = decisions
    router = Router(conn)
    key = attempt("muse")
    registry = PrivateMuseRegistry(now=lambda: "2025-01-01T00:00:00+00:00")
    name = router.handoff_id(key)
    sender = {"kind": "operator", "id": "sender", "authenticated_by": "api_key"}
    assert run(
        router.dispatch_muse(
            key,
            "registry-2",
            int(time.time() * 1000) - 5000,
            registry,
            {"source_harness": "pi", "target_harness": "codex", "goal": "test"},
            sender,
            {"sender": "sender", "worker": "worker"},
        )
    )
    registry.transition(name, "claimed", {**sender, "id": "worker"})
    registry.transition(name, "accepted", {**sender, "id": "worker"})
    for view in (registry, PrivateMuseRegistry(snapshot=registry.repo.export_state())):
        assert (
            run(
                router.sync_muse(
                    key,
                    view,
                    principals={"sender": "sender", "worker": "worker"},
                    allowed=True,
                    authorized_ms=int(time.time() * 1000),
                )
            )["state"]
            == "accepted"
        )
    assert run(conn.fetchval("SELECT count(*) FROM console_router_receipt")) == 1


def test_muse_never_redelivers_existing_registry_entries(decisions):  # noqa: F811
    server, _, conn, run = decisions
    key = attempt("muse")
    sender = {"kind": "operator", "id": "sender", "authenticated_by": "api_key"}
    registry = PrivateMuseRegistry()
    router = Router(conn)
    name = router.handoff_id(key)
    body = {"source_harness": "pi", "target_harness": "codex", "goal": "work"}
    registry.create(
        {**body, "handoff_id": name, "source_agent_id": "sender", "target_agent_id": "worker"},
        sender,
    )
    assert not run(
        router.dispatch_muse(
            key,
            "start",
            int(time.time() * 1000),
            registry,
            body,
            sender,
            {"sender": "sender", "worker": "worker"},
        )
    )
    assert (
        run(
            router.sync_muse(
                key,
                registry,
                principals={"sender": "sender", "worker": "worker"},
                allowed=True,
                authorized_ms=int(time.time() * 1000),
            )
        )["state"]
        == "unknown"
    )


def test_resolution_waiting_on_a_row_lock_rechecks_expiration(decisions):  # noqa: F811
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    _, call, conn, run = decisions
    router = Router(conn)
    key = attempt()
    now = int(time.time() * 1000)
    run(router.send(key, "first", now - 120000))
    run(router.refresh(key, allowed=True, as_of_ms=now))
    [item] = call()[1]["items"]
    run(
        conn.execute(
            "UPDATE console_decision SET visible_until=clock_timestamp()+interval '500 milliseconds'"
        )
    )
    with ThreadPoolExecutor(1) as pool:

        async def resolve():
            async with conn.transaction():
                await conn.fetch("SELECT * FROM console_decision FOR UPDATE")
                response = pool.submit(
                    call,
                    "/" + item["decision_id"] + "/resolve",
                    {"via": "tap", "resolution": "approve"},
                )
                await asyncio.sleep(0.7)
            return response

        assert run(resolve()).result()[0] == 404


def test_conflicting_dispatch_quarantines_and_withdraws_the_original(decisions):  # noqa: F811
    _, call, conn, run = decisions
    key = attempt()
    router = Router(conn)
    now = int(time.time() * 1000)
    run(router.send(key, "original", now - 120_000))
    run(router.refresh(key, allowed=True, as_of_ms=now))
    assert call("/count")[1]["count"] == 1
    with pytest.raises(ValueError):
        run(router.send(key, "original", now - 100_000))
    assert call("/count")[1]["count"] == 0
    assert run(router.read(key, allowed=True))["state"] == "unknown"
    assert call("/dispatches")[1]["items"][0]["state"] == "unknown"
    assert (
        run(router.refresh(key, allowed=True, as_of_ms=int(time.time() * 1000)))["state"]
        == "unknown"
    )


def test_changed_muse_request_invalidates_original_dispatch(decisions):  # noqa: F811
    server, _, conn, run = decisions
    registry = PrivateMuseRegistry()
    router = Router(conn)
    key = attempt("muse")
    sent = int(time.time() * 1000) - 120000
    body = {"source_harness": "pi", "target_harness": "codex", "goal": "approved task"}
    actor = {"id": "sender", "authenticated_by": "api_key", "kind": "operator"}
    principals = {"sender": "sender", "worker": "worker"}
    assert run(router.dispatch_muse(key, "new", sent, registry, body, actor, principals))
    run(
        router.sync_muse(
            key,
            registry,
            principals={"sender": "sender", "worker": "worker"},
            allowed=True,
            authorized_ms=int(time.time() * 1000),
        )
    )
    with pytest.raises(ValueError):
        run(
            router.dispatch_muse(
                key, "new", sent, registry, {**body, "goal": "different"}, actor, principals
            )
        )
    assert run(router.read(key, allowed=True))["state"] == "unknown"


def test_bad_late_actor_does_not_commit_earlier_receipts(decisions):  # noqa: F811
    server, _, conn, run = decisions
    key = attempt("muse")
    router = Router(conn)
    sender = {"kind": "operator", "id": "sender", "authenticated_by": "api_key"}
    actor = {**sender, "id": "worker"}
    registry = PrivateMuseRegistry()
    name = router.handoff_id(key)
    assert run(
        router.dispatch_muse(
            key,
            "new",
            int(time.time() * 1000) - 5000,
            registry,
            {"source_harness": "pi", "target_harness": "codex", "goal": "task"},
            sender,
            {"sender": "sender", "worker": "worker"},
        )
    )
    registry.transition(name, "claimed", actor)
    registry.transition(name, "accepted", actor)
    registry.transition(name, "in_progress", {**actor, "id": "other"})
    assert (
        run(
            router.sync_muse(
                key,
                registry,
                principals={"sender": "sender", "worker": "worker"},
                allowed=True,
                authorized_ms=int(time.time() * 1000),
            )
        )["state"]
        == "unknown"
    )
    assert run(conn.fetchval("SELECT count(*) FROM console_router_receipt")) == 0


def test_older_registry_cannot_refresh_visible_receipts(decisions):  # noqa: F811
    from herdr_engineering.control_plane.repo import ControlPlaneRepo

    server, call, conn, run = decisions
    key = attempt("muse")
    router = Router(conn)
    sender = {"kind": "operator", "id": "sender", "authenticated_by": "api_key"}
    actor = {**sender, "id": "worker"}
    registry = PrivateMuseRegistry()
    name = router.handoff_id(key)
    assert run(
        router.dispatch_muse(
            key,
            "new",
            int(time.time() * 1000) - 5000,
            registry,
            {"source_harness": "pi", "target_harness": "codex", "goal": "task"},
            sender,
            {"sender": "sender", "worker": "worker"},
        )
    )
    registry.transition(name, "claimed", actor)
    earlier = ControlPlaneRepo()
    earlier.import_state(registry.repo.export_state())
    assert PrivateMuseRegistry(snapshot=earlier.export_state()).get(name)["state"] == "claimed"
    registry.transition(name, "accepted", actor)
    assert (
        run(
            router.sync_muse(
                key,
                registry,
                principals={"sender": "sender", "worker": "worker"},
                allowed=True,
                authorized_ms=int(time.time() * 1000),
            )
        )["state"]
        == "accepted"
    )
    assert (
        run(
            router.sync_muse(
                key,
                PrivateMuseRegistry(snapshot=earlier.export_state()),
                principals={"sender": "sender", "worker": "worker"},
                allowed=True,
                authorized_ms=int(time.time() * 1000),
            )
        )["state"]
        == "unknown"
    )
    assert call("/dispatches")[1]["items"] == []


def test_generic_writer_cannot_restore_rejected_muse_binding(decisions):  # noqa: F811
    server, call, conn, run = decisions
    key = attempt("muse")
    registry = PrivateMuseRegistry()
    router = Router(conn)
    now = int(time.time() * 1000)
    run(router.send(key, "unbound", now - 120000))
    run(
        router.sync_muse(
            key,
            registry,
            principals={"sender": "sender", "worker": "worker"},
            allowed=True,
            authorized_ms=int(time.time() * 1000),
        )
    )
    with pytest.raises(PermissionError):
        run(router.refresh(key, allowed=True, as_of_ms=int(time.time() * 1000)))
    with pytest.raises(PermissionError):
        run(router.record(key, "x", "accepted", now, actor=key.recipient))
    assert call("/dispatches")[1]["items"] == []


def test_muse_cannot_renew_after_a_later_revocation(decisions):  # noqa: F811
    server, _, conn, run = decisions
    key = attempt("muse")
    registry = PrivateMuseRegistry()
    router = Router(conn)
    actor = {"kind": "operator", "id": "sender", "authenticated_by": "api_key"}
    stamp = int(time.time() * 1000)
    assert run(
        router.dispatch_muse(
            key,
            "dispatch",
            stamp - 90000,
            registry,
            {"source_harness": "pi", "target_harness": "codex", "goal": "work"},
            actor,
            {"sender": "sender", "worker": "worker"},
        )
    )
    run(router.refresh(key, allowed=False, as_of_ms=stamp))
    with pytest.raises(ValueError, match="outdated"):
        run(
            router.sync_muse(
                key,
                registry,
                principals={"sender": "sender", "worker": "worker"},
                allowed=True,
                authorized_ms=stamp - 1000,
            )
        )


def test_dispatch_source_id_cannot_double_as_a_receipt(decisions):  # noqa: F811
    _, call, conn, run = decisions
    key = attempt()
    router = Router(conn)
    stamp = int(time.time() * 1000)
    run(router.send(key, "dispatch", stamp - 120000))
    run(router.refresh(key, allowed=True, as_of_ms=stamp))
    with pytest.raises(ValueError):
        run(router.record(key, "dispatch", "accepted", stamp, actor=key.recipient))
    assert run(router.read(key, allowed=True))["state"] == "unknown"
    assert call("/count")[1]["count"] == 0


def test_new_attempt_can_reuse_old_source_identity(decisions):  # noqa: F811
    _, _, conn, run = decisions
    router = Router(conn)
    now = int(time.time() * 1000)
    assert run(router.send(attempt(), "counter1", now - 120000))
    assert run(router.send(attempt(number=2), "counter1", now))


def test_long_dispatches_share_no_display_identity(decisions):  # noqa: F811
    from dataclasses import replace

    _, call, conn, run = decisions
    router = Router(conn)
    now = int(time.time() * 1000)
    for suffix in ("abc", "def"):
        key = replace(attempt(), dispatch="x" * 125 + suffix)
        run(router.send(key, "counter1", now - 120000))
        run(router.refresh(key, allowed=True, as_of_ms=now))
    assert len({r["title"] for r in call()[1]["items"]}) == 2
    assert len({r["short_title"] for r in call("/voice")[1]["items"]}) == 2


def test_autospec_threshold_uses_the_half_hour_contract():
    assert (
        Attempt(
            "autospec", "dispatch", 1, "task", "sender", "worker", "agar", "router"
        ).threshold_seconds
        == 1800
    )


def test_private_muse_dispatch_refuses_the_viewer_visible_registry(decisions):  # noqa: F811
    server, _, conn, run = decisions
    router = Router(conn)
    key = attempt("muse")
    with pytest.raises(PermissionError):
        run(
            router.dispatch_muse(
                key,
                "send",
                int(time.time() * 1000),
                server.handoffs,
                {"goal": "private", "source_harness": "pi", "target_harness": "codex"},
                {"kind": "operator", "id": "sender", "authenticated_by": "api_key"},
                {"sender": "sender", "worker": "worker"},
            )
        )
    assert not server.handoffs.list()
    assert not server.repo.stream("handoff", router.handoff_id(key))
    assert run(conn.fetchval("SELECT count(*) FROM console_router_attempt")) == 0


@pytest.mark.parametrize("age", [0, 61000])
def test_pending_registry_sync_does_not_revoke_dispatch(decisions, age):  # noqa: F811
    _, _, conn, run = decisions
    router = Router(conn)
    key = attempt("muse")
    now = int(time.time() * 1000)
    run(router.send(key, "sent", now, request_fingerprint="a" * 64))
    assert (
        run(router.sync_muse(key, PrivateMuseRegistry(), allowed=True, authorized_ms=now - age))[
            "state"
        ]
        == "unknown"
    )
    assert run(conn.fetchval("SELECT checked_ms FROM console_router_attempt")) is None
    run(router.sync_muse(key, PrivateMuseRegistry(), allowed=False, authorized_ms=now))
    assert run(conn.fetchval("SELECT checked_ms FROM console_router_attempt")) is not None


@pytest.mark.parametrize("fault", ["gap", "state"])
def test_registry_replay_requires_complete_history(decisions, fault):  # noqa: F811
    _, _, conn, run = decisions
    key = attempt("muse")
    router = Router(conn)
    actor = {"kind": "operator", "id": "sender", "authenticated_by": "api_key"}
    registry = PrivateMuseRegistry()
    assert run(
        router.dispatch_muse(
            key,
            "first",
            int(time.time() * 1000) - 5000,
            registry,
            {"source_harness": "pi", "target_harness": "codex", "goal": "work"},
            actor,
            {"sender": "sender", "worker": "worker"},
        )
    )
    name = router.handoff_id(key)
    for state in ("claimed", "accepted"):
        registry.transition(name, state, {**actor, "id": "worker"})
    saved = registry.repo.export_state()
    stream = saved["events"]["handoff|" + name]
    if fault == "gap":
        del stream[1]
    else:
        stream[2]["payload"]["from"] = "failed"
    view = PrivateMuseRegistry(snapshot=saved)
    assert (
        run(
            router.sync_muse(
                key,
                view,
                principals={"sender": "sender", "worker": "worker"},
                allowed=True,
                authorized_ms=int(time.time() * 1000),
            )
        )["state"]
        == "unknown"
    )


@pytest.mark.parametrize(
    "fault",
    [
        "naive",
        "missing",
        "garbage",
        "absent_map",
        "rebound",
        "actor",
        "queued_time",
        "claimed_time",
        "provenance",
        "harness",
        "duplicate_event_id",
        "empty_event_id",
        "queued_future",
        "claimed_past",
    ],
)
def test_untrusted_muse_receipts_withdraw_an_existing_escalation(decisions, fault):  # noqa: F811
    _, call, conn, run = decisions
    key = attempt("muse")
    router = Router(conn)
    registry = PrivateMuseRegistry()
    actor = {"kind": "operator", "id": "sender", "authenticated_by": "api_key"}
    principals = {"sender": "sender", "worker": "key:worker"}
    stamp = int(time.time() * 1000)
    assert run(
        router.dispatch_muse(
            key,
            "first",
            stamp - 120000,
            registry,
            {"source_harness": "pi", "target_harness": "codex", "goal": "work"},
            actor,
            principals,
        )
    )
    run(router.sync_muse(key, registry, allowed=True, authorized_ms=stamp, principals=principals))
    assert call("/count")[1]["count"] == 1
    name = router.handoff_id(key)
    for state in ("claimed", "accepted"):
        registry.transition(
            name,
            state,
            {**actor, "id": "worker" if fault in ("absent_map", "rebound") else "key:worker"},
        )
    saved = registry.repo.export_state()
    last = saved["events"]["handoff|" + name][-1]
    if fault == "missing":
        del last["source_timestamp"]
    elif fault in ("naive", "garbage"):
        last["source_timestamp"] = "2026-01-01T12:00:00" if fault == "naive" else "bad"
    elif fault in ("queued_time", "claimed_time"):
        saved["events"]["handoff|" + name][int(fault == "claimed_time")]["source_timestamp"] = "bad"
    elif fault in ("queued_future", "claimed_past"):
        saved["events"]["handoff|" + name][int(fault == "claimed_past")]["source_timestamp"] = (
            "2099-01-01T00:00:00Z" if fault == "queued_future" else "1999-01-01T00:00:00Z"
        )
    elif fault == "harness":
        saved["events"]["handoff|" + name][0]["payload"]["target"]["harness"] = "claude"
    elif fault == "duplicate_event_id":
        last["event_id"] = saved["events"]["handoff|" + name][1]["event_id"]
    elif fault == "empty_event_id":
        last["event_id"] = ""
    elif fault == "provenance":
        saved["events"]["handoff|" + name][0]["payload"]["provenance"]["request_fingerprint"] = (
            "0" * 64
        )
    elif fault == "actor":
        last["payload"]["actor"] = "incorrect"
    elif fault == "absent_map":
        principals = None
    else:
        principals = {"sender": "sender", "worker": "worker"}
    result = run(
        router.sync_muse(
            key,
            PrivateMuseRegistry(snapshot=saved),
            allowed=True,
            authorized_ms=int(time.time() * 1000),
            principals=principals,
        )
    )
    assert result["state"] == "unknown"
    assert call("/count")[1]["count"] == 0
    assert not call("/dispatches")[1]["items"]


def test_invalid_muse_registration_never_supersedes_pending_work(decisions):  # noqa: F811
    _, call, conn, run = decisions
    router = Router(conn)
    registry = PrivateMuseRegistry()
    actor = {"kind": "operator", "id": "sender", "authenticated_by": "api_key"}
    principals = {"sender": "sender", "worker": "worker"}
    request = {"source_harness": "pi", "target_harness": "codex", "goal": "work"}
    now = int(time.time() * 1000)
    key = attempt("muse")
    run(router.dispatch_muse(key, "first", now - 120000, registry, request, actor, principals))
    run(router.sync_muse(key, registry, allowed=True, authorized_ms=now, principals=principals))
    for bad in (
        {"source_harness": "pi", "goal": "work"},
        {**request, "target_harness": "invalid"},
        {**request, "goal": ""},
    ):
        with pytest.raises(ValueError):
            run(
                router.dispatch_muse(
                    attempt("muse", 2), "next", now, registry, bad, actor, principals
                )
            )
        assert call("/count")[1]["count"] == 1
    assert run(
        router.dispatch_muse(attempt("muse", 2), "next", now, registry, request, actor, principals)
    )


@pytest.mark.parametrize("partial", [False, True])
def test_muse_registration_collision_preserves_overdue_attempt(decisions, partial):  # noqa: F811
    _, call, conn, run = decisions
    actor = {"kind": "operator", "id": "sender", "authenticated_by": "api_key"}
    principals = {"sender": "sender", "worker": "worker"}
    request = {"source_harness": "pi", "target_harness": "codex", "goal": "work"}
    now = int(time.time() * 1000)
    router = Router(conn)
    registry = PrivateMuseRegistry()
    first, second = attempt("muse"), attempt("muse", 2)
    run(router.dispatch_muse(first, "first", now - 120000, registry, request, actor, principals))
    run(router.sync_muse(first, registry, allowed=True, authorized_ms=now, principals=principals))
    registry.create({**request, "handoff_id": router.handoff_id(second)}, actor)
    if partial:
        registry.transition(router.handoff_id(second), "claimed", actor)
        snapshot = registry.repo.export_state()
        del snapshot["events"]["handoff|" + router.handoff_id(second)][0]
        registry = PrivateMuseRegistry(snapshot=snapshot)
    assert not run(router.dispatch_muse(second, "next", now, registry, request, actor, principals))
    assert call("/count")[1]["count"] == 1
    assert run(conn.fetchval("SELECT max(attempt) FROM console_router_attempt")) == 1


def test_conflicting_concurrent_registrations_cannot_authorize_delivery(decisions):  # noqa: F811
    import asyncio

    import asyncpg

    _, _, conn, run = decisions
    registry = PrivateMuseRegistry()
    key = attempt("muse")
    now = int(time.time() * 1000)

    async def concurrent():
        socket = await conn.fetchval("SHOW unix_socket_directories")
        other = await asyncpg.connect(f"postgresql://t@/postgres?host={socket}")
        try:

            async def submit(db, goal):
                return await Router(db).dispatch_muse(
                    key,
                    "first",
                    now,
                    registry,
                    {"source_harness": "pi", "target_harness": "codex", "goal": goal},
                    {"kind": "operator", "id": "sender", "authenticated_by": "api_key"},
                    {"sender": "sender", "worker": "worker"},
                )

            return await asyncio.gather(
                submit(conn, "one"), submit(other, "two"), return_exceptions=True
            )
        finally:
            await other.close()

    results = run(concurrent())
    assert True not in results and any(isinstance(e, ValueError) for e in results)
    assert run(conn.fetchval("SELECT conflicted FROM console_router_attempt")) is True
