"""Workspace capability uses real local repositories and scoped identity."""

import subprocess
from pathlib import Path

import pytest

from herdr_engineering.workspace_files import checkout, inspect_workspace, session_report


def run(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def test_scoped_checkout_and_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run(repo, "init", "-q")
    (repo / "source.py").write_text("print('ready')\n")
    (repo / ".env").write_text("private")
    (repo / "escape").symlink_to(tmp_path / "hidden")
    (tmp_path / "hidden").write_text("outside")
    run(repo, "add", ".")
    run(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.org",
        "commit",
        "-qm",
        "initial",
    )
    assert checkout(repo, (repo,)) == repo
    with pytest.raises(ValueError):
        checkout(tmp_path, (repo,))
    found = inspect_workspace(repo, "source.py")
    assert found["files"] == ["source.py"]
    assert found["text"] == "print('ready')\n"
    assert found["commits"][0]["subject"] == "initial"
    for path in (".env", "../hidden", "escape", ".git/config"):
        with pytest.raises(ValueError):
            inspect_workspace(repo, path)


def test_reports_require_one_scoped_session(tmp_path: Path) -> None:
    record = tmp_path / "codex-abc.md"
    record.write_text("Test report")
    assert session_report(tmp_path, "codex", "abc") == "Test report"
    assert session_report(tmp_path, "codex", "../abc") is None
    assert session_report(tmp_path, "other", "abc") is None
    assert session_report(tmp_path, "claude", "abc") is None
    (tmp_path / "pi-abc.md").symlink_to(record)
    assert session_report(tmp_path, "pi", "abc") is None


def test_workspace_requires_explicit_opt_in(tmp_path: Path) -> None:
    from herdr_engineering.terminal_gateway import GatewayConfigError, parse_config

    repository = str(tmp_path)
    config = {"bind": "100.64.0.1", "users": ["demo@example.org"], "review_roots": [repository]}
    assert not parse_config(config, state_dir=tmp_path).workspace_roots
    config["workspace_roots"] = [repository]
    assert parse_config(config, state_dir=tmp_path).workspace_roots == (tmp_path,)
    with pytest.raises(GatewayConfigError):
        parse_config(dict(config, workspace_roots=["/elsewhere"]), state_dir=tmp_path)


def test_replaced_file_cannot_alias_private_content(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run(repo, "init", "-q")
    target = repo / "notes.txt"
    target.write_text("hello")
    run(repo, "add", ".")
    run(repo, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "a")
    private = tmp_path / "private"
    private.write_text("unrelated")
    target.unlink()
    target.hardlink_to(private)
    with pytest.raises(ValueError):
        inspect_workspace(repo, "notes.txt")


def test_only_staged_files_and_empty_preview(tmp_path: Path) -> None:
    run(tmp_path, "init", "-q")
    (tmp_path / "__init__.py").touch()
    run(tmp_path, "add", ".")
    result = inspect_workspace(tmp_path, "__init__.py")
    assert result["text"] == ""
    assert result["commits"] == []
