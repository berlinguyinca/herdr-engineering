import http.client
import json
import threading
import urllib.error
import urllib.request

import pytest

from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from herdr_engineering.version import __version__


class Client:
    def __init__(self, port):
        self.base = f"http://127.0.0.1:{port}"

    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def post(self, path, body):
        req = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()


@pytest.fixture()
def server(acknowledged_sink):
    repo = ControlPlaneRepo(sink=acknowledged_sink)
    svr = ControlPlaneServer(repo, scheduler_admission=True)
    thread = threading.Thread(target=svr.serve, daemon=True)
    thread.start()
    svr.wait_until_ready()
    yield Client(svr.port), repo
    svr.shutdown()


def test_health(server):
    c, _ = server
    status, _, body = c.get("/api/v1/health")
    assert status == 200
    assert json.loads(body)["status"] == "ok"


def test_health_reports_deployment_context(server):
    c, _ = server
    _, _, body = c.get("/api/v1/health")
    h = json.loads(body)
    # an in-memory repo reports source=memory + image version/commit
    assert h["source"] == "memory"
    assert h["version"] == __version__
    assert h["commit"] == "dev"
    assert "missions" in h and "timestamp" in h


def test_missions_roundtrip(server):
    c, repo = server
    mid = repo.create_mission("Dynamic Aliases")
    status, _, body = c.get("/api/v1/missions")
    assert status == 200
    data = json.loads(body)
    assert [m["mission_id"] for m in data["missions"]] == [mid]
    # detail
    status, _, body = c.get(f"/api/v1/missions/{mid}")
    assert json.loads(body)["title"] == "Dynamic Aliases"


def test_mission_not_found_404(server):
    c, _ = server
    status, _, _ = c.get("/api/v1/missions/mission_nope")
    assert status == 404


def test_mission_delivery_routes(server):
    c, repo = server
    mid = repo.create_mission("Delivery routes")
    repo.upsert_test_run("tr1", mission_id=mid, status="passed",
                         passed=3, failed=0, total=3, kind="test")
    repo.upsert_test_run("tr2", mission_id=mid, status="passed",
                         passed=1, failed=0, total=1, kind="test")
    repo.upsert_test_run("build1", mission_id=mid, status="ok", kind="build")
    # a run belonging to a different mission must not leak into this one's lists
    repo.upsert_test_run("other", mission_id="MSN-other", status="failed",
                         failed=1, total=1, kind="test")
    repo.upsert_review("rv1", mission_id=mid, reviewer="codex",
                       status="completed", verdict="approved")
    repo.upsert_pull_request("pr1", mission_id=mid, repository="acme/w",
                             number=7, url="https://github.com/acme/w/pull/7",
                             status="merged")
    repo.upsert_pull_request("pr2", mission_id=mid, repository="acme/w",
                             number=8, url="https://github.com/acme/w/pull/8",
                             status="open")

    _, _, body = c.get(f"/api/v1/missions/{mid}/tests")
    tests = json.loads(body)["tests"]
    assert [t["test_run_id"] for t in tests] == ["tr1", "tr2"]
    assert all(t["mission_id"] == mid for t in tests)
    # Counts must survive value-only redaction: the ``passed`` key is not a
    # secret hint (key-name redaction would wrongly turn it into [REDACTED]).
    assert tests[0]["passed"] == 3 and tests[0]["failed"] == 0

    _, _, body = c.get(f"/api/v1/missions/{mid}/builds")
    builds = json.loads(body)["builds"]
    assert [b["test_run_id"] for b in builds] == ["build1"]

    _, _, body = c.get(f"/api/v1/missions/{mid}/reviews")
    reviews = json.loads(body)["reviews"]
    assert [rv["review_id"] for rv in reviews] == ["rv1"]
    assert reviews[0]["verdict"] == "approved"

    _, _, body = c.get(f"/api/v1/missions/{mid}/pulls")
    pulls = json.loads(body)["pulls"]
    assert [p["pr_id"] for p in pulls] == ["pr1", "pr2"]
    assert all(p["mission_id"] == mid for p in pulls)


def test_mission_delivery_redaction_keeps_counts_but_scans_values(server):
    c, repo = server
    mid = repo.create_mission("Redaction")
    repo.upsert_test_run("tr", mission_id=mid, status="failed",
                         passed=4, failed=1, total=5,
                         results=[{"name": "runner leaked token abc123xyz789"}])
    repo.upsert_pull_request("pr", mission_id=mid, number=1, status="open",
                             url="https://example.com/pr/1")
    _, _, body = c.get(f"/api/v1/missions/{mid}/tests")
    tests = json.loads(body)["tests"]
    assert tests[0]["passed"] == 4 and tests[0]["failed"] == 1
    # a leaked secret in a string value is redacted, a URL is preserved
    assert "abc123xyz789" not in body.decode()
    _, _, body = c.get(f"/api/v1/missions/{mid}/pulls")
    assert json.loads(body)["pulls"][0]["url"] == "https://example.com/pr/1"


def test_mission_delivery_routes_unknown_mission_404(server):
    c, _ = server
    for sub in ("tests", "builds", "reviews", "pulls"):
        status, _, _ = c.get(f"/api/v1/missions/mission_nope/{sub}")
        assert status == 404, sub


def test_mission_delivery_routes_empty_for_known_mission(server):
    c, repo = server
    mid = repo.create_mission("No delivery records")
    for sub in ("tests", "builds", "reviews", "pulls"):
        status, _, body = c.get(f"/api/v1/missions/{mid}/{sub}")
        assert status == 200, sub
        assert json.loads(body)[sub] == [], sub


