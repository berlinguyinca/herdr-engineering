# ruff: noqa: F811  (the public-listener fixture is imported by name)
"""Cross-linking relations (design 2026-10-24, step 2)."""

import json
import threading
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta

import pytest

from herdr_engineering.control_plane import relations
from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_collab_public import stack  # noqa: F401


def _world():
    repo = ControlPlaneRepo()
    repo.upsert_host("beast", "beast", "100.1.1.1")
    repo.upsert_session(
        "s1",
        host_id="beast",
        agent_role="pi",
        repository_id="github.com/org/app",
        commit_sha="a" * 40,
        branch="fix/parser",
    )
    repo.upsert_session("s2", host_id="beast", agent_role="pi", parent_session_id="s1")
    repo.upsert_session("s9", host_id="beast", agent_role="pi")
    repo.upsert_review(
        "r1",
        repository="github.com/org/app",
        pull_request_number=214,
        session_id="s1",
        reviewer="codex",
        status="done",
        verdict="approved",
    )
    repo.upsert_pull_request(
        "pr1", repository="github.com/org/app", number=214, status="open", branch="fix/parser"
    )
    repo.observe_ci_pipeline(
        {
            "repository": "github.com/org/app",
            "provider_repo_id": 7,
            "run_number": 12,
            "revision": "a" * 40,
            "ref": "refs/pull/214/head",
            "branch": "fix/parser",
            "state": "success",
        }
    )
    repo.observe_ci_pipeline(
        {
            "repository": "github.com/org/app",
            "provider_repo_id": 7,
            "run_number": 13,
            "branch": "other",
            "state": "failure",
        }
    )
    svc = repo.register_service("web", "beast", 8080, session_id="s1")
    return repo, svc


def _ids(answer, group):
    return {i["id"] for i in answer["relations"].get(group, [])}


def test_session_links_host_parent_child_service_ci_review():
    repo, svc = _world()
    a = relations.related(repo, "session", "s1")
    assert _ids(a, "host") == {"beast"}
    assert {(i["id"], i["relation"]) for i in a["relations"]["agents"]} == {("s2", "child")}
    assert _ids(a, "service") == {svc} and _ids(a, "ci") == {"7:12"} and _ids(a, "review") == {"r1"}
    assert a["relations"]["llm"] == {"requests": 0, "tokens_out": 0, "problems": 0}
    assert a["partial"] == []
    assert {
        (i["id"], i["relation"])
        for i in relations.related(repo, "session", "s2")["relations"]["agents"]
    } == {("s1", "parent")}


def test_host_service_ci_review_pr_project():
    repo, svc = _world()
    assert _ids(relations.related(repo, "host", "beast"), "agents") == {"s1", "s2", "s9"}
    assert _ids(relations.related(repo, "host", "beast"), "service") == {svc}
    sv = relations.related(repo, "service", svc)
    assert _ids(sv, "host") == {"beast"} and _ids(sv, "agents") == {"s1"}
    ci = relations.related(repo, "ci", "7:12")
    assert (
        _ids(ci, "agents") == {"s1"} and _ids(ci, "pr") == {"pr1"} and _ids(ci, "review") == {"r1"}
    )
    rv = relations.related(repo, "review", "r1")
    assert _ids(rv, "agents") == {"s1"} and _ids(rv, "pr") == {"pr1"} and _ids(rv, "ci") == {"7:12"}
    pr = relations.related(repo, "pr", "pr1")
    assert _ids(pr, "review") == {"r1"} and _ids(pr, "ci") == {"7:12"}
    pj = relations.related(repo, "project", "github.com/org/app")
    assert (
        _ids(pj, "agents") == {"s1"}
        and _ids(pj, "ci") == {"7:12", "7:13"}
        and _ids(pj, "pr") == {"pr1"}
    )


def test_unknown_entity_and_bad_input():
    repo, _ = _world()
    for kind, eid in [("session", "nope"), ("host", "nope"), ("ci", "7:99"), ("project", "x/y")]:
        assert relations.related(repo, kind, eid) is None
    with pytest.raises(ValueError):
        relations.related(repo, "bogus", "a")
    with pytest.raises(ValueError):
        relations.related(repo, "session", "")
    with pytest.raises(ValueError):
        relations.related(repo, "session", "x" * 301)


def test_lists_are_capped_with_a_more_count():
    repo = ControlPlaneRepo()
    repo.upsert_host("h", "h", "100.1.1.2")
    for i in range(27):
        repo.upsert_session(f"s{i}", host_id="h", agent_role="pi")
    a = relations.related(repo, "host", "h")
    assert len(a["relations"]["agents"]) == relations.CAP and a["more"] == {"agents": 7}


