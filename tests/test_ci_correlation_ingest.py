"""CI links survive real lifecycle ingestion and durable event reconstruction."""
import copy

import pytest

from herdr_engineering.control_plane.bridge import PostgresSource, load_into
from herdr_engineering.control_plane.ingest import IngestService
from herdr_engineering.control_plane.project_links import annotate_ci
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from tests.control_plane.test_inspector_write_modes import database as private_database

database = private_database
SHA = "a" * 40
OTHER_SHA = "b" * 64


class DurableFixture:
    def __init__(self):
        self.rows = []

    def record(self, event):
        self.rows.append(copy.deepcopy(event))

    def record_required(self, event):
        self.record(event)

    def events(self):
        return self.rows

    def missions(self):
        return []

    def sessions(self):
        return []

    def hosts(self):
        return []

    def services(self):
        return []


def event(kind, entity_id, payload, source="herdr"):
    return {"entity_type": kind, "entity_id": entity_id, "event_type": f"{kind}.updated",
            "source": source, "payload": payload}


def ci_view(sha=SHA):
    return {"repos": [{"id": 1, "repository": "owner/app", "forge_url": "https://github.com/Owner/App"}],
            "pipelines": {"1": [{"repo_id": 1, "revision": sha, "repository": "owner/app"}]}}


def linked(repo, sha=SHA):
    return annotate_ci(ci_view(sha), repo)["pipelines"]["1"][0]


def test_actual_ingest_links_exact_ci_repo_commit_and_replays_namespaces():
    source = DurableFixture()
    repo = ControlPlaneRepo(sink=source)
    ingest = IngestService(repo)
    ingest.ingest(event("mission", "same-id", {"repository_id": "github.com/Owner/App", "commit_sha": SHA.upper()}, "pi"))
    ingest.ingest(event("mission", "same-id", {"forge_url": "https://other.example/owner/app", "commit_sha": SHA}))
    ingest.ingest(event("session", "host:session", {"repo_url": "git@github.com:Owner/App.git", "commit_sha": SHA,
                                                  "revision": 129, "mission_id": "same-id"}, "pi"))
    before = linked(repo)
    assert before["related_sessions"] == [{"session_id": "host:session"}]
    assert repo.get_session("host:session")["revision"] == 129
    assert repo.get_session("host:session")["commit_sha"] == SHA
    # Heartbeats omit identity and must preserve the explicitly advertised pair.
    ingest.ingest(event("session", "host:session", {"revision": 130}))
    ingest.ingest(event("mission", "same-id", {"stage": "testing"}, "pi"))
    restarted = ControlPlaneRepo()
    load_into(restarted, source)
    after = linked(restarted)
    assert after["related_sessions"] == before["related_sessions"]
    assert restarted.get_mission("pi:same-id")["mission_id"] == "same-id"
    assert restarted.get_session("host:session")["revision"] == 130
    assert restarted.get_session("host:session")["commit_sha"] == SHA


@pytest.mark.parametrize("field", ["repository_id", "forge_url", "repository_url", "repo_url", "clone_url"])
def test_explicit_identity_aliases_are_canonicalized(field):
    repo = ControlPlaneRepo()
    IngestService(repo).ingest(event("session", "s", {field: "https://github.com/OWNER/APP.git", "commit_sha": SHA}))
    assert repo.get_session("s")["repository_id"] == "github.com/owner/app"
    assert linked(repo)["related_sessions"] == [{"session_id": "s"}]


def test_sha256_updates_replace_identity_without_touching_sequence_revision():
    source = DurableFixture()
    repo = ControlPlaneRepo(sink=source)
    ingest = IngestService(repo)
    ingest.ingest(event("session", "s", {"repository_id": "github.com/owner/app", "commit_sha": SHA, "revision": 17}))
    ingest.ingest(event("session", "s", {"commit_sha": OTHER_SHA.upper(), "revision": 18}))
    ingest.ingest(event("mission", "m", {"repository_id": "github.com/owner/app", "commit_sha": OTHER_SHA}))
    assert not linked(repo)["related_sessions"]
    assert linked(repo, OTHER_SHA)["related_sessions"] == [{"session_id": "s"}]
    restarted = ControlPlaneRepo()
    load_into(restarted, source)
    assert linked(restarted, OTHER_SHA)["related_sessions"] == [{"session_id": "s"}]
    assert restarted.get_session("s")["revision"] == 18


