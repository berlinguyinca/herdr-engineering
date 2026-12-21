"""Runtime path checks against real temporary homes, executables and the installed interpreter."""
import os
import subprocess
import sys

import pytest

from herdr_engineering.control_plane.memory_explorer import MemoryAdapter, MemoryUnavailable
from herdr_engineering.memory_install import MemoryInstaller


def test_missing_hook_reports_offline_on_stderr_only(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "herdr_engineering.cli", "memory", "hook", "claude", "SessionStart"],
        input="{}", text=True, capture_output=True, env={"HOME": str(tmp_path), "PATH": str(tmp_path)},
    )
    assert result.returncode == 0 and not result.stdout
    assert "herdr-memory CLI not found on PATH" in result.stderr


def test_adapter_pins_installed_cli_and_reports_removal(tmp_path, monkeypatch):
    binary = tmp_path / "herdr-memory"
    binary.symlink_to(sys.executable)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    adapter = MemoryAdapter()
    assert adapter.command == (str(binary),)
    binary.unlink()
    with pytest.raises(MemoryUnavailable):
        adapter.status()


def test_missing_managed_executable_is_distinct_from_valid_config(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    binary = tmp_path / "path with space"
    binary.symlink_to(sys.executable)
    installer = MemoryInstaller(tmp_path, command=[str(binary)])
    unit = installer.adapter("codex").units()[0]
    unit.path.parent.mkdir()
    unit.path.write_text(unit.install(None))
    binary.unlink()
    checks = installer.doctor(["codex"])["checks"]
    assert any(c["name"] == "executable:codex:mcp" and c["status"] == "warn" for c in checks)


def test_installer_pin_survives_path_loss(tmp_path, monkeypatch):
    from herdr_engineering.memory_install import memory_executable

    monkeypatch.setenv("HOME", str(tmp_path))
    binary = tmp_path / "herdr-memory"
    binary.symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(tmp_path) + ":" + os.environ["PATH"])
    installer = MemoryInstaller(tmp_path)
    installer._save_manifest({"client_path": str(binary)})
    monkeypatch.setenv("PATH", "")
    assert memory_executable("herdr-memory") == str(binary)
    binary.unlink()
    assert memory_executable("herdr-memory") is None
    fallback = tmp_path / "bin"
    fallback.mkdir()
    (fallback / "herdr-memory").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(fallback))
    assert memory_executable("herdr-memory") == str(fallback / "herdr-memory")