def test_a_failing_source_is_named_partial_not_empty():
    repo, _ = _world()
    repo.ci_reports = lambda: (_ for _ in ()).throw(RuntimeError("down"))
    a = relations.related(repo, "session", "s1")
    assert a["partial"] == ["ci"] and "ci" not in a["relations"] and _ids(a, "agents") == {"s2"}


def test_labels_are_bounded_and_unprintable_stripped():
    repo = ControlPlaneRepo()
    repo.upsert_host("h", "h", "192.0.2.1")
    repo.upsert_session("s", host_id="h", agent_role="x" * 500 + "\x00")
    item = relations.related(repo, "host", "h")["relations"]["agents"][0]
    assert len(item["label"]) <= 120 and "\x00" not in item["label"]


def _serve(repo, **kw):
    svr = ControlPlaneServer(repo, host="127.0.0.1", port=0, **kw)
    threading.Thread(target=svr.serve, daemon=True).start()
    svr.wait_until_ready()
    return svr


def _get(svr, path):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{svr.port}{path}", timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_route_statuses():
    repo, _ = _world()
    svr = _serve(repo, allow_open=True)
    try:
        st, body = _get(svr, "/api/v1/related?kind=session&id=s1")
        assert st == 200 and body["kind"] == "session" and _ids(body, "host") == {"beast"}
        assert _get(svr, "/api/v1/related?kind=bogus&id=s1")[0] == 400
        assert _get(svr, "/api/v1/related?kind=session")[0] == 400
        assert _get(svr, "/api/v1/related?kind=session&id=zzz")[0] == 404
        assert _get(svr, "/api/v1/related?kind=session&id=" + "a" * 400)[0] == 400
    finally:
        svr.shutdown()


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/related?kind=session&id=s1",
        "/entity-links.js",
        "/entity-refs.js",
        "/related-panel.js",
    ],
)
def test_related_does_not_exist_on_the_public_listener(stack, path):
    status, _ = stack.pub.call("GET", path)
    assert status == 404


def test_retired_kind_is_not_queryable_even_with_historical_rows():
    repo = ControlPlaneRepo()
    repo.record_event("mission","old","MissionStarted",{"title":"old"})
    repo.upsert_session("s")
    with pytest.raises(ValueError):
        relations.related(repo, "mission", "old")
    assert "mission" not in relations.related(repo, "session", "s")["relations"]


def test_only_the_explicit_pull_request_reference_links_a_review():
    repo = ControlPlaneRepo()
    repo.upsert_session("s", agent_role="pi", repository_id="org/app")
    repo.upsert_review("r", session_id="s", repository="org/app", pull_request_number=42)
    for key, slug, num in (
        ("right", "org/app", 42),
        ("wrong", "org/other", 42),
        ("next", "org/app", 43),
    ):
        repo.upsert_pull_request(key, repository=slug, number=num)
    assert _ids(relations.related(repo, "review", "r"), "pr") == {"right"}
    assert _ids(relations.related(repo, "pr", "right"), "agents") == {"s"}
    assert not _ids(relations.related(repo, "pr", "wrong"), "review")


def test_bare_repository_cannot_bridge_distinct_forges():
    repo = ControlPlaneRepo()
    repo.upsert_session("s", agent_role="pi")
    repo.upsert_review("r", session_id="s", repository="org/app", pull_request_number=7)
    for host in ("github.com", "gitlab.com"):
        repo.upsert_pull_request(host, repository=host + "/org/app", number=7)
    assert not _ids(relations.related(repo, "review", "r"), "pr")
    for host in ("github.com", "gitlab.com"):
        assert not _ids(relations.related(repo, "pr", host), "review")


@pytest.mark.parametrize("suffix", ["pull/42", "commit/" + "a" * 40])
def test_pipeline_forge_web_links_qualify_session_and_pr(suffix):
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="github.com/org/app", commit_sha="a" * 40)
    repo.observe_ci_pipeline(
        {
            "repository": "org/app",
            "provider_repo_id": 7,
            "run_number": 10,
            "forge_url": "https://github.com/org/app/" + suffix,
            "revision": "a" * 40,
            "ref": "refs/pull/42/head",
        }
    )
    for forge in ("github.com", "other.test"):
        repo.upsert_pull_request(forge, repository=forge + "/org/app", number=42)
    assert _ids(relations.related(repo, "session", "s"), "ci") == {"7:10"}
    assert _ids(relations.related(repo, "ci", "7:10"), "pr") == {"github.com"}
    assert not _ids(relations.related(repo, "pr", "other.test"), "ci")


