"""Decision API with a real loopback listener and private PostgreSQL."""

import json
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.bridge import PostgresSource, load_into
from herdr_engineering.control_plane.decision_inbox import DecisionDraft, InboxError
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_inspector_write_modes import database as private_database

database = private_database


@pytest.fixture
def decisions(database):
    _, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    source = PostgresSource(dsn=f"postgresql://t@/postgres?host={socket}")
    repo = ControlPlaneRepo()
    load_into(repo, source)
    keys = {name: secrets.token_hex(32) for name in ("owner", "other", "viewer")}
    server = ControlPlaneServer(
        repo,
        api_keys={key: "viewer" if who == "viewer" else "operator" for who, key in keys.items()},
        port=0,
    )
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    server.wait_until_ready()

    def call(path="", body=None, who="owner"):
        headers = {"Content-Type": "application/json"}
        if who:
            headers["X-API-Key"] = keys[who]
        request = Request(
            f"http://127.0.0.1:{server.port}/api/v1/decisions" + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers,
        )
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.load(error)

    try:
        yield server, call, conn, run
    finally:
        server.shutdown()
        thread.join(timeout=5)
        source.close()


def draft(**changes):
    data = dict(
        kind="out_of_class",
        title="Resume worker",
        one_line_consequence="Resume one session",
        project_id="agar",
        milestone_id="enrollment",
        context={"event": "internal-only"},
        proposed_class="resume-small",
    )
    return DecisionDraft(**{**data, **changes})


def test_operator_only_routes_and_durable_decisions(decisions):
    server, call, conn, run = decisions
    assert call(who=None)[0] in (401, 403)
    assert call(who="viewer")[0] == 403
    assert call("?tenant_id=other")[0] == 400
    assert call("/count") == (200, {"count": 0})
    key = server.decisions.submit(draft(), source_ref="item-1")
    assert key == server.decisions.submit(draft(), source_ref="item-1")
    with pytest.raises(InboxError):
        server.decisions.submit(draft(title="different"), source_ref="item-1")
    status, page = call()
    assert status == 200 and page["count"] == 1 and page["items"][0]["decision_id"] == key
    assert "internal-only" not in json.dumps(page)
    assert call("/voice")[1]["items"][0]["short_title"] == "Resume worker"
    path = f"/{key}/resolve"
    payload = {"resolution": "approve_as_class", "via": "tap"}
    assert call(path, payload, "viewer")[0] == 403
    assert call(path, {**payload, "actor": "forged"})[0] == 400
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: call(path, payload), range(2)))
    assert sorted(r[0] for r in results) == [200, 409]
    assert call("/count") == (200, {"count": 0})
    assert server.decisions.submit(draft(), source_ref="item-1") == key
    assert call()[1]["items"] == []
    row = run(conn.fetchrow("SELECT * FROM console_resolution WHERE decision_id=$1", key))
    assert json.loads(row["snapshot"])["context"]["event"] == "internal-only"
    assert json.loads(row["handoff"])["proposed_class"] == "resume-small"
    assert row["actor"].startswith("key:")


def test_voice_bound_to_action_and_operator_and_routine_only_audited(decisions):
    server, call, conn, run = decisions
    assert (
        server.decisions.submit(
            draft(kind="money_decision", amount=3, currency="USD", class_ceiling=4),
            source_ref="routine",
        )
        is None
    )
    assert call("/count")[1]["count"] == 0
    assert run(conn.fetchval("SELECT count(*) FROM console_decision WHERE routine")) == 1
    key = server.decisions.submit(draft(), source_ref="item-2")
    path = f"/{key}/resolve"
    payload = {"resolution": "deny", "via": "voice"}
    assert call(path, payload)[0] == 409
    status, shown = call(f"/{key}/show", {"resolution": "deny"})
    assert status == 200 and shown["decision_id"] == key
    confirmed = {**payload, "confirmation": shown["confirmation"]}
    assert call(path, confirmed, "other")[0] == 409
    assert call(path, {**confirmed, "resolution": "approve"})[0] == 409
    assert call(path, confirmed)[0] == 409
    _, shown = call(f"/{key}/show", {"resolution": "deny"})
    confirmed["confirmation"] = shown["confirmation"]
    assert call(path, confirmed)[0] == 200
    assert call(path, confirmed)[0] == 409