@pytest.mark.parametrize("payload", [
    {"repository_id": "github.com/owner/app", "commit_sha": "123abc"},
    {"repository_id": "github.com/owner/app", "commit_sha": 42},
    {"repository_id": "github.com/owner/app", "forge_url": "https://other.example/owner/app"},
    {"repository_id": "owner/app"},
])
def test_invalid_or_conflicting_advertisements_do_not_mutate_identity(payload):
    repo = ControlPlaneRepo()
    with pytest.raises(ValueError):
        IngestService(repo).ingest(event("session", "s", payload))
    assert repo.get_session("s") is None


def test_cwd_branch_ports_and_numeric_revision_cannot_create_ci_link():
    repo = ControlPlaneRepo()
    IngestService(repo).ingest(event("session", "s", {"repository_id": "github.com/owner/app",
                                                   "cwd": "/owner/app", "branch": SHA, "revision": 91, "port": 49199}))
    assert not linked(repo)["related_sessions"]


def test_even_hex_session_revision_is_not_a_commit_advertisement():
    repo = ControlPlaneRepo()
    IngestService(repo).ingest(event("session", "s", {"repository_id": "github.com/owner/app", "revision": SHA}))
    assert not linked(repo)["related_sessions"]


@pytest.mark.parametrize("kind", ["session", "mission"])
def test_repository_change_clears_old_commit_live_and_after_replay(kind):
    source = DurableFixture()
    repo = ControlPlaneRepo(sink=source)
    ingest = IngestService(repo)
    ingest.ingest(event(kind, "entity", {"repository_id": "github.com/owner/old", "commit_sha": SHA}))
    ingest.ingest(event(kind, "entity", {"repository_id": "github.com/owner/app"}))
    getter = repo.get_session if kind == "session" else repo.get_mission
    assert getter("entity")["commit_sha"] is None
    assert not linked(repo)["related_sessions"]
    restarted = ControlPlaneRepo()
    load_into(restarted, source)
    getter = restarted.get_session if kind == "session" else restarted.get_mission
    assert getter("entity")["repository_id"] == "github.com/owner/app"
    assert getter("entity")["commit_sha"] is None
    assert not linked(restarted)["related_sessions"]
    ingest.ingest(event(kind, "entity", {"repository_id": "github.com/owner/app", "commit_sha": SHA}))
    assert bool(linked(repo)["related_sessions"]) == (kind == "session")


def test_session_namespace_survives_heartbeat_and_explicit_reassignment():
    source = DurableFixture()
    repo = ControlPlaneRepo(sink=source)
    ingest = IngestService(repo)
    ingest.ingest(event("mission", "same", {}, "herdr"))
    ingest.ingest(event("mission", "same", {}, "pi"))
    ingest.ingest(event("session", "s", {"mission_id": "same"}, "pi"))
    ingest.ingest(event("session", "s", {"revision": 19}))
    assert repo.get_session("s")["mission_key"] == "pi:same"
    assert repo.get_session("s")["mission_source"] == "pi"
    restarted = ControlPlaneRepo()
    load_into(restarted, source)
    assert restarted.get_mission("same")["sessions"] == []
    assert restarted.get_mission("pi:same")["sessions"] == ["s"]
    assert restarted.get_session("s")["mission_key"] == "pi:same"
    ingest.ingest(event("session", "s", {"mission_id": "same"}, "herdr"))
    assert repo.get_mission("pi:same")["sessions"] == []
    assert repo.get_mission("same")["sessions"] == ["s"]
    load_into(restarted, source)
    assert restarted.get_mission("pi:same")["sessions"] == []
    assert restarted.get_mission("same")["sessions"] == ["s"]


def test_session_before_mission_keeps_explicit_namespace():
    repo = ControlPlaneRepo()
    ingest = IngestService(repo)
    ingest.ingest(event("session", "s", {"mission_id": "future"}, "pi"))
    ingest.ingest(event("mission", "future", {}, "herdr"))
    ingest.ingest(event("mission", "future", {}, "pi"))
    assert repo.get_mission("future")["sessions"] == []
    assert repo.get_mission("pi:future")["sessions"] == ["s"]


def test_single_label_origin_survives_session_ingestion_and_recovery():
    source = DurableFixture()
    repo = ControlPlaneRepo(sink=source)
    IngestService(repo).ingest(event("session","s",{"repo_url":"https://git/org/app","commit_sha":SHA}))
    restored = ControlPlaneRepo()
    load_into(restored,source)
    for reader in (repo,restored):
        assert reader.get_session("s")["repository_id"]=="git/org/app"
        view = {"repos":[{"id":1,"repository":"org/app","forge_url":"https://git/org/app"}],
                "pipelines":{"1":[{"repository":"org/app","revision":SHA}]}}
        assert annotate_ci(view,reader)["pipelines"]["1"][0]["related_sessions"]==[{"session_id":"s"}]


