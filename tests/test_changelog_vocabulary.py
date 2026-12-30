"""Keep retired product names out of release notes without changing published releases."""

import re
from pathlib import Path


def test_changelog_excludes_retired_parent_vocabulary():
    text = (Path(__file__).parents[1] / "CHANGELOG.md").read_text()
    assert not re.search(r"(?<![A-Za-z])missions?(?![A-Za-z])", text, re.I)