def test_sessions_and_services(server):
    c, repo = server
    mid = repo.create_mission("m")
    sid = repo.create_session(mission_id=mid, model="gpt-4o")
    repo.register_service("web", "host_h", 8080, session_id=sid)
    status, _, body = c.get("/api/v1/sessions")
    assert len(json.loads(body)["sessions"]) == 1
    status, _, body = c.get("/api/v1/services")
    assert json.loads(body)["services"][0]["port"] == 8080


def test_session_commits_endpoint_reports_a_state_and_404_for_an_unknown_agent(server):
    c, repo = server
    repo.upsert_session("sx", host_id="h", agent_role="pi", repository_id="github.com/org/app", branch="feat/x")
    status, _, body = c.get("/api/v1/sessions/sx/commits")
    out = json.loads(body)
    assert status == 200 and out["state"] == "unknown" and out["session_id"] == "sx" and out["commits"] == []
    assert c.get("/api/v1/sessions/nope/commits")[0] == 404


def test_pull_request_trail_endpoint_links_the_agent_and_rejects_bad_or_unknown_pull_requests(server):
    c, repo = server
    repo.upsert_session("sx", host_id="h", agent_role="pi", repository_id="github.com/org/app", branch="feat/x", status="active")
    repo.upsert_pull_request("pr-1", repository="github.com/org/app", number=7, status="open", branch="feat/x")
    status, _, body = c.get("/api/v1/pull-requests/org/app/7/trail")
    out = json.loads(body)
    assert status == 200 and out["pull_request"]["number"] == 7 and out["state"] == "linked"
    assert [s["session_id"] for s in out["sessions"]] == ["sx"] and out["sources"]["ci"] == "unavailable"
    assert out["signals"]["ci_green_first_try"]["value"] is None
    assert c.get("/api/v1/pull-requests/org/app/8/trail")[0] == 404
    assert c.get("/api/v1/pull-requests/org/app/0/trail")[0] == 400


def test_pull_request_trail_is_cached_briefly_and_validates_the_host(server):
    c, repo = server
    repo.upsert_session("sx", host_id="h", agent_role="pi", repository_id="github.com/org/app", branch="feat/x", status="active")
    repo.upsert_pull_request("pr-1", repository="github.com/org/app", number=7, status="open", branch="feat/x")
    first = json.loads(c.get("/api/v1/pull-requests/org/app/7/trail")[2])
    repo.upsert_pull_request("pr-1", repository="github.com/org/app", number=7, status="merged", branch="feat/x")
    assert json.loads(c.get("/api/v1/pull-requests/org/app/7/trail")[2])["pull_request"]["status"] == first["pull_request"]["status"] == "open"
    assert c.get("/api/v1/pull-requests/org/app/7/trail?host=github.com")[0] == 200
    assert c.get("/api/v1/pull-requests/org/app/7/trail?host=bad%20host!")[0] == 400


def test_session_with_colon_id_fetches_percent_encoded(server):
    """Entity ids like ``w9:p5`` are percent-encoded by the web client
    (encodeURIComponent -> ``w9%3Ap5``); the server must URL-decode them so
    session detail resolves instead of 404ing."""
    c, repo = server
    repo.upsert_session("w9:p5", host_id="beast", mission_id="w9",
                        agent_role="pi")
    # literal colon in the path segment also works
    status, _, body = c.get("/api/v1/sessions/w9:p5")
    assert status == 200
    assert json.loads(body)["agent_role"] == "pi"
    # percent-encoded colon (what the web client actually sends)
    status, _, body = c.get("/api/v1/sessions/w9%3Ap5")
    assert status == 200
    assert json.loads(body)["session_id"] == "w9:p5"


def test_api_responses_are_never_cached(server):
    """Dynamic API/static responses carry no-store so stale 404s and stale
    app bundles can never be served from a browser cache (the fix for the
    persistent "session not found" view after a server-side route fix)."""
    c, _ = server
    status, headers, _ = c.get("/api/v1/sessions/w9%3Ap5")
    assert status == 404  # unknown session, but headers still present
    assert headers.get("Cache-Control") == "no-store"
    status, headers, _ = c.get("/api/v1/health")
    assert status == 200
    assert headers.get("Cache-Control") == "no-store"


def test_hosts_health(server):
    c, repo = server
    hid = repo.register_host("bender", "100.64.8.6")
    repo.record_heartbeat(hid)
    status, _, body = c.get("/api/v1/hosts")
    assert json.loads(body)["hosts"][0]["status"] == "healthy"


def test_activity_returns_recent_events(server):
    c, repo = server
    repo.create_mission("a")
    status, _, body = c.get("/api/v1/activity?limit=5")
    events = json.loads(body)["events"]
    assert any(e["event_type"] == "MissionCreated" for e in events)


def test_send_message_and_action(server):
    c, repo = server
    sid = repo.create_session()
    status, body = c.post(f"/api/v1/sessions/{sid}/messages",
                          {"message": "use pytest", "artifact_ids": []})
    assert status == 502
    assert json.loads(body)["ok"] is False
    assert repo.get_session(sid)["messages"] == 0
    status, body = c.post(f"/api/v1/sessions/{sid}/actions", {"action": "approve"})
    assert status == 501 and json.loads(body)["error"] == "unsupported_action"


def test_send_message_unknown_session_404(server):
    c, _ = server
    status, body = c.post("/api/v1/sessions/session_nope/messages",
                          {"message": "hi"})
    assert status == 404


def test_analytics(server):
    c, repo = server
    repo.upsert_session("a", status="active")
    status, _, body = c.get("/api/v1/analytics/sessions")
    assert status == 200
    assert json.loads(body) == {"total": 1, "by_status": {"active": 1}}
    status, _, body = c.get("/api/v1/analytics/hosts")
    assert json.loads(body)["total"] == 0


