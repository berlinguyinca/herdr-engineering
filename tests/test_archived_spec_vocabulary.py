"""Archived designs must not restore removed routes, flags or entities."""

import re
from pathlib import Path

ROOT = Path(__file__).parents[1] / "docs/specs"


# Recorded output of real runs: evidence is kept word for word, including the limits each run stated.
EVIDENCE = ROOT / "pi-bolt-runtime-evaluation-20261023/results"


def test_retired_vocabulary_is_absent_from_spec_sources():
    retired = re.compile(r"(?<![a-zA-Z])(?i:missions?)(?![a-z])|[a-z]Mission")
    matches = []
    for path in ROOT.rglob("*"):
        if path.is_file() and EVIDENCE not in path.parents and path.suffix in {".md", ".json", ".yaml", ".txt"}:
            if retired.search(path.read_text(errors="replace")):
                matches.append(str(path.relative_to(ROOT)))
    assert not matches, matches


def test_source_pointers_identify_the_exact_document_and_revision():
    root = ROOT.parents[1]
    linked = 0
    for path in ROOT.rglob("*.md"):
        for line in path.read_text().splitlines():
            if line.startswith("> Historical notes edited to remove retired interfaces."):
                linked += 1
                assert f"/blob/dda87b91cb4c81e9b415e57be9f680fe15edf79e/{path.relative_to(root)})" in line, path
    assert linked == 87
