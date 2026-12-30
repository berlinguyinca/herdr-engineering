"""Exercise the native view over real in-memory control-plane events."""

import json
from datetime import UTC, datetime

import pytest

from herdr_engineering.control_plane.repo import ControlPlaneRepo
from herdr_engineering.native_reports import read_report
from herdr_engineering.native_usage import account_report, publish_report

NOW = datetime(2026, 12, 29, 12, tzinfo=UTC)
RULE = {
    "project": "garden",
    "key_id": "private-id",
    "source": "llm-proxy",
    "provider": "Company",
    "account": "Work",
    "session_remaining_percent": 35,
}
PRICES = {"prices": [{"model": "sample", "input": 2, "output": 4, "cached": 1}]}


def test_real_projection_is_scoped_and_uses_operator_pricing(tmp_path):
    repo = ControlPlaneRepo(now=NOW.timestamp)
    for project, key, name in [
        ("garden", "private-id", "a"),
        ("garden", "private-id", "a"),
        ("garden", "other", "b"),
        ("other", "private-id", "c"),
    ]:
        repo.record_token_usage(
            project, "sample", 1000, 500, cache_read_tokens=200, key_id=key, request_id=name
        )
    result = account_report(repo, [RULE], PRICES, as_of=NOW)
    (account,) = result
    assert account["days"] == [
        {"date": "2026-12-29", "input": 1000, "output": 500, "estimated_usd": 0.0038}
    ]
    assert account["session_remaining_percent"] == 35
    assert "private-id" not in json.dumps(result)
    path = tmp_path / "usage.json"
    publish_report(path, "alice", result)
    assert read_report(path, "alice") == {"accounts": result}
    assert read_report(path, "bob") == {}
    assert path.stat().st_mode & 0o777 == 0o600


def test_mixed_prices_and_days_do_not_invent_costs():
    repo = ControlPlaneRepo(now=NOW.timestamp)
    for model in ("sample", "unpriced"):
        repo.record_token_usage("garden", model, 1000, 500, key_id="private-id")
    (row,) = account_report(repo, [RULE], PRICES, as_of=NOW)
    assert row["days"][0]["estimated_usd"] is None
    assert row["days"][0]["input"] == 2000
    assert account_report(repo, [RULE], PRICES, as_of=NOW.replace(year=2027))[0]["days"] == []
    assert account_report(repo, [RULE], PRICES, as_of=NOW.replace(year=2025))[0]["days"] == []


def test_invalid_scopes_and_duplicate_mapping_fail_closed(tmp_path):
    repo = ControlPlaneRepo()
    for rules in (
        [RULE, RULE],
        [dict(RULE, key_id="")],
        [dict(RULE, account="private-id")],
        [dict(RULE, provider="name@example.org")],
    ):
        with pytest.raises(ValueError):
            account_report(repo, rules, PRICES, as_of=NOW)
    output = tmp_path / "existing"
    output.write_text('{"owner":"other"}')
    with pytest.raises(ValueError):
        publish_report(output, "alice", [])
    assert output.read_text() == '{"owner":"other"}'


def test_automatic_export_and_retention_disclosure(tmp_path):
    from herdr_engineering.native_usage import NativeUsageExport

    path = tmp_path / "summary.json"
    assert NativeUsageExport.configure(None, {}, 14) is None
    config = {"owner": "alice", "path": str(path), "accounts": [RULE]}
    job = NativeUsageExport.configure(config, PRICES, 14)
    repo = ControlPlaneRepo(now=NOW.timestamp)
    repo.record_token_usage("garden", "sample", 123, 20, key_id="private-id")
    job.refresh(repo, as_of=NOW)
    report = read_report(path, "alice")
    (account,) = report["accounts"]
    assert account["days"][0]["input"] == 123
    assert account["retention_days"] == 14
    assert account["generated_at"].endswith("+00:00")
    assert "private-id" not in path.read_text()
    repo.record_token_usage("garden", "unpriced", 22, 30, key_id="private-id")
    job.refresh(repo, as_of=NOW)
    assert read_report(path, "alice")["accounts"][0]["days"][0]["input"] == 145
    with pytest.raises(ValueError):
        NativeUsageExport.configure(dict(config, path="relative"), PRICES, 14)
    with pytest.raises(ValueError):
        NativeUsageExport.configure(
            dict(config, accounts=[dict(RULE, account="identity@example.org")]), PRICES, 14
        )