def test_analytics_tokens_survives_projectless_ingest_row(server):
    c, repo = server
    repo.add_token_usage({"mission_id": "m1", "model": "gpt",
                          "request_id": "req-np", "input_tokens": 3})
    status, _, body = c.get("/api/v1/analytics/tokens")
    assert status == 200
    assert json.loads(body)["total"]["input_tokens"] == 3


def test_analytics_stages_and_usage(server):
    c, repo = server
    mid = repo.create_mission("stage-api")
    repo.set_mission_stage(mid, "implementation")
    repo.set_mission_stage(mid, "complete")
    repo.add_token_usage({"mission_id": mid, "model": "gpt-4o",
                          "request_id": "req-a", "input_tokens": 3})
    repo.add_resource_usage({"mission_id": mid, "kind": "cpu", "value": 1.0})
    status, _, body = c.get("/api/v1/analytics/stages")
    assert status == 200
    assert json.loads(body)["bottleneck"] == "implementation"
    status, _, body = c.get("/api/v1/analytics/usage")
    u = json.loads(body)
    assert u["tokens"]["by_model"]["gpt-4o"]["input_tokens"] == 3
    assert u["resources"]["cpu"]["total"] == 1.0
    # Mission-scoped usage via ?mission=
    status, _, body = c.get(f"/api/v1/analytics/usage?mission={mid}")
    assert json.loads(body)["resources"]["cpu"]["total"] == 1.0


def test_sse_stream_content_type(server):
    c, _ = server
    conn = http.client.HTTPConnection("127.0.0.1", _port(c))
    conn.request("GET", "/api/v1/events/stream")
    resp = conn.getresponse()
    assert resp.status == 200
    assert resp.getheader("Content-Type").startswith("text/event-stream")
    # read the first SSE frame, then close (do NOT block on the infinite stream)
    line = resp.readline()
    assert line.startswith(b"data: ")
    conn.close()


def _port(client):
    return int(client.base.rsplit(":", 1)[1])


def test_host_detail_and_telemetry_routes(server):
    c, repo = server
    hid = repo.register_host("bender", "100.64.8.6")
    repo.record_telemetry(hid, {"cpu_pct": 12, "mem_pct": 38})
    # host detail must still work
    status, _, body = c.get(f"/api/v1/hosts/{hid}")
    assert status == 200 and json.loads(body)["host_name"] == "bender"
    # telemetry sub-route must NOT be swallowed by the detail route
    status, _, body = c.get(f"/api/v1/hosts/{hid}/telemetry")
    assert status == 200
    samples = json.loads(body)["samples"]
    assert samples[0]["cpu_pct"] == 12 and samples[0]["mem_pct"] == 38


def test_entity_event_stream(server):
    c, repo = server
    mid = repo.create_mission("stream me")
    repo.set_mission_stage(mid, "implementation")
    status, _, body = c.get(f"/api/v1/events?entity_type=mission&entity_id={mid}")
    assert status == 200
    events = json.loads(body)["events"]
    assert [e["event_type"] for e in events] == ["MissionCreated", "MissionStageChanged"]
    assert events[0]["sequence"] == 0 and events[1]["sequence"] == 1
    # missing params -> 400
    status, _, _ = c.get("/api/v1/events")
    assert status == 400


def test_unknown_route_404(server):
    c, _ = server
    status, _, _ = c.get("/api/v1/does-not-exist")
    assert status == 404


def test_auth_required_when_key_set():
    repo = ControlPlaneRepo()
    svr = ControlPlaneServer(repo, api_key="sekret")
    thread = threading.Thread(target=svr.serve, daemon=True)
    thread.start()
    svr.wait_until_ready()
    c = Client(svr.port)
    try:
        status, _, _ = c.get("/api/v1/missions")   # health stays open (liveness only)
        assert status == 401
        req = urllib.request.Request(
            f"http://127.0.0.1:{svr.port}/api/v1/missions",
            headers={"X-API-Key": "sekret"})
        with urllib.request.urlopen(req) as r:
            assert r.status == 200
    finally:
        svr.shutdown()


def test_ingest_endpoint_upserts_host(server):
    c, repo = server
    status, body = c.post("/api/v1/ingest", {
        "entity_type": "host", "entity_id": "bender",
        "event_type": "host.registered",
        "payload": {"host_name": "bender", "tailnet_ip": "100.64.8.6"}})
    assert status == 200
    assert json.loads(body)["ok"] is True
    status, body = c.post("/api/v1/ingest", {
        "entity_type": "host", "entity_id": "bender",
        "event_type": "host.heartbeat",
        "payload": {"cpu": 12, "mem": 40}})
    assert status == 200
    hosts = repo.list_hosts()
    assert len(hosts) == 1  # idempotent — one stable host
    assert hosts[0]["cpu"] == 12
    # the ingested events are visible to a GET on the same stream
    _, _, stream = c.get("/api/v1/events?entity_type=host&entity_id=bender")
    evs = json.loads(stream)["events"]
    # a routine heartbeat (same identity) records no HostHeartbeat event
    assert [e["event_type"] for e in evs] == ["HostRegistered"]


def test_ingest_review_names_its_pull_request_and_a_bad_number_is_a_400(server):
    c, repo = server
    ok = {"entity_type": "review", "entity_id": "rv-pr", "event_type": "review.started",
          "payload": {"reviewer": "codex", "repository": "github.com/org/app", "pull_request_number": 7}}
    status, _ = c.post("/api/v1/ingest", ok)
    assert status == 200
    assert repo.list_reviews()[0]["pull_request_number"] == 7
    status, body = c.post("/api/v1/ingest", {**ok, "entity_id": "rv-bad", "payload": {**ok["payload"], "pull_request_number": "7"}})
    assert status == 400, body
    assert [r["review_id"] for r in repo.list_reviews()] == ["rv-pr"]


