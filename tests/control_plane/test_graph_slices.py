"""P2-P4 slice tests: session/repo/trace emitters over the existing GraphProjection.

Verifies the emitters produce lineage events that the existing lineage graph
applies idempotently, and that the spec's mapping (session/handoff,
repository/dependency, request/span/calls/observed_in) lands in the projection.
"""
import json
import subprocess
import sys

from herdr_engineering.control_plane.graph import GraphProjection
from herdr_engineering.control_plane.graph_repo import (
    RepositoryGraphEmitter,
    parse_dependencies,
    repo_lineage_events,
)
from herdr_engineering.control_plane.graph_trace import (
    TraceGraphEmitter,
    from_inferweave,
    trace_lineage_events,
)
from tests.control_plane.test_graph_history import session_events


class TestSessionSlice:
    def test_session_projection(self):
        graph = GraphProjection()
        for event in session_events(2):
            graph.apply(event)
        snap = graph.snapshot()
        assert snap["nodes"]["session:m0"]["state"] == "running"
        assert "session:m1" in snap["nodes"]

    def test_explicit_session_edges_replay_without_inferred_links(self):
        events = session_events(3, False)
        for i,kind in enumerate(("handoff","spawn","blocked_by"),4):
            events.append({**events[0],"source_sequence":i,"event_id":f"pi-{i}","event_type":"edge.add",
                          "payload":{"edge_type":kind,"from_id":"session:m0","to_id":"session:m1"}})
        snapshots = []
        for copies in (1,2):
            graph = GraphProjection()
            for event in events * copies:
                graph.apply(event)
            snapshots.append(graph.snapshot())
        assert snapshots[0]["nodes"] == snapshots[1]["nodes"]
        assert snapshots[0]["edges"] == snapshots[1]["edges"]
        assert {e["edge_type"] for e in snapshots[0]["edges"].values()} == {"handoff","spawn","blocked_by"}


class TestRepoSlice:
    def test_dep_parsing(self):
        assert parse_dependencies({"project": {"dependencies": ["click>=8.0", "flask==2.3"]}},
                                  "pyproject") == ["click", "flask"]
        assert parse_dependencies({"dependencies": {"lodash": "^4.17", "react": "18"}},
                                  "package.json") == ["lodash", "react"]
        assert parse_dependencies({"dependencies": {"serde": "1", "tokio": "1"}},
                                  "Cargo.toml") == ["serde", "tokio"]

    def test_pyproject_optional_dependencies_mapping(self):
        """optional-dependencies is a MAPPING of extra -> dep list (PEP 621)."""
        manifest = {"project": {
            "dependencies": ["requests[socks]>=2.0", "foo; python_version >= '3.10'"],
            "optional-dependencies": {
                "dev": ["pytest>=8.0", "black"],
                "test": ["coverage"],
            },
        }}
        deps = parse_dependencies(manifest, "pyproject")
        assert "requests" in deps and "foo" in deps
        assert "pytest" in deps and "black" in deps and "coverage" in deps
        # the extra NAME "dev"/"test" must never be reported as a dependency
        assert "dev" not in deps and "test" not in deps

    def test_repo_graph(self):
        g = GraphProjection()
        em = RepositoryGraphEmitter()
        RepositoryGraphEmitter.apply_all(g, repo_lineage_events(em, [
            {"name": "acme/api", "depends_on": ["acme/lib"]},
            {"name": "acme/lib", "depends_on": ["acme/core"]},
            {"name": "acme/core"},
        ]))
        snap = g.snapshot()
        assert "repository:acme/api" in snap["nodes"]
        assert snap["nodes"]["repository:acme/api"]["label"] == "acme/api"
        triples = {(e.get("edge_type"), e.get("from_id"), e.get("to_id"))
                   for e in snap["edges"].values()}
        assert ("dependency", "repository:acme/api", "repository:acme/lib") in triples
        assert ("dependency", "repository:acme/lib", "repository:acme/core") in triples

    def test_supersession_rename(self):
        g = GraphProjection()
        em = RepositoryGraphEmitter()
        RepositoryGraphEmitter.apply_all(g, em.repo("acme/api-v2", supersedes="acme/api"))
        RepositoryGraphEmitter.apply_all(g, em.repo("acme/api"))
        triples = {(e.get("edge_type"), e.get("from_id"), e.get("to_id"))
                   for e in g.snapshot()["edges"].values()}
        assert ("supersession", "repository:acme/api-v2", "repository:acme/api") in triples


class TestTraceSlice:
    def test_request_and_span_mapping(self):
        g = GraphProjection()
        em = TraceGraphEmitter()
        rows = [
            {"request_id": "r1", "model": "flint-40b", "status": "ok", "duration_ms": 120},
            {"request_id": "r1", "span_id": "s1", "op": "tool_calls",
             "duration_ms": 80, "parent_span_id": None, "sampled": True},
            {"request_id": "r1", "span_id": "s2", "op": "content",
             "duration_ms": 40, "parent_span_id": "s1", "sampled": True},
        ]
        events = trace_lineage_events(em, [from_inferweave(r) for r in rows])
        TraceGraphEmitter.apply_all(g, events)
        snap = g.snapshot()
        assert "request:r1" in snap["nodes"]
        assert "span:s1" in snap["nodes"]
        assert "span:s2" in snap["nodes"]
        triples = {(e.get("edge_type"), e.get("from_id"), e.get("to_id"))
                   for e in snap["edges"].values()}
        assert ("observed_in", "span:s1", "request:r1") in triples
        # parent span -> calls edge; orphan span gets none (honesty)
        assert ("calls", "span:s1", "span:s2") in triples
        assert not any(t[0] == "calls" and t[2] == "span:s1" for t in triples)

    def test_sampled_flag_surfaced_not_fabricated(self):
        g = GraphProjection()
        em = TraceGraphEmitter()
        TraceGraphEmitter.apply_all(g, em.request("r9", status="sampled_out", sampled=False))
        assert g.snapshot()["nodes"]["request:r9"]["attrs"]["sampled"] is False

    def test_orphan_span_never_fabricates_request_none(self):
        """A span with no request_id must not create a request:None node."""
        g = GraphProjection()
        em = TraceGraphEmitter()
        TraceGraphEmitter.apply_all(g, em.span("s0", request_id=None, op="tool_calls"))
        snap = g.snapshot()
        assert "request:None" not in snap["nodes"]
        assert snap["nodes"]["span:s0"]["attrs"]["orphan"] is True
        # no observed_in edge to a fabricated request
        assert not any(
            e.get("edge_type") == "observed_in" and e.get("to_id") == "request:None"
            for e in snap["edges"].values())


class TestArtifactCli:
    def test_cli_render_command(self):
        """graph-artifact render produces a deterministic file from a snapshot."""
        snapshot = {"nodes": {"session:m1": {"node_type": "session", "state": "running",
                                             "owner": "k", "attrs": {"stage": "plan"}}},
                    "edges": {}}
        import os
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"title": "Test", **snapshot}, f)
            path = f.name
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "herdr_engineering.cli",
                 "graph-artifact", "render", path, "--out", path + ".html"],
                capture_output=True, text=True, timeout=60)
            assert proc.returncode == 0, proc.stderr
            out = json.loads(proc.stdout)
            assert out["ok"] is True and out["nodes"] == 1
            assert os.path.exists(path + ".html")
        finally:
            for p in (path, path + ".html"):
                try:
                    os.unlink(p)
                except OSError:
                    pass
