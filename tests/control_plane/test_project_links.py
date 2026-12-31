"""Repository correlation requires forge identity and exact commit evidence."""
import copy
import json
from types import SimpleNamespace

from herdr_engineering.control_plane.project_links import annotate_ci, canonical_repository

SHA = "abcdef0123456789" * 2 + "abcdef01"


def records(sessions=()):
    return SimpleNamespace(list_sessions=lambda: list(sessions))


def snapshot():
    return {
        "repos": [{"id": 17, "repository": "org/frontend", "forge_url": "https://github.com/org/frontend",
                   "clone_url": "https://github.com/org/frontend.git"},
                  {"id": 18, "repository": "org/backend", "forge_url": "https://github.com/org/backend"}],
        "pipelines": {"org/frontend": [{"repository": "org/frontend", "provider_repo_id": 17,
                                        "revision": SHA, "run_number": 1}],
                      "org/backend": [{"repository": "org/backend", "provider_repo_id": 18,
                                       "revision": SHA, "run_number": 2}]},
    }


def test_normalizes_git_transports_without_using_service_ports_or_cwd():
    assert canonical_repository("git@github.com:org/frontend.git") == "github.com/org/frontend"
    assert canonical_repository("ssh://git@github.com/org/frontend.git") == "github.com/org/frontend"
    assert canonical_repository("https://GITHUB.COM/org/frontend/") == "github.com/org/frontend"
    assert canonical_repository("github.com/org/frontend") == "github.com/org/frontend"
    assert canonical_repository("org/frontend") is None
    assert canonical_repository("/home/user/org/frontend") is None
    assert canonical_repository("http://localhost:1234") is None


def test_defaults_to_forge_identity_and_preserves_snapshot(monkeypatch):
    monkeypatch.delenv("HERDR_ENGINEERING_PROJECT_REPOS_FILE", raising=False)
    view = snapshot()
    original = copy.deepcopy(view)
    result = annotate_ci(view, records())
    assert result["repos"][0]["project_id"] == "github.com/org/frontend"
    assert result["repos"][0]["provider_repo_id"] == "17"
    assert result["pipelines"]["org/frontend"][0]["repository_id"] == "github.com/org/frontend"
    assert result["pipelines"]["org/frontend"][0]["related_sessions"] == []
    assert view == original


def test_shared_project_override_groups_separate_repos_without_merging_runs(tmp_path, monkeypatch):
    path = tmp_path / "projects.json"
    path.write_text(json.dumps({"github.com/org/frontend": "my-project",
                                "github.com/org/backend": "my-project"}))
    monkeypatch.setenv("HERDR_ENGINEERING_PROJECT_REPOS_FILE", str(path))
    result = annotate_ci(snapshot(), records())
    assert {row["project_id"] for row in result["repos"]} == {"my-project"}
    assert len(result["pipelines"]) == 2
    assert result["projects"] == [{"project_id": "my-project", "repositories": [
        "github.com/org/backend", "github.com/org/frontend"]}]


def test_same_repo_and_commit_on_different_forges_do_not_cross_link(monkeypatch):
    monkeypatch.delenv("HERDR_ENGINEERING_PROJECT_REPOS_FILE", raising=False)
    view = snapshot()
    view["repos"].append({"id": 19, "repository": "org/frontend", "forge_url": "https://gitlab.com/org/frontend"})
    view["pipelines"]["org/frontend (gitlab.com #19)"] = [
        {"provider_repo_id": 19, "repository": "org/frontend", "revision": SHA}]
    sessions = [{"session_id": "s1", "repository": "https://github.com/org/frontend.git", "commit_sha": SHA},
                {"session_id": "s2", "repository": "org/frontend", "forge_host": "gitlab.com", "commit_sha": SHA}]
    result = annotate_ci(view, records(sessions))
    assert result["pipelines"]["org/frontend"][0]["related_sessions"] == [{"session_id": "s1"}]
    gitlab = result["pipelines"]["org/frontend (gitlab.com #19)"][0]
    assert gitlab["related_sessions"] == [{"session_id": "s2"}]
    assert gitlab["project_id"] == "gitlab.com/org/frontend"


