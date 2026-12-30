"""Authenticated console reads using real PostgreSQL and a live loopback server."""

import json
import secrets
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import asyncpg
import pytest

from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.bridge import PostgresSource, load_into
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from herdr_engineering.control_plane.sink import DurableEventSink
from herdr_engineering.control_plane.usage_spend import usage_prices_config
from tests.control_plane.test_inspector_write_modes import database as private_db

database = private_db


@pytest.fixture
def planning(database, request):
    _, conn, run = database
    socket = run(conn.fetchval("SHOW unix_socket_directories"))
    dsn = f"postgresql://t@/postgres?host={socket}"
    source = PostgresSource(dsn=dsn)
    writer = source._run(asyncpg.connect(dsn))
    repo = ControlPlaneRepo(
        host_aliases={"old-host": "canonical-host"},
        sink=DurableEventSink(conn=writer, run=source._run, dsn=dsn),
    )
    load_into(repo, source)
    key = secrets.token_hex(32)
    prices = usage_prices_config({"prices": [{"model": "metered", "input": 1, "output": 2}]})
    config = (
        {"ci_fix": {"enabled": True, "hosts": ["test"], "agent_api_key": key}}
        if getattr(request, "param", "") == "runner"
        else {"api_key": key}
    )
    server = ControlPlaneServer(repo, host="127.0.0.1", port=0, usage_prices=prices, **config)
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    server.wait_until_ready()

    def read(path, signed=True):
        req = Request(
            f"http://127.0.0.1:{server.port}/api/v1/{path}",
            headers={"X-API-Key": key} if signed else {},
        )
        try:
            with urlopen(req, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            return exc.code, json.load(exc)

    try:
        yield read, conn, run, repo
    finally:
        server.shutdown()
        thread.join(timeout=4)
        source._run(writer.close())
        source.close()


def test_seeded_portfolio_and_scope_cannot_be_selected_by_client(planning):
    read, conn, run, _ = planning
    assert read("projects", False)[0] == 401
    status, body = read("projects")
    assert status == 200
    assert {p["project_id"] for p in body["projects"]} == {
        "herdr-platform",
        "pi-engineering",
        "agar",
        "inferweave",
    }
    assert read("projects?tenant_id=other")[0] == 400
    assert read("projects/missing")[0] == 404
    assert read("projects/herdr-platform")[1]["milestones"]


def test_week_and_month_include_linked_sessions_exclusively(planning):
    read, conn, run, repo = planning
    run(
        conn.execute("""INSERT INTO console_project(tenant_id,project_id,name) VALUES ('other','herdr-platform','private');
     INSERT INTO console_milestone(tenant_id,project_id,milestone_id,title,due_at) VALUES
        ('dev-fleet','herdr-platform','one','Release','2026-09-01T00:00:00Z'),
        ('dev-fleet','herdr-platform','two','Later','2026-09-08T00:00:00Z'),
        ('other','herdr-platform','one','Secret','2026-09-02T00:00:00Z');
     INSERT INTO console_session_link(tenant_id,project_id,milestone_id,session_id)
        VALUES ('dev-fleet','herdr-platform','one','s1')""")
    )
    repo.upsert_session("s1", host_id="host", pane_id="p1", status="blocked")
    for group in ("week", "month"):
        status, body = read("timeline?start=2026-09-01&end=2026-09-08&granularity=" + group)
        assert status == 200
        assert [r["milestone_id"] for r in body["entries"]] == ["one"]
        assert body["entries"][0]["at_risk"]
    status, detail = read("projects/herdr-platform")
    assert status == 200
    assert detail["status"] == "blocked"
    first = next(m for m in detail["milestones"] if m["milestone_id"] == "one")
    assert first["sessions"][0]["session_id"] == "s1"
    assert first["sessions"][0]["pane_id"] == "p1"
    assert "Secret" not in json.dumps(detail)
    assert read("timeline?start=invalid")[0] == 400
    assert read("timeline?granularity=day")[0] == 400


def test_spend_uses_linked_sessions_and_real_provider_pricing(planning):
    read, conn, run, repo = planning
    run(
        conn.execute("""UPDATE console_project SET budget_usd=1.00 WHERE project_id='agar';
        INSERT INTO console_session_link(tenant_id,project_id,milestone_id,session_id)
        VALUES ('dev-fleet','agar','enrollment','s1')""")
    )
    repo.upsert_session("s1", host_id="h", status="working", pane_id="p1")
    repo.record_token_usage("agar", "metered", 1000000, 500000, session_id="s1")
    repo.record_token_usage("other", "metered", 2000000, 0, session_id="s1")
    status, detail = read("projects/agar")
    assert status == 200
    assert detail["spend"] == 2 and detail["over_budget"] is True
    assert read("projects/pi-engineering")[1]["spend"] is None


def test_closed_database_does_not_report_an_empty_portfolio(planning):
    read, conn, run, repo = planning
    run(conn.execute("ALTER TABLE console_milestone RENAME TO offline"))
    assert read("projects")[0] == 503


def test_summary_and_detail_use_the_same_cached_cut(planning):
    read, conn, run, _ = planning
    status, first = read("projects")
    assert status == 200
    run(conn.execute("UPDATE console_project SET name='Changed' WHERE project_id='agar'"))
    second = read("projects/agar")[1]
    assert second["name"] == "AGAR fleet"
    assert second["as_of"] == first["as_of"]


def test_no_raw_storage_details_on_unavailable_usage(planning):
    read, conn, run, _ = planning
    run(
        conn.execute(
            "INSERT INTO console_session_link(tenant_id,project_id,session_id) VALUES ('dev-fleet','agar','s1')"
        )
    )
    run(conn.execute("ALTER TABLE llm_usage_hourly RENAME TO unavailable"))
    status, body = read("projects")
    assert status == 503
    assert "llm_usage_hourly" not in str(body)


@pytest.mark.parametrize("planning", ["runner"], indirect=True)
def test_runner_authority_cannot_read_planning_on_an_open_listener(planning):
    read, *_ = planning
    for endpoint in ("projects", "timeline", "projects/agar"):
        assert read(endpoint)[0] == 403


def test_pending_link_keeps_failure_evidence_and_unknown_cost(planning):
    read, conn, run, repo = planning
    run(
        conn.execute("""INSERT INTO console_session_link(tenant_id,project_id,milestone_id,session_id,judge_failed)
                        VALUES ('dev-fleet','agar','enrollment','s1',false),
                               ('dev-fleet','agar','enrollment','missing',true)""")
    )
    repo.upsert_session("s1", host_id="h", status="working")
    repo.record_token_usage("agar", "metered", 1000000, 0, session_id="s1")
    result = read("projects/agar")[1]
    assert result["spend"] is None
    assert result["status"] == "at_risk"
    assert result["judge_failed_session_ids"] == ["missing"]
    m = next(m for m in result["milestones"] if m["milestone_id"] == "enrollment")
    assert next(s for s in m["sessions"] if s["session_id"] == "missing")["href"] is None


@pytest.mark.parametrize("arrived", [True, False])
def test_usage_session_header_joins_only_the_linked_project(planning, arrived):
    from herdr_engineering.llm_session_id import header_form

    read, conn, run, repo = planning
    sid = "herdr:beast:eng:w1%3Ap1"
    run(
        conn.execute(
            """INSERT INTO console_session_link(tenant_id,project_id,milestone_id,session_id)
                        VALUES ('dev-fleet','agar','enrollment',$1)""",
            sid,
        )
    )
    if arrived:
        repo.upsert_session(sid, host_id="beast", status="working", pane_id="w1:p1")
    repo.record_token_usage("agar", "metered", 1000000, 0, session_id=header_form(sid))
    repo.record_token_usage("pi-engineering", "metered", 4000000, 0, session_id=header_form(sid))
    assert read("projects/agar")[1]["spend"] == 1
    assert read("projects/pi-engineering")[1]["spend"] is None


def test_unknown_usage_is_never_priced_as_zero_and_hosts_are_canonical(planning):
    read, conn, run, repo = planning
    run(
        conn.execute("""INSERT INTO console_session_link(tenant_id,project_id,milestone_id,session_id)
                     VALUES ('dev-fleet','agar','enrollment','s1')""")
    )
    repo.upsert_session("s1", host_id="old-host", status="working", pane_id="p1")
    repo.record_token_usage_row(
        {
            "schema": 2,
            "project": "agar",
            "model": "metered",
            "session_id": "s1",
            "usage_known": False,
            "status": 200,
            "input_tokens": 0,
            "output_tokens": 0,
        }
    )
    detail = read("projects/agar")[1]
    assert detail["spend"] is None
    entry = next(m for m in detail["milestones"] if m["milestone_id"] == "enrollment")
    assert entry["sessions"][0]["host_id"] == "canonical-host"


def test_overlapping_transcript_does_not_double_bill_a_proxy_request(planning):
    read, conn, run, repo = planning
    run(
        conn.execute("""INSERT INTO console_session_link(tenant_id,project_id,milestone_id,session_id)
                        VALUES ('dev-fleet','agar','enrollment','s1')""")
    )
    repo.upsert_session("s1", status="working")
    for source in ("llm-proxy", "transcript"):
        repo.record_token_usage("agar", "metered", 1000000, 0, session_id="s1", source=source)
    assert read("projects/agar")[1]["spend"] == 1


def test_explicit_timeline_end_does_not_overflow_a_calendar_boundary(planning):
    read, *_ = planning
    assert read("timeline?start=9999-12-29&end=9999-12-31")[0] == 200


def test_next_month_begins_at_midnight_even_for_a_midday_start(planning):
    read, _, _, _ = planning
    status, result = read("timeline?start=2026-12-20T12:00:00Z&granularity=month")
    assert status == 200
    assert result["end"] == "2027-01-01T00:00:00+00:00"


def test_whitespace_only_project_name_is_rejected_in_storage(planning):
    _, conn, run, _ = planning
    with pytest.raises(asyncpg.CheckViolationError):
        run(conn.execute("UPDATE console_project SET name=$1 WHERE project_id='agar'", " \t "))


def test_pipeline_sources_use_distinct_keys_and_preserve_existing_enrollment(planning):
    read, _, _, _ = planning
    expected = {
        "herdr-platform": {"membership": 1125, "reservations": 1125, "identity": 1125},
        "pi-engineering": {"pool": 811, "runner": 873},
        "agar": {"enrollment": 267, "enrollment-delegation": 350},
    }
    for project, sources in expected.items():
        status, body = read("projects/" + project)
        assert status == 200
        milestones = {m["milestone_id"]: m for m in body["milestones"]}
        for key, issue in sources.items():
            assert milestones[key]["issue_number"] == issue
            assert milestones[key]["due_at"] is None


def test_reapplying_pipeline_seed_preserves_planning_changes_and_other_tenants(database):
    from pathlib import Path

    _, conn, run = database
    seed = (
        Path(__file__).resolve().parents[2]
        / "deploy/control-plane/migrations/0068_pipeline_milestones.sql"
    ).read_text()
    run(
        conn.execute("""
        UPDATE console_milestone SET title='Reviewed scope', due_at='2027-01-01T00:00:00Z'
        WHERE tenant_id='dev-fleet' AND project_id='agar' AND milestone_id='enrollment-delegation';
        INSERT INTO console_project(tenant_id,project_id,name,repository_id)
        VALUES ('other','agar','Other','berlinguyinca/agar');
    """)
    )
    run(conn.execute(seed))
    assert run(conn.fetchval("SELECT count(*) FROM console_milestone WHERE tenant_id='other'")) == 0
    assert (
        run(
            conn.fetchval("""
        SELECT count(*) FROM console_milestone WHERE project_id='agar'
        AND title='Reviewed scope' AND due_at='2027-01-01T00:00:00Z'
    """)
        )
        == 1
    )


def test_calendar_includes_explicit_project_deadlines_and_unassigned_sessions(planning):
    read, conn, run, repo = planning
    run(
        conn.execute("""
        UPDATE console_project SET target_date='2026-09-01T00:00:00Z' WHERE project_id='agar';
        UPDATE console_project SET target_date='2026-09-08T00:00:00Z' WHERE project_id='pi-engineering';
        INSERT INTO console_project(tenant_id,project_id,name,target_date)
            VALUES ('private','agar','other tenant','2026-09-02T00:00:00Z');
        INSERT INTO console_session_link(tenant_id,project_id,session_id) VALUES ('dev-fleet','agar','session/one');
        INSERT INTO console_milestone(tenant_id,project_id,milestone_id,title,due_at)
            VALUES ('dev-fleet','agar','release','Release','2026-09-01T00:00:00Z');
    """)
    )
    repo.upsert_session("session/one", host_id="host", pane_id="pane", status="blocked")
    for group in ("week", "month"):
        status, calendar = read(f"timeline?granularity={group}&start=2026-09-01&end=2026-09-08")
        assert status == 200
        assert [(r["kind"], r["project_id"], r["milestone_id"]) for r in calendar["entries"]] == [
            ("project_deadline", "agar", None),
            ("milestone", "agar", "release"),
        ]
        deadline = calendar["entries"][0]
        assert deadline["at_risk"] and deadline["title"] != "other tenant"
        assert deadline["bucket"].startswith("2026-08-31" if group == "week" else "2026-09-01")
    status, detail = read("projects/agar")
    assert status == 200
    assert detail["unassigned_sessions"] == [
        {
            "session_id": "session/one",
            "host_id": "host",
            "pane_id": "pane",
            "href": "#/herd/session/session%2Fone",
        }
    ]