def test_ingest_delivery_entities_via_http_preserves_counts(server):
    c, repo = server
    # A numeric ``passed`` count must survive ingest-body redaction (the key
    # contains the substring ``pass``) so the HTTP path accepts a real report.
    status, body = c.post("/api/v1/ingest", {
        "entity_type": "test_run", "entity_id": "http-run-1",
        "event_type": "test_run.started",
        "payload": {"mission_id": "m1", "status": "failed",
                    "passed": 5, "failed": 1, "skipped": 0, "total": 6}})
    assert status == 200, body
    runs = repo.list_test_runs(mission_id="m1")
    assert len(runs) == 1 and runs[0]["passed"] == 5


def test_ingest_endpoint_validates_body(server):
    c, _ = server
    status, body = c.post("/api/v1/ingest", {"entity_type": "host"})
    assert status == 400
    status, body = c.post("/api/v1/ingest", {})
    assert status == 400


def test_native_dispatch_requires_identity_and_preserves_observed_status(server):
    c, repo = server
    sid = repo.create_session()
    status, raw = c.post(f"/api/v1/sessions/{sid}/messages", {"message": "hello", "operation_id": "one"})
    assert status == 502
    assert json.loads(raw)["status"] == "failed"
    assert repo.get_session(sid)["messages"] == 0
    status, raw = c.post(f"/api/v1/sessions/{sid}/actions", {"action": "resume"})
    assert status == 501
    assert json.loads(raw)["error"] == "unsupported_action"


def test_api_delivers_original_message_once_and_returns_native_receipt(acknowledged_sink):
    received = []
    def dispatch(session, text, artifacts):
        received.append((session["session_id"], text))
        return {"status": "delivered", "receipt": {"ok": True}}
    repo = ControlPlaneRepo(sink=acknowledged_sink)
    sid = repo.create_session()
    svr = ControlPlaneServer(repo, dispatcher=dispatch)
    thread = threading.Thread(target=svr.serve, daemon=True)
    thread.start()
    svr.wait_until_ready()
    try:
        client = Client(svr.port)
        body = {"message": "use pytest", "operation_id": "request-one"}
        first = client.post(f"/api/v1/sessions/{sid}/messages", body)
        second = client.post(f"/api/v1/sessions/{sid}/messages", body)
        assert first[0] == second[0] == 200
        assert json.loads(first[1])["status"] == "delivered"
        assert received == [(sid, "use pytest")]
    finally:
        svr.shutdown()


def test_default_native_dispatch_checks_conversation_before_prompt(monkeypatch):
    from herdr_engineering.herdr_adapter import NativeHerdrAdapter
    conversation = {"source": "integration", "agent": "pi", "kind": "path", "value": "/tmp/session.jsonl"}
    calls = []
    class Runner:
        def run(self, args, timeout=30):
            calls.append(args)
            if args[-2:] == ["api", "snapshot"]:
                return json.dumps({"ok": True, "result": {"snapshot": {"agents": [{
                    "agent": "pi", "terminal_id": "term-1", "pane_id": "w1:p1", "agent_session": conversation,
                    "agent_status": "idle", "interactive_ready": True,
                }]}}})
            return json.dumps({"result":{"type":"agent_prompted","agent":{"terminal_id":"term-1","pane_id":"w1:p1","agent_session":conversation}}})
    adapter = NativeHerdrAdapter(runner=Runner())
    monkeypatch.setattr("herdr_engineering.herdr_adapter.NativeHerdrAdapter", lambda: adapter)
    record = {"host_id": "beast", "machine": "machine-beast", "herdr_session": "eng",
              "terminal_id": "term-1", "agent_session": dict(conversation)}
    receipt = ControlPlaneServer._dispatch_native_message(None, record, "literal hello", [])
    assert receipt["status"] == "delivered"
    assert calls[-1] == ["--machine", "machine-beast", "--session", "eng", "agent", "prompt", "w1:p1", "literal hello"]
    record["agent_session"] = {**conversation, "value": "/tmp/different-session.jsonl"}
    from herdr_engineering.errors import InvalidError
    with pytest.raises(InvalidError, match="identity changed"):
        ControlPlaneServer._dispatch_native_message(None, record, "do not deliver", [])
    assert len(calls) == 3  # snapshot+prompt, then only the mismatched snapshot


def test_message_without_durable_sink_returns_unavailable_without_dispatch():
    calls = []
    def dispatch(*args):
        calls.append(args)
        return {"status": "delivered"}
    repo = ControlPlaneRepo()
    sid = repo.create_session()
    svr = ControlPlaneServer(repo, dispatcher=dispatch)
    thread = threading.Thread(target=svr.serve, daemon=True)
    thread.start()
    svr.wait_until_ready()
    try:
        client = Client(svr.port)
        status, raw = client.post(f"/api/v1/sessions/{sid}/messages",
                                  {"message": "hello", "operation_id": "requires-durability"})
        assert status == 503
        assert json.loads(raw)["error"] == "receipt_persistence_unavailable"
        assert calls == []
        assert repo.get_session(sid)["messages"] == 0
        assert client.get("/api/v1/health")[0] == 200
    finally:
        svr.shutdown()