def test_sweep_exports_project_scoped_events(tmp_path):
    from herdr_engineering.control_plane.api import ControlPlaneServer
    from herdr_engineering.native_usage import NativeUsageExport

    repo = ControlPlaneRepo()
    path = tmp_path / "usage.json"
    job = NativeUsageExport.configure(
        {"owner": "alice", "accounts": [RULE], "path": str(path)}, PRICES, 14
    )
    server = ControlPlaneServer(repo, native_usage=job)
    try:
        repo.record_token_usage("garden", "sample", 100, 100, key_id="private-id")
        server.sweep_once()
        assert read_report(path, "alice")["accounts"][0]["days"][0]["output"] == 100
    finally:
        server.shutdown()


def test_public_labels_cannot_reveal_another_scope_or_owner(tmp_path):
    from herdr_engineering.native_usage import NativeUsageExport

    other = dict(RULE, key_id="another-id", account="private-id")
    with pytest.raises(ValueError):
        account_report(ControlPlaneRepo(), [RULE, other], PRICES)
    with pytest.raises(ValueError):
        NativeUsageExport.configure(
            {"owner": "Work", "accounts": [RULE], "path": str(tmp_path / "report")}, PRICES, 7
        )


def test_export_refuses_shared_directories_and_unrelated_files(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    with pytest.raises(ValueError):
        publish_report(shared / "report", "owner", [])
    existing = tmp_path / "private"
    original = '{"owner":"owner","accounts":[{"private":"keep this"}]}'
    existing.write_text(original)
    existing.chmod(0o600)
    with pytest.raises(ValueError):
        publish_report(existing, "owner", [])
    assert existing.read_text() == original


def test_unknown_counts_do_not_erase_other_accounts_or_imply_free_usage():
    repo = ControlPlaneRepo(now=NOW.timestamp)
    repo.record_token_usage("garden", "sample", 120, 20, key_id="private-id")
    repo.record_token_usage(
        "garden", "sample", None, None, key_id="private-id", v2={"usage_known": False}
    )
    [account] = account_report(repo, [RULE], PRICES, as_of=NOW)
    assert account["days"] == [
        {"date": "2026-12-29", "input": 120, "output": 20, "estimated_usd": None}
    ]


def test_unknown_counts_preserve_each_known_direction():
    repo = ControlPlaneRepo(now=NOW.timestamp)
    for incoming, outgoing in [(3, None), (None, 7)]:
        repo.record_token_usage(
            "garden", "sample", incoming, outgoing, key_id="private-id", v2={"usage_known": False}
        )
    [report] = account_report(repo, [RULE], PRICES, as_of=NOW)
    assert report["days"] == [
        {"date": "2026-12-29", "input": 3, "output": 7, "estimated_usd": None}
    ]


@pytest.mark.parametrize("field", ["project", "key_id", "source"])
def test_account_identifiers_cannot_be_trimmed_onto_another_scope(field):
    with pytest.raises(ValueError):
        account_report(ControlPlaneRepo(), [{**RULE, field: " " + RULE[field]}], PRICES)


def test_owner_and_source_are_exact_identities(tmp_path):
    from herdr_engineering.native_usage import NativeUsageExport

    with pytest.raises(ValueError):
        NativeUsageExport.configure(
            {"owner": " alice ", "path": str(tmp_path / "usage.json"), "accounts": [RULE]},
            PRICES,
            14,
        )
    repo = ControlPlaneRepo(now=NOW.timestamp)
    repo.record_token_usage("garden", "sample", 5, 7, key_id="private-id", source="llm-gateway")
    assert account_report(repo, [RULE], PRICES, as_of=NOW)[0]["days"] == []
    [gateway] = account_report(repo, [dict(RULE, source="llm-gateway")], PRICES, as_of=NOW)
    assert gateway["days"][0]["input"] == 5


def test_cost_matches_source_convention_and_ignores_expired_usage(tmp_path):
    from herdr_engineering.native_usage import NativeUsageExport

    repo = ControlPlaneRepo(now=NOW.timestamp)
    scope = dict(RULE, source="llm-gateway")
    repo.record_token_usage(
        "garden",
        "sample",
        1000,
        500,
        cache_read_tokens=200,
        key_id="private-id",
        source="llm-gateway",
    )
    [row] = account_report(repo, [scope], PRICES, as_of=NOW)
    assert row["days"][0]["estimated_usd"] == 0.0042
    job = NativeUsageExport.configure(
        {"owner": "alice", "path": str(tmp_path / "daily"), "accounts": [scope]}, PRICES, 5
    )
    from datetime import timedelta

    job.refresh(repo, as_of=NOW + timedelta(days=5, seconds=1))
    assert read_report(job.path, "alice")["accounts"][0]["days"] == []


def test_no_public_alias_may_reuse_any_project_identifier():
    with pytest.raises(ValueError):
        account_report(
            ControlPlaneRepo(),
            [RULE, dict(RULE, project="private-project", account="Garden")],
            PRICES,
        )


def test_documented_mapping_loads_in_the_real_fleet_schema(tmp_path):
    from pathlib import Path

    from herdr_engineering.fleet_config import load_fleet_config
    from herdr_engineering.native_usage import NativeUsageExport

    doc = Path(__file__).resolve().parents[1] / "docs/operations/native-account-usage.md"
    path = tmp_path / "fleet.yaml"
    path.write_text(doc.read_text().split("```yaml\n")[1].split("```")[0])
    path.chmod(0o600)
    config = load_fleet_config(path).section("control_plane")
    assert (
        NativeUsageExport.configure(config["native_usage"], config["usage"], 14).owner == "operator"
    )


def test_preexisting_oversize_or_foreign_files_are_never_replaced(tmp_path):
    path = tmp_path / "report"
    valid = json.dumps({"owner": "alice", "accounts": []})
    for original in (
        valid.ljust(1000001) + "other data",
        json.dumps({"owner": "bob", "accounts": []}),
    ):
        path.write_text(original)
        path.chmod(0o600)
        with pytest.raises(ValueError):
            publish_report(path, "alice", [])
        assert path.read_text() == original


def test_concurrent_new_publishers_cannot_replace_another_owner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    barrier = Barrier(6)
    path = tmp_path / "usage.json"

    def publish(owner):
        barrier.wait(timeout=10)
        try:
            publish_report(path, owner, [])
            return owner
        except ValueError:
            return None

    with ThreadPoolExecutor(6) as pool:
        successes = [v for v in pool.map(publish, [f"owner{i}" for i in range(6)]) if v]
    assert successes == [json.loads(path.read_text())["owner"]]
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    "alias", ["Work private-id", "private-id-key", "Garden account", "Account GARDEN"]
)
def test_labels_do_not_embed_private_identifiers(alias):
    with pytest.raises(ValueError):
        account_report(ControlPlaneRepo(), [dict(RULE, account=alias)], PRICES)