def test_pull_urls_disambiguate_bare_repositories_in_both_directions():
    repo = ControlPlaneRepo()
    for host in ("github.com", "other.test"):
        repo.upsert_pull_request(
            host, repository="org/app", number=7, url=f"https://{host}/org/app/pull/7"
        )
    repo.upsert_review("r", repository="github.com/org/app", pull_request_number=7)
    assert _ids(relations.related(repo, "review", "r"), "pr") == {"github.com"}
    assert not _ids(relations.related(repo, "pr", "other.test"), "review")


@pytest.mark.parametrize("source", ["reviews", "pull_requests"])
def test_unreadable_optional_index_keeps_project_sessions(source):
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="org/app")
    getattr(repo, "_" + source)["damaged"] = None
    result = relations.related(repo, "project", "org/app")
    assert result["partial"] == [source]
    assert _ids(result, "agents") == {"s"}


def test_incomplete_index_cannot_authorize_a_bare_relationship():
    repo = ControlPlaneRepo()
    repo.upsert_pull_request("p", repository="github.com/org/app", number=7)
    repo.upsert_review("bare", repository="org/app", pull_request_number=7)
    repo.upsert_review("explicit", repository="github.com/org/app", pull_request_number=7)
    repo._pull_requests["damaged"] = None
    result = relations.related(repo, "pr", "p")
    assert _ids(result, "review") == {"explicit"}


def test_conflicting_clone_does_not_fall_back_to_repository_id():
    row = relations._run_context(
        {
            "repository_id": "github.com/org/app",
            "repository": "org/app",
            "clone_url": "https://other.test/org/app",
            "ref": "refs/pull/7/head",
        }
    )
    assert row.get("repository_identity_conflict")


def test_qualified_project_includes_bare_names_with_verified_origins():
    repo = ControlPlaneRepo()
    repo.upsert_pull_request(
        "p", repository="org/app", number=7, url="https://github.com/org/app/pull/7"
    )
    result = relations.related(repo, "project", "github.com/org/app")
    assert _ids(result, "pr") == {"p"}


def test_project_hostname_must_agree_with_bare_record_evidence():
    repo = ControlPlaneRepo()
    repo.upsert_review("r", repository="org/app", pull_request_number=7)
    repo.upsert_pull_request("p", repository="github.com/org/app", number=7)
    repo.upsert_pull_request("bare", repository="org/app", number=8)
    assert relations.related(repo, "project", "other.test/org/app") is None


def test_review_alone_can_identify_project():
    repo = ControlPlaneRepo()
    repo.upsert_review("r", repository="github.com/org/app", pull_request_number=7)
    assert _ids(relations.related(repo, "project", "github.com/org/app"), "review") == {"r"}


def test_pull_on_custom_port_cannot_override_bare_path():
    repo = ControlPlaneRepo()
    repo.upsert_review("r", repository="forge.test:8443/wrong/app", pull_request_number=7)
    repo.upsert_pull_request(
        "p", repository="org/app", number=7, url="https://forge.test:8443/wrong/app/pull/7"
    )
    assert not _ids(relations.related(repo, "review", "r"), "pr")


def test_provider_local_run_collision_is_unavailable_in_both_directions():
    repo = ControlPlaneRepo()
    for name in ("one", "two"):
        slug = "github.com/org/" + name
        repo.upsert_pull_request(name, repository=slug, number=7)
        repo.observe_ci_pipeline(
            {
                "repository": slug,
                "provider_url": f"https://{name}.test",
                "provider_repo_id": 7,
                "run_number": 1,
                "ref": "refs/pull/7/head",
            }
        )
    ambiguous = relations.related(repo, "ci", "7:1")
    assert ambiguous["relations"] == {} and ambiguous["partial"] == ["ci"]
    assert relations.related(repo, "ci", "7:2") is None
    for name in ("one", "two"):
        found = relations.related(repo, "pr", name)
        assert not _ids(found, "ci") and found["partial"] == ["ci"]


def test_a_run_collision_is_named_only_where_the_runs_would_have_linked():
    repo, _ = _world()
    for name in ("one", "two"):
        repo.observe_ci_pipeline(
            {
                "repository": "github.com/org/elsewhere",
                "provider_url": f"https://{name}.test",
                "provider_repo_id": 70,
                "run_number": 1,
                "revision": "c" * 40,
                "ref": "refs/pull/5/head",
            }
        )
    for kind, key in (
        ("session", "s1"),
        ("review", "r1"),
        ("pr", "pr1"),
        ("ci", "7:12"),
        ("project", "github.com/org/app"),
    ):
        assert relations.related(repo, kind, key)["partial"] == [], kind
    repo.upsert_session("hit", repository_id="github.com/org/elsewhere", commit_sha="c" * 40)
    repo.upsert_review(
        "hit", session_id="hit", repository="github.com/org/elsewhere", pull_request_number=5
    )
    repo.upsert_pull_request("hit", repository="github.com/org/elsewhere", number=5)
    for kind, key in (
        ("session", "hit"),
        ("review", "hit"),
        ("pr", "hit"),
        ("project", "github.com/org/elsewhere"),
    ):
        assert relations.related(repo, kind, key)["partial"] == ["ci"], kind