def test_session_rejects_contradictory_explicit_origin_before_storage():
    repo = ControlPlaneRepo()
    with pytest.raises(ValueError, match="repository"):
        IngestService(repo).ingest(event("session", "s", {
            "repo_url": "https://git/owner/app", "forge_host": "other.test", "commit_sha": SHA}))
    assert repo.get_session("s") is None


def test_empty_forge_host_counts_as_absent():
    repo = ControlPlaneRepo()
    IngestService(repo).ingest(event("session", "s", {
        "repo_url": "https://github.com/owner/app", "forge_host": "", "commit_sha": SHA}))
    assert repo.get_session("s")["repository_id"] == "github.com/owner/app"
    assert linked(repo)["related_sessions"] == [{"session_id": "s"}]


def test_malformed_forge_host_is_still_rejected():
    repo = ControlPlaneRepo()
    with pytest.raises(ValueError, match="repository"):
        IngestService(repo).ingest(event("session", "s", {
            "repo_url": "https://github.com/owner/app", "forge_host": "not a host", "commit_sha": SHA}))
    assert repo.get_session("s") is None


def test_scheme_less_qualified_run_link_on_internal_forge():
    repo = ControlPlaneRepo()
    IngestService(repo).ingest(event("session", "s", {
        "repo_url": "https://git/owner/app", "commit_sha": SHA}))
    view = ci_view()
    view["repos"][0]["forge_url"] = "https://git/owner/app"
    view["pipelines"]["1"][0]["forge_url"] = "git/owner/app/commit/" + SHA
    assert annotate_ci(view, repo)["pipelines"]["1"][0]["related_sessions"] == [{"session_id": "s"}]


def test_retained_session_forge_checked_on_commit_only_update(database):
    sink, conn, run = database
    repo = ControlPlaneRepo(sink=sink)
    ingest = IngestService(repo)
    ingest.ingest(event("session", "s", {"repo_url": "https://git/owner/app", "commit_sha": SHA}))
    with pytest.raises(ValueError, match="repository"):
        ingest.ingest(event("session", "s", {"forge_host": "other.test", "commit_sha": OTHER_SHA}))
    restarted = ControlPlaneRepo()
    load_into(restarted, PostgresSource(conn, run=run))
    for projection in (repo, restarted):
        assert projection.get_session("s")["commit_sha"] == SHA
        assert projection.get_session("s")["repository_id"] == "git/owner/app"


def test_single_label_repository_id_with_host_is_already_qualified():
    repo = ControlPlaneRepo()
    IngestService(repo).ingest(event("session", "s", {"repository_id": "git/owner/app",
        "forge_host": "git", "commit_sha": SHA}))
    assert repo.get_session("s")["repository_id"] == "git/owner/app"


def test_duplicate_commit_update_survives_later_session_move():
    repo = ControlPlaneRepo()
    ingest = IngestService(repo)
    ingest.ingest(event("session", "s", {"repository_id": "git.example/owner/app"}))
    update = dict(event("session", "s", {"forge_host": "git.example", "commit_sha": SHA}),
                  schema_version=2, event_id="update", source_sequence=1)
    ingest.ingest(update)
    ingest.ingest(event("session", "s", {"repository_id": "other.example/owner/app"}))
    assert ingest.ingest(update)["envelope"]["duplicate"]
    assert repo.get_session("s")["repository_id"] == "other.example/owner/app"


def test_evicted_commit_retry_uses_durable_content_identity(database):
    from herdr_engineering.control_plane.envelope import EnvelopeConflict, SourceLedger

    sink, _, _ = database
    repo = ControlPlaneRepo(sink=sink)
    repo.ledger = SourceLedger(max_events=1)
    ingest = IngestService(repo)
    ingest.ingest(event("session", "s", {"repository_id": "git.example/owner/app"}))
    update = dict(event("session", "s", {"forge_host": "git.example", "commit_sha": SHA}),
                  schema_version=2, event_id="update", source_sequence=1)
    ingest.ingest(update)
    ingest.ingest(dict(event("session", "s", {"repository_id": "other.example/owner/app"}),
                       schema_version=2, event_id="move", source_sequence=2))
    assert not repo.ledger._events.get(("", "update"))
    with pytest.raises(EnvelopeConflict):
        ingest.ingest({**update, "payload": {**update["payload"], "commit_sha": OTHER_SHA}})
    assert ingest.ingest(update)["envelope"]["duplicate"]
    assert repo.get_session("s")["repository_id"] == "other.example/owner/app"