def test_services_archive_filter_is_optional_and_detail_history_remains(server):
    c, repo = server
    clock = [1_800_000_000]
    repo._now = lambda: clock[0]
    sid = repo.register_service('old web', 'host', 8000, status='unavailable')
    clock[0] += 8 * 86400
    _, _, body = c.get('/api/v1/services')
    data = json.loads(body)
    assert len(data['services']) == 1
    assert data['summary']['archived'] == 1
    _, _, body = c.get('/api/v1/services?include_archived=false')
    data = json.loads(body)
    assert data['services'] == []
    assert data['summary']['total'] == 1
    status, _, body = c.get(f'/api/v1/services/{sid}')
    assert status == 200
    assert json.loads(body)['lifecycle']['archived'] is True
    _, _, body = c.get('/api/v1/services?host_id=host')
    assert len(json.loads(body)['services']) == 1
    _, _, body = c.get('/api/v1/services?host_id=host&fields=feed')
    slim = json.loads(body)['services'][0]
    assert set(slim) == {'service_id', 'service_name', 'host_id', 'source_port', 'session_id',
                         'discovery_source', 'verified_origin', 'ownership', 'listener_identity'}
    _, _, body = c.get('/api/v1/services?host_id=other')
    data = json.loads(body)
    assert data['services'] == [] and data['summary']['total'] == 0  # summary follows the filter


def test_services_list_is_paged_with_default_cap_and_next_offset(server):
    c, repo = server
    for port in range(8000, 8007):
        repo.register_service(f'svc{port}', 'host', port, status='healthy')
    # No parameters: the capped default page, with an explicit marker.
    _, _, body = c.get('/api/v1/services')
    data = json.loads(body)
    assert len(data['services']) == 7
    assert data['pagination'] == {'total': 7, 'limit': 500, 'offset': 0,
                                  'next_offset': None, 'truncated': False}
    # Explicit paging walks the whole inventory exactly once, summary spans all.
    seen, offset = [], 0
    while offset is not None:
        _, _, body = c.get(f'/api/v1/services?limit=3&offset={offset}')
        data = json.loads(body)
        assert data['summary']['total'] == 7
        assert len(data['services']) <= 3
        seen += [s['service_id'] for s in data['services']]
        offset = data['pagination']['next_offset']
    assert len(seen) == 7 and len(set(seen)) == 7
    _, _, body = c.get('/api/v1/services?limit=3')
    page = json.loads(body)['pagination']
    assert page == {'total': 7, 'limit': 3, 'offset': 0, 'next_offset': 3, 'truncated': True}
    # Feed projection pages the same way.
    _, _, body = c.get('/api/v1/services?host_id=host&fields=feed&limit=2&offset=6')
    data = json.loads(body)
    assert len(data['services']) == 1 and data['pagination']['next_offset'] is None
    for bad in ('limit=0', 'limit=abc', 'limit=100000', 'offset=-1', 'offset=x'):
        assert c.get(f'/api/v1/services?{bad}')[0] == 400


def test_services_page_order_is_stable_with_an_id_tiebreaker(server):
    c, repo = server
    repo._stamp = lambda: '2026-01-01T00:00:00+00:00'  # identical created_at for every row
    for port in range(9000, 9006):
        repo.register_service(f'tie{port}', 'host', port, status='healthy')
    ids = [s['service_id'] for s in json.loads(c.get('/api/v1/services')[2])['services']]
    assert ids == sorted(ids, reverse=True)
    paged = []
    for offset in range(0, 6, 2):
        paged += [s['service_id'] for s in
                  json.loads(c.get(f'/api/v1/services?limit=2&offset={offset}')[2])['services']]
    assert paged == ids


def test_services_offset_beyond_total_is_an_empty_final_page(server):
    c, repo = server
    for port in range(9100, 9103):
        repo.register_service(f'svc{port}', 'host', port, status='healthy')
    data = json.loads(c.get('/api/v1/services?limit=2&offset=50')[2])
    assert data['services'] == []
    assert data['pagination'] == {'total': 3, 'limit': 2, 'offset': 50,
                                  'next_offset': None, 'truncated': False}


def test_services_paging_combines_with_filters(server):
    c, repo = server
    clock = [1_800_000_000]
    repo._now = lambda: clock[0]
    repo.register_service('old', 'hostA', 9200, status='unavailable')
    clock[0] += 8 * 86400
    for port in range(9201, 9206):
        repo.register_service(f'a{port}', 'hostA', port, status='healthy')
    repo.register_service('b', 'hostB', 9300, status='healthy')
    seen, offset = [], 0
    while offset is not None:
        data = json.loads(c.get(f'/api/v1/services?host_id=hostA&include_archived=false&limit=2&offset={offset}')[2])
        assert data['pagination']['total'] == 5 and data['summary']['total'] == 6
        seen += [s['service_name'] for s in data['services']]
        offset = data['pagination']['next_offset']
    assert sorted(seen) == [f'a{p}' for p in range(9201, 9206)]


def test_retire_endpoint_is_a_dry_run_unless_told_otherwise(server):
    c, repo = server
    clock = [1_800_000_000]
    repo._now = lambda: clock[0]
    sid = repo.register_service('silent', 'host', 8000, status='healthy')
    clock[0] += 9 * 86400
    status, body = c.post('/api/v1/services/retire', {'older_than_days': 7})
    data = json.loads(body)
    assert status == 200 and data['dry_run'] is True and data['matched'] == 1 and data['retired'] == 0
    status, body = c.post('/api/v1/services/retire', {'older_than_days': 7, 'dry_run': False})
    assert json.loads(body)['retired'] == 1
    assert json.loads(c.get(f'/api/v1/services/{sid}')[2])['lifecycle']['archived'] is True
    status, _ = c.post('/api/v1/services/retire', {'older_than_days': 0})
    assert status == 400


# ------------------------------------------------------------ fleet config
import hashlib  # noqa: E402
import os  # noqa: E402

import yaml  # noqa: E402

from herdr_engineering.fleet_config import FleetConfigStore  # noqa: E402

