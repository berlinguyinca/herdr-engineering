"""Durable session evidence survives compaction and subsequent updates."""

from herdr_engineering.control_plane.work_weekly import weekly_events
from tests.control_plane.test_project_planning_api import database, planning  # noqa: F401


def test_compacted_session_keeps_first_completion(planning):  # noqa: F811
    _, _, _, repo = planning
    for day, status in enumerate(("running", "completed", "completed", "running")):
        repo._now = lambda day=day: 1735689600 + day * 86400
        repo.record_event(
            "session",
            "example",
            "SessionStarted" if not day else "SessionUpdated",
            {"host_id": "old-host", "status": status},
            require_durable=True,
        )
    assert len(repo._events["session", "example"]) == 1
    body = weekly_events(repo, since="2025-01-01T00:00:00Z", until="2025-01-06T00:00:00Z")
    assert [(e["kind"], e["occurred_at"], e["host_id"]) for e in body["events"]] == [
        ("started", "2025-01-01T00:00:00Z", "canonical-host"),
        ("finished", "2025-01-02T00:00:00Z", "canonical-host"),
    ]


def test_fallback_feed_keeps_finishes_and_excludes_orphans(database):  # noqa: F811
    from herdr_engineering.control_plane.bridge import PostgresSource, load_into
    from herdr_engineering.control_plane.repo import ControlPlaneRepo
    from herdr_engineering.control_plane.sink import DurableEventSink

    _, conn, run = database
    source = PostgresSource(conn=conn, run=run, use_checkpoints=False)
    repo = ControlPlaneRepo(sink=DurableEventSink(conn=conn, run=run), now=lambda: 1735689600)
    load_into(repo, source)
    for status in ("completed", "running"):
        repo.record_event(
            "session", "valid", "SessionUpdated", {"status": status}, require_durable=True
        )
    run(
        conn.execute("""INSERT INTO fabric_events(event_id,sequence,event_type,entity_type,entity_id,source_timestamp)
                        VALUES ('orphan',1,'SessionStarted','session',NULL,'2025-01-01T00:00Z'),
                               ('empty',1,'SessionStarted','session','','2025-01-01T00:00Z')""")
    )
    assert [r["payload"]["status"] for r in repo.recent_events(2)] == ["running", "completed"]
    body = weekly_events(repo, since="2025-01-01T00:00:00Z", until="2025-01-06T00:00:00Z")
    assert [(e["entity_id"], e["kind"]) for e in body["events"]] == [("valid", "finished")]


def assert_normalized_only(repo):
    from herdr_engineering.control_plane.ingest import IngestService

    repo._now = lambda: 1735689600
    IngestService(repo).ingest(
        {
            "schema_version": 2,
            "event_id": "raw-session",
            "source": "pi",
            "source_sequence": 0,
            "entity_type": "session",
            "entity_id": "s",
            "event_type": "session.started",
            "occurred_at": "2024-12-30T00:00:00Z",
            "payload": {"host_id": "host", "agent_role": "pi"},
        },
        {"id": "key:w", "kind": "agent", "authenticated_by": "api_key"},
    )
    rows = repo.stream("session", "s")
    assert any(e["event_id"] == "raw-session" for e in rows)
    body = weekly_events(repo, since="2024-12-29T00:00:00Z", until="2025-01-06T00:00:00Z")
    assert body["coverage"]["horizon"] == "2025-01-01T00:00:00Z"
    assert [e["kind"] for e in body["events"]] == ["started"]


def test_in_memory_envelopes_are_not_lifecycle_evidence():
    from herdr_engineering.control_plane.repo import ControlPlaneRepo

    assert_normalized_only(ControlPlaneRepo())


def test_durable_envelopes_are_not_lifecycle_evidence(planning):  # noqa: F811
    assert_normalized_only(planning[-1])


def test_private_writes_cannot_reenter_the_global_feed(database):  # noqa: F811
    from herdr_engineering.control_plane.bridge import PostgresSource, load_into
    from herdr_engineering.control_plane.repo import ControlPlaneRepo

    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink)
    load_into(repo, PostgresSource(conn=conn, run=run, use_checkpoints=False))
    repo.record_event(
        "session", "example", "SessionStarted", {"status": "active"}, require_durable=True
    )
    for kind, name in (
        ("attention", "AttentionAck"),
        ("assistant_audit", "AssistantAuditAppended"),
        ("memory_explorer", "MemoryExplorerRead"),
        ("pr_trail", "ReviewRecorded"),
        ("session", "SummaryReportRequested"),
        ("session", "SummaryReportCompleted"),
        ("session", "SummaryReportFailed"),
        ("deployment_action", "DeploymentForceRefused"),
    ):
        repo.record_event(
            kind,
            "private",
            name,
            {"note": "restricted"},
            feed=False,
            publish=False,
            require_durable=True,
        )
    assert [r["event_type"] for r in repo.recent_events(1)] == ["SessionStarted"]
    assert [r["event_type"] for r in repo.recent_events(100)] == ["SessionStarted"]
    assert repo.stream("assistant_audit", "private")[0]["payload"]["note"] == "restricted"


def test_summary_internals_stay_off_generic_session_routes(planning):  # noqa: F811
    read, _, _, repo = planning
    repo.record_event(
        "session", "one", "SessionStarted", {"status": "running"}, require_durable=True
    )
    repo.record_event(
        "session",
        "one",
        "SummaryReportRequested",
        {"note": "restricted"},
        feed=False,
        publish=False,
        require_durable=True,
    )
    for suffix in ("", "&limit=20", "&limit=1"):
        status, body = read("events?entity_type=session&entity_id=one" + suffix)
        assert status == 200
        assert [e["event_type"] for e in body["events"]] == ["SessionStarted"]
        if suffix:
            assert body["last_event_id"] == body["events"][0]["event_id"]
            assert body["latest_sequence"] == body["events"][0]["sequence"]
            assert not body["has_more"] and body["next_cursor"] is None


