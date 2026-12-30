"""Check release fragment names and contents before collection."""

import re
from pathlib import Path


def test_fragments_do_not_restore_retired_identifiers():
    folder = Path(__file__).parents[1] / "changelog.d"
    retired = re.compile(r"(?<![A-Za-z])missions?(?![a-z])", re.I)
    assert not [
        path.name
        for path in folder.glob("*.md")
        if retired.search(path.name) or retired.search(path.read_text())
    ]
