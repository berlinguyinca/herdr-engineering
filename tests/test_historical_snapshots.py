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