@pytest.mark.parametrize(("hours", "linked"), [(0, True), (-3, False), (3, False), (None, True)])
def test_a_run_outside_the_time_of_the_session_is_not_its_own(hours, linked):
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="github.com/org/app", commit_sha="a" * 40)
    repo.upsert_review("r", session_id="s", repository="github.com/org/app", pull_request_number=42)
    repo.upsert_pull_request("p", repository="github.com/org/app", number=42)
    row = {
        "repository": "github.com/org/app",
        "provider_repo_id": 7,
        "run_number": 1,
        "revision": "a" * 40,
        "ref": "refs/pull/42/head",
    }
    if hours is not None:
        row["created_at"] = (datetime.now(UTC) + timedelta(hours=hours)).isoformat()
    repo.observe_ci_pipeline(row)
    expected = {"7:1"} if linked else set()
    assert _ids(relations.related(repo, "session", "s"), "ci") == expected
    assert _ids(relations.related(repo, "review", "r"), "ci") == expected
    assert _ids(relations.related(repo, "ci", "7:1"), "agents") == ({"s"} if linked else set())


def test_a_run_with_an_empty_forge_host_and_no_forge_url_keeps_its_session_link():
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="github.com/org/app", commit_sha="a" * 40)
    repo.observe_ci_pipeline(
        {
            "repository": "github.com/org/app",
            "forge_host": "",
            "provider_repo_id": 7,
            "run_number": 1,
            "revision": "a" * 40,
        }
    )
    assert _ids(relations.related(repo, "session", "s"), "ci") == {"7:1"}
    assert _ids(relations.related(repo, "ci", "7:1"), "agents") == {"s"}


def test_retained_runs_are_normalized_once_until_a_run_changes():
    repo, _ = _world()
    read, reads = repo.ci_reports, []
    repo.ci_reports = lambda: reads.append(1) or read()
    first = relations.related(repo, "session", "s1")
    assert relations.related(repo, "session", "s1") == first
    assert relations.related(repo, "pr", "pr1")["partial"] == [] and len(reads) == 1
    repo.observe_ci_pipeline(
        {
            "repository": "github.com/org/app",
            "provider_repo_id": 7,
            "run_number": 14,
            "revision": "a" * 40,
        }
    )
    assert _ids(relations.related(repo, "session", "s1"), "ci") == {"7:12", "7:14"}
    assert len(reads) == 2


def test_explicit_review_mismatch_suppresses_session_run_links_both_ways():
    repo, _ = _world()
    repo.upsert_review(
        "other", session_id="s1", repository="github.com/org/other", pull_request_number=214
    )
    repo.upsert_review(
        "next", session_id="s1", repository="github.com/org/app", pull_request_number=215
    )
    assert _ids(relations.related(repo, "ci", "7:12"), "review") == {"r1"}
    for key in ("other", "next"):
        assert not _ids(relations.related(repo, "review", key), "ci")


def test_bare_path_contradicting_clone_never_links():
    run = relations._run_context(
        {
            "repository": "org/app",
            "clone_url": "https://github.com/wrong/app.git",
            "revision": "a" * 40,
            "ref": "refs/pull/7/head",
        }
    )
    assert run.get("repository_identity_conflict")


def test_nested_group_must_agree_with_clone_origin():
    row = relations._run_context(
        {"repository": "group/sub/repo", "clone_url": "https://gitlab.com/wrong/sub/repo.git"}
    )
    assert row.get("repository_identity_conflict")


def test_explicit_origin_with_port_must_qualify_bare_path():
    row = relations._run_context({"repository": "org/app", "forge_host": "forge.test:8443"})
    assert row["repository_id"] == "forge.test:8443/org/app"


@pytest.mark.parametrize(
    "extra",
    [{"pull_request_number": 43}, {"pr_number": 43}, {"pull_request_number": 42, "pr_number": 43}],
)
def test_provider_ref_disagreement_invalidates_explicit_number(extra):
    row = relations._run_context(
        {
            "repository": "github.com/org/app",
            "ref": "refs/pull/42/head",
            "forge_url": "https://github.com/org/app/pull/43",
            **extra,
        }
    )
    assert row.get("repository_identity_conflict")


def test_nullable_pull_number_cannot_shadow_alternate_number():
    row = relations._run_context(
        {
            "repository": "github.com/org/app",
            "pull_request_number": None,
            "pr_number": 42,
            "forge_url": "https://github.com/org/app/pull/43",
        }
    )
    assert row.get("repository_identity_conflict")


