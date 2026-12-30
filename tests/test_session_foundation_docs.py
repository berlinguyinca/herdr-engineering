"""Historical designs link original code samples and describe supported entities."""

import re
from pathlib import Path


def test_archived_examples_do_not_reintroduce_retired_routes_or_identifiers():
    root = Path(__file__).parents[1] / "docs/superpowers"
    for path in (
        "plans/2026-10-06-herdr-control-plane-phase1-foundation.md",
        "specs/2026-10-24-cross-linking-design.md",
    ):
        text = (root / path).read_text()
        assert not re.search(r"(?<![a-z])missions?(?![a-z])", text, re.I)
        assert text.count("```") % 2 == 0