def test_internal_origin_also_owner_with_trailing_slash():
    repo = ControlPlaneRepo()
    IngestService(repo).ingest(event("session", "s", {"repository_id": "git/app/", "forge_host": "git",
                                                       "commit_sha": SHA}))
    assert repo.get_session("s")["repository_id"] == "git/git/app"
    view = ci_view()
    view["repos"][0] = {"id": 1, "repository": "git/app/", "forge_host": "git"}
    view["pipelines"]["1"][0]["repository"] = "git/app/"
    assert annotate_ci(view, repo)["pipelines"]["1"][0]["related_sessions"] == [{"session_id": "s"}]


def test_absolute_clone_disambiguates_repeated_internal_forge_namespace():
    repo = ControlPlaneRepo()
    IngestService(repo).ingest(event("session", "s", {"forge_host": "git", "repository_id": "git/sub/app",
                              "clone_url": "https://git/git/sub/app.git", "commit_sha": SHA}))
    assert repo.get_session("s")["repository_id"] == "git/git/sub/app"
    view = ci_view()
    view["repos"][0] = {"id": 1, "forge_host": "git", "repository_id": "git/sub/app",
                        "clone_url": "https://git/git/sub/app.git"}
    view["pipelines"]["1"][0]["repository"] = "git/sub/app"
    result = annotate_ci(view, repo)
    assert result["repos"][0]["repository_id"] == "git/git/sub/app"
    assert result["pipelines"]["1"][0]["related_sessions"] == [{"session_id": "s"}]


def test_dotted_nested_namespace_agrees_with_absolute_clone():
    repo = ControlPlaneRepo()
    IngestService(repo).ingest(event("session", "s", {"forge_host": "gitlab.com",
        "repository_id": "team.dev/sub/app", "clone_url": "https://gitlab.com/team.dev/sub/app.git",
        "commit_sha": SHA}))
    assert repo.get_session("s")["repository_id"] == "gitlab.com/team.dev/sub/app"


def test_retained_run_cannot_inherit_provider_local_identity_from_new_server():
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="github.com/owner/app", commit_sha=SHA)
    view = ci_view()
    view["repos"][0]["provider_url"] = "https://current.test"
    view["pipelines"]["1"][0]["provider_url"] = "https://previous.test"
    run = annotate_ci(view, repo)["pipelines"]["1"][0]
    assert not run["related_sessions"] and run["repository_id"] is None


def test_protocol_relative_foreign_forge_cannot_be_treated_as_a_namespace():
    repo = ControlPlaneRepo()
    with pytest.raises(ValueError, match="repository"):
        IngestService(repo).ingest(event("session", "s", {"forge_host":"git",
            "forge_url":"//other.example/org/app", "clone_url":"https://git/other.example/org/app.git",
            "commit_sha":SHA}))
    assert repo.get_session("s") is None


def test_clone_namespace_trailing_slash_does_not_change_correlation():
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="git/git/sub/app", commit_sha=SHA)
    view = ci_view()
    view["repos"][0] = {"id":1,"repository":"git/sub/app/", "clone_url":"https://git/git/sub/app.git"}
    view["pipelines"]["1"][0]["repository"] = "git/sub/app/"
    assert annotate_ci(view, repo)["pipelines"]["1"][0]["related_sessions"] == [{"session_id":"s"}]


def test_dotted_two_part_owner_uses_advertised_forge_without_clone():
    repo = ControlPlaneRepo()
    fields = {"forge_host":"git.example","repository_id":"team.dev/app"}
    IngestService(repo).ingest(event("session", "s", {**fields, "commit_sha":SHA}))
    view = ci_view()
    view["repos"][0] = {"id":1,**fields}
    view["pipelines"]["1"][0]["repository"] = "team.dev/app"
    assert annotate_ci(view, repo)["pipelines"]["1"][0]["related_sessions"] == [{"session_id":"s"}]