def test_disagreeing_bare_paths_cannot_link_either_direction():
    repo = ControlPlaneRepo()
    repo.upsert_pull_request("p", repository="github.com/wrong/app", number=7)
    repo.observe_ci_pipeline(
        {
            "repository": "org/app",
            "repository_id": "wrong/app",
            "provider_repo_id": 17,
            "run_number": 4,
            "ref": "refs/pull/7/head",
        }
    )
    assert not _ids(relations.related(repo, "pr", "p"), "ci")
    assert not _ids(relations.related(repo, "ci", "17:4"), "pr")


def test_single_label_forge_does_not_become_a_namespace_in_either_direction():
    repo = ControlPlaneRepo()
    repo.observe_ci_pipeline(
        {
            "repository": "org/app",
            "forge_url": "https://forge/org/app/pull/7",
            "provider_repo_id": 17,
            "run_number": 4,
        }
    )
    repo.upsert_pull_request("wrong", repository="gitlab.com/forge/org/app", number=7)
    repo.upsert_pull_request(
        "right", repository="org/app", number=7, url="https://forge/org/app/pull/7"
    )
    assert _ids(relations.related(repo, "ci", "17:4"), "pr") == {"right"}
    assert not _ids(relations.related(repo, "pr", "wrong"), "ci")
    assert _ids(relations.related(repo, "pr", "right"), "ci") == {"17:4"}


def test_internal_forge_label_also_names_a_subgroup():
    repo = ControlPlaneRepo()
    for num, path in [(1, "forge/org/app"), (2, "org/app")]:
        url = f"https://forge/{path}/-/merge_requests/7"
        repo.observe_ci_pipeline(
            {
                "repository": "forge/org/app",
                "forge_url": url,
                "provider_repo_id": 17,
                "run_number": num,
            }
        )
    repo.upsert_pull_request(
        "right",
        repository="forge/org/app",
        number=7,
        url="https://forge/forge/org/app/-/merge_requests/7",
    )
    repo.upsert_pull_request(
        "wrong", repository="org/app", number=7, url="https://forge/org/app/-/merge_requests/7"
    )
    assert _ids(relations.related(repo, "ci", "17:1"), "pr") == {"right"}
    assert not _ids(relations.related(repo, "ci", "17:2"), "pr")
    assert _ids(relations.related(repo, "pr", "right"), "ci") == {"17:1"}
    assert not _ids(relations.related(repo, "pr", "wrong"), "ci")


def test_dotted_namespace_does_not_override_explicit_forge():
    repo = ControlPlaneRepo()
    repo.observe_ci_pipeline(
        {
            "repository": "team.dev/sub/app",
            "provider_repo_id": 7,
            "run_number": 1,
            "forge_url": "https://gitlab.com/team.dev/sub/app/-/merge_requests/7",
        }
    )
    repo.upsert_pull_request("p", repository="gitlab.com/team.dev/sub/app", number=7)
    assert _ids(relations.related(repo, "pr", "p"), "ci") == {"7:1"}
    assert _ids(relations.related(repo, "ci", "7:1"), "pr") == {"p"}


def test_numeric_provider_project_does_not_merge_unrelated_histories():
    repo = ControlPlaneRepo()
    for index in (1, 2):
        repo.observe_ci_pipeline(
            {
                "repository": f"github.com/org/app{index}",
                "provider_repo_id": 7,
                "run_number": index,
                "provider_url": f"https://ci{index}.test",
            }
        )
    assert relations.related(repo, "project", "7") is None


def test_only_normalized_origin_contributes_session_and_ambiguity_evidence():
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="gitlab.com/team.dev/sub/app", commit_sha="a" * 40)
    repo.observe_ci_pipeline(
        {
            "repository": "team.dev/sub/app",
            "provider_repo_id": 7,
            "run_number": 1,
            "revision": "a" * 40,
            "forge_url": "https://gitlab.com/team.dev/sub/app/-/merge_requests/7",
        }
    )
    repo.upsert_review("r", repository="sub/app", pull_request_number=8)
    repo.upsert_pull_request("p", repository="github.com/sub/app", number=8)
    assert _ids(relations.related(repo, "session", "s"), "ci") == {"7:1"}
    assert _ids(relations.related(repo, "ci", "7:1"), "agents") == {"s"}
    assert _ids(relations.related(repo, "review", "r"), "pr") == {"p"}


def test_dotted_namespace_with_clone_links_session_and_pull_request():
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="gitlab.com/team.dev/sub/app", commit_sha="a" * 40)
    repo.upsert_pull_request("p", repository="gitlab.com/team.dev/sub/app", number=7)
    repo.observe_ci_pipeline(
        {
            "repository": "team.dev/sub/app",
            "provider_repo_id": 7,
            "run_number": 1,
            "revision": "a" * 40,
            "clone_url": "https://gitlab.com/team.dev/sub/app.git",
            "ref": "refs/merge-requests/7/head",
        }
    )
    for kind, key, group in [("session", "s", "agents"), ("pr", "p", "pr")]:
        assert _ids(relations.related(repo, kind, key), "ci") == {"7:1"}
        assert _ids(relations.related(repo, "ci", "7:1"), group) == {key}


