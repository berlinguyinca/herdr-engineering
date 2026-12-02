from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from herdr_engineering.ship import reviewer

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy/ci-review/always-on-review.py"
BCFG = {"wrapper": ["nice", "-n", "5"], "command": "claude", "max_turns": 7}


def _load_script():
    spec = importlib.util.spec_from_file_location("always_on_review_for_ship_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["always_on_review_for_ship_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_ship_and_server_build_the_same_argv():
    script = _load_script()
    assert script.claude_argv(BCFG, "opus", "SYS") == reviewer.claude_argv(
        BCFG["command"], BCFG["wrapper"], "opus", "SYS", 7
    )


def test_server_script_shares_the_schema_and_usage_limit_objects():
    script = _load_script()
    assert script.VERDICT_SCHEMA == reviewer.VERDICT_SCHEMA
    assert script.CATEGORIES == reviewer.CATEGORIES
    assert script.SEVERITIES == reviewer.SEVERITIES
    assert script.USAGE_LIMIT_RE is reviewer.USAGE_LIMIT_RE
    assert script.CHILD_ENV_KEYS == reviewer.CHILD_ENV_KEYS


def test_argv_is_read_only():
    argv = reviewer.claude_argv("claude", [], "opus", "SYS", 3)
    assert argv[0] == "claude"
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert argv[argv.index("--max-turns") + 1] == "3"
    assert argv[argv.index("--append-system-prompt") + 1] == "SYS"
    assert json.loads(argv[argv.index("--json-schema") + 1]) == reviewer.VERDICT_SCHEMA
    start = argv.index("--disallowedTools") + 1
    end = next(i for i in range(start, len(argv)) if argv[i].startswith("--"))
    disallowed = argv[start:end]
    assert {"Edit", "Write", "WebFetch"} <= set(disallowed)
    rest = argv[:start] + argv[end:]
    assert "Bash" not in rest and "Edit" not in rest


def test_wrapper_precedes_the_command():
    argv = reviewer.claude_argv("claude", ["nice", "-n", "5"], "m", "s", 1)
    assert argv[:4] == ["nice", "-n", "5", "claude"]


def test_usage_limit_is_recognised_in_stdout_or_stderr_of_a_failed_run():
    msg = "You've hit your weekly limit"
    assert reviewer.is_usage_limit(1, msg, "")
    assert reviewer.is_usage_limit(1, "", "Usage limit reached")
    assert not reviewer.is_usage_limit(1, "boom", "crash")
    assert not reviewer.is_usage_limit(0, msg, "")