def test_scheduled_batch_wakes_the_existing_authenticated_stream_once(decisions):
    from datetime import UTC, datetime

    from herdr_engineering.control_plane.decision_routes import schedule_from

    server, _, _, _ = decisions
    server.decisions.schedule = schedule_from(
        {"tz": "America/Los_Angeles", "times": ["08:00", "18:00"]}
    )
    at = datetime(2026, 12, 30, 16, tzinfo=UTC)
    key = next(k for k, role in server._keys.items() if role == "operator")
    url = f"http://127.0.0.1:{server.port}/api/v1/events/stream"
    with urlopen(Request(url, headers={"X-API-Key": key}), timeout=4) as response:
        assert b"StreamConnected" in response.readline()
        response.readline()
        server.decisions.submit(draft(), source_ref="1")
        assert not server.decisions.tick(at.replace(hour=15))
        assert server.decisions.tick(at)
        assert not server.decisions.tick(at)
        data = response.readline()
        assert b"DecisionInboxChanged" in data and b"internal-only" not in data


@pytest.mark.parametrize("checkpoints", [False, True])
def test_the_server_delivers_scheduled_hints_with_either_storage(database, checkpoints):
    from datetime import UTC, datetime, timedelta

    from herdr_engineering.control_plane.decision_routes import schedule_from

    _, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    source = PostgresSource(
        dsn=f"postgresql://t@/postgres?host={socket}", use_checkpoints=checkpoints
    )
    repo = ControlPlaneRepo()
    load_into(repo, source)
    assert isinstance(repo._durable_history, PostgresSource) is not checkpoints
    now = datetime.now(UTC)
    server = ControlPlaneServer(
        repo,
        api_keys={secrets.token_hex(32): "operator"},
        port=0,
        decision_schedule=schedule_from(
            {"times": [(now + timedelta(minutes=n)).strftime("%H:%M") for n in range(3)]}
        ),
    )
    hinted = threading.Event()
    server.decisions.notify = lambda event: hinted.set()
    server.decisions.submit(draft(), source_ref="before-start")
    assert not hinted.is_set()
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    try:
        assert hinted.wait(10)
    finally:
        server.shutdown()
        thread.join(timeout=5)
        source.close()


@pytest.mark.parametrize("checkpoints", [False, True])
def test_a_decision_request_after_the_storage_closed_fails_at_once(database, checkpoints):
    from herdr_engineering.control_plane.decision_routes import DecisionService
    from herdr_engineering.control_plane.projection_history import DurableHistoryUnavailable

    _, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    source = PostgresSource(
        dsn=f"postgresql://t@/postgres?host={socket}", use_checkpoints=checkpoints
    )
    repo = ControlPlaneRepo()
    load_into(repo, source)
    service = DecisionService(repo, lambda event: None)
    assert service.read("count") == {"count": 0}
    source.close()
    raised = []

    def read():
        try:
            service.read("count")
        except DurableHistoryUnavailable as error:
            raised.append(error)

    # A request against a stopped loop waits forever, so watch it from outside.
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(timeout=5)
    assert not reader.is_alive() and len(raised) == 1


def test_expired_confirmation_cannot_resolve(decisions):
    server, call, conn, run = decisions
    key = server.decisions.submit(draft(), source_ref="1")
    _, shown = call(f"/{key}/show", {"resolution": "approve"})
    run(conn.execute("UPDATE console_voice_challenge SET shown_at=shown_at-interval '6 minutes'"))
    assert (
        call(
            f"/{key}/resolve",
            {"resolution": "approve", "via": "voice", "confirmation": shown["confirmation"]},
        )[0]
        == 409
    )
    assert call("/count")[1]["count"] == 1


def test_chat_pings_are_audit_only_and_unknown_kinds_are_rejected(decisions):
    server, call, conn, run = decisions
    assert (
        server.decisions.submit(draft(kind="chat_ping", proposed_class=None), source_ref="ping")
        is None
    )
    assert run(conn.fetchval("SELECT count(*) FROM console_decision WHERE routine")) == 1
    assert call("/count")[1]["count"] == 0
    with pytest.raises(InboxError):
        server.decisions.submit(draft(kind="not-a-kind"), source_ref="invalid")