def test_qualified_id_can_resolve_dotted_namespace_without_clone():
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="gitlab.com/team.dev/sub/app", commit_sha="a" * 40)
    repo.observe_ci_pipeline(
        {
            "repository": "team.dev/sub/app",
            "provider_repo_id": 7,
            "run_number": 1,
            "revision": "a" * 40,
            "repository_id": "gitlab.com/team.dev/sub/app",
            "forge_host": "gitlab.com",
            "ref": "refs/merge-requests/7/head",
        }
    )
    assert _ids(relations.related(repo, "session", "s"), "ci") == {"7:1"}


def test_unrelated_provider_collision_preserves_unambiguous_project():
    repo = ControlPlaneRepo()
    for name in ("one", "two"):
        repo.observe_ci_pipeline(
            {
                "repository": "github.com/org/" + name,
                "provider_url": f"https://{name}.test",
                "provider_repo_id": 7,
                "run_number": 1,
            }
        )
    repo.observe_ci_pipeline(
        {"repository": "github.com/org/sub", "provider_repo_id": 9, "run_number": 1}
    )
    assert _ids(relations.related(repo, "project", "9"), "ci") == {"9:1"}


def test_run_collision_only_blocks_bare_lookups_for_affected_paths():
    repo = ControlPlaneRepo()
    repo.upsert_review("r", repository="org/app", pull_request_number=7)
    repo.upsert_pull_request("p", repository="org/app", number=7)
    for name in ("one", "two"):
        repo.observe_ci_pipeline(
            {
                "repository": f"{name}.test/org/different",
                "provider_url": f"https://{name}.test",
                "provider_repo_id": 7,
                "run_number": 1,
            }
        )
    assert _ids(relations.related(repo, "review", "r"), "pr") == {"p"}
    assert _ids(relations.related(repo, "pr", "p"), "review") == {"r"}


def test_numeric_project_combines_compatible_qualified_and_bare_provider_runs():
    repo = ControlPlaneRepo()
    for num in (1, 2):
        repo.observe_ci_pipeline(
            {
                "repository": "org/app",
                "provider_url": "https://ci.test",
                "provider_repo_id": 9,
                "run_number": num,
                "forge_url": "https://github.com/org/app/pull/7" if num == 2 else None,
            }
        )
    assert _ids(relations.related(repo, "project", "9"), "ci") == {"9:1", "9:2"}


def test_explicit_qualified_repository_id_is_not_reassigned_to_a_foreign_clone():
    row = relations._run_context(
        {
            "repository_id": "github.com/org/app",
            "clone_url": "https://gitlab.com/github.com/org/app.git",
            "revision": "a" * 40,
        }
    )
    assert row.get("repository_identity_conflict")
    assert not relations._repo_match(
        {"repository_id": "gitlab.com/github.com/org/app", "commit_sha": "a" * 40}, row
    )


def test_missing_commit_metadata_does_not_conflict_with_direct_pull_ref():
    repo = ControlPlaneRepo()
    repo.observe_ci_pipeline(
        {
            "repository": "org/app",
            "provider_repo_id": 7,
            "run_number": 1,
            "forge_url": "https://github.com/org/app/commit/" + "a" * 40,
            "ref": "refs/pull/7/head",
        }
    )
    repo.upsert_pull_request("p", repository="github.com/org/app", number=7)
    assert _ids(relations.related(repo, "pr", "p"), "ci") == {"7:1"}
    assert _ids(relations.related(repo, "ci", "7:1"), "pr") == {"p"}


@pytest.mark.parametrize(
    "slug, details",
    [
        (
            "github.com/org/app",
            {"repository": "org/app", "forge_url": "https://github.com/org/app/commit/" + "a" * 40},
        ),
        (
            "gitlab.com/team.dev/sub/app",
            {"repository": "team.dev/sub/app", "forge_host": "gitlab.com", "revision": "a" * 40},
        ),
    ],
)
def test_provider_identity_evidence_is_sufficient_for_session_links(slug, details):
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id=slug, commit_sha="a" * 40)
    repo.observe_ci_pipeline({"provider_repo_id": 7, "run_number": 1, **details})
    assert _ids(relations.related(repo, "session", "s"), "ci") == {"7:1"}
    assert _ids(relations.related(repo, "ci", "7:1"), "agents") == {"s"}


