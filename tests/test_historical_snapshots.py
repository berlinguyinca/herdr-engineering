"""Private historical file exports never resume an agent or write to a checkout."""

from __future__ import annotations

import asyncio
import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from herdr_engineering.session_checkpoints import Checkpoints, Refused, Scope
from herdr_engineering.terminal_gateway_sessions import SessionReader
from tests.test_session_checkpoints import SID, recorded, work  # noqa: F401


@pytest.fixture
def snapshot(recorded, tmp_path):  # noqa: F811
    made, *_ = recorded
    scope = Scope(
        "owner",
        "key",
        {
            "agent": "claude",
            "agent_session": {"kind": "id", "value": SID},
            "agent_status": "idle",
            "pane_id": "pane",
        },
        made.root,
    )
    api = Checkpoints(SessionReader(tmp_path), tmp_path / "state", file_snapshots=True)
    return api, scope, made


def export(api, scope, point):
    return asyncio.run(api.restore(scope, point["id"], "file_snapshot", None))


def test_preview_export_and_archive_are_separate_from_the_source(snapshot):
    api, scope, made = snapshot
    unrelated = made.root / "local.txt"
    unrelated.write_text("personal edits")
    review = api.view(scope)
    assert "file_snapshot" in review["restore"]["modes"]
    first, second, third = review["checkpoints"]
    assert first["snapshot"] == {"files": ["a.txt"], "absent": ["b.txt"], "skipped_files": {}}
    assert third["snapshot"]["files"] == ["a.txt"] and not third["snapshot"]["absent"]
    before = made.path.read_bytes()
    answer = export(api, scope, second)
    folder = Path(answer["snapshot_path"])
    assert folder.is_dir() and not folder.is_relative_to(scope.root)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert [p.name for p in folder.iterdir()] == ["a.txt"]
    assert (folder / "a.txt").read_text() == "one\n"
    assert stat.S_IMODE((folder / "a.txt").stat().st_mode) == 0o600
    assert answer["absent_files"] == ["b.txt"]
    assert (scope.root / "a.txt").read_text() == "three\n" and (
        scope.root / "b.txt"
    ).read_text() == "two\n"
    assert unrelated.read_text() == "personal edits" and made.path.read_bytes() == before
    assert len(list(made.path.parent.glob("*.jsonl"))) == 1
    assert api.view(scope)["operations"][0]["undo_available"]
    with pytest.raises(Refused):
        asyncio.run(api.undo(replace(scope, owner="other"), answer["operation"]))
    archived = asyncio.run(api.undo(scope, answer["operation"]))
    assert not folder.exists()
    assert (Path(archived["snapshot_path"]) / "a.txt").read_text() == "one\n"
    assert not api.view(scope)["operations"][0]["undo_available"]
    with pytest.raises(Refused):
        asyncio.run(api.undo(scope, answer["operation"]))


@pytest.mark.parametrize("change", ["contents", "extra", "symlink", "hardlink", "folder", "mode"])
def test_undo_refuses_changed_snapshot(snapshot, change):
    api, scope, made = snapshot
    answer = export(api, scope, api.view(scope)["checkpoints"][0])
    folder = Path(answer["snapshot_path"])
    path = folder / "a.txt"
    if change == "contents":
        path.write_text("newer")
    elif change == "extra":
        (folder / "new").write_text("newer")
    elif change == "folder":
        (folder / "nested").mkdir()
    elif change == "mode":
        path.chmod(0o644)
    elif change == "symlink":
        path.unlink()
        path.symlink_to(scope.root / "a.txt")
    else:
        os.link(path, folder.parent / "other")
    assert not api.view(scope)["operations"][0]["undo_available"]
    with pytest.raises(Refused):
        asyncio.run(api.undo(scope, answer["operation"]))
    assert folder.exists() and api.operations(scope)[0]["status"] == "done"
    assert (made.root / "a.txt").read_text() == "three\n"


def test_changed_history_or_source_invalidates_preview(snapshot):
    api, scope, made = snapshot
    point = api.view(scope)["checkpoints"][0]
    (scope.root / "b.txt").write_text("changed")
    with pytest.raises(Refused):
        export(api, scope, point)
    point = api.view(scope)["checkpoints"][0]
    for p in made.backups.iterdir():
        if p.read_bytes() == b"original\n":
            p.write_text("altered historical content")
    with pytest.raises(Refused):
        export(api, scope, point)
    assert not api.operations(scope)
    assert (scope.root / "b.txt").read_text() == "changed"


