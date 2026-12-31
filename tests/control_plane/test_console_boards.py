"""Board snapshots over real session and handoff state, PostgreSQL and loopback HTTP."""

import json

from herdr_engineering.control_plane.handoffs import HandoffRegistry
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_project_planning_api import database, planning  # noqa: F401


def test_authorized_board_does_not_export_raw_context(planning):  # noqa: F811
    read, _, _, repo = planning
    assert read("boards", False)[0] in (401, 403)
    repo.upsert_host("h", "host", "192.0.2.11", inventory={"note": "private journal"})
    repo.upsert_session(
        "one",
        host_id="h",
        status="working",
        model="local",
        agent_role="pi",
        pane_id="p",
        cmdline="private invocation",
        cwd="/private/work",
        summary="private details",
    )
    status, body = read("boards")
    assert status == 200
    assert not any(value in json.dumps(body) for value in ("private", "192.0.2.11"))
    [session] = body["coordination"]["items"]
    assert session["state"] == "working" and session["session_id"] == "one"
    assert session["model"] == "local" and session["host_id"] == "h"
    assert body["health"]["items"][0]["host_id"] == "h"
    assert {p["project_id"] for p in body["budget"]["items"]} == {
        "herdr-platform",
        "agar",
        "pi-engineering",
        "inferweave",
    }
    assert all(p["spend"] is None for p in body["budget"]["items"])
    assert read("boards?tenant_id=other")[0] == 400
    repo.upsert_session("one", host_id="h", status="failed")
    assert read("boards")[1]["coordination"]["items"][0]["state"] == "dead"


def test_handoff_transitions_do_not_follow_agent_aliases():
    from herdr_engineering.control_plane.console_boards import coordination

    repo = ControlPlaneRepo()
    registry = HandoffRegistry(repo)
    for sid in ("one", "two"):
        repo.upsert_session(sid, status="running", agent_role="pi")
    actor = {"kind": "operator", "id": "local", "authenticated_by": "api_key"}
    registry.create(
        {
            "handoff_id": "example",
            "source_session_id": "one",
            "source_agent_id": "pi",
            "source_harness": "pi",
            "target_harness": "codex",
            "goal": "never echo this",
        },
        actor,
    )
    for state, expected in (
        (None, "sent"),
        ("claimed", "claimed"),
        ("accepted", "accepted"),
        ("in_progress", "running"),
    ):
        if state:
            registry.transition("example", state, actor)
        feed = coordination(repo, registry, repo._now())
        rows = {r["session_id"]: r for r in feed["items"]}
        assert rows["one"]["handoff"]["state"] == expected
        assert rows["two"]["handoff"] is None
        assert "never echo" not in json.dumps(rows)


def test_no_stale_report_can_claim_live_work():
    from herdr_engineering.control_plane.console_boards import coordination

    repo = ControlPlaneRepo()
    registry = HandoffRegistry(repo)
    repo.upsert_session("s", status="running")
    assert coordination(repo, registry, repo._now() + 86400)["items"][0]["state"] == "unconfirmed"


def test_session_summary_cap_reports_truncation_without_sending_raw_commands():
    from herdr_engineering.control_plane.console_boards import LIMIT, coordination

    repo = ControlPlaneRepo()
    registry = HandoffRegistry(repo)
    for n in range(LIMIT + 1):
        repo.upsert_session(f"s{n}", agent_role="pi", status="active", summary="private command")
    board = coordination(repo, registry, repo._now())
    assert board["truncated"] and board["total"] == LIMIT + 1 and len(board["items"]) == LIMIT
    assert "private command" not in json.dumps(board)


def test_stale_host_status_is_explicitly_marked(planning):  # noqa: F811
    read, _, _, repo = planning
    repo.upsert_host("old", "old", "192.0.2.12", status="healthy")
    repo._now = lambda: 2051222400.0
    host = read("boards")[1]["health"]["items"][0]
    assert host["status"] == "unconfirmed" and host["reported_status"] == "healthy"