def test_ingested_usage_alias_and_numeric_request_ids_are_local_to_their_row():
    from herdr_engineering.control_plane.ingest import IngestService

    repo = ControlPlaneRepo(now=NOW.timestamp)
    service = IngestService(repo)
    for index, (kind, identity, request_id) in enumerate(
        [
            ("TokenUsageRecorded", "garden", "first"),
            ("token_usage.recorded", "garden", 42),
            ("token_usage.recorded", "per-request", "third"),
        ]
    ):
        service.ingest(
            {
                "schema_version": 2,
                "event_id": f"usage-{index}",
                "source": "pi",
                "source_sequence": index + 1,
                "entity_type": "token_usage",
                "entity_id": identity,
                "event_type": kind,
                "occurred_at": NOW.isoformat(),
                "payload": {
                    "project": "garden",
                    "source": "llm-proxy",
                    "key_id": "private-id",
                    "request_id": request_id,
                    "model": "sample",
                    "input_tokens": 3,
                    "output_tokens": 6,
                    "cache_read_tokens": 0,
                },
            },
            {"id": "agent", "kind": "agent", "authenticated_by": "api_key"},
        )
    assert account_report(repo, [RULE], PRICES, as_of=NOW)[0]["days"][0]["input"] == 9


def test_overflow_does_not_discard_an_independent_account():
    repo = ControlPlaneRepo(now=NOW.timestamp)
    other = dict(RULE, account="Personal", key_id="other-key")
    for value in (2**62, 2**62):
        repo.record_token_usage("garden", "sample", value, 1, key_id="private-id")
    repo.record_token_usage("garden", "sample", 42, 6, key_id="other-key")
    report = {r["account"]: r for r in account_report(repo, [RULE, other], PRICES, as_of=NOW)}
    assert report["Personal"]["days"][0]["input"] == 42
    assert report["Work"]["days"][0]["estimated_usd"] is None
    assert 0 < report["Work"]["days"][0]["input"] < 2**63


