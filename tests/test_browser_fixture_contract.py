"""Keep browser test data aligned with the supported event and session contracts."""

import re
from pathlib import Path


def test_browser_fixture_sources_have_no_retired_parents():
    root = Path(__file__).parent / "playwright"
    retired = re.compile(r"(?<![a-zA-Z])(?i:missions?)(?![a-z])|[a-z]Mission")
    stale = [str(path.relative_to(root)) for path in root.rglob("*.mjs")
             if retired.search(path.read_text())]
    assert not stale, stale


def test_no_retired_screen_is_kept_as_a_browser_baseline():
    folder = Path(__file__).parent / "playwright/screenshots"
    retired = re.compile(r"(?<![a-z])missions?(?![a-z])", re.I)
    assert not [p for p in folder.rglob("*.png") if retired.search(p.name)]
