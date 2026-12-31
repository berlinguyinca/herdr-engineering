import hashlib
import json
from datetime import UTC, datetime

import pytest

from herdr_engineering.control_plane.repo import ControlPlaneRepo

NOW = 1800000000
DAY = 86400


def cache(number=1, **overrides):
    row = dict(schema_version='cache-operation-v1', operation_id=f'{number:064x}',
                repo='org/app', pipeline='1', phase='build', kind='go', operation='restore',
                outcome='hit', wall_seconds=2)
    return {**row, **overrides}


def timing(number=1, *, finished=NOW, wall=10):
    row = dict(schema=1, phase='build', metadata={'repo': 'org/app', 'pipeline': str(number)},
               started_at=finished - wall, finished_at=finished,
               wall_seconds=wall, cpu_seconds=wall / 2, exit_status=0)
    digest = hashlib.sha256(b'timing-v1\0' + json.dumps(
        row, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return dict(row, record_type='timing-v1', operation_id=digest)


def validate(records):
    from herdr_engineering.control_plane.ci_performance import validate_ci_telemetry
    return validate_ci_telemetry({'schema_version': 1, 'records': records})


def ingest(repo, *records):
    return repo.record_ci_telemetry(validate(list(records)))


def test_schema_accepts_real_relay_shapes_without_filling_missing_metrics():
    missing = cache()
    del missing['wall_seconds']
    rows = validate([missing, timing()])
    assert 'wall_seconds' not in rows[0]
    assert rows[0]['repository'] == 'org/app'
    assert rows[0]['branch'] is None
    assert rows[1]['wall_seconds'] == 10
    assert rows[1]['record_type'] == 'timing-v1'


@pytest.mark.parametrize('change', [
    {'schema_version': 2}, {'wall_seconds': float('nan')}, {'wall_seconds': True},
    {'wall_seconds': -1}, {'wall_seconds': 31536001}, {'compressed_bytes': 2**53},
    {'expanded_bytes': 1.2}, {'entry_count': -1}, {'operation_id': 'secret'},
    {'kind': []}, {'outcome': 'saved'}, {'repo': '/private/file'},
    {'phase': '../secrets'}, {'environment': {'TOKEN': 'secret'}}, {'wall_seconds': 10**400},
])
def test_rejects_whole_invalid_bundle(change):
    repo = ControlPlaneRepo(now=lambda: NOW)
    with pytest.raises(ValueError):
        ingest(repo, cache(1), cache(2, **change))
    assert not repo._events


@pytest.mark.parametrize('change', [
    {'schema': True}, {'finished_at': -1}, {'finished_at': 253402300800},
    {'started_at': NOW + 1}, {'cpu_seconds': float('inf')}, {'exit_status': 256},
    {'metadata': {'repo': 'org/app', 'token': 'secret'}}, {'record_type': 'other'},
])
def test_rejects_invalid_timing_records(change):
    with pytest.raises(ValueError):
        validate([{**timing(), **change}])


def test_duplicates_restore_and_scope_are_retained():
    repo = ControlPlaneRepo(now=lambda: NOW)
    result = ingest(repo, cache(), cache(), timing())
    assert (result['accepted'], result['duplicates']) == (2, 1)
    assert result['scope']['memory_only'] is True
    assert result['scope']['partial'] is True
    restored = ControlPlaneRepo(now=lambda: NOW)
    restored.import_state(repo.export_state())
    assert ingest(restored, cache(), timing())['accepted'] == 0
    assert restored.ci_performance()['scope']['record_count'] == 2
    assert len(restored.stream('ci_telemetry', cache()['operation_id'])) == 1


def test_conflicting_duplicate_does_not_write_partial_bundle():
    repo = ControlPlaneRepo(now=lambda: NOW)
    ingest(repo, cache())
    with pytest.raises(ValueError):
        ingest(repo, cache(2), cache(1, wall_seconds=99))
    assert repo.ci_performance()['scope']['record_count'] == 1


def test_nearest_rank_missing_data_hit_rate_and_budget_alerts():
    repo = ControlPlaneRepo(now=lambda: NOW)
    for number, seconds in enumerate([1, 2, 3, 4, 81, 6, 7, 8, 9, 90], 1):
        ingest(repo, cache(number, wall_seconds=seconds, outcome='hit' if number < 5 else 'miss'))
    for number in range(11, 16):
        ingest(repo, cache(number, operation='save', outcome='saved', wall_seconds=81))
    view = repo.ci_performance()
    group = view['cache_groups'][0]
    assert group['restore'] == dict(sample_count=10, p50=6, p95=90, mean=21.1,
                                    insufficient_data=False)
    assert group['save']['p95'] == 81
    assert group['hit_rate'] == 0.4
    assert group['restore_count'] == 10
    assert {(a['rule'], a['metric']) for a in view['alerts']} == {
        ('cache_budget', 'restore_p95'), ('cache_budget', 'save_p95'), ('low_hit_rate', 'hit_rate')}
    assert all(a['window'] == view['window'] for a in view['alerts'])


def test_small_groups_do_not_invent_percentiles_or_alerts():
    repo = ControlPlaneRepo(now=lambda: NOW)
    for number in range(4):
        ingest(repo, cache(number, wall_seconds=89, outcome='miss'))
    missing = cache(10)
    del missing['wall_seconds']
    ingest(repo, missing)
    view = repo.ci_performance()
    group = view['cache_groups'][0]
    assert group['sample_count'] == 5
    assert group['restore']['sample_count'] == 4
    assert group['restore']['p50'] is None
    assert group['restore']['p95'] is None
    assert group['save']['mean'] is None
    assert group['insufficient_data']
    assert view['alerts'] == []


def test_windows_are_half_open_baselines_comparable_and_stale_explicit():
    clock = [NOW - 8 * DAY]
    repo = ControlPlaneRepo(now=lambda: clock[0])
    ingest(repo, cache())
    clock[0] = NOW
    for number in range(5):
        ingest(repo, timing(number, finished=NOW - 8 * DAY, wall=10),
               timing(number + 10, finished=NOW - DAY, wall=20))
    ingest(repo, timing(40, finished=NOW - 14 * DAY - 1, wall=1000),
           timing(41, finished=NOW - 7 * DAY, wall=20),
           timing(42, finished=NOW + 1, wall=999))
    week = repo.ci_performance(days=7)
    trend = week['execution_trends'][0]
    assert not week['cache_groups']
    assert trend['sample_count'] == 6
    assert trend['baseline']['sample_count'] == 5
    assert trend['p95'] == 20
    assert week['alerts'][0]['rule'] == 'execution_regression'
    assert week['alerts'][0]['baseline_value'] == 10
    fortnight = repo.ci_performance(days=14)
    assert len(fortnight['cache_groups']) == 1
    assert fortnight['execution_trends'][0]['sample_count'] == 11
    assert not fortnight['alerts']
    assert fortnight['scope']['stale'] is True
    assert repo.ci_performance(repository='other/repo')['execution_trends'] == []
    assert repo.ci_performance(branch='main')['cache_groups'] == []
    with pytest.raises(ValueError):
        repo.ci_performance(days=30)


def test_provider_execution_excludes_queue_and_remains_separate_from_phase_timing():
    repo = ControlPlaneRepo(now=lambda: NOW)
    def iso(seconds):
        return datetime.fromtimestamp(seconds, UTC).isoformat()
    for number in range(5):
        repo.observe_ci_pipeline(dict(repository='org/app', provider_repo_id=17,
            run_number=number, branch='main', created_at=iso(NOW - 1000),
            started_at=iso(NOW - 100), finished_at=iso(NOW - 20), state='success'))
    ingest(repo, timing(wall=5))
    trend = repo.ci_performance(branch='main')['execution_trends'][0]
    assert trend['p95'] == 80
    assert trend['measurement_source'] == 'provider_execution'
    assert trend['sample_count'] == 5
    assert len(repo.ci_performance()['execution_trends']) == 2


def test_retention_bounds_replay_and_discloses_missing_event_times(monkeypatch):
    from herdr_engineering.control_plane import ci_performance
    monkeypatch.setattr(ci_performance, 'RECORD_LIMIT', 2)
    repo = ControlPlaneRepo(now=lambda: NOW)
    ingest(repo, cache(1), cache(2), cache(3))
    state = repo.export_state()
    restored = ControlPlaneRepo(now=lambda: NOW)
    restored.import_state(state)
    view = restored.ci_performance()
    assert view['scope']['record_count'] == 2
    assert view['scope']['record_limit'] == 2
    assert view['scope']['complete'] is False
    assert view['coverage']['cache_time_source'] == 'ingestion_time'
    assert view['cache_groups'][0]['branch'] is None


def test_durable_failure_cannot_acknowledge_or_leave_a_false_duplicate(tmp_path):
    class Journal:
        fail = True

        def record_required(self, event):
            if self.fail:
                raise RuntimeError('private error')
            with (tmp_path / 'events').open('a') as stream:
                stream.write(json.dumps(event) + '\n')

    journal = Journal()
    repo = ControlPlaneRepo(now=lambda: NOW, sink=journal)
    with pytest.raises(RuntimeError):
        ingest(repo, cache())
    journal.fail = False
    receipt = ingest(repo, cache())
    assert receipt['accepted'] == 1
    assert receipt['scope']['persistence'] == 'durable_sink'
    assert receipt['scope']['memory_only'] is False
    assert len((tmp_path / 'events').read_text().splitlines()) == 1


def test_durable_replay_decodes_payloads_and_preserves_idempotency(tmp_path):
    from herdr_engineering.control_plane.bridge import load_into

    class Journal:
        def record_required(self, event):
            with (tmp_path / 'events').open('a') as stream:
                stream.write(json.dumps({**event, 'payload': json.dumps(event['payload'])}) + '\n')

        def events(self):
            return [json.loads(line) for line in (tmp_path / 'events').read_text().splitlines()]

        def missions(self):
            return []

        sessions = services = hosts = missions

    journal = Journal()
    repo = ControlPlaneRepo(now=lambda: NOW, sink=journal)
    ingest(repo, cache(), timing())
    restored = ControlPlaneRepo(now=lambda: NOW, sink=journal)
    load_into(restored, journal)
    assert ingest(restored, cache(), timing())['duplicates'] == 2
    assert restored.ci_performance()['cache_groups'][0]['hit_rate'] == 1
    assert len(journal.events()) == 2


@pytest.mark.parametrize('current_count,baseline_count', [(4, 5), (5, 4)])
def test_execution_alert_requires_five_samples_in_each_window(current_count, baseline_count):
    repo = ControlPlaneRepo(now=lambda: NOW)
    for number in range(current_count):
        ingest(repo, timing(number, wall=100))
    for number in range(baseline_count):
        ingest(repo, timing(number + 10, finished=NOW - 8 * DAY, wall=10))
    assert repo.ci_performance(days=7)['alerts'] == []


def test_hit_rate_exact_threshold_and_nine_misses_do_not_alert():
    repo = ControlPlaneRepo(now=lambda: NOW)
    ingest(repo, *(cache(n, outcome='hit' if n < 5 else 'miss') for n in range(10)))
    ingest(repo, *(cache(n + 10, kind='cargo', outcome='miss') for n in range(9)))
    assert repo.ci_performance()['alerts'] == []


def test_retained_provider_identity_is_not_conflated_across_provider_repos():
    repo = ControlPlaneRepo(now=lambda: NOW)
    for provider in (17, 18):
        repo.observe_ci_pipeline(dict(repository='org/app', provider_repo_id=provider,
                                      run_number=1, branch='main', project_id=f'project-{provider}'))
    ingest(repo, cache())
    group = repo.ci_performance()['cache_groups'][0]
    assert group['provider_repo_id'] is None
    assert group['project_id'] is None
    assert group['branch'] is None


def test_provider_percentiles_and_alerts_only_use_successful_positive_executions():
    repo = ControlPlaneRepo(now=lambda: NOW)

    def observe(number, state, finished, duration):
        repo.observe_ci_pipeline(dict(repository='org/app', provider_repo_id=17,
            run_number=number, branch='main', state=state,
            started_at=datetime.fromtimestamp(finished - duration, UTC).isoformat(),
            finished_at=datetime.fromtimestamp(finished, UTC).isoformat()))

    for number in range(5):
        observe(number, 'success', NOW - 8 * DAY, 10)
        observe(number + 10, 'passed', NOW - DAY, 10)
        observe(number + 20, 'failure', NOW - DAY, 100)
        observe(number + 30, 'error', NOW - 8 * DAY, 100)
    for number, state in enumerate(('running', 'pending', 'canceled', 'skipped'), 40):
        observe(number, state, NOW - DAY, 100)
    observe(50, 'success', NOW - DAY, 0)
    observe(51, 'success', 0, 0)
    view = repo.ci_performance(days=7)
    trend = view['execution_trends'][0]
    assert trend['sample_count'] == 5
    assert trend['p95'] == 10
    assert trend['baseline']['sample_count'] == 5
    assert trend['baseline']['p95'] == 10
    assert view['alerts'] == []


def test_failed_provider_executions_cannot_supply_regression_baseline():
    repo = ControlPlaneRepo(now=lambda: NOW)
    for number in range(10):
        finished = NOW - (8 if number < 5 else 1) * DAY
        duration = 10 if number < 5 else 100
        repo.observe_ci_pipeline(dict(repository='org/app', provider_repo_id=17,
            run_number=number, branch='main', state='failure' if number < 5 else 'success',
            started_at=datetime.fromtimestamp(finished - duration, UTC).isoformat(),
            finished_at=datetime.fromtimestamp(finished, UTC).isoformat()))
    trend = repo.ci_performance(days=7)['execution_trends'][0]
    assert trend['baseline']['sample_count'] == 0
    assert trend['baseline']['p95'] is None
    assert repo.ci_performance(days=7)['alerts'] == []


def test_performance_never_reinstates_a_session_link_after_a_forge_conflict():
    from herdr_engineering.control_plane.ci_performance import annotate_performance

    repo = ControlPlaneRepo(now=lambda: NOW)
    inventory = [{"id":17, "repository":"org/app", "forge_url":"https://github.com/org/app"}]
    repo.upsert_session("s", repository_id="github.com/org/app", commit_sha="a"*40)
    repo.observe_ci_pipeline(dict(repository="org/app",provider_repo_id=17,run_number=1,
                                  branch="main",revision="a"*40,forge_url="https://gitlab.com/org/app"))
    ingest(repo,cache())
    result = annotate_performance(repo.ci_performance(inventory=inventory), repo, inventory, {})
    assert result["cache_groups"][0]["related_sessions"] == []


@pytest.mark.parametrize("conflict",[1,5])
def test_conflicting_samples_withhold_aggregate_links_in_both_orders(conflict):
    from herdr_engineering.control_plane.ci_performance import annotate_performance

    repo = ControlPlaneRepo(now=lambda:NOW)
    inventory=[{"id":17,"repository":"org/app","forge_url":"https://github.com/org/app"}]
    repo.upsert_session("s",repository_id="github.com/org/app",commit_sha="a"*40)
    for n in range(1,6):
        host="gitlab.com" if n==conflict else "github.com"
        repo.observe_ci_pipeline(dict(repository="org/app",provider_repo_id=17,run_number=n,
                                     branch="main",revision="a"*40,forge_url=f"https://{host}/org/app"))
        ingest(repo,cache(n,pipeline=str(n),wall_seconds=90),timing(n))
    result=annotate_performance(repo.ci_performance(inventory=inventory), repo, inventory,{})
    for key in ("cache_groups","execution_trends","alerts"):
        assert result[key] and all(not item["related_sessions"] for item in result[key])
    assert sum(bool(s["related_sessions"]) for s in result["execution_trends"][0]["samples"])==4


@pytest.mark.parametrize("commit,linked", [("a"*40,True),("b"*40,False)])
def test_aggregate_commits_use_all_hints_and_normalize_case(commit,linked):
    from herdr_engineering.control_plane.ci_performance import annotate_performance

    repo=ControlPlaneRepo(now=lambda:NOW)
    inventory=[{"id":17,"repository":"org/app","forge_url":"https://github.com/org/app"}]
    repo.upsert_session("s",repository_id="github.com/org/app",commit_sha="a"*40)
    for n,rev in enumerate(("a"*40,"A"*40),1):
        repo.observe_ci_pipeline(dict(repository="org/app",provider_repo_id=17,run_number=n,revision=rev,commit_sha=commit))
        ingest(repo,cache(n,pipeline=str(n)),timing(n))
    result=annotate_performance(repo.ci_performance(inventory=inventory), repo, inventory,{})
    for row in result["cache_groups"]+result["execution_trends"]+result["execution_trends"][0]["samples"]:
        assert bool(row["related_sessions"]) == linked


def test_self_hosted_forge_identity_survives_reannotation():
    from herdr_engineering.control_plane.ci_performance import annotate_performance

    repo=ControlPlaneRepo(now=lambda:NOW)
    inventory=[{"id":17,"repository":"org/app","forge_url":"https://git/org/app"}]
    repo.upsert_session("s",repository_id="https://git/org/app",commit_sha="a"*40)
    repo.observe_ci_pipeline(dict(repository="org/app",provider_repo_id=17,run_number=1,
        branch="main",revision="a"*40,forge_url="https://git/org/app/-/commit/"+"a"*40))
    ingest(repo,cache(),timing())
    result=annotate_performance(repo.ci_performance(inventory=inventory), repo, inventory,{})
    for row in result["cache_groups"]+result["execution_trends"]+result["execution_trends"][0]["samples"]:
        assert row["related_sessions"]==[{"session_id":"s"}]


@pytest.mark.parametrize("path,stored",[("app.git.git","app.git"),("app%253Frepo","app%3Frepo")])
def test_performance_preserves_normalized_session_paths(path,stored):
    from herdr_engineering.control_plane.ci_performance import annotate_performance

    repo=ControlPlaneRepo(now=lambda:NOW)
    name = "org/"+path
    inventory=[{"id":17,"repository":name,"forge_url":"https://git/"+name}]
    repo.upsert_session("s",repository_id="git/org/"+stored,commit_sha="a"*40)
    repo.observe_ci_pipeline(dict(repository=name,provider_repo_id=17,run_number=1,
        branch="main",revision="a"*40,state="success",started_at=NOW-30,finished_at=NOW-5))
    if "%" not in name:
        ingest(repo,cache(repo=name))
    result=annotate_performance(repo.ci_performance(inventory=inventory), repo, inventory,{})
    assert result["execution_trends"]
    if "%" not in name:
        assert result["cache_groups"]
    for row in result["cache_groups"]+result["execution_trends"]+result["execution_trends"][0]["samples"]:
        assert row["related_sessions"]==[{"session_id":"s"}]


def _mixed_provider_view(matched, *, urls=None, inventory_url="https://ci"):
    """Two runs of one repository; only the runs in `matched` have a retained provider pipeline."""
    from herdr_engineering.control_plane.ci_performance import annotate_performance

    repo = ControlPlaneRepo(now=lambda: NOW)
    inventory = [{"id": 17, "repository": "org/app", "provider_url": inventory_url,
                  "forge_url": "https://github.com/org/app"}]
    for n in matched:
        repo.observe_ci_pipeline(dict(repository="org/app", provider_repo_id=17, run_number=n, branch="main",
                                      revision="a" * 40, provider_url=(urls or {}).get(n, "https://ci"),
                                      forge_url="https://github.com/org/app"))
    repo.upsert_session("s", repository_id="github.com/org/app", commit_sha="a" * 40)
    for n in (1, 2):
        ingest(repo, cache(n, pipeline=str(n), wall_seconds=90), timing(n))
    return annotate_performance(repo.ci_performance(inventory=inventory), repo, inventory, {"org/app": "Python"})


@pytest.mark.parametrize("matched", [1, 2])
def test_telemetry_without_a_retained_pipeline_is_not_a_provider_conflict(matched):
    result = _mixed_provider_view([matched])
    group, = result["cache_groups"]
    assert group["sample_count"] == 2
    assert group["provider_url"] == "https://ci"
    assert group["repository_id"] == "github.com/org/app"
    assert not group["repository_identity_conflict"]
    # One run has no known commit, so the group as a whole still cannot claim a session.
    assert group["revision"] is None and group["related_sessions"] == []


def test_distinct_provider_urls_remain_a_conflict():
    result = _mixed_provider_view([1, 2], urls={2: "https://other-ci"}, inventory_url=None)
    group, = result["cache_groups"]
    assert group["provider_url"] is None
    assert group["repository_identity_conflict"] is True
    assert group["related_sessions"] == []


@pytest.mark.parametrize("conflicted", [1, 2])
def test_group_does_not_borrow_a_forge_identity_withheld_by_a_conflicted_run(conflicted):
    from herdr_engineering.control_plane.ci_performance import performance

    pipelines = [dict(repository="org/app", provider_repo_id=17, run_number=n, branch="main", project_id="p",
                      provider_url="https://ci", repository_identity_conflict=n == conflicted,
                      repository_id=None if n == conflicted else "github.com/org/app",
                      forge_host=None if n == conflicted else "github.com") for n in (1, 2)]
    records = [dict(record_type="cache-operation-v1", repository="org/app", run_number=n, kind="uv",
                    operation="restore", outcome="hit", ingested_at=datetime.fromtimestamp(NOW, UTC).isoformat())
               for n in (1, 2)]
    group, = performance(records, pipelines, now=NOW, persistence="durable")["cache_groups"]
    assert group["repository_identity_conflict"] is True
    assert group["repository_id"] is None and group["forge_host"] is None
    assert group["provider_url"] == "https://ci"
