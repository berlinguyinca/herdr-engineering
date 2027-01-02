"""Require aggregate executable statement, branch and function coverage of the native gateway."""

import json
import sys
from configparser import ConfigParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main(report: Path) -> int:
    config = ConfigParser()
    config.read(ROOT / ".coveragerc-terminal-gateway")
    expected = {path.removeprefix("*/") for path in config["run"]["include"].split()}
    data = json.loads(report.read_text())
    measured = data["files"]
    if len(expected) < 27 or expected != set(measured) or not data["meta"]["branch_coverage"]:
        print("Incomplete terminal gateway coverage. Check the source list and branch tracing.")
        return 1
    summaries = [file["summary"] for file in measured.values()]
    functions = [
        item["summary"]
        for file in measured.values()
        for name, item in file["functions"].items()
        if name
    ]
    # coverage.py counts Python statements on executable source lines.
    totals = {
        "executable lines (statements)": (
            sum(s["covered_lines"] for s in summaries),
            sum(s["num_statements"] for s in summaries),
        ),
        "branches": (
            sum(s["covered_branches"] for s in summaries),
            sum(s["num_branches"] for s in summaries),
        ),
        "functions": (sum(item["covered_lines"] > 0 for item in functions), len(functions)),
    }
    failed = False
    for label, (covered, total) in totals.items():
        print(f"terminal gateway {label}: {covered}/{total} ({covered / max(total, 1):.2%})")
        failed |= total == 0 or covered * 100 < total * 80
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