_DB_URL = f"postgres://{'dbuser'}:{'dbvalue'}@h/db"  # assembled, not a literal credential URL
_FC_SECRET = "placeholder-fleet-value"


def _fc_sha(t):
    return hashlib.sha256(t.encode()).hexdigest()


def _fc_doc(extra=""):
    return {
        "version": 1,
        "sections": {
            "llm": {"roles": ["builder"], "values": {"key": _FC_SECRET + extra}},
            "ci": {"roles": ["ci"], "values": {"token": "placeholder-ci-only"}},
            "control_plane": {"roles": ["control-plane"], "values": {"pg_dsn": _DB_URL}},
        },
        "hosts": {
            "bender": {"roles": ["builder"], "token_sha256": _fc_sha("placeholder-host-bender")},
            "beast": {"roles": ["ci"], "token_sha256": _fc_sha("placeholder-host-beast")},
        },
    }


def _fc_write(path, doc):
    path.write_text(yaml.safe_dump(doc))
    os.chmod(path, 0o600)


def _fc_req(port, method, path, headers=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    h = dict(headers or {})
    if data is not None:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


@pytest.fixture()
def fc_server(tmp_path, acknowledged_sink):
    path = tmp_path / "fleet.yaml"
    _fc_write(path, _fc_doc())
    store = FleetConfigStore(path)
    svr = ControlPlaneServer(ControlPlaneRepo(sink=acknowledged_sink),
                             api_keys={"opkey": "operator", "viewkey": "viewer"},
                             fleet_config=store)
    threading.Thread(target=svr.serve, daemon=True).start()
    svr.wait_until_ready()
    yield svr.port, path, store
    svr.shutdown()


def test_fleet_config_requires_valid_host_token(fc_server):
    port, _, _ = fc_server
    for hdrs in ({}, {"X-Host-Token": "nope"}, {"X-API-Key": "opkey"}):
        status, _, body = _fc_req(port, "GET", "/api/v1/fleet/config", hdrs)
        assert status == 401
        assert json.loads(body) == {"error": "unauthorized"}


def test_fleet_config_returns_scoped_slice_no_store_header(fc_server):
    port, _, _ = fc_server
    status, headers, body = _fc_req(port, "GET", "/api/v1/fleet/config", {"X-Host-Token": "placeholder-host-bender"})
    assert status == 200
    assert headers["Cache-Control"] == "no-store"
    data = json.loads(body)
    assert data["values"] == {"llm": {"key": _FC_SECRET}}
    assert len(data["revision"]) == 12
    assert "control_plane" not in data["values"] and "ci" not in data["values"]


def test_applied_revision_shows_in_status(fc_server):
    port, _, store = fc_server
    rev = store.current().revision
    status, _, _ = _fc_req(port, "POST", "/api/v1/fleet/config/applied",
                           {"X-Host-Token": "placeholder-host-bender"}, {"host_id": "bender", "revision": rev})
    assert status == 200
    # token of another host cannot report for bender
    status, _, _ = _fc_req(port, "POST", "/api/v1/fleet/config/applied",
                           {"X-Host-Token": "placeholder-host-beast"}, {"host_id": "bender", "revision": "x"})
    assert status == 401
    status, _, body = _fc_req(port, "GET", "/api/v1/fleet/config/status", {"X-API-Key": "viewkey"})
    assert status == 200
    data = json.loads(body)
    assert data["revision"] == rev and data["last_error"] is None
    hosts = {h["id"]: h for h in data["hosts"]}
    assert hosts["bender"]["applied_revision"] == rev
    assert hosts["bender"]["roles"] == ["builder"]
    assert hosts["beast"]["applied_revision"] is None
    # status needs the normal API key
    assert _fc_req(port, "GET", "/api/v1/fleet/config/status")[0] == 401
    assert _fc_req(port, "GET", "/api/v1/fleet/config/status", {"X-Host-Token": "placeholder-host-bender"})[0] == 401


def test_broken_edit_keeps_last_good_revision(fc_server):
    port, path, store = fc_server
    good = store.current().revision
    path.write_text("version: 1\nsections: [broken")
    os.chmod(path, 0o600)
    os.utime(path, (os.stat(path).st_atime + 5, os.stat(path).st_mtime + 5))
    status, _, body = _fc_req(port, "GET", "/api/v1/fleet/config", {"X-Host-Token": "placeholder-host-bender"})
    assert status == 200
    assert json.loads(body)["revision"] == good
    _, _, sbody = _fc_req(port, "GET", "/api/v1/fleet/config/status", {"X-API-Key": "viewkey"})
    s = json.loads(sbody)
    assert s["revision"] == good and s["last_error"]
    # a valid edit afterwards is picked up and clears the error
    _fc_write(path, _fc_doc("-v2"))
    os.utime(path, (os.stat(path).st_atime + 10, os.stat(path).st_mtime + 10))
    _, _, body = _fc_req(port, "GET", "/api/v1/fleet/config", {"X-Host-Token": "placeholder-host-bender"})
    assert json.loads(body)["revision"] != good
    assert json.loads(_fc_req(port, "GET", "/api/v1/fleet/config/status", {"X-API-Key": "viewkey"})[2])["last_error"] is None


def test_status_never_contains_secret_values(fc_server):
    port, path, _ = fc_server
    path.write_text(f"version: 1\nsections: [{_FC_SECRET}")
    os.chmod(path, 0o600)
    os.utime(path, (os.stat(path).st_atime + 5, os.stat(path).st_mtime + 5))
    _, _, body = _fc_req(port, "GET", "/api/v1/fleet/config/status", {"X-API-Key": "opkey"})
    text = body.decode()
    for needle in (_FC_SECRET, "placeholder-ci-only", "postgres://", _fc_sha("placeholder-host-bender"), "placeholder-host-bender"):
        assert needle not in text


def test_fleet_config_routes_404_without_store(server):
    c, _ = server
    assert c.get("/api/v1/fleet/config")[0] == 404
    assert c.get("/api/v1/fleet/config/status")[0] == 404


@pytest.fixture()
def keyed_server(acknowledged_sink):
    svr = ControlPlaneServer(ControlPlaneRepo(sink=acknowledged_sink),
                             api_keys={"opkey": "operator", "ingkey": "ingest", "agentkey": "agent"})
    threading.Thread(target=svr.serve, daemon=True).start()
    svr.wait_until_ready()
    yield svr.port
    svr.shutdown()


def _post_as(port, path, body, key):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "X-API-Key": key})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_agent_role_may_post_ingest_and_host_tool_routes(keyed_server):
    port = keyed_server
    ev = {"entity_type": "host", "entity_id": "bender", "event_type": "host.registered",
          "payload": {"host_name": "bender", "tailnet_ip": "100.64.8.6"}}
    assert _post_as(port, "/api/v1/ingest", ev, "agentkey") == 200
    # reaches the handler (not 401/403): the body is invalid or the entity absent
    for path in ("/api/v1/llm/keys", "/api/v1/llm/keys/k1/revoke", "/api/v1/reviews",
                 "/api/v1/reviews/r1/result", "/api/v1/reviews/r1/heartbeat",
                 "/api/v1/reviews/r1/failure"):
        assert _post_as(port, path, {}, "agentkey") not in (401, 403), path


