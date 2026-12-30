"""Keep only generated visual failures beside the gate journal."""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


def changed_paths() -> list[str] | None:
    base = "origin/main" if os.environ.get("CI_PIPELINE_EVENT") == "pull_request" else "HEAD^"
    result = subprocess.run(
        ["git", "diff", "--name-only", "-z", base, "HEAD"], capture_output=True, check=False, timeout=30,
    )
    if result.returncode:
        return None
    return os.fsdecode(result.stdout).split("\0")


def classify(name: str, changed: list[str] | None) -> str:
    if changed is None:
        return "change list unavailable"
    slug = name.split("__")[0].split("--")[0]
    area = slug.removeprefix("dashboard-").removeprefix("collab-").split("-")[0].removesuffix("s")
    for path in changed:
        words = {word.removesuffix("s") for word in re.split("[-_]", Path(path).stem)}
        if path.startswith(("packages/", "tests/visual/", "docs/assets/screenshots/")) and (
            slug in path or (area and area in words)
        ):
            return "matching changed path"
    return "no matching changed path (check shared layout)"


def archive(source: Path, dest: Path) -> None:
    changed = changed_paths()
    dest.mkdir(mode=0o700, parents=True, exist_ok=False)
    for path in sorted(source.glob("*.png")):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+__(desktop|mobile|tablet)(-dark)?\.(actual|diff)\.png", path.name):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        output = dest / path.name
        shutil.copyfile(path, output)
        print(f"ui-gates: {classify(path.name, changed)}: {output}")


if __name__ == "__main__":
    archive(Path(sys.argv[1]), Path(sys.argv[2]))