def test_transport_specific_port_cannot_collapse_into_https_default():
    repo = ControlPlaneRepo()
    IngestService(repo).ingest(event("session","s",{"clone_url":"ssh://git@git:443/owner/app.git","commit_sha":SHA}))
    assert repo.get_session("s")["repository_id"] == "git:443/owner/app"
    view = ci_view()
    view["repos"][0]["forge_url"] = "https://git/owner/app"
    assert not annotate_ci(view,repo)["pipelines"]["1"][0]["related_sessions"]


def test_postgres_duplicate_restores_evicted_receipt_in_ledger(database):
    from herdr_engineering.control_plane.envelope import SourceLedger

    sink, _, _ = database
    repo = ControlPlaneRepo(sink=sink)
    ingest = IngestService(repo)
    update = dict(event("session","s",{"commit_sha":SHA}),schema_version=2,event_id="saved",source_sequence=2)
    ingest.ingest(update)
    repo.ledger = SourceLedger()
    assert ingest.ingest(update)["envelope"]["duplicate"]
    assert repo.ledger.last_sequence(None, "herdr") == 2


def test_stored_session_paths_are_not_decoded_or_stripped_twice():
    from herdr_engineering.control_plane.ci_performance import annotate_performance

    for source, persisted, collision in (("app.git.git","app.git","app"), ("app%252Erepo","app%2Erepo","app.repo")):
        repo = ControlPlaneRepo()
        IngestService(repo).ingest(event("session","s",{"clone_url":"https://git/owner/"+source,"commit_sha":SHA}))
        assert repo.get_session("s")["repository_id"] == "git/owner/"+persisted
        for path, expected in ((collision,[]), (source,[{"session_id":"s"}])):
            view = ci_view()
            view["repos"][0].update(repository="owner/"+path,forge_url="https://git/owner/"+path)
            view["pipelines"]["1"][0]["repository"] = "owner/"+path
            run = annotate_ci(view,repo)["pipelines"]["1"][0]
            assert run["related_sessions"] == expected
            inputs = {"cache_groups":[],"alerts":[],"execution_trends":[dict(run,samples=[run])]}
            trend = annotate_performance(inputs,repo,view["repos"],{})["execution_trends"][0]
            assert trend["related_sessions"] == trend["samples"][0]["related_sessions"] == expected


def test_relative_inventory_paths_preserve_nondefault_clone_authority():
    repo = ControlPlaneRepo()
    source = "ssh://git@git:443/owner/app.git"
    IngestService(repo).ingest(event("session","s",{"clone_url":source,"commit_sha":SHA}))
    for path in (None, "/owner/app/commit/" + SHA):
        view = ci_view()
        view["repos"][0] = {"id":1,"repository":"owner/app","clone_url":source}
        view["pipelines"]["1"][0]["forge_url"] = path
        for _ in range(2):
            view = annotate_ci(view,repo)
            assert view["repos"][0]["repository_id"] == "git:443/owner/app"
            assert view["pipelines"]["1"][0]["related_sessions"] == [{"session_id":"s"}]


def test_transport_authority_works_with_explicit_session_host_and_relative_forge_url():
    repo = ControlPlaneRepo()
    source = "ssh://git@git:443/owner/app.git"
    IngestService(repo).ingest(event("session","s",{"clone_url":source,"forge_host":"git:443",
        "repository_id":"owner/app","commit_sha":SHA}))
    view = ci_view()
    view["repos"][0] = {"id":1,"repository":"owner/app","clone_url":source}
    for path in ("/owner/app","owner/app"):
        view["pipelines"]["1"][0]["forge_url"] = path
        assert annotate_ci(view,repo)["pipelines"]["1"][0]["related_sessions"] == [{"session_id":"s"}]


def test_qualified_id_does_not_inherit_transport_port_from_inventory():
    repo = ControlPlaneRepo()
    source = "ssh://git@git.example:443/owner/app.git"
    repo.upsert_session("s",repository_id="git.example:443/owner/app",commit_sha=SHA)
    view = ci_view()
    view["repos"][0] = {"id":1,"repository":"owner/app","clone_url":source}
    view["pipelines"]["1"][0]["repository_id"] = "git.example/owner/app"
    assert not annotate_ci(view,repo)["pipelines"]["1"][0]["related_sessions"]


def test_explicit_id_matching_clone_preserves_transport_port():
    repo = ControlPlaneRepo()
    IngestService(repo).ingest(event("session","s",{"clone_url":"ssh://git@git.example:443/owner/app.git",
        "forge_host":"git.example:443","repository_id":"git.example:443/owner/app","commit_sha":SHA}))
    assert repo.get_session("s")["repository_id"] == "git.example:443/owner/app"


