#!/usr/bin/env python3
"""Changelog fragments: one file per pull request under changelog.d/, folded into CHANGELOG.md at release.

Parallel pull requests that all add lines at the top of `## [Unreleased]` conflict on GitHub's server-side merge,
which CI uses to merge (the `merge=union` driver only helps local merges). A fragment is a new file, so two pull
requests never touch the same lines.

    changelog.py check            every fragment is non-empty Markdown starting with a `### ` heading; exit 1 if not
    changelog.py render           print CHANGELOG.md with all fragments placed at the top of `## [Unreleased]`
    changelog.py collect          write that into CHANGELOG.md and delete the folded fragments (at release time)

Fragments are folded in file-name order. `README.md` in changelog.d/ is documentation, never a fragment.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UNRELEASED = "## [Unreleased]\n"


def fragments(root: Path) -> list[Path]:
    folder = root / "changelog.d"
    return sorted(p for p in folder.glob("*.md") if p.name != "README.md") if folder.is_dir() else []


def problems(root: Path) -> list[str]:
    out = []
    for p in fragments(root):
        text = p.read_text(encoding="utf-8").strip()
        if not text:
            out.append(f"{p.name}: empty")
        elif not text.startswith("### "):
            out.append(f"{p.name}: must start with a `### <Kind>: <title>` heading")
        elif "\n## " in "\n" + text:
            out.append(f"{p.name}: must not contain a `## ` (release) heading")
    return out


def render(root: Path) -> str:
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    if UNRELEASED not in changelog:
        raise SystemExit("changelog.py: CHANGELOG.md has no `## [Unreleased]` heading")
    parts = [p.read_text(encoding="utf-8").strip() + "\n\n" for p in fragments(root)]
    head, tail = changelog.split(UNRELEASED, 1)
    return head + UNRELEASED + "\n" + "".join(parts) + tail.lstrip("\n")


def main(argv: list[str], root: Path = ROOT) -> int:
    cmd = argv[1] if len(argv) == 2 else ""
    if cmd not in ("check", "render", "collect"):
        print(__doc__, file=sys.stderr)
        return 2
    bad = problems(root)
    if bad:
        print("\n".join(f"changelog.d/{b}" for b in bad), file=sys.stderr)
        return 1
    if cmd == "check":
        return 0
    text = render(root)
    if cmd == "render":
        sys.stdout.write(text)
        return 0
    folded = fragments(root)
    (root / "CHANGELOG.md").write_text(text, encoding="utf-8")
    for p in folded:
        p.unlink()
    print(f"folded {len(folded)} fragment(s) into CHANGELOG.md")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