def test_agent_role_is_refused_everywhere_else(keyed_server):
    port = keyed_server
    for path in ("/api/v1/services/retire", "/api/v1/llm/models", "/api/v1/llm/models/m/delete",
                 "/api/v1/sessions/s1/messages", "/api/v1/sessions/s1/actions",
                 "/api/v1/hosts/h1/telemetry", "/api/v1/reviews/r1/other"):
        assert _post_as(port, path, {}, "agentkey") == 403, path
    # ingest stays ingest-only
    assert _post_as(port, "/api/v1/llm/keys", {}, "ingkey") == 403
    assert _post_as(port, "/api/v1/services/retire", {}, "opkey") != 403


def test_fleet_config_takes_one_snapshot_per_request(tmp_path, acknowledged_sink):
    """A reload between the token check and the slice (here: the host is revoked in
    the second snapshot) must not raise: the request answers from ONE snapshot."""
    from herdr_engineering.fleet_config import _parse
    first = _parse(_fc_doc())
    revoked = _fc_doc()
    del revoked["hosts"]["bender"]
    second = _parse(revoked)

    class FlippingStore:
        def __init__(self):
            self.calls = 0

        def current(self):
            self.calls += 1
            return first if self.calls == 1 else second

        def record_applied(self, *_a):
            pass

    store = FlippingStore()
    svr = ControlPlaneServer(ControlPlaneRepo(sink=acknowledged_sink), fleet_config=store)
    store.calls = 0  # construction reads the review_gate section once; count requests only
    svr._deployments_stop.set()  # the deployment tick reads the config on its own thread; count requests only
    threading.Thread(target=svr.serve, daemon=True).start()
    svr.wait_until_ready()
    try:
        status, _, body = _fc_req(svr.port, "GET", "/api/v1/fleet/config", {"X-Host-Token": "placeholder-host-bender"})
        assert status == 200 and json.loads(body)["revision"] == first.revision
        assert store.calls == 1
    finally:
        svr.shutdown()


def test_scheduler_api_is_readable_and_queues_untrusted_host(server):
    c, repo = server
    repo.upsert_host("beast", "beast", "100.0.0.2", host_uid="uid-beast", aliases=["beast"],
                     platform="linux", scheduler_capacity={"total_cpu": 16, "total_memory_gib": 64})
    status, _, body = c.get("/api/v1/scheduler")
    assert status == 200 and json.loads(body)["hosts"][0]["host_uid"] == "uid-beast"
    status, body = c.post("/api/v1/scheduler/plan", {
        "request_id": "api-request", "agent_family": "codex", "placement_mode": "automatic",
        "resource_profile": {"class": "coding", "cpu_cores": 1, "memory_gib": 1},
    })
    assert status == 200
    assert json.loads(body)["state"] == "queued"


def test_scheduler_lease_heartbeat_route_renews_and_rejects_stale_token(server):
    c, repo = server
    repo.upsert_host("beast", "beast", "100.0.0.2", host_uid="uid-beast", aliases=["beast"],
                     platform="linux", scheduler_owned=True, scheduler_trusted=True,
                     scheduler_policy={"mode": "automatic", "revision": 1},
                     scheduler_capacity={"total_cpu": 4, "total_memory_gib": 8, "total_disk_gib": 20})
    repo.record_telemetry("beast", {"freshness_seconds": 1, "sequence": 1})
    base = {"request_id": "api-lease", "agent_family": "codex", "placement_mode": "automatic",
            "resource_profile": {"class": "coding", "cpu_cores": 1, "memory_gib": 1}}
    status, body = c.post("/api/v1/scheduler/reservations", base)
    assert status == 201
    reservation = json.loads(body)
    status, body = c.post("/api/v1/scheduler/reservations/commit", {"reservation_id": reservation["reservation_id"]})
    assert status == 200
    committed = json.loads(body)
    lease = repo.list_scheduler_leases()[0]
    status, body = c.post("/api/v1/scheduler/leases/heartbeat", {
        "lease_id": lease["lease_id"], "generation": lease["generation"], "token": lease["token"], "ttl": 120,
    })
    assert status == 200 and json.loads(body)["lease_id"] == committed["lease_id"]
    status, body = c.post("/api/v1/scheduler/leases/heartbeat", {
        "lease_id": lease["lease_id"], "generation": lease["generation"], "token": "wrong", "ttl": 120,
    })
    assert status == 409


