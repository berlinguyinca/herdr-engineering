"""Heap profile of the ``import_state`` phases (issue #1055, W2).

Real dependencies, no mocks: the capsule is written by the production encoder
(``projection_store.encode_capsule_sections``) from a real repository that was filled through the real
reducer entry points, and the profile restores it through the production path
(``ControlPlaneRepo.import_state``) with the real ``tracemalloc`` tracer. No database, no live host.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from herdr_engineering.control_plane.projection_checkpoint import CORE_FIELDS, capture_projection
from herdr_engineering.control_plane.projection_store import encode_capsule_sections
from herdr_engineering.control_plane.repo import ControlPlaneRepo
from scripts.profile_import_state import (
    PhaseStat,
    StructureStat,
    as_json,
    main,
    profile,
    read_capsule,
    render_table,
    structure_stats,
)

# The phase boundaries import_state reports. Everything except head/tail must appear in the report.
REPORTED_PHASES = (
    "copy event streams",
    "bound streams",
    "scheduler state",
    "ledger",
    "lineage graph",
    "delivery and CI history",
    "agent, inspector and host projections",
)


def _capsule(repo: ControlPlaneRepo) -> dict:
    """A capsule from the production capture path: the same function the publisher calls."""
    event_core = {name: getattr(repo, f"_{name}") for name in CORE_FIELDS}
    return capture_projection(repo, event_core, coverage={"position": 1, "legacy_rows": 0})


@pytest.fixture()
def filled_repo() -> ControlPlaneRepo:
    """A repository with both shared records and separately stored private state."""
    repo = ControlPlaneRepo(now=lambda: 1_000)
    repo.upsert_host("h1", "host-one", "10.0.0.1")
    repo.upsert_mission("m1", title="Memory profile", purpose="measure the import phases")
    repo.upsert_session("s1", host_id="h1", mission_id="m1")
    repo.upsert_service("h1", "web", 8080)
    for index in range(40):
        repo.record_event("task", f"t{index}", "TaskUpdated", {"index": index, "body": "x" * 200})
    repo._checkpoint_host_projection = {"h1": {"latest": {"cpu": 15}}}
    other = ControlPlaneRepo(now=lambda: 1_000)
    message = other.record_event(
        "collab",
        "log",
        "message.created",
        {"org_id": "o", "correlation_id": "c", "created_at": other._stamp(), "text": "private"},
    )
    repo._collab_replay.append(message)
    return repo


@pytest.fixture()
def capsule_file(filled_repo: ControlPlaneRepo, tmp_path: Path) -> Path:
    """A real sectioned capsule on disk, written by the production encoder."""
    stream, manifest = encode_capsule_sections(_capsule(filled_repo))
    path = tmp_path / "capsule.bin"
    path.write_bytes(stream)
    assert path.read_bytes().endswith(manifest.encode("ascii"))
    return path


def test_read_capsule_returns_the_production_encoding(capsule_file: Path):
    """The file the operator points at is the file the publisher wrote: it decodes back to the capsule."""
    capsule = read_capsule(capsule_file)
    assert capsule["schema"] == 1
    assert isinstance(capsule["repo"], dict)
    assert "missions" in capsule["repo"]


def test_read_capsule_accepts_the_legacy_single_blob_format(
    filled_repo: ControlPlaneRepo, tmp_path: Path
):
    """An operator's capsule can predate the sectioned format; the profiler reads both."""
    import hashlib
    import zlib

    from herdr_engineering.control_plane.projection_store import encode_checkpoint

    packed, checksum = encode_checkpoint(_capsule(filled_repo))
    path = tmp_path / "legacy.bin"
    path.write_bytes(packed)
    assert not path.read_bytes().startswith(b"HERDRSECT1")
    assert read_capsule(path)["repo"]
    assert checksum == hashlib.sha256(zlib.decompress(packed)).hexdigest()


def test_read_capsule_rejects_a_file_that_is_not_a_checkpoint(tmp_path: Path):
    from herdr_engineering.control_plane.projection_store import CheckpointInvalid

    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    with pytest.raises(CheckpointInvalid):
        read_capsule(empty)

    garbage = tmp_path / "garbage.bin"
    garbage.write_bytes(b"HERDRSECT1" + b"\x00" * 64)
    with pytest.raises(CheckpointInvalid):
        read_capsule(garbage)


def test_profile_returns_one_stat_per_phase(capsule_file: Path):
    """The acceptance criterion: every import_state phase carries a byte count."""
    stats = profile(capsule_file)
    assert stats and all(isinstance(stat, PhaseStat) for stat in stats)

    reported = {stat.phase for stat in stats}
    for phase in REPORTED_PHASES:
        assert phase in reported, f"phase {phase!r} missing from the profile"
    assert [s.phase for s in stats] == [*REPORTED_PHASES, "tail"]

    # The capsule carries real rows, so at least one phase must have allocated something.
    assert any(stat.allocated_bytes > 0 for stat in stats)
    assert all(isinstance(stat.allocated_bytes, int) and stat.retained_bytes >= 0 for stat in stats)
    assert all(stat.seconds >= 0 for stat in stats)


def test_profile_measures_the_real_restore(capsule_file: Path):
    """The numbers come from a real restore into a fresh repo, not from a stub."""
    target = ControlPlaneRepo(now=lambda: 1_000)
    profile(capsule_file, repo=target)
    # import_state ran for real: the mission in the capsule is on the restored repo.
    assert target._collab_replay[0]["payload"]["text"] == "private"
    assert target._checkpoint_host_projection["h1"]["latest"]["cpu"] == 15
    assert "m1" in target._missions
    assert target._missions["m1"]["title"] == "Memory profile"


