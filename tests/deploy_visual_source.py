"""Independent local Git origin for offline launcher tests."""

import subprocess
from pathlib import Path

URL = "https://github.com/berlinguyinca/herdr-engineering.git"


def published_main(home: Path, source: Path, revision: str) -> None:
    """Publish an existing commit in an isolated bare repository using shared objects."""
    remote = home / "upstream.git"
    if not remote.exists():
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        objects = subprocess.check_output(
            [
                "git",
                "-C",
                str(source),
                "rev-parse",
                "--path-format=absolute",
                "--git-path",
                "objects",
            ],
            text=True,
        ).strip()
        (remote / "objects/info/alternates").write_text(objects + "\n")
        subprocess.run(
            ["git", "config", "--file", str(home / ".gitconfig"), f"url.{remote}.insteadOf", URL],
            check=True,
        )
    commit = subprocess.check_output(
        ["git", "-C", str(source), "rev-parse", "--verify", revision], text=True
    ).strip()
    subprocess.run(["git", "-C", str(remote), "update-ref", "refs/heads/main", commit], check=True)