def test_only_exact_full_commit_and_explicit_repository_link(monkeypatch):
    monkeypatch.delenv("HERDR_ENGINEERING_PROJECT_REPOS_FILE", raising=False)
    sessions = [{"session_id": "good", "repository_id": "github.com/org/frontend", "commit_sha": SHA},
                {"session_id": "short", "repository_id": "github.com/org/frontend", "revision": SHA[:12]},
                {"session_id": "sequence", "repository_id": "github.com/org/frontend", "revision": 40},
                {"session_id": "cwd", "cwd": "/home/user/frontend", "commit_sha": SHA},
                {"session_id": "different", "repository_id": "github.com/org/frontend", "commit_sha": "f"*40},
                {"session_id": "branch", "repository_id": "github.com/org/frontend", "branch": "main"}]
    result = annotate_ci(snapshot(), records(sessions))
    row = result["pipelines"]["org/frontend"][0]
    assert row["related_sessions"] == [{"session_id": "good"}]


def test_ambiguous_same_name_without_provider_id_fails_closed(monkeypatch):
    monkeypatch.delenv("HERDR_ENGINEERING_PROJECT_REPOS_FILE", raising=False)
    view = snapshot()
    view["repos"].append({"id": 19, "repository": "org/frontend", "forge_url": "https://gitlab.com/org/frontend"})
    view["pipelines"]["org/frontend"][0].pop("provider_repo_id")
    row = annotate_ci(view, records())["pipelines"]["org/frontend"][0]
    assert row["repository_id"] is None
    assert row["project_id"] is None
    assert row["related_sessions"] == []


def test_malformed_mapping_reports_safe_error_and_uses_default_identity(tmp_path, monkeypatch):
    path = tmp_path / "private.json"
    path.write_text('{"secret":"DO_NOT_EXPOSE"')
    monkeypatch.setenv("HERDR_ENGINEERING_PROJECT_REPOS_FILE", str(path))
    result = annotate_ci(snapshot(), records())
    assert result["project_mapping_status"] == "error"
    assert "DO_NOT_EXPOSE" not in json.dumps(result)
    assert result["repos"][0]["project_id"] == "github.com/org/frontend"


def test_missing_forge_is_unresolved_even_with_matching_bare_names(monkeypatch):
    monkeypatch.delenv("HERDR_ENGINEERING_PROJECT_REPOS_FILE", raising=False)
    view = snapshot()
    view["repos"][0].pop("forge_url")
    view["repos"][0].pop("clone_url")
    result = annotate_ci(view, records([{"session_id": "bare", "repository": "org/frontend", "commit_sha": SHA}]))
    assert result["repos"][0]["project_id"] is None
    assert result["pipelines"]["org/frontend"][0]["related_sessions"] == []


def test_conflicting_repository_or_commit_metadata_fails_closed(monkeypatch):
    monkeypatch.delenv("HERDR_ENGINEERING_PROJECT_REPOS_FILE", raising=False)
    sessions = [
        {"session_id": "conflicting-forge", "repository_id": "github.com/org/frontend",
         "repository": "https://gitlab.com/org/frontend", "commit_sha": SHA},
        {"session_id": "conflicting-commit", "repository_id": "github.com/org/frontend",
         "revision": SHA, "commit_sha": "f" * 40},
    ]
    row = annotate_ci(snapshot(), records(sessions))["pipelines"]["org/frontend"][0]
    assert row["related_sessions"] == []


def test_project_group_does_not_imply_same_commit_relationship(tmp_path, monkeypatch):
    path = tmp_path / "projects.json"
    path.write_text(json.dumps({"github.com/org/frontend": "app", "github.com/org/backend": "app"}))
    monkeypatch.setenv("HERDR_ENGINEERING_PROJECT_REPOS_FILE", str(path))
    result = annotate_ci(snapshot(), records([
        {"session_id": "frontend", "repository_id": "github.com/org/frontend", "commit_sha": SHA}]))
    assert result["pipelines"]["org/frontend"][0]["related_sessions"] == [{"session_id": "frontend"}]
    assert result["pipelines"]["org/backend"][0]["related_sessions"] == []