def test_replays_preserve_number_types_and_current_digest_policy(decisions):
    from datetime import UTC, datetime, timedelta

    from herdr_engineering.control_plane.decision_routes import schedule_from

    server, call, _, _ = decisions
    off = (datetime.now(UTC) + timedelta(hours=5)).strftime("%H:%M")
    server.decisions.schedule = schedule_from({"times": [off], "urgency_override_enabled": True})
    normal = draft(context={"amount": 1e20})
    key = server.decisions.submit(normal, source_ref="a")
    assert server.decisions.submit(normal, source_ref="a") == key
    with pytest.raises(InboxError):
        server.decisions.submit(draft(context={"amount": 10**20}), source_ref="a")
    urgent = draft(kind="escalation", escalation_reason="emergency_stop", urgent=True)
    stop = server.decisions.submit(urgent, source_ref="b")
    assert [item["decision_id"] for item in call("/digest")[1]["items"]] == [stop]
    server.decisions.schedule = schedule_from({"times": [off]})
    assert call("/digest")[1]["items"] == []
    assert call("/count")[1]["count"] == 2


def test_private_context_never_prevents_public_summary_read(decisions):
    server, call, _, _ = decisions
    key = server.decisions.submit(draft(context={"control": "a\0b"}), source_ref="unusual")
    assert call()[1]["items"][0]["decision_id"] == key
    assert call(f"/{key}/resolve", {"resolution": "deny", "via": "tap"})[0] == 200


def test_viewer_stream_skips_private_inbox_hints(decisions):
    server, _, _, _ = decisions
    key = next(k for k, role in server._keys.items() if role == "viewer")
    url = f"http://127.0.0.1:{server.port}/api/v1/events/stream"
    with urlopen(Request(url, headers={"X-API-Key": key}), timeout=4) as response:
        assert b"StreamConnected" in response.readline()
        response.readline()
        server.decisions._changed()
        server.repo.record_event("session", "public", "SessionStarted", {"status": "running"})
        assert b"SessionStarted" in response.readline()


def test_show_replaces_the_operators_previous_voice_confirmation(decisions):
    server, call, _, _ = decisions
    key = server.decisions.submit(draft(), source_ref="replacement")
    old, current = [
        call(f"/{key}/show", {"resolution": "approve"})[1]["confirmation"] for _ in range(2)
    ]
    assert old != current
    payload = {"resolution": "approve", "via": "voice"}
    assert call(f"/{key}/resolve", {**payload, "confirmation": old})[0] == 409
    assert call(f"/{key}/resolve", {**payload, "confirmation": current})[0] == 200


def test_enable_overrides_for_existing_urgent_selections(decisions):
    from datetime import UTC, datetime, timedelta

    from herdr_engineering.control_plane.decision_routes import schedule_from

    server, call, _, _ = decisions
    off = (datetime.now(UTC) + timedelta(hours=4)).strftime("%H:%M")
    server.decisions.schedule = schedule_from({"times": [off]})
    item = server.decisions.submit(
        draft(kind="escalation", escalation_reason="emergency_stop", urgent=True),
        source_ref="emergency",
    )
    assert call("/digest")[1]["items"] == []
    assert not call()[1]["items"][0]["urgent"]
    server.decisions.schedule = schedule_from({"times": [off], "urgency_override_enabled": True})
    assert [i["decision_id"] for i in call("/digest")[1]["items"]] == [item]


def test_decision_audit_rejects_credential_bearing_drafts_and_references(decisions):
    server, _, conn, run = decisions
    credential = "ghp_" + "P7z2" * 10
    for field in (
        {"context": {"notes": [credential]}},
        {"title": credential},
        {"context": {credential: "detail"}},
    ):
        with pytest.raises(InboxError, match="credential"):
            server.decisions.submit(draft(**field), source_ref="sensitive")
    with pytest.raises(InboxError, match="credential"):
        server.decisions.submit(draft(), source_ref=credential)
    assert run(conn.fetchval("SELECT count(*) FROM console_decision")) == 0


def test_operator_schedule_example_loads_through_fleet_config(tmp_path):
    from pathlib import Path

    from herdr_engineering.control_plane.decision_routes import schedule_from
    from herdr_engineering.fleet_config import load_fleet_config

    guide = Path(__file__).resolve().parents[2] / "docs/operations/decision-inbox.md"
    path = tmp_path / "fleet.yaml"
    path.write_text(guide.read_text().split("```yaml\n")[1].split("```")[0])
    path.chmod(0o600)
    config = load_fleet_config(path).section("control_plane")
    schedule = schedule_from(config["decision_schedule"])
    assert str(schedule.tz) == "America/Los_Angeles"
