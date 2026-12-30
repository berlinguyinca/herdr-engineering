"""Check the actual lock file, installer, cache and fingerprint playbooks."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from herdr_engineering import fleet

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "scripts/install-artifacts.sh"


def test_gate_report_and_legacy_default():
    assert (
        fleet._handoff_state(["host", 'handoff=fail:pi:herdr-artifact"'])
        == "fail:pi:herdr-artifact"
    )
    assert fleet._handoff_state(["host"]) == "unknown"
    for name in ("fleet-status", "fleet-sync"):
        assert "handoff={{ fp_handoff" in (ROOT / f"ansible/playbooks/{name}.yml").read_text()


def test_install_delegates_and_warns_on_missing_offline_cache(tmp_path):
    entry = (ROOT / "scripts/install.sh").read_text()
    assert "install-artifacts.sh" in entry and "c6156ea" not in entry
    result = subprocess.run(
        ["bash", str(INSTALL), "--offline"],
        env={
            "HOME": str(tmp_path),
            "PATH": os.environ["PATH"],
            "HERDR_ARTIFACT_REPO": str(tmp_path / "absent"),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode and "not installed" in result.stderr


def test_real_artifact_cache_all_harnesses(tmp_path):
    pin = yaml.safe_load((ROOT / "lock/upstreams.yaml").read_text())["dependencies"][
        "herdr-artifacts"
    ]["revision"]
    root = Path.home() / ".local/share/herdr-artifacts"
    for cache in (root / pin, root / pin[:7]):
        if cache.is_dir() and all(
            subprocess.run(
                [
                    "git",
                    "--no-replace-objects",
                    "-C",
                    str(cache),
                    "cat-file",
                    "blob",
                    f"{pin}:{file}",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
            ).returncode
            == 0
            for file in (
                "install/install.sh",
                "skill/herdr-artifact/SKILL.md",
                "skill/herdr-artifact/scripts/herdr-artifact",
            )
        ):
            break
    else:
        pytest.skip("requires the pinned herdr-artifacts checkout")
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "HERDR_ARTIFACT_REPO": str(cache)}
    env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.autocrlf", GIT_CONFIG_VALUE_0="true")
    cache_root = tmp_path / ".local/share/herdr-artifacts"
    (cache_root / pin).mkdir(parents=True)
    (cache_root / pin[:7]).symlink_to(cache, target_is_directory=True)
    env["HERDR_ARTIFACT_REPO"] = str(tmp_path / "absent")
    for _ in range(2):
        subprocess.run(["bash", str(INSTALL), "--offline"], env=env, check=True)
    for path in [".codex/skills", ".claude/skills", ".pi/agent/skills", ".config/opencode/skills"]:
        expected = subprocess.check_output(
            [
                "git",
                "--no-replace-objects",
                "-C",
                str(cache),
                "show",
                f"{pin}:skill/herdr-artifact/SKILL.md",
            ]
        )
        assert (tmp_path / path / "herdr-artifact/SKILL.md").read_bytes() == expected
    extracted = tmp_path / ".local/share/herdr-engineering/artifact-skills" / pin
    skill = extracted / "skill/herdr-artifact/SKILL.md"
    skill.write_text("changed")
    assert subprocess.run(["bash", str(INSTALL), "--offline"], env=env).returncode == 1
    skill.write_bytes(expected)
    wrapper = extracted / "skill/herdr-artifact/scripts/herdr-artifact"
    wrapper.chmod(0o644)
    assert subprocess.run(["bash", str(INSTALL), "--offline"], env=env).returncode == 1
    wrapper.chmod(0o755)

    custom = tmp_path / ".codex/skills/herdr-artifact"
    custom.unlink()
    custom.mkdir()
    (custom / "SKILL.md").write_text("custom")
    assert subprocess.run(["bash", str(INSTALL), "--offline"], env=env).returncode == 42
    assert (custom / "SKILL.md").read_text() == "custom"
    missing = tmp_path / ".config/opencode/skills/herdr-artifact"
    missing.unlink()
    missing.mkdir()
    assert subprocess.run(["bash", str(INSTALL), "--offline"], env=env).returncode == 1


def test_handoff_shellcheck():
    if not shutil.which("shellcheck"):
        pytest.skip("requires shellcheck")
    subprocess.run(
        ["shellcheck", "-S", "warning", str(ROOT / "scripts/install-handoff.sh")], check=True
    )


def test_explicit_override_is_reported(tmp_path):
    result = subprocess.run(
        ["bash", str(INSTALL), "--offline"],
        env={"HOME": str(tmp_path), "PATH": os.environ["PATH"], "HERDR_ARTIFACT_REF": "old"},
        capture_output=True,
        text=True,
    )
    assert result.returncode and "HERDR_ARTIFACT_REF" in result.stderr