def test_agent_evolution_endpoint_serves_phases_and_a_learning_record_and_404s_for_an_unknown_agent(server):
    c, repo = server
    repo.upsert_session("sx", host_id="h", agent_role="pi", repository_id="github.com/org/app", branch="feat/x", status="finished")
    repo.upsert_pull_request("pr-1", repository="github.com/org/app", number=7, status="open", branch="feat/x")
    repo.inspector.ingest("sx", {"events": [{"kind": "tool", "call_id": "c1", "phase": "start", "tool": "bash", "args_preview": "pytest -q"},
                                            {"kind": "tool", "call_id": "c1", "phase": "end", "output": "boom", "is_error": True, "exit_code": 1}]})
    status, _, body = c.get("/api/v1/sessions/sx/evolution")
    out = json.loads(body)
    assert status == 200 and out["session_id"] == "sx"
    assert [p["key"] for p in out["phases"]] == ["assigned", "worked", "handed_off", "produced", "verified", "outcome", "cost"]
    lr = out["learning_record"]
    assert lr["tool_calls"]["total"]["value"] == 1 and lr["tool_calls"]["failed"]["value"] == 1 and lr["outcome"]["value"] == "finished"
    assert lr["cost_usd_estimate"]["value"] is None and "price table" in lr["cost_usd_estimate"]["reason"]
    pr = next(i for p in out["phases"] if p["key"] == "produced" for i in p["items"] if i["kind"] == "pull_request")
    assert pr["number"] == 7 and pr["trail"].startswith("#/pr/org/app/7")
    assert c.get("/api/v1/sessions/nope/evolution")[0] == 404


def test_agent_evolution_is_cached_briefly(server):
    c, repo = server
    repo.upsert_session("sx", host_id="h", agent_role="pi", status="running")
    first = json.loads(c.get("/api/v1/sessions/sx/evolution")[2])
    repo.upsert_session("sx", host_id="h", agent_role="pi", status="failed")
    again = json.loads(c.get("/api/v1/sessions/sx/evolution")[2])
    assert first["learning_record"]["outcome"]["value"] == again["learning_record"]["outcome"]["value"] == "running"


def test_agent_evolution_requires_a_viewer_key_like_commits(fc_server):
    port, _, _ = fc_server
    for path in ("/api/v1/sessions/nope/evolution", "/api/v1/sessions/nope/commits"):
        assert _fc_req(port, "GET", path)[0] == 401
        assert _fc_req(port, "GET", path, {"X-API-Key": "wrong"})[0] == 401
        assert _fc_req(port, "GET", path, {"X-API-Key": "viewkey"})[0] == 404          # authorised, then the agent is unknown


def test_agent_evolution_reports_an_absent_tool_ring_as_not_held_not_as_none(server):
    c, repo = server
    repo.upsert_session("sy", host_id="h", agent_role="pi", status="running")
    out = json.loads(c.get("/api/v1/sessions/sy/evolution")[2])
    total = out["learning_record"]["tool_calls"]["total"]
    assert total["value"] is None and "evicted" in total["reason"]


def test_evolution_config_is_validated():
    from herdr_engineering.control_plane.agent_evolution import evolution_config
    assert evolution_config(None) == {"stale_after_minutes": 120} and evolution_config({"stale_after_minutes": 30}) == {"stale_after_minutes": 30}
    for bad in ([], {"stale_after_minutes": 0}, {"stale_after_minutes": True}, {"stale_after_minutes": "5"}, {"nope": 1}):
        with pytest.raises(ValueError):
            evolution_config(bad)


def test_learning_trails_default_to_the_operator_role_and_reject_missing_or_wrong_keys(fc_server):
    port, _, _ = fc_server
    for path in ("/api/v1/learning/trails", "/api/v1/learning/trails.jsonl"):
        assert _fc_req(port, "GET", path)[0] == 401
        assert _fc_req(port, "GET", path, {"X-API-Key": "wrong"})[0] == 401
        assert _fc_req(port, "GET", path, {"X-API-Key": "viewkey"})[0] == 403
        assert _fc_req(port, "GET", path, {"X-API-Key": "opkey"})[0] == 200
        assert _fc_req(port, "GET", path + "?limit=0", {"X-API-Key": "opkey"})[0] == 400


def test_a_client_that_hangs_up_during_ingest_is_not_logged_as_an_ingest_failure(
        acknowledged_sink, caplog, monkeypatch):
    import logging
    import socket
    import time

    svr = ControlPlaneServer(ControlPlaneRepo(sink=acknowledged_sink), scheduler_admission=True)
    threading.Thread(target=svr.serve, daemon=True).start()
    svr.wait_until_ready()
    real = svr.ingest.ingest

    def slow(*args, **kwargs):
        time.sleep(0.4)  # the client resets the connection while we work
        return real(*args, **kwargs)

    monkeypatch.setattr(svr.ingest, "ingest", slow)
    body = json.dumps({"entity_type": "host", "entity_id": "bender", "event_type": "host.registered",
                       "payload": {"host_name": "bender"}}).encode()
    try:
        with caplog.at_level(logging.ERROR):
            s = socket.create_connection(("127.0.0.1", svr.port))
            s.sendall(b"POST /api/v1/ingest HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                      b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
            time.sleep(0.1)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
            s.close()  # RST
            time.sleep(0.8)
        assert "ingest failed" not in caplog.text
    finally:
        svr.shutdown()
