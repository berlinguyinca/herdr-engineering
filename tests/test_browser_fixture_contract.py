"""Keep browser test data aligned with the supported event and session contracts."""

import re
from pathlib import Path


def test_browser_fixture_sources_have_no_retired_parents():
    root = Path(__file__).parent / "playwright"
    retired = re.compile(r"(?<![a-zA-Z])(?i:missions?)(?![a-z])|[a-z]Mission")
    stale = [str(path.relative_to(root)) for path in root.rglob("*.mjs")
             if retired.search(path.read_text())]
    assert not stale, stale


def test_retired_screens_are_archived_outside_the_active_checkout():
    root = Path(__file__).parents[1]
    retired = re.compile(r"(?<![a-z])missions?(?![a-z])", re.I)
    for folder in (root / "tests/playwright/screenshots", root / "docs/specs"):
        assert not [p for p in folder.rglob("*.png") if retired.search(p.name)]