@pytest.mark.parametrize("qualified",["GIT.EXAMPLE:443/owner/app","git.example:443/owner/app/"])
def test_qualified_id_normalization_does_not_remove_transport_port(qualified):
    repo = ControlPlaneRepo()
    IngestService(repo).ingest(event("session","s",{"clone_url":"ssh://git@git.example:443/owner/app.git",
        "forge_host":"git.example:443","repository_id":qualified,"commit_sha":SHA}))
    assert repo.get_session("s")["repository_id"] == "git.example:443/owner/app"


def test_internal_qualified_id_preserves_explicit_port_across_ingest_and_inventory():
    repo = ControlPlaneRepo()
    fields = {"clone_url":"ssh://git@git:443/owner/app.git","forge_host":"git:443",
              "repository_id":"GIT:443/owner/app"}
    IngestService(repo).ingest(event("session","s",{**fields,"commit_sha":SHA}))
    view = ci_view()
    view["repos"][0].update(fields,forge_url=None)
    assert annotate_ci(view,repo)["pipelines"]["1"][0]["related_sessions"] == [{"session_id":"s"}]


def test_dotted_ssh_namespace_with_nondefault_port_matches_inventory():
    repo = ControlPlaneRepo()
    fields = {"clone_url":"ssh://git@git.example:443/team.dev/sub/app.git","forge_host":"git.example:443",
              "repository_id":"team.dev/sub/app"}
    IngestService(repo).ingest(event("session","s",{**fields,"commit_sha":SHA}))
    view = ci_view()
    view["repos"][0] = {"id":1,**fields}
    view["pipelines"]["1"][0]["repository"] = "team.dev/sub/app"
    assert annotate_ci(view,repo)["pipelines"]["1"][0]["related_sessions"] == [{"session_id":"s"}]


@pytest.mark.parametrize("source",["ssh://git@git.example:443/owner/app.git","https://git.example/owner/app.git.git"])
def test_repeated_annotation_does_not_collapse_an_inventory_only_id(source):
    repo = ControlPlaneRepo()
    repo.upsert_session("s",repository_id="git.example/owner/app",commit_sha=SHA)
    view=ci_view()
    view["repos"][0]={"id":1,"repository_id":source}
    view["pipelines"]["1"][0].pop("repository")
    for _ in range(3):
        view = annotate_ci(view,repo)
        assert not view["pipelines"]["1"][0]["related_sessions"]


@pytest.mark.parametrize("slug",["github.com/Owner/App","github.com/owner/app/"])
def test_qualified_inventory_with_host_still_normalizes_github_owner(slug):
    repo=ControlPlaneRepo()
    repo.upsert_session("s",repository_id="github.com/owner/app",commit_sha=SHA)
    view=ci_view()
    view["repos"][0]={"id":1,"forge_host":"github.com","repository_id":slug}
    assert annotate_ci(view,repo)["pipelines"]["1"][0]["related_sessions"] == [{"session_id":"s"}]


def test_fresh_inventory_with_forge_host_still_decodes_a_transport_suffix():
    repo = ControlPlaneRepo()
    for name in ("app","app.git"):
        IngestService(repo).ingest(event("session",name,{"clone_url":"https://git.example/owner/"+name+".git","commit_sha":SHA}))
    view = ci_view()
    view["repos"][0]={"id":1,"forge_host":"git.example","repository_id":"git.example/owner/app.git"}
    for _ in range(2):
        view = annotate_ci(view,repo)
        assert view["pipelines"]["1"][0]["related_sessions"] == [{"session_id":"app"}]


def test_fresh_qualified_id_matching_literal_suffix_is_still_transport_evidence():
    repo = ControlPlaneRepo()
    repo.upsert_session("s",repository_id="git.example/owner/app.git",commit_sha=SHA)
    view=ci_view()
    view["repos"][0]={"id":1,"clone_url":"https://git.example/owner/app.git.git","repository_id":"git.example/owner/app.git"}
    assert annotate_ci(view,repo)["repos"][0]["repository_id"] is None


def test_canonical_escaped_path_keeps_literal_escape_across_annotation():
    view=ci_view()
    view["repos"][0]={"id":1,"repository_id":"https://git.example/owner/app%253Frepo.git"}
    for _ in range(3):
        view=annotate_ci(view,ControlPlaneRepo())
        assert view["repos"][0]["repository_id"] == "git.example/owner/app%3Frepo"
