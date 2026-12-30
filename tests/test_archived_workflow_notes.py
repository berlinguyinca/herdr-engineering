"""Archived guidance must not revive retired runtime instructions."""

import re
from pathlib import Path


def test_older_proposals_do_not_resurrect_retired_workflows():
    root = Path(__file__).parents[1] / "docs/superpowers"
    for path in sorted(root.rglob("*.md")):
        if path.name in (
            "2026-10-06-herdr-control-plane-phase1-foundation.md",
            "2026-10-24-cross-linking-design.md",
        ):
            continue  # Separate contract and schema archive.
        assert not re.search(r"(?<![a-z])missions?(?![a-z])", path.read_text(), re.I), path