def test_command_receipt_does_not_refresh_session_on_replay():
    from herdr_engineering.control_plane.bridge import _reconstruct_from_events
    from herdr_engineering.control_plane.console_boards import coordination

    now = [1800000000.0]
    repo = ControlPlaneRepo(now=lambda: now[0])
    repo.upsert_session("s", status="running")
    now[0] += 3600
    repo.record_event(
        "session", "s", "SessionCommandSettled", {"status": "delivered"}, session_id="s"
    )
    repo._sessions = _reconstruct_from_events(repo._events)[0]
    assert repo._sessions["s"]["messages"] == 1
    [row] = coordination(repo, HandoffRegistry(repo), now[0])["items"]
    assert row["state"] == "unconfirmed" and row["report_age_seconds"] == 3600


def test_board_includes_authorized_pi_lineage(planning):  # noqa: F811
    from herdr_engineering.control_plane.ingest import IngestService
    from tests.control_plane.test_graph import Feed, _AnyKey

    read, _, _, repo = planning
    repo.upsert_session("a", status="working")
    feed = Feed(IngestService(repo, key_scopes=_AnyKey()))
    feed.node("handoff:open", state="acknowledged", attrs={"from_session_id": "session:a"})
    [row] = read("boards")[1]["coordination"]["items"]
    assert row["handoff"] == {"id": "handoff:open", "state": "accepted", "role": "source"}


def test_terminal_status_needs_a_valid_report_even_after_compaction():
    from herdr_engineering.control_plane.console_boards import coordination

    repo = ControlPlaneRepo()
    registry = HandoffRegistry(repo)
    repo.upsert_session("s", status="failed")
    now = repo._now()
    assert coordination(repo, registry, now + 86400)["items"][0]["state"] == "dead"
    assert coordination(repo, registry, now - 600)["items"][0]["state"] == "unconfirmed"
    repo._events[("session", "s")].clear()
    assert coordination(repo, registry, now)["items"][0]["state"] == "unconfirmed"


def test_board_skips_unapplied_session_envelopes():
    from herdr_engineering.control_plane.console_boards import coordination

    now = [1800000000.0]
    repo = ControlPlaneRepo(now=lambda: now[0])
    repo.upsert_session("s", status="running")
    now[0] += 3600
    stream = repo._events[("session", "s")]
    stream.append(
        {**stream[0], "schema_version": 2, "source_sequence": 1, "ingest_timestamp": repo._stamp()}
    )
    [row] = coordination(repo, HandoffRegistry(repo), now[0])["items"]
    assert row["state"] == "unconfirmed" and row["report_age_seconds"] == 3600


def test_non_string_host_cannot_break_the_board():
    from herdr_engineering.control_plane.console_boards import coordination

    repo = ControlPlaneRepo(host_aliases={"old": "new"})
    for sid, host in (("one", ["bad"]), ("two", {}), ("three", "old")):
        repo.upsert_session(sid, host_id=host, status="running")
    rows = coordination(repo, HandoffRegistry(repo), repo._now())["items"]
    assert {r["session_id"]: r["host_id"] for r in rows} == {
        "one": None,
        "two": None,
        "three": "new",
    }


def test_budget_lookup_tolerates_malformed_linked_host(planning):  # noqa: F811
    read, conn, run, repo = planning
    run(
        conn.execute(
            "INSERT INTO console_session_link(tenant_id,project_id,session_id) VALUES ('dev-fleet','agar','s1')"
        )
    )
    repo.upsert_session("s1", host_id=["bad"], status="running")
    status, result = read("boards")
    assert status == 200 and result["budget"]["available"]
    assert result["coordination"]["items"][0]["host_id"] is None


