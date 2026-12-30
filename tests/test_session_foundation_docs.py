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


def test_original_examples_remain_pinned_and_labeled():
    root = Path(__file__).parents[1]
    plan = "docs/superpowers/plans/2026-10-06-herdr-control-plane-phase1-foundation.md"
    links = re.findall(
        r"\[Original sample, lines (\d+)–(\d+)\]\(([^)]+)\)", (root / plan).read_text()
    )
    assert len(links) == 14
    for start, end, url in links:
        assert int(start) < int(end)
        assert (
            url
            == f"https://github.com/berlinguyinca/herdr-engineering/blob/618dea1dec69f5f453bf280fd8fd433077b1f11d/{plan}#L{start}-L{end}"
        )
    design = (root / "docs/superpowers/specs/2026-10-24-cross-linking-design.md").read_text()
    assert "Selected examples" in design and "original implementation notes" in design
