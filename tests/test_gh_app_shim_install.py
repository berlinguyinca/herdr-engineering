"""Fleet install of gh-app-shim: the real installer against a throwaway HOME, the installed shim running the real gh,
the doctor check, and the Ansible wiring that runs the installer on every fleet host."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from herdr_engineering.doctor import gh_app_shim_status

ROOT = Path(__file__).resolve().parents[1]
SHIM = ROOT / "scripts" / "gh-app-shim"
INSTALLER = ROOT / "scripts" / "install-gh-app-shim.sh"
REAL_GH = shutil.which("gh", path=os.pathsep.join(
    d for d in os.environ.get("PATH", "").split(os.pathsep) if d and ".local/bin" not in d))


def install(home: Path, src: Path = SHIM) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["/bin/sh", str(INSTALLER), str(src)], env={**os.environ, "HOME": str(home)},
                          capture_output=True, text=True, timeout=30)


def dest(home: Path) -> Path:
    return home / ".local" / "share" / "herdr-gh-app" / "gh-app-shim"


def link(home: Path) -> Path:
    return home / ".local" / "bin" / "gh"


def test_fresh_host_gets_the_shim_linked_as_gh_and_a_rerun_changes_nothing(tmp_path: Path) -> None:
    first = install(tmp_path)
    assert first.returncode == 0, first.stderr
    assert first.stdout.startswith("changed:"), first.stdout
    assert link(tmp_path).is_symlink() and os.readlink(link(tmp_path)) == str(dest(tmp_path))
    assert dest(tmp_path).read_bytes() == SHIM.read_bytes()
    assert os.access(dest(tmp_path), os.X_OK)
    again = install(tmp_path)
    assert (again.returncode, again.stdout.split(":")[0]) == (0, "unchanged"), again.stdout


def test_a_newer_shim_replaces_the_installed_copy(tmp_path: Path) -> None:
    install(tmp_path)
    newer = tmp_path / "newer-shim"
    newer.write_bytes(SHIM.read_bytes() + b"\n# newer\n")
    out = install(tmp_path, newer)
    assert out.stdout.startswith("changed: shim updated"), out.stdout
    assert dest(tmp_path).read_bytes() == newer.read_bytes()


def test_an_old_hand_copied_shim_is_replaced_by_the_link(tmp_path: Path) -> None:
    link(tmp_path).parent.mkdir(parents=True)
    # The hand install: a regular-file copy predating the mark, recognised by its opening line.
    link(tmp_path).write_text('#!/usr/bin/env python3\n"""gh wrapper: run agent `gh` calls on the herdr-engineering'
                              ' GitHub App (old)."""\n')
    out = install(tmp_path)
    assert "old shim copy replaced by the link" in out.stdout, out.stdout
    assert link(tmp_path).is_symlink() and os.readlink(link(tmp_path)) == str(dest(tmp_path))


def test_a_real_gh_binary_in_local_bin_is_never_overwritten(tmp_path: Path) -> None:
    link(tmp_path).parent.mkdir(parents=True)
    link(tmp_path).write_bytes(b"\x7fELF not the shim")
    out = install(tmp_path)
    assert out.returncode == 0 and out.stdout.startswith("kept:"), out.stdout
    assert link(tmp_path).read_bytes() == b"\x7fELF not the shim" and not link(tmp_path).is_symlink()


def test_a_dangling_link_or_one_to_another_shim_copy_is_repointed(tmp_path: Path) -> None:
    link(tmp_path).parent.mkdir(parents=True)
    link(tmp_path).symlink_to(tmp_path / "gone")
    out = install(tmp_path)
    assert "link repointed" in out.stdout, out.stdout
    assert os.readlink(link(tmp_path)) == str(dest(tmp_path))
    other = tmp_path / "old-shim-copy"
    other.write_bytes(SHIM.read_bytes())
    link(tmp_path).unlink()
    link(tmp_path).symlink_to(other)
    assert "link repointed" in install(tmp_path).stdout
    assert os.readlink(link(tmp_path)) == str(dest(tmp_path))


def test_a_link_to_a_real_gh_is_kept(tmp_path: Path) -> None:
    # e.g. a tarball install under ~/opt/gh linked into ~/.local/bin: possibly the only route to gh.
    real = tmp_path / "opt" / "gh" / "bin" / "gh"
    real.parent.mkdir(parents=True)
    real.write_bytes(b"\x7fELF real gh")
    real.chmod(0o755)
    link(tmp_path).parent.mkdir(parents=True)
    link(tmp_path).symlink_to(real)
    out = install(tmp_path)
    assert out.returncode == 0 and out.stdout.startswith("kept:"), out.stdout
    assert os.readlink(link(tmp_path)) == str(real)


