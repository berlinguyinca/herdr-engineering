"""Image source must remain readable for the unprivileged collaboration container."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_private_deploy_session_does_not_build_root_only_application_files(tmp_path):
    # Use the real archive step without starting Docker, scheduling a deploy or writing a fleet file.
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
        DRY=1
        WORK="$2/tree"
        mkdir -m 700 "$WORK"
        {block}
        touch "$WORK/receipt"
        echo "$WORK"
    """,
            "test",
            str(ROOT),
            str(tmp_path),
        ],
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