def test_ingested_session_commit_links_only_its_exact_repository(monkeypatch):
    from herdr_engineering.control_plane.ingest import IngestService
    from herdr_engineering.control_plane.repo import ControlPlaneRepo

    monkeypatch.delenv("HERDR_ENGINEERING_PROJECT_REPOS_FILE", raising=False)
    repo = ControlPlaneRepo()
    ingest = IngestService(repo)
    for session,host in (("pi-session","github.com"),("unrelated","gitlab.com")):
        ingest.ingest({"entity_type":"session","entity_id":session,"event_type":"session.started",
                       "source":"pi","payload":{"host_id":"lab", "repository_id":host+"/org/frontend","commit_sha":SHA}})
    row = annotate_ci(snapshot(), repo)["pipelines"]["org/frontend"][0]
    assert row["related_sessions"] == [{"session_id": "pi-session"}]


def test_flat_ci_history_keeps_exact_context_links_without_mutating_coverage():
    from herdr_engineering.control_plane.project_links import annotate_ci_history
    view = snapshot()
    view['pipelines'] = [row for rows in view['pipelines'].values() for row in rows]
    view['coverage'] = {'17': {'exhausted': True}}
    original = copy.deepcopy(view)
    result = annotate_ci_history(view, records(
        sessions=[{'session_id': 's1', 'repository_id': 'github.com/org/frontend', 'commit_sha': SHA}]))
    assert result['repos'][0]['repository_id'] == 'github.com/org/frontend'
    assert result['pipelines'][0]['related_sessions'] == [{'session_id': 's1'}]
    assert result['pipelines'][1]['related_sessions'] == []
    assert result['coverage'] == original['coverage']
    assert view == original


def test_repository_language_propagates_to_recent_and_flat_history_without_mutation():
    from herdr_engineering.control_plane.project_links import annotate_ci_history

    view = snapshot()
    original = copy.deepcopy(view)
    languages = {'github.com/org/frontend': 'Rust', 'github.com/org/backend': 'Go'}
    recent = annotate_ci(view, records(), repository_languages=languages)
    view['pipelines'] = [row for rows in view['pipelines'].values() for row in rows]
    history = annotate_ci_history(view, records(), repository_languages=languages)
    for result in (recent, history):
        assert [(row['language'], row['language_source']) for row in result['repos']] == [
            ('Rust', 'github_primary_language'), ('Go', 'github_primary_language')]
    assert [row['language'] for row in history['pipelines']] == ['Rust', 'Go']
    assert recent['pipelines']['org/frontend'][0]['language'] == 'Rust'
    assert original['repos'] == view['repos']
    assert 'language' not in view['pipelines'][0]


def test_language_prefers_explicit_provider_metadata_and_never_matches_bare_names():
    view = snapshot()
    view['repos'][0]['language'] = ' Go '
    view['repos'].append({'id': 19, 'repository': 'org/frontend',
                          'forge_url': 'https://gitlab.com/org/frontend'})
    view['pipelines']['19'] = [{'provider_repo_id': 19}]
    result = annotate_ci(view, records(), repository_languages={'github.com/org/frontend': 'Rust'})
    assert result['repos'][0]['language'] == 'Go'
    assert result['repos'][0]['language_source'] == 'provider_repository'
    assert result['pipelines']['19'][0]['language'] is None
    assert result['pipelines']['19'][0]['language_source'] == 'unknown'
    assert result['repos'][1]['language'] is None


def test_invalid_repository_languages_are_explicit_unknown():
    for language in (None, '', ' ', 12, {}, ['Go'], 'x' * 101, 'Rust\nGo', '[REDACTED]', 'token=private-value'):
        view = snapshot()
        view['repos'][0]['language'] = language
        result = annotate_ci(view, records(), repository_languages={'github.com/org/backend': language})
        assert all(row['language'] is None and row['language_source'] == 'unknown'
                   for row in result['repos'])


def test_conflicting_run_forge_does_not_inherit_another_forges_language():
    view = snapshot()
    view['pipelines']['org/frontend'][0]['forge_url'] = 'https://gitlab.com/org/frontend'
    result = annotate_ci(view, records(), repository_languages={'github.com/org/frontend': 'Rust'})
    assert result['pipelines']['org/frontend'][0]['language'] is None


def test_conflicting_explicit_run_identities_are_not_treated_as_missing():
    view = snapshot()
    row = view['pipelines']['org/frontend'][0]
    row.update(repository_id='github.com/org/frontend', forge_url='https://gitlab.com/org/frontend')
    result = annotate_ci(view, records(), repository_languages={'github.com/org/frontend': 'Rust'})
    assert result['pipelines']['org/frontend'][0]['language'] is None
    assert result['pipelines']['org/frontend'][0]['language_source'] == 'unknown'


