from __future__ import annotations

import json

from herdr_engineering.ship import reviewer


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


def test_child_env_keeps_the_user_name_and_drops_secrets(monkeypatch):
    """Claude Code on macOS looks up the logged-in account's keychain credential by USER; secrets never pass."""
    monkeypatch.setenv("USER", "someone")
    monkeypatch.setenv("LOGNAME", "someone")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-pass")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-should-not-pass")
    env = reviewer.child_env()
    assert env["USER"] == "someone" and env["LOGNAME"] == "someone"
    assert "ANTHROPIC_API_KEY" not in env and "GITHUB_TOKEN" not in env