def test_registry_takes_precedence_over_colliding_lineage_id():
    from herdr_engineering.control_plane.console_boards import coordination

    repo = ControlPlaneRepo()
    registry = HandoffRegistry(repo)
    for sid in ("one", "two"):
        repo.upsert_session(sid, status="working")
    registry.create(
        {
            "handoff_id": "same",
            "source_session_id": "one",
            "source_harness": "pi",
            "target_harness": "codex",
            "goal": "test",
        },
        {"kind": "operator", "id": "local", "authenticated_by": "api_key"},
    )
    lineage = [
        {
            "handoff_id": "same",
            "state": "failed",
            "updated_at": "2099-01-01T00:00:00Z",
            "source": {"session_id": "two"},
            "target": {},
        }
    ]
    rows = coordination(repo, registry, repo._now(), lineage)["items"]
    assert {r["session_id"]: r["handoff"] for r in rows} == {
        "one": {"id": "same", "state": "sent", "role": "source"},
        "two": None,
    }


def test_malformed_host_names_preserve_health_and_other_sections(planning):  # noqa: F811
    read, _, _, repo = planning
    for host, name in (("one", "alpha"), ("two", ["bad"]), ("three", {"unknown": 1})):
        repo.upsert_host(host, name, "192.0.2.15")
    status, board = read("boards")
    assert status == 200 and board["budget"]["available"]
    assert {row["host_id"] for row in board["health"]["items"]} == {"one", "two", "three"}
    assert board["coordination"]["total"] == 0


def test_long_pi_references_do_not_match_a_session_with_a_common_prefix():
    from herdr_engineering.control_plane.console_boards import coordination
    from herdr_engineering.control_plane.handoff_lineage import row_from_node

    prefix = "s" * 192
    repo = ControlPlaneRepo()
    for sid in (prefix, prefix + "a"):
        repo.upsert_session(sid, status="working")
    row = row_from_node(
        {
            "id": "handoff:long",
            "node_type": "handoff",
            "state": "acknowledged",
            "attrs": {
                "from_session_id": "session:" + prefix + "a",
                "to_session_id": "session:" + prefix + "x" * 100,
            },
        }
    )
    board = coordination(repo, HandoffRegistry(repo), repo._now(), [row])
    links = {item["session_id"]: item["handoff"] for item in board["items"]}
    assert links[prefix] is None
    assert links[prefix + "a"]["role"] == "source"


def test_unrelated_events_do_not_start_the_observation_clock():
    from herdr_engineering.control_plane.bridge import _reconstruct_from_events
    from herdr_engineering.control_plane.console_boards import coordination

    now = [1800000000.0]
    repo = ControlPlaneRepo(now=lambda: now[0])
    registry = HandoffRegistry(repo)
    repo.record_event("session", "s", "SessionCommandQueued", {}, session_id="s")
    repo._sessions = _reconstruct_from_events(repo._events)[0]
    assert coordination(repo, registry, now[0])["items"][0]["observed_seconds"] is None
    now[0] += 600
    repo.upsert_session("s", status="working")
    now[0] += 300
    repo.upsert_session("s", status="idle")
    assert coordination(repo, registry, now[0])["items"][0]["observed_seconds"] == 300
    repo._events[("session", "s")] = repo._events[("session", "s")][-1:]
    assert coordination(repo, registry, now[0])["items"][0]["observed_seconds"] is None


def test_unpublishable_latest_handoff_does_not_revive_an_older_state():
    from herdr_engineering.control_plane.console_boards import coordination

    repo = ControlPlaneRepo()
    repo.upsert_session("s", status="running")
    previous = {
        "handoff_id": "old",
        "updated_at": "2026-12-01T00:00:00Z",
        "state": "accepted",
        "source": {"session_id": "s"},
        "target": {},
    }
    latest = {
        **previous,
        "handoff_id": "x" * 257,
        "updated_at": "2026-12-02T00:00:00Z",
        "state": "failed",
    }
    for pair in ([previous, latest], [latest, previous]):
        [item] = coordination(repo, HandoffRegistry(repo), repo._now(), pair)["items"]
        assert item["handoff"] is None