def test_github_pipeline_context_urls_keep_repository_language_for_pull_and_push_runs():
    for event, path in [('pull_request', 'pull/1206'), ('push', f'commit/{SHA}')]:
        for advertised_identity in ({}, {'repository_id': 'github.com/org/frontend'}):
            view = snapshot()
            row = view['pipelines']['org/frontend'][0]
            row.update(event=event, forge_url=f'https://github.com/Org/Frontend/{path}',
                       **advertised_identity)
            result = annotate_ci(view, records(), repository_languages={'github.com/org/frontend': 'Rust'})
            run = result['pipelines']['org/frontend'][0]
            assert run['language'] == 'Rust'
            assert run['language_source'] == 'github_primary_language'
            assert run['forge_url'] == row['forge_url']


def test_pipeline_context_normalization_does_not_hide_conflicting_repositories_or_forges():
    for url in ('https://github.com/org/other/pull/1206',
                f'https://gitlab.com/org/frontend/commit/{SHA}',
                'https://github.com/org/frontend/commit/not-a-commit'):
        view = snapshot()
        row = view['pipelines']['org/frontend'][0]
        row.update(repository_id='github.com/org/frontend', forge_url=url)
        result = annotate_ci(view, records(), repository_languages={'github.com/org/frontend': 'Rust'})
        assert result['pipelines']['org/frontend'][0]['language'] is None
        assert result['pipelines']['org/frontend'][0]['language_source'] == 'unknown'


def test_any_web_link_inside_the_repository_keeps_session_links():
    cases = [("github.com/org/frontend", path, linked) for path, linked in (
        ("releases/tag/v1.2.0", True), ("tree/main", True), ("actions/runs/12", True), ("pull/8/commits/" + SHA, True),
        ("pull/8/commits/" + "1" * 40, False), ("commit/not-a-commit", False))]
    cases += [("git.example/org/app", "pulls/7", True), ("git.example/org/app", "releases/tag/v1", True),
              ("gitlab.com/group/nested/app", "-/tags/v1", True), ("gitlab.com/group/nested/app", "-/commit/abc", False)]
    for identity, path, linked in cases:
        sessions = records([{"session_id": "s", "repository_id": identity, "commit_sha": SHA}])
        view = {"repos": [{"id": 9, "repository_id": identity}],
                "pipelines": {"9": [{"provider_repo_id": 9, "forge_url": f"https://{identity}/{path}", "revision": SHA}]}}
        run = annotate_ci(view, sessions)["pipelines"]["9"][0]
        assert bool(run["related_sessions"]) == linked, (identity, path)
        if linked:
            assert "repository_identity_conflict" not in run, (identity, path)


def test_a_repository_whose_name_only_starts_the_same_is_another_repository():
    sessions = records([{"session_id": "s", "repository_id": "git.example/org/app", "commit_sha": SHA}])
    for url in ("https://git.example/org/app2/pulls/7", "https://git.example/org/app-old/releases/tag/v1"):
        view = {"repos": [{"id": 9, "repository_id": "git.example/org/app"}],
                "pipelines": {"9": [{"provider_repo_id": 9, "forge_url": url, "revision": SHA}]}}
        run = annotate_ci(view, sessions)["pipelines"]["9"][0]
        assert run["repository_identity_conflict"] and not run["related_sessions"], url


def test_pipeline_forge_conflict_cannot_create_session_links():
    from herdr_engineering.control_plane.repo import ControlPlaneRepo
    repo = ControlPlaneRepo()
    repo.upsert_session("exact", repository_id="github.com/org/frontend", commit_sha=SHA)
    view = snapshot()
    view["pipelines"]["org/frontend"][0]["forge_url"]="https://gitlab.com/org/frontend"
    row=annotate_ci(view,repo)["pipelines"]["org/frontend"][0]
    assert row["related_sessions"]==[]