def test_refuses_a_source_that_is_not_the_shim(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.write_text("#!/bin/sh\necho hi\n")
    out = install(tmp_path / "home", other)
    assert out.returncode == 2 and "not the gh-app-shim" in out.stderr
    assert not link(tmp_path / "home").exists()


@pytest.mark.skipif(REAL_GH is None, reason="the real gh CLI is not installed")
def test_the_installed_shim_runs_the_real_gh(tmp_path: Path) -> None:
    install(tmp_path)
    assert REAL_GH is not None
    env = {**os.environ, "HOME": str(tmp_path), "HERDR_GH_APP": "off",
           "PATH": f"{link(tmp_path).parent}{os.pathsep}{Path(REAL_GH).parent}{os.pathsep}/usr/bin:/bin"}
    out = subprocess.run([str(link(tmp_path)), "--version"], env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and out.stdout.startswith("gh version"), (out.stdout, out.stderr)


def _key(home: Path, mode: int) -> None:
    key = home / ".config" / "herdr-engineering" / "github-app" / "github-app.pem"
    key.parent.mkdir(parents=True)
    key.write_text("not a real key; the doctor only checks presence and mode\n")
    key.chmod(mode)


def test_doctor_is_ok_with_the_shim_first_on_path_and_a_private_key(tmp_path: Path) -> None:
    install(tmp_path)
    _key(tmp_path, 0o600)
    status, detail, data = gh_app_shim_status(str(link(tmp_path).parent), tmp_path)
    assert status == "ok", detail
    assert data["gh"] == str(link(tmp_path))


def test_doctor_warns_when_the_key_is_missing_or_too_open(tmp_path: Path) -> None:
    install(tmp_path)
    status, detail, _ = gh_app_shim_status(str(link(tmp_path).parent), tmp_path)
    assert status == "warn" and "missing" in detail
    _key(tmp_path, 0o644)
    status, detail, _ = gh_app_shim_status(str(link(tmp_path).parent), tmp_path)
    assert status == "warn" and "644" in detail


def test_doctor_warns_when_a_real_gh_comes_first_on_path(tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    real = bindir / "gh"
    real.write_text("#!/bin/sh\nexit 0\n")
    real.chmod(0o755)
    install(tmp_path)
    _key(tmp_path, 0o600)
    status, detail, data = gh_app_shim_status(f"{bindir}{os.pathsep}{link(tmp_path).parent}", tmp_path)
    assert status == "warn" and "not the gh-app-shim" in detail
    assert "fleet-sync.yml" in data["fix"]


def test_doctor_warns_without_any_gh(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert gh_app_shim_status(str(empty), tmp_path)[:2] == ("warn", "no gh on PATH")


def test_fleet_sync_and_the_daily_fleet_update_both_install_the_shim() -> None:
    sync = yaml.safe_load((ROOT / "ansible/playbooks/fleet-sync.yml").read_text())
    sync_includes = [t.get("ansible.builtin.include_tasks") for t in sync[0]["tasks"]]
    assert "../tasks/gh-app-shim.yml" in sync_includes
    # fabric-agent.yml sets herdr_engineering_checkout (the pinned release on the host): it must come first.
    assert sync_includes.index("../tasks/fabric-agent.yml") < sync_includes.index("../tasks/gh-app-shim.yml")
    update = yaml.safe_load((ROOT / "ansible/roles/herdr_fleet_update/tasks/main.yml").read_text())

    def walk(tasks):
        for t in tasks or []:
            yield t
            yield from walk(t.get("block"))

    update_tasks = list(walk(update))
    names = [t.get("ansible.builtin.include_tasks", "") for t in update_tasks]
    shim = next(t for t in update_tasks if t.get("ansible.builtin.include_tasks", "").endswith("/gh-app-shim.yml"))
    # The nightly update never rolls out unpinned code (the controller's working checkout).
    assert shim.get("when") == "herdr_engineering_revision is defined"
    agent = next(i for i, n in enumerate(names) if n.endswith("/fabric-agent.yml"))
    assert agent < names.index(shim["ansible.builtin.include_tasks"])
    tasks = yaml.safe_load((ROOT / "ansible/tasks/gh-app-shim.yml").read_text())
    staged = next(t for t in tasks if "ansible.builtin.copy" in t)
    assert staged["loop"] == ["gh-app-shim", "install-gh-app-shim.sh"]
    copy = staged["ansible.builtin.copy"]
    assert copy["src"].startswith("{{ herdr_engineering_checkout }}/") and copy["remote_src"] is True
    run = next(t for t in tasks if "ansible.builtin.command" in t)
    assert run["ansible.builtin.command"]["argv"][1].endswith("install-gh-app-shim.sh.staged")