@pytest.mark.parametrize(
    "path", ["org/app/pull/7", "/org/app/pull/7", "forge.test:8443/org/app/pull/7"]
)
def test_relative_forge_urls_resolve_against_custom_port(path):
    repo = ControlPlaneRepo()
    slug = "forge.test:8443/org/app"
    repo.upsert_session("s", repository_id=slug, commit_sha="a" * 40)
    repo.upsert_pull_request("p", repository=slug, number=7)
    repo.observe_ci_pipeline(
        {
            "repository": "org/app",
            "provider_repo_id": 7,
            "run_number": 1,
            "forge_url": path,
            "forge_host": "forge.test:8443",
            "ref": "refs/pull/7/head",
            "revision": "a" * 40,
        }
    )
    assert _ids(relations.related(repo, "pr", "p"), "ci") == {"7:1"}
    assert _ids(relations.related(repo, "ci", "7:1"), "agents") == {"s"}


def test_relative_link_with_same_namespace_as_host_links_in_both_directions():
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="forge/forge/org/app", commit_sha="a" * 40)
    repo.upsert_pull_request(
        "p", repository="forge/org/app", number=7, url="https://forge/forge/org/app/pull/7"
    )
    repo.observe_ci_pipeline(
        {
            "repository": "forge/org/app",
            "provider_repo_id": 7,
            "run_number": 1,
            "forge_url": "forge/org/app/pull/7",
            "forge_host": "forge",
            "revision": "a" * 40,
        }
    )
    for kind, key, group in [("session", "s", "agents"), ("pr", "p", "pr")]:
        assert _ids(relations.related(repo, kind, key), "ci") == {"7:1"}
        assert _ids(relations.related(repo, "ci", "7:1"), group) == {key}


def test_internal_session_origin_disambiguates_bare_review_before_ci_observation():
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="forge/org/app")
    repo.upsert_review("r", session_id="s", repository="org/app", pull_request_number=7)
    repo.upsert_pull_request("p", repository="github.com/org/app", number=7)
    assert not _ids(relations.related(repo, "review", "r"), "pr")
    assert not _ids(relations.related(repo, "pr", "p"), "review")


def test_explicit_id_disambiguates_repeated_dotted_host_in_relative_url():
    run = relations._run_context(
        {
            "repository": "forge.test/org/app",
            "repository_id": "forge.test/forge.test/org/app",
            "forge_host": "forge.test",
            "forge_url": "forge.test/org/app/pull/7",
        }
    )
    assert not run.get("repository_identity_conflict")


def test_session_project_uses_internal_authority_for_builds():
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="forge/org/app")
    for num, authority in [(1, "forge"), (2, "gitlab.com/forge")]:
        repo.observe_ci_pipeline(
            {
                "repository": "org/app" if num == 1 else "forge/org/app",
                "provider_repo_id": num,
                "run_number": 1,
                "forge_url": f"https://{authority}/org/app/pull/7",
            }
        )
    assert _ids(relations.related(repo, "project", "forge/org/app"), "ci") == {"1:1"}


def test_clone_disambiguates_repeated_dotted_forge_namespace():
    repo = ControlPlaneRepo()
    slug = "forge.test/forge.test/org/app"
    repo.upsert_session("s", repository_id=slug, commit_sha="a" * 40)
    repo.upsert_pull_request("p", repository=slug, number=7)
    repo.observe_ci_pipeline(
        {
            "repository": "forge.test/org/app",
            "provider_repo_id": 7,
            "run_number": 1,
            "forge_url": "forge.test/org/app/pull/7",
            "forge_host": "forge.test",
            "revision": "a" * 40,
            "clone_url": "https://forge.test/forge.test/org/app.git",
        }
    )
    for kind, key, group in [("session", "s", "agents"), ("pr", "p", "pr")]:
        assert _ids(relations.related(repo, kind, key), "ci") == {"7:1"}
        assert _ids(relations.related(repo, "ci", "7:1"), group) == {key}


@pytest.mark.parametrize("qualified", [True, False])
@pytest.mark.parametrize(
    ("identity", "page", "linked"),
    [
        ("github.com/org/frontend", "releases/tag/v1.2.0", True),
        ("github.com/org/frontend", "tree/main", True),
        ("github.com/org/frontend", "actions/runs/12", True),
        ("github.com/org/frontend", "pull/8/commits/" + "a" * 40, True),
        ("github.com/org/frontend", "pull/8/commits/" + "1" * 40, False),
        ("github.com/org/frontend", "commit/not-a-commit", False),
        ("git.example/org/app", "pulls/7", True),
        ("git.example/org/app", "releases/tag/v1", True),
        ("gitlab.com/group/nested/app", "-/tags/v1", True),
        ("gitlab.com/group/nested/app", "-/commit/abc", False),
    ],
)
def test_run_pages_inside_the_repository_link_like_the_ci_page(identity, page, linked, qualified):
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id=identity, commit_sha="a" * 40)
    repo.observe_ci_pipeline(
        {
            "repository": identity if qualified else identity.split("/", 1)[1],
            "provider_repo_id": 9,
            "run_number": 1,
            "forge_url": f"https://{identity}/{page}",
            "revision": "a" * 40,
        }
    )
    assert _ids(relations.related(repo, "session", "s"), "ci") == ({"9:1"} if linked else set())