def test_only_session_relationships_are_published():
    from herdr_engineering.control_plane.repo import ControlPlaneRepo
    repo = ControlPlaneRepo()
    repo.upsert_session("exact", repository_id="github.com/org/frontend", commit_sha=SHA)
    row=annotate_ci(snapshot(),repo)["pipelines"]["org/frontend"][0]
    assert {k:v for k,v in row.items() if k.startswith("related_")} == {"related_sessions":[{"session_id":"exact"}]}


def test_gitlab_run_links_require_the_same_nested_repository_and_commit():
    from herdr_engineering.control_plane.repo import ControlPlaneRepo
    repo = ControlPlaneRepo()
    identity = "gitlab.com/group/nested/app"
    repo.upsert_session("gitlab", repository_id=identity, commit_sha=SHA)
    for path, valid in [(f"commit/{SHA}",True),("merge_requests/9",True),(f"commit/{'b'*40}",False)]:
        row={"provider_repo_id":9,"forge_url":f"https://{identity}/-/{path}","revision":SHA}
        view={"repos":[{"id":9,"repository_id":identity}],"pipelines":{"9":[row]}}
        assert bool(annotate_ci(view,repo)["pipelines"]["9"][0]["related_sessions"])==valid


def test_single_label_forge_and_missing_commit_handling():
    from herdr_engineering.control_plane.repo import ControlPlaneRepo
    repo = ControlPlaneRepo()
    repo.upsert_session("s",repository_id="github.com/org/frontend",commit_sha=SHA)
    view=snapshot()
    row=view["pipelines"]["org/frontend"][0]
    row["forge_url"]=f"https://git/org/frontend/-/commit/{SHA}"
    assert annotate_ci(view,repo)["pipelines"]["org/frontend"][0]["related_sessions"]==[]
    row["forge_url"]=f"https://github.com/org/frontend/commit/{SHA}"
    row.pop("revision")
    result=annotate_ci(view,repo,repository_languages={"github.com/org/frontend":"Rust"})
    run=result["pipelines"]["org/frontend"][0]
    assert run["language"]=="Rust" and run["related_sessions"]==[]


def test_empty_forge_host_of_a_run_counts_as_absent():
    view=snapshot()
    view["pipelines"]["org/frontend"][0]["forge_host"]=""
    row=annotate_ci(view,records([{"session_id":"s","repository_id":"github.com/org/frontend","commit_sha":SHA}]))["pipelines"]["org/frontend"][0]
    assert not row.get("repository_identity_conflict")
    assert row["related_sessions"]==[{"session_id":"s"}]


def test_explicit_forge_host_conflict_cannot_be_overwritten():
    from herdr_engineering.control_plane.repo import ControlPlaneRepo
    repo=ControlPlaneRepo()
    repo.upsert_session("s",repository_id="github.com/org/frontend",commit_sha=SHA)
    view=snapshot()
    view["pipelines"]["org/frontend"][0].update(repository_id="github.com/org/frontend",forge_host="elsewhere.test",repository=None)
    first=annotate_ci(view,repo)
    for result in (first, annotate_ci(first,repo)):
        assert result["pipelines"]["org/frontend"][0]["related_sessions"]==[]


def test_relative_run_names_cannot_contradict_inventory():
    view=snapshot()
    view["pipelines"]["org/frontend"][0]["repository"]="other/repo"
    row=annotate_ci(view,records([{"session_id":"s","repository_id":"github.com/org/frontend","commit_sha":SHA}]))["pipelines"]["org/frontend"][0]
    assert row["related_sessions"]==[]


def test_self_hosted_commit_layout_preserves_same_repository():
    view=snapshot()
    view["repos"][0].update(forge_url="https://forge.example/org/frontend",clone_url="https://forge.example/org/frontend.git")
    view["pipelines"]["org/frontend"][0]["forge_url"]=f"https://forge.example/org/frontend/commit/{SHA}"
    row=annotate_ci(view,records([{"session_id":"s","repository_id":"forge.example/org/frontend","commit_sha":SHA}]))["pipelines"]["org/frontend"][0]
    assert row["related_sessions"]==[{"session_id":"s"}]


def test_relative_names_are_checked_on_nonstandard_ports():
    view=snapshot()
    view["repos"][0].update(forge_url="https://forge.example:8443/org/frontend",clone_url=None)
    sessions=records([{"session_id":"s","repository_id":"https://forge.example:8443/org/frontend","commit_sha":SHA}])
    row=view["pipelines"]["org/frontend"][0]
    assert annotate_ci(view,sessions)["pipelines"]["org/frontend"][0]["related_sessions"]
    row["repository"]="other/frontend"
    assert not annotate_ci(view,sessions)["pipelines"]["org/frontend"][0]["related_sessions"]


