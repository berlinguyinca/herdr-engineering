"""Image source must remain readable for the unprivileged collaboration container."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("dry", ["0", "1"], ids=["image-build", "archive"])
def test_private_deploy_session_does_not_build_root_only_application_files(tmp_path, dry):
    # Use a private Git repository so the deployment checkout never touches the user's worktree registry.
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)

    git("init", "-q", "-b", "test/modes")
    for name in (
        "deploy/fabric-stack/config.yaml",
        "packages/index.html",
        "herdr_engineering/cli.py",
        "deploy/control-plane/deploy.sh",
    ):
        (repo / name).parent.mkdir(exist_ok=True, parents=True)
        shutil.copy2(ROOT / name, repo / name)
    git("add", ".")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgSign=false",
        "commit",
        "-qm",
        "Build inputs",
    )
    deploy = (ROOT / "deploy/control-plane/deploy.sh").read_text()
    block = deploy[
        deploy.index("# Only the tracked build inputs") : deploy.index(
            "# herdr-eng from exactly the commit"
        )
    ]
    result = subprocess.run(
        [
            "bash",
            "-euc",
            f"""
        umask 077
        REPO="$1"
        FULL=HEAD
        DRY="$3"
        WORK="$2/tree"
        mkdir -m 700 "$WORK"
        {block}
        touch "$WORK/receipt"
        echo "$WORK"
    """,
            "test",
            str(repo),
            str(tmp_path),
            dry,
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    work = Path(result.stdout.strip())
    assert work.stat().st_mode & 0o777 == 0o700
    assert (work / "receipt").stat().st_mode & 0o777 == 0o600
    for name in (
        "deploy/fabric-stack/config.yaml",
        "packages/index.html",
        "herdr_engineering/cli.py",
    ):
        assert (work / name).stat().st_mode & 0o777 == 0o644
    assert (work / "deploy/control-plane/deploy.sh").stat().st_mode & 0o777 == 0o755