def test_single_huge_count_saturates_and_invalid_cache_pricing_is_local():
    repo = ControlPlaneRepo(now=NOW.timestamp)
    scopes = [
        dict(RULE, account=label, key_id="internal-" + label)
        for label in ("Single", "Cache", "Healthy")
    ]
    for _, key, cin, out, cache in [
        (1, "Single", 2**64, 1, 0),
        (2, "Cache", 2, 3, 10**306),
        (3, "Healthy", 1000.0, 500.0, 0.0),
    ]:
        repo.record_event(
            "token_usage",
            "garden",
            "TokenUsageRecorded",
            {
                "source": "llm-proxy",
                "project": "garden",
                "key_id": "internal-" + key,
                "model": "sample",
                "input_tokens": cin,
                "output_tokens": out,
                "cache_read_tokens": cache,
            },
        )
    report = {a["account"]: a["days"][0] for a in account_report(repo, scopes, PRICES, as_of=NOW)}
    assert report["Single"]["input"] == 2**63 - 1 and report["Single"]["estimated_usd"] is None
    assert report["Cache"]["input"] == 2 and report["Cache"]["estimated_usd"] is None
    assert report["Healthy"]["input"] == 1000 and report["Healthy"]["estimated_usd"] == 0.004


@pytest.mark.parametrize(
    "timestamp", [None, "not-a-date", "2026-12-30T12:00:00", "9999-12-31T23:59:59-23:00"]
)
def test_unusable_timestamps_do_not_block_other_records(timestamp):
    repo = ControlPlaneRepo(now=NOW.timestamp)
    repo.record_token_usage("garden", "sample", 10, 5, key_id="private-id")
    repo.record_token_usage("garden", "sample", 15, 10, key_id="private-id")
    repo._events[("token_usage", "garden")][0]["source_timestamp"] = timestamp
    [account] = account_report(repo, [RULE], PRICES, as_of=NOW)
    assert account["days"][0]["input"] == 15


def test_duplicate_request_uses_first_arrival_even_when_an_older_stream_has_a_later_copy():
    repo = ControlPlaneRepo(now=NOW.timestamp)
    data = dict(
        project="garden",
        source="llm-proxy",
        key_id="private-id",
        model="sample",
        cache_read_tokens=0,
        output_tokens=0,
    )
    for stream, request, amount in [("old", "other", 1), ("new", "retry", 2), ("old", "retry", 20)]:
        repo.record_event(
            "token_usage",
            stream,
            "TokenUsageRecorded",
            {**data, "request_id": request, "input_tokens": amount},
        )
    [report] = account_report(repo, [RULE], PRICES, as_of=NOW)
    assert report["days"][0]["input"] == 3


def test_malformed_serialized_record_cannot_suppress_a_healthy_account():
    repo = ControlPlaneRepo(now=NOW.timestamp)
    repo.record_event("token_usage", "other", "TokenUsageRecorded", "{")
    repo.record_token_usage("garden", "sample", 123, 10, key_id="private-id")
    [report] = account_report(repo, [RULE], PRICES, as_of=NOW)
    assert report["days"][0]["input"] == 123


def test_request_id_remains_unique_across_project_and_account_retries():
    repo = ControlPlaneRepo(now=NOW.timestamp)
    second = dict(RULE, account="Personal", key_id="other-id")
    for project, key in [("garden", "other-id"), ("garden", "private-id")]:
        repo.record_token_usage(project, "sample", 120, 10, key_id=key, request_id="one")
    assert account_report(repo, [RULE], PRICES, as_of=NOW)[0]["days"] == []
    both = account_report(repo, [RULE, second], PRICES, as_of=NOW)
    assert sum(d["input"] for row in both for d in row["days"]) == 120