def test_profile_does_not_disturb_the_callers_tracer(capsule_file: Path):
    """tracemalloc is process-global: profile() starts and stops it only when it started it."""
    import tracemalloc

    tracemalloc.start()
    try:
        profile(capsule_file)
        assert tracemalloc.is_tracing()
        profile(capsule_file)
        assert tracemalloc.is_tracing()
    finally:
        tracemalloc.stop()
    assert not tracemalloc.is_tracing()
    # And still fine standalone, which is how the CLI runs it.
    stats = profile(capsule_file)
    assert stats
    assert not tracemalloc.is_tracing()


def test_structure_stats_ranks_the_live_structures(capsule_file: Path):
    """The spec's W2 table is about the long-lived structures; their retained size is measured, not guessed."""
    target = ControlPlaneRepo(now=lambda: 1_000)
    profile(capsule_file, repo=target)
    stats = structure_stats(target)

    assert stats and all(isinstance(stat, StructureStat) for stat in stats)
    by_name = {stat.name: stat for stat in stats}
    # Every structure the W2 table names is reported, including the empty ones (they are 0, not absent).
    for name in (
        "_events",
        "_agent_identity_history",
        "_collab_replay",
        "_missions",
        "_sessions",
        "_hosts",
        "_token_usage",
        "_stage_runs",
    ):
        assert name in by_name
    sizes = [stat.retained_bytes for stat in stats]
    assert sizes == sorted(sizes, reverse=True), "structures must be reported largest first"
    # The restored repo really holds the 40 task rows, so the event stream is not empty.
    assert by_name["_events"].items > 0
    assert by_name["_events"].retained_bytes > 0


def test_render_table_lists_every_phase_and_structure(capsule_file: Path):
    """The text table is the operator-facing output: each phase and each structure has a byte count."""
    target = ControlPlaneRepo(now=lambda: 1_000)
    stats = profile(capsule_file, repo=target)
    text = render_table(stats, structure_stats(target))

    for phase in REPORTED_PHASES:
        assert phase in text
    for name in ("_events", "_missions", "_token_usage"):
        assert name in text
    assert any(row.startswith("_events ") and "KiB" in row for row in text.splitlines())

    # --top narrows the rows but never the headers.
    narrowed = render_table(stats, structure_stats(target), top=1)
    assert len(narrowed.splitlines()) < len(text.splitlines())
    assert "retained repository structures" in narrowed


def test_as_json_has_the_phases_key(capsule_file: Path):
    """The acceptance criterion: the JSON output parses and has a ``phases`` key."""
    target = ControlPlaneRepo(now=lambda: 1_000)
    stats = profile(capsule_file, repo=target)
    structures = structure_stats(target)
    record = as_json(capsule_file, stats, structures)

    assert "phases" in record
    assert json.loads(json.dumps(record))["phases"]
    assert {entry["phase"] for entry in record["phases"]} == {stat.phase for stat in stats}
    assert all(
        {"phase", "allocated_bytes", "retained_bytes", "rss_bytes", "seconds"} <= set(entry)
        for entry in record["phases"]
    )
    assert {"name", "retained_bytes", "items"} <= set(record["structures"][0])


def test_main_writes_the_json_record(capsule_file: Path, tmp_path: Path):
    out = tmp_path / "profile.json"
    assert main([str(capsule_file), "--json", str(out), "--no-table"]) == 0

    record = json.loads(out.read_text())
    assert record["phases"]
    assert record["capsule"] == str(capsule_file)
    assert record["structures"]


def test_main_prints_the_table_by_default(capsule_file: Path, capsys):
    assert main([str(capsule_file)]) == 0
    printed = capsys.readouterr().out
    for phase in REPORTED_PHASES:
        assert phase in printed
    assert "_events" in printed


def test_main_reports_a_missing_capsule(capsule_file: Path, tmp_path: Path, capsys):
    assert main([str(tmp_path / "nope.bin")]) == 2
    assert "no such capsule file" in capsys.readouterr().err


def test_phase_order_is_the_order_import_state_reports():
    """REPORTED_PHASES documents the real boundary order; the reducer's markers are the source of truth."""
    import inspect

    from herdr_engineering.control_plane import repo as repo_module

    source = inspect.getsource(repo_module.ControlPlaneRepo.import_state)
    marked = [
        line.split('phase("')[1].split('")')[0] for line in source.splitlines() if 'phase("' in line
    ]
    assert marked, "import_state no longer reports phase boundaries"
    assert marked == list(REPORTED_PHASES), (
        f"import_state phases changed; update the expected report. reported={marked}"
    )


def test_profile_preserves_phase_logging(capsule_file, caplog):
    import logging

    with caplog.at_level(logging.INFO, logger=ControlPlaneRepo.__module__):
        profile(capsule_file)
    assert any("boot import_state: copy event streams" in message for message in caplog.messages)


def test_size_does_not_count_artificial_dict_item_tuples():
    import sys

    from scripts.profile_import_state import _retained_size

    data = {"one": [123]}
    size, count = _retained_size(data)
    assert count == 4
    assert size == sum(sys.getsizeof(value) for value in (data, "one", data["one"], 123))


def test_output_cannot_replace_input(capsule_file):
    original = capsule_file.read_bytes()
    assert main([str(capsule_file), "--json", str(capsule_file)]) == 2
    assert capsule_file.read_bytes() == original
