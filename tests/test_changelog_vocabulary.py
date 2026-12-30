"""Keep retired product names out of release notes without changing published releases."""

import re
from pathlib import Path


def test_changelog_excludes_retired_parent_vocabulary():
    changelog = (Path(__file__).parents[1] / "CHANGELOG.md").read_text()
    text = changelog.split("## [Unreleased]", 1)[1].split("\n## [", 1)[0]
    assert not re.search(r"(?<![A-Za-z])missions?(?![A-Za-z])", text, re.I)