def test_dotted_namespace_conflict_and_default_host_port():
    view=snapshot()
    sessions=records([{"session_id":"s","repository_id":"github.com/org/frontend","commit_sha":SHA}])
    row=view["pipelines"]["org/frontend"][0]
    row.update(forge_host="github.com:443")
    assert annotate_ci(view,sessions)["pipelines"]["org/frontend"][0]["related_sessions"]
    row.update(repository="org.team/frontend")
    assert not annotate_ci(view,sessions)["pipelines"]["org/frontend"][0]["related_sessions"]


def test_relative_context_inherits_only_the_matching_inventory_origin():
    view=snapshot()
    sessions=records([{"session_id":"s","repository_id":"github.com/org/frontend","commit_sha":SHA}])
    for path,expected in [(f"org/frontend/commit/{SHA}",True),("org/frontend/pull/8",True),
                          (f"other/repo/commit/{SHA}",False),("other/repo/pull/8",False)]:
        view["pipelines"]["org/frontend"][0]["forge_url"]=path
        assert bool(annotate_ci(view,sessions)["pipelines"]["org/frontend"][0]["related_sessions"])==expected


def test_pipeline_relative_forge_links_do_not_override_inventory():
    from herdr_engineering.control_plane.repo import ControlPlaneRepo
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="github.com/org/frontend", commit_sha=SHA)
    view = snapshot()
    for path in ("/other/frontend/pull/2", "//elsewhere.test/org/frontend/pull/2",
                 "/org/frontend/commit/" + "1" * 40, "/other/frontend"):
        view["pipelines"]["org/frontend"][0]["forge_url"] = path
        assert not annotate_ci(view, repo)["pipelines"]["org/frontend"][0]["related_sessions"], path


def test_relative_dotted_namespace_is_part_of_the_repository():
    from herdr_engineering.control_plane.repo import ControlPlaneRepo
    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="forge.example/team.dev/frontend", commit_sha=SHA)
    view = snapshot()
    view["repos"][0].update(repository="team.dev/frontend", forge_url="https://forge.example/team.dev/frontend", clone_url=None)
    for prefix in ("", "/", "//forge.example/"):
        view["pipelines"]["org/frontend"][0].update(repository="team.dev/frontend", forge_url=prefix + "team.dev/frontend/commit/" + SHA)
        assert annotate_ci(view, repo)["pipelines"]["org/frontend"][0]["related_sessions"] == [{"session_id": "s"}]


def test_repository_inventory_must_agree_with_relative_forge_link():
    view = snapshot()
    view["repos"][0]["forge_url"] = "/other/repo"
    assert annotate_ci(view, records())["repos"][0]["repository_id"] is None


def test_nested_dotted_namespaces_inherit_forge_from_clone():
    view = snapshot()
    path = "team.dev/inner/frontend"
    identity = "gitlab.com/" + path
    view["repos"][0].update(repository=path, forge_url="/" + path, clone_url="https://" + identity + ".git")
    view["pipelines"]["org/frontend"][0].update(repository=path, forge_url=path + "/-/commit/" + SHA)
    from herdr_engineering.control_plane.repo import ControlPlaneRepo

    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id=identity, commit_sha=SHA)
    result = annotate_ci(view, repo)
    assert result["repos"][0]["repository_id"] == identity
    assert result["pipelines"]["org/frontend"][0]["related_sessions"] == [{"session_id": "s"}]


def test_dotted_nested_repository_uses_explicit_host_without_other_anchor():
    view = snapshot()
    view["repos"]=[{"id":17,"forge_host":"gitlab.com","repository":"group.dev/nested/app"}]
    assert annotate_ci(view,records())["repos"][0]["repository_id"]=="gitlab.com/group.dev/nested/app"


def test_scheme_less_clone_still_checks_root_relative_forge_conflict():
    view = snapshot()
    view["repos"][0].update(clone_url="github.com/org/frontend.git",forge_url="/another/app")
    assert annotate_ci(view,records())["repos"][0]["repository_id"] is None