def test_symlinked_source_is_skipped(snapshot):
    api, scope, made = snapshot
    b = made.root / "b.txt"
    b.unlink()
    b.symlink_to(made.root / "a.txt")
    point = api.view(scope)["checkpoints"][0]
    assert "b.txt" in point["snapshot"]["skipped_files"]
    answer = export(api, scope, point)
    assert b.is_symlink() and "b.txt" in answer["skipped_files"]
    assert not (Path(answer["snapshot_path"]) / "b.txt").exists()


def test_a_redirected_owner_folder_cannot_write_to_checkout(snapshot):
    api, scope, made = snapshot
    preview = api.view(scope)["checkpoints"][0]
    before = sorted(made.root.iterdir())
    api.state.mkdir()
    api._folder(scope.owner).symlink_to(scope.root, target_is_directory=True)
    with pytest.raises(Refused):
        export(api, scope, preview)
    assert sorted(made.root.iterdir()) == before


def test_history_links_and_unsafe_names_are_not_exported(snapshot):
    api, scope, made = snapshot
    replacement = made.backups.with_name("old")
    made.backups.rename(replacement)
    made.backups.symlink_to(replacement, target_is_directory=True)
    assert "file_snapshot" not in api.view(scope)["restore"]["modes"]


def test_nested_export_excludes_sensitive_paths_and_unsafe_content(tmp_path):
    from herdr_engineering.checkpoint_claude import Targets
    from herdr_engineering.historical_snapshots import export as write_snapshot
    from herdr_engineering.historical_snapshots import prepare, untouched

    targets = Targets(
        {
            "source/index.py": b"pass",
            "../../escape": b"bad",
            ".git/config": b"bad",
            "settings.env": b"ghp_" + b"x" * 40,
            ".env": b"bad",
        },
        {},
    )
    snapshot = prepare(targets)
    assert list(snapshot.data) == ["source/index.py"]
    assert set(snapshot.skipped) == {"../../escape", ".git/config", "settings.env", ".env"}
    manifest = write_snapshot(tmp_path, snapshot)
    assert untouched(tmp_path, manifest)
    assert (tmp_path / "files/source/index.py").read_bytes() == b"pass"
    assert not (tmp_path / "files/.git").exists()


def test_undo_reuses_an_empty_private_archive_reservation(snapshot):
    api, scope, _ = snapshot
    made = export(api, scope, api.view(scope)["checkpoints"][0])
    source = Path(made["snapshot_path"])
    (source.parent / "archive").mkdir(mode=0o700)
    answer = asyncio.run(api.undo(scope, made["operation"]))
    assert not source.exists()
    assert (Path(answer["snapshot_path"]) / "a.txt").read_text() == "original\n"


def test_review_detects_a_completed_move_without_modifying_a_stale_journal(snapshot):
    api, scope, _ = snapshot
    made = export(api, scope, api.view(scope)["checkpoints"][0])
    source = Path(made["snapshot_path"])
    archive = source.parent / "archive"
    archive.mkdir(mode=0o700)
    source.rename(archive / "files")
    journal = source.parent / "op.json"
    before = journal.read_bytes()
    view = api.view(scope)["operations"][0]
    assert not view["undo_available"] and view["status"] == "archived"
    assert Path(view["snapshot_path"]) == archive / "files"
    assert journal.read_bytes() == before
    result = asyncio.run(api.undo(scope, made["operation"]))
    assert Path(result["snapshot_path"]) == archive / "files"
    assert api.operations(scope)[0]["status"] == "archived"
    assert (archive / "files/a.txt").read_text() == "original\n"


@pytest.mark.parametrize(
    "problem", ["not_private", "occupied", "link", "edited_after_move", "source_link"]
)
def test_recovery_refuses_untrusted_or_ambiguous_archive(snapshot, problem):
    api, scope, made = snapshot
    result = export(api, scope, api.view(scope)["checkpoints"][0])
    source = Path(result["snapshot_path"])
    archive = source.parent / "archive"
    if problem == "link":
        archive.symlink_to(made.root, target_is_directory=True)
    else:
        archive.mkdir(mode=0o700)
        if problem == "not_private":
            archive.chmod(0o755)
        elif problem == "occupied":
            (archive / "files").mkdir(mode=0o700)
        else:
            source.rename(archive / "files")
            if problem == "source_link":
                source.symlink_to(archive / "files", target_is_directory=True)
            else:
                (archive / "files/a.txt").write_text("later")
    view = api.view(scope)["operations"][0]
    assert not view["undo_available"] and view["status"] != "archived"
    with pytest.raises(Refused):
        asyncio.run(api.undo(scope, result["operation"]))
    assert api.operations(scope)[0]["status"] == "done"
    if problem == "occupied":
        assert list((archive / "files").iterdir()) == []
    if problem == "edited_after_move":
        assert (archive / "files/a.txt").read_text() == "later"
    assert (made.root / "a.txt").read_text() == "three\n"