def test_hidden_outcomes_do_not_reappear_in_postgres_activity(planning):  # noqa: F811
    from herdr_engineering.control_plane.projection_history import OUTCOME_EVENT as EVENT

    read, _, _, repo = planning
    repo.record_event(
        "mission", "historical", EVENT, {"note": "restricted"}, feed=False, require_durable=True
    )
    assert read("activity")[1]["events"] == []


def assert_weekly_ignores_private_history(repo):
    repo._now = lambda: 1735689600
    repo.record_event(
        "session",
        "s",
        "SummaryReportCompleted",
        {"host_id": "internal"},
        feed=False,
        publish=False,
        require_durable=repo._sink is not None,
    )
    repo._now = lambda: 1735776000
    repo.record_event(
        "session",
        "s",
        "SessionStarted",
        {"host_id": "public"},
        require_durable=repo._sink is not None,
    )
    body = weekly_events(repo, since="2025-01-01T00:00:00Z", until="2025-01-04T00:00:00Z")
    assert body["coverage"]["horizon"] == "2025-01-02T00:00:00Z"
    assert body["events"][0]["host_id"] == "public"


def test_weekly_excludes_private_session_reports_in_memory():
    from herdr_engineering.control_plane.repo import ControlPlaneRepo

    assert_weekly_ignores_private_history(ControlPlaneRepo())


def test_weekly_excludes_private_session_reports_on_postgres(planning):  # noqa: F811
    assert_weekly_ignores_private_history(planning[-1])


def assert_exact_quota(repo):
    repo._now = lambda: 1735689600
    for status in (
        "quota_ok",
        "quota",
        "not_paused_quota",
        "paused_quota",
        "PAUSED QUOTA",
        "paused-quota",
    ):
        repo.record_event(
            "session",
            status,
            "SessionUpdated",
            {"status": status},
            require_durable=repo._sink is not None,
        )
    body = weekly_events(repo, since="2025-01-01T00:00:00Z", until="2025-01-04T00:00:00Z")
    assert {e["entity_id"] for e in body["events"] if e["kind"] == "paused_quota"} == {
        "paused_quota",
        "PAUSED QUOTA",
        "paused-quota",
    }


def test_exact_quota_in_memory():
    from herdr_engineering.control_plane.repo import ControlPlaneRepo

    assert_exact_quota(ControlPlaneRepo())


def test_exact_quota_postgres(planning):  # noqa: F811
    assert_exact_quota(planning[-1])


def test_fallback_history_reconnects_between_reads(database):  # noqa: F811
    from herdr_engineering.control_plane.bridge import PostgresSource, load_into
    from herdr_engineering.control_plane.repo import ControlPlaneRepo

    sink, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    repo = ControlPlaneRepo(sink=sink)
    repo.upsert_session("reconnected", status="working")
    source = PostgresSource(dsn=f"postgresql://t@/postgres?host={socket}", use_checkpoints=False)
    restored = ControlPlaneRepo()
    try:
        load_into(restored, source)
        source._run(source._conn.close())
        assert any(e["entity_id"] == "reconnected" for e in source.recent_events())
        source._run(source._conn.close())
        assert source.weekly_session_history()
        source._run(source._conn.close())
        assert source.history_stream("session", "reconnected")
        source._run(source._conn.close())
        assert source.history_page("session", "reconnected")["events"]
    finally:
        source.close()


def test_failure_after_recovery_is_new_evidence_not_a_repeat(planning):  # noqa: F811
    from herdr_engineering.control_plane.repo import ControlPlaneRepo

    _, _, _, durable = planning
    for repo in (ControlPlaneRepo(), durable):
        for day, state in enumerate(("running", "failed", "failed", "working", "failed", "failed")):
            repo._now = lambda day=day: 1735689600 + day * 86400
            repo.record_event(
                "session",
                "restarted",
                "SessionStarted" if not day else "SessionUpdated",
                {"status": state, "host_id": "host"},
                require_durable=repo is durable,
            )
        rows = weekly_events(repo, since="2025-01-01T00:00:00Z", until="2025-01-08T00:00:00Z")[
            "events"
        ]
        assert [r["occurred_at"] for r in rows if r["kind"] == "failed"] == [
            "2025-01-02T00:00:00Z",
            "2025-01-05T00:00:00Z",
        ]
        later = weekly_events(repo, since="2025-01-03T00:00:00Z", until="2025-01-08T00:00:00Z")[
            "events"
        ]
        assert [r["occurred_at"] for r in later] == ["2025-01-05T00:00:00Z"]


def test_memory_page_cursor_retains_raw_index_across_private_gaps(planning):  # noqa: F811
    from herdr_engineering.control_plane.repo import ControlPlaneRepo

    _, _, _, repo = planning
    for kind in ("SessionStarted", "SummaryReportRequested", "SessionUpdated", "SessionUpdated"):
        repo.record_event("session", "cursor", kind, {}, require_durable=True)
    memory = ControlPlaneRepo()
    memory._events["session", "cursor"] = repo.stream("session", "cursor")
    first = memory.stream_page("session", "cursor", limit=2)
    assert first["has_more"]
    next_page = repo.stream_page("session", "cursor", limit=2, before=first["next_cursor"])
    assert [r["event_type"] for r in next_page["events"]] == ["SessionStarted"]