def test_a_repository_whose_name_only_starts_the_same_is_another_repository():
    for url in (
        "https://git.example/org/app2/pulls/7",
        "https://git.example/org/app-old/releases/tag/v1",
    ):
        run = relations._run_context({"repository_id": "git.example/org/app", "forge_url": url})
        assert run["repository_identity_conflict"], url


def test_gitea_pull_request_url_links_its_review_and_run():
    repo = ControlPlaneRepo()
    repo.upsert_pull_request(
        "p", repository="org/app", number=7, url="https://git.example/org/app/pulls/7"
    )
    repo.upsert_review("r", repository="git.example/org/app", pull_request_number=7)
    repo.observe_ci_pipeline(
        {
            "repository": "git.example/org/app",
            "provider_repo_id": 9,
            "run_number": 1,
            "forge_url": "https://git.example/org/app/pulls/7",
        }
    )
    found = relations.related(repo, "pr", "p")
    assert _ids(found, "review") == {"r"} and _ids(found, "ci") == {"9:1"}


@pytest.mark.parametrize(
    ("legacy", "collapsed"),
    [({}, True), ({"revision": "b" * 40}, False), ({"revision": None}, False)],
)
def test_only_an_equal_legacy_observation_yields_to_its_provider_scoped_run(legacy, collapsed):
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="github.com/org/app", commit_sha="a" * 40)
    row = {
        "repository": "github.com/org/app",
        "provider_repo_id": 7,
        "run_number": 1,
        "revision": "a" * 40,
    }
    repo.observe_ci_pipeline({**row, **legacy})
    repo.observe_ci_pipeline({**row, "provider_url": "https://ci.test"})
    found = relations.related(repo, "session", "s")
    assert _ids(found, "ci") == ({"7:1"} if collapsed else set())
    assert ("ci" in found["partial"]) is not collapsed
    run = relations.related(repo, "ci", "7:1")
    assert _ids(run, "agents") == ({"s"} if collapsed else set())
    assert run["partial"] == ([] if collapsed else ["ci"])


@pytest.mark.parametrize("evidence", ["run", "review"])
def test_session_links_pull_requests_of_its_own_runs_and_reviews(evidence):
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="github.com/org/app", commit_sha="a" * 40)
    if evidence == "run":
        repo.observe_ci_pipeline(
            {
                "repository": "github.com/org/app",
                "provider_repo_id": 7,
                "run_number": 1,
                "revision": "a" * 40,
                "ref": "refs/pull/42/head",
            }
        )
    else:
        repo.upsert_review(
            "r", session_id="s", repository="github.com/org/app", pull_request_number=42
        )
    for key, slug, number in (
        ("right", "github.com/org/app", 42),
        ("next", "github.com/org/app", 43),
        ("foreign", "gitlab.com/org/app", 42),
    ):
        repo.upsert_pull_request(key, repository=slug, number=number)
    assert _ids(relations.related(repo, "session", "s"), "pr") == {"right"}
    assert _ids(relations.related(repo, "pr", "right"), "agents") == {"s"}
    for key in ("next", "foreign"):
        assert not _ids(relations.related(repo, "pr", key), "agents")


@pytest.mark.parametrize(("other", "found"), [("org/app", True), ("org/different", False)])
def test_numeric_project_keeps_runs_recorded_before_the_provider_address(other, found):
    repo = ControlPlaneRepo()
    row = {"provider_repo_id": 9}
    repo.observe_ci_pipeline({**row, "repository": f"github.com/{other}", "run_number": 1})
    repo.observe_ci_pipeline(
        {
            **row,
            "repository": "github.com/org/app",
            "run_number": 2,
            "provider_url": "https://ci.test",
        }
    )
    answer = relations.related(repo, "project", "9")
    assert (_ids(answer, "ci") == {"9:1", "9:2"}) if found else answer is None


def test_a_display_name_does_not_contradict_the_qualified_repository():
    run = relations._run_context(
        {
            "repository": "app",
            "repository_id": "github.com/org/app",
            "forge_url": "https://github.com/org/app/pull/7",
        }
    )
    assert not run.get("repository_identity_conflict")
    assert run["repository_id"] == "github.com/org/app" and run["pull_request_number"] == 7