def test_preview_counts_paths_including_absent_and_skipped():
    from herdr_engineering.checkpoint_claude import Targets
    from herdr_engineering.historical_snapshots import Unrestorable, prepare

    files = {"kept": b"one", **{f"missing-{i}": None for i in range(254)}}
    assert len(prepare(Targets(files, {"ignored": "excluded"})).absent) == 254
    with pytest.raises(Unrestorable, match="Too many"):
        prepare(Targets(files, {"ignored": "excluded", "extra": "excluded"}))


def test_preview_counts_bytes_for_each_path_even_with_identical_content():
    from herdr_engineering.checkpoint_claude import Targets
    from herdr_engineering.historical_snapshots import Unrestorable, prepare

    block = b"0" * 5_000_000
    files = {f"chunk-{i}": block for i in range(6)}
    assert len(prepare(Targets(files, {})).data) == 6
    with pytest.raises(Unrestorable, match="bounded"):
        prepare(Targets({**files, "extra": b"x"}, {}))


def test_one_review_scans_each_distinct_backup_only_once(snapshot):
    import cProfile

    from herdr_engineering import historical_snapshots as storage

    api, scope, _ = snapshot
    for _ in range(2):
        with cProfile.Profile() as profile:
            review = api.view(scope)
        assert len(review["checkpoints"]) == 3
        calls = {entry.code: entry.callcount for entry in profile.getstats()}
        # Two historical contents, two current files, each checked anew on the next review.
        assert calls[storage._found.__code__] == 2
        assert calls[storage.digest.__code__] == 4


def test_export_failure_leaves_a_failed_journal_entry(snapshot, tmp_path):
    import json
    import subprocess
    import sys

    api, scope, made = snapshot
    backup = next(p for p in made.backups.iterdir() if p.read_bytes() == b"original\n")
    backup.write_bytes(b"a" * 8192)
    point = api.view(scope)["checkpoints"][0]
    # The child may write the small journal but not an 8 KiB export. Its file limit
    # and signal handler cannot affect pytest or another gateway.
    child = """
import json, resource, signal, sys
from pathlib import Path
from herdr_engineering.session_checkpoints import Checkpoints, Refused, Scope
from herdr_engineering.terminal_gateway_sessions import SessionReader
home, state, root, pane, checkpoint=sys.argv[1:]
api=Checkpoints(SessionReader(Path(home)), Path(state), file_snapshots=True)
scope=Scope("owner","key",json.loads(pane),Path(root))
signal.signal(signal.SIGXFSZ,signal.SIG_IGN)
limits=resource.getrlimit(resource.RLIMIT_FSIZE)
resource.setrlimit(resource.RLIMIT_FSIZE,(2048,limits[1]))
try:
    api._export(scope,checkpoint)
except Refused as exc:
    assert exc.status == 503
else:
    raise AssertionError("export unexpectedly succeeded")
finally:
    resource.setrlimit(resource.RLIMIT_FSIZE,limits)
"""
    subprocess.run(
        [
            sys.executable,
            "-c",
            child,
            tmp_path,
            api.state,
            made.root,
            json.dumps(scope.pane),
            point["id"],
        ],
        check=True,
    )
    [entry] = api.operations(scope)
    assert entry["status"] == "failed"
    failed = api.view(scope)["operations"][0]
    assert not failed["undo_available"]
    assert failed["snapshot_path"] == str(api._folder(scope.owner) / entry["id"] / "files")
    assert failed["status"] == "failed"
    assert (made.root / "a.txt").read_text() == "three\n"


def test_exclusive_move_cannot_replace_an_empty_destination(tmp_path):
    from herdr_engineering.historical_snapshots import _move_exclusive

    source = tmp_path / "files"
    target = tmp_path / "archive"
    destination = target / "files"
    source.mkdir(mode=0o700)
    destination.mkdir(mode=0o700, parents=True)
    prior = destination.stat()
    parent_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    target_fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(FileExistsError):
            _move_exclusive(parent_fd, target_fd)
        assert source.is_dir() and os.path.samestat(prior, destination.stat())
    finally:
        os.close(target_fd)
        os.close(parent_fd)


def test_redacted_paths_still_count_toward_the_limit():
    from herdr_engineering.checkpoint_claude import Targets
    from herdr_engineering.historical_snapshots import Unrestorable, prepare

    skipped = {"ghp_" + f"{n:040d}": "excluded" for n in range(256)}
    with pytest.raises(Unrestorable, match="Too many"):
        prepare(Targets({"one": b"data"}, skipped))