def test_protocol_relative_repository_is_checked():
    view=snapshot()
    view["repos"][0]["repository"]="//other.test/org/frontend"
    assert annotate_ci(view,records())["repos"][0]["repository_id"] is None


def test_nested_relative_web_link_is_not_a_conflicting_qualified_clone():
    view=snapshot()
    path="team.dev/sub/app"
    view["repos"][0].update(repository=path,forge_url=path,clone_url="https://gitlab.com/"+path+".git")
    assert annotate_ci(view,records())["repos"][0]["repository_id"]=="gitlab.com/"+path


def test_inventory_conflict_survives_reannotation():
    view=snapshot()
    view["repos"][0]["forge_host"]="other.example"
    first=annotate_ci(view,records())
    assert first["repos"][0]["repository_id"] is None
    assert annotate_ci(first,records())["repos"][0]["repository_id"] is None


def test_root_relative_identity_fields_are_checked_against_inventory():
    for field in ("repository","repository_id"):
        view=snapshot()
        view["repos"][0][field]="/someone/else"
        assert annotate_ci(view,records())["repos"][0]["repository_id"] is None


def test_explicit_host_with_matching_dotted_relative_web_link():
    view=snapshot()
    path="team.dev/sub/frontend"
    view["repos"][0].update(forge_host="gitlab.com",repository=path,forge_url=path,clone_url=None)
    assert annotate_ci(view,records())["repos"][0]["repository_id"]=="gitlab.com/"+path


def test_repository_only_anchor_rejects_a_contradictory_root_link():
    view=snapshot()
    view["repos"][0].update(repository="github.com/org/frontend",clone_url=None,forge_url="/other/frontend")
    assert annotate_ci(view,records())["repos"][0]["repository_id"] is None


def test_repository_group_can_match_the_forge_name():
    view=snapshot()
    path="gitlab.com/sub/project"
    view["repos"][0].update(repository=path,clone_url="https://gitlab.com/"+path+".git",forge_url=None)
    assert annotate_ci(view,records())["repos"][0]["repository_id"]=="gitlab.com/"+path


def test_matching_explicit_forge_does_not_duplicate_qualified_repository():
    view=snapshot()
    view["repos"][0].update(forge_host="github.com",repository="github.com/org/frontend",clone_url=None,forge_url=None)
    assert annotate_ci(view,records())["repos"][0]["repository_id"]=="github.com/org/frontend"


def test_host_case_and_default_port_do_not_turn_an_origin_into_a_namespace():
    for origin in ("GITHUB.COM","github.com:443","GitHub.com.:443"):
        view=snapshot()
        view["repos"][0].update(forge_host="github.com",repository=origin+"/org/frontend",clone_url=None,forge_url=None)
        assert annotate_ci(view,records())["repos"][0]["repository_id"]=="github.com/org/frontend"


def test_unresolved_absolute_origin_never_inherits_inventory():
    from herdr_engineering.control_plane.repo import ControlPlaneRepo

    repo = ControlPlaneRepo()
    repo.upsert_session("s", repository_id="github.com/org/frontend", commit_sha=SHA)
    for bad in ("https://gitlab.com/org", "https://gitlab.com/", "//gitlab.com", "https://[broken"):
        view = snapshot()
        view["pipelines"]["org/frontend"][0]["forge_url"] = bad
        run = annotate_ci(view, repo)["pipelines"]["org/frontend"][0]
        assert not run["related_sessions"] and run["repository_identity_conflict"]


def test_display_name_neither_overrides_nor_supplies_a_repository_identity():
    from herdr_engineering.control_plane.project_links import _identity

    qualified = {"repository_id": "github.com/example/fixture", "repository": "fixture"}
    assert _identity(qualified) == "github.com/example/fixture"
    assert _identity({**qualified, "repository": "another name"}) == "github.com/example/fixture"
    # A name alone, or next to a bare forge host, is still not an identity.
    assert _identity({"repository": "fixture"}) is None
    assert _identity({"repository": "fixture", "forge_host": "github.com"}) is None
    # Anything that does claim an owner or a forge must still agree.
    for claim in ("other/fixture", "https://git.example.com/example/fixture", "https://github.com", "/fixture", ".."):
        assert _identity({**qualified, "repository": claim}) is None, claim
