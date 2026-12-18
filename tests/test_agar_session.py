# ruff: noqa: F811
"""agar-session: two panes of one agent act under two AGAR sessions, against a REAL AGAR server (same fixture as agar-badge).

The harness is a tiny program that does what a harness does with its MCP config: sends `Authorization: Bearer
${AGAR_SESSION_TOKEN:-<parent>}` to AGAR's real `whoami`. No mocks.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from herdr_engineering import agar_badge, agar_session
from tests.test_agar_badge import Agar, agar  # noqa: F401  (the real-server fixture)

WHOAMI = (
    "import json, os, sys, urllib.request\n"
    "tok = os.environ.get('AGAR_SESSION_TOKEN') or sys.argv[2]\n"
    "r = urllib.request.Request(sys.argv[1] + '/api/v1/whoami', headers={'Authorization': 'Bearer ' + tok})\n"
    "w = json.load(urllib.request.urlopen(r))\n"
    "print(json.dumps({'sid': w['token']['agent_session_id'], 'label': w['token']['label'], 'agent': w['agent']['name'],\n"
    "                  'session_token': os.environ.get('AGAR_SESSION_TOKEN')}))\n"
)


def write_home(home: Path, agar: Agar, agent: str = "owner-pi") -> None:
    (home / ".pi" / "agent").mkdir(parents=True, exist_ok=True)
    (home / ".pi" / "agent" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"agar": {"url": agar.url + "/mcp", "headers": {"Authorization": "Bearer " + agar.tokens[agent]}}}}))


def wrapped(tmp_path: Path, agar: Agar, pane: str, extra_env: dict[str, str] | None = None, *, enabled: bool = False) -> dict:
    script = tmp_path / "whoami.py"
    script.write_text(WHOAMI)
    home = tmp_path / "home"
    write_home(home, agar)
    if enabled:  # rollout step 1 already ran: the config carries ${AGAR_SESSION_TOKEN:-<parent>}
        assert agar_session.enable(home, ["pi"], write=True) == {"pi": "changed"}
    exe = tmp_path / "pi"  # basename picks the harness; a script standing in for the binary
    exe.write_text(f"#!{sys.executable}\nimport runpy, sys\nsys.argv = [sys.argv[0]] + sys.argv[1:]\nrunpy.run_path({str(script)!r}, run_name='__main__')\n")
    exe.chmod(0o755)
    env = {**os.environ, "HERDR_PANE_ID": pane, **(extra_env or {})}
    env.pop("AGAR_SESSION_TOKEN", None)
    out = subprocess.run([sys.executable, "-c", "import sys; from herdr_engineering.cli import main; sys.exit(main(sys.argv[1:]))",
                          "agar-session", "run", "--home", str(home), "--", str(exe), agar.url, agar.tokens["owner-pi"]],
                         env={**env, "PYTHONPATH": str(Path(__file__).parents[1])}, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert agar.tokens["owner-pi"] not in out.stdout + out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_two_panes_of_one_agent_get_distinct_sessions(agar: Agar, tmp_path: Path) -> None:
    a = wrapped(tmp_path, agar, "w1-1")
    b = wrapped(tmp_path, agar, "w1-2")
    assert a["agent"] == b["agent"] == "owner-pi"
    assert a["sid"] and b["sid"] and a["sid"] != b["sid"]
    assert (a["label"], b["label"]) == ("session:herdr-w1-1", "session:herdr-w1-2")


def test_the_unwrapped_pane_still_uses_the_parent_token(agar: Agar, tmp_path: Path) -> None:
    assert wrapped(tmp_path, agar, "w1-9", {"AGAR_SESSIONS": "0"})["sid"] is None  # opted out
    assert wrapped(tmp_path, agar, "")["sid"] is None  # not in a herdr pane


def test_session_is_revoked_when_the_harness_exits(agar: Agar, tmp_path: Path) -> None:
    session = agar_session.attach(agar.url, agar.tokens["owner-pi"], "herdr-x")
    assert agar_badge.fetch_identity(agar.url, session.token).session_id == session.session_id
    agar_session.renew(session, 600)
    agar_session.revoke(session)
    with pytest.raises(agar_badge.AgarError):
        agar_badge.fetch_identity(agar.url, session.token)
    with pytest.raises(agar_session.SessionError):
        agar_session.attach(agar.url, session.token, "nested")  # T-5: a session cannot attach


def test_wrapper_revokes_and_badge_sees_the_session_env(agar: Agar, tmp_path: Path) -> None:
    got = wrapped(tmp_path, agar, "w2-1")
    assert got["sid"] and got["session_token"]
    with pytest.raises(agar_badge.AgarError):  # the wrapper revoked it when the harness exited
        agar_badge.fetch_identity(agar.url, got["session_token"])
    # the same label attached again is a NEW session (attach is not idempotent per label, agar#311)
    assert wrapped(tmp_path, agar, "w2-1")["sid"] != got["sid"]


def test_attach_failure_falls_back_to_the_parent_token(agar: Agar, tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".pi" / "agent").mkdir(parents=True)
    (home / ".pi" / "agent" / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"agar": {"url": "http://127.0.0.1:9/mcp", "headers": {"Authorization": "Bearer agr_parent"}}}}))
    code = agar_session.run_wrapped([sys.executable, "-c", "import os,sys; sys.exit(0 if 'AGAR_SESSION_TOKEN' not in os.environ else 3)"],
                                    harness="pi", home=home, env={**os.environ, "HERDR_PANE_ID": "p"}, lease_s=60, renew_every_s=30)
    assert code == 0


def test_exit_code_is_passed_through_and_no_pane_means_no_session(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k not in ("HERDR_PANE_ID", "AGAR_SESSION_TOKEN")}
    code = agar_session.run_wrapped([sys.executable, "-c", "raise SystemExit(7)"], harness="pi", home=tmp_path, env=env,
                                    lease_s=60, renew_every_s=30)
    assert code == 7
    assert agar_session.should_attach(env) == "no-pane"
    assert agar_session.should_attach({**env, "HERDR_PANE_ID": "p", "AGAR_SESSION_TOKEN": "x"}) == "inherited"
    assert agar_session.should_attach({**env, "HERDR_PANE_ID": "p", "AGAR_SESSIONS": "0"}) == "disabled"
    assert agar_session.should_attach({**env, "HERDR_PANE_ID": "p"}) is None


def test_codex_gets_the_env_header_override_before_its_subcommand() -> None:
    assert agar_session.harness_argv("codex", ["codex", "exec", "x"]) == ["codex", "-c", agar_session.CODEX_OVERRIDE, "exec", "x"]
    assert agar_session.harness_argv("pi", ["pi", "-p"]) == ["pi", "-p"]


def test_pane_label_matches_the_attach_charset() -> None:
    assert agar_session.pane_label("w1:2 p/3", "pi") == "herdr-w1-2-p/3"


def test_enable_rewrites_pi_and_claude_keeping_the_parent_as_fallback(tmp_path: Path) -> None:
    (tmp_path / ".pi" / "agent").mkdir(parents=True)
    (tmp_path / ".pi" / "agent" / "mcp.json").write_text(json.dumps({"mcpServers": {"agar": {"url": "u/mcp", "headers": {"Authorization": "Bearer agr_p-1"}}}}))
    (tmp_path / ".claude.json").write_text(json.dumps({"x": 1, "mcpServers": {"agar": {"type": "http", "url": "u/mcp", "headers": {"Authorization": "Bearer agr_c-1"}}}}))
    assert agar_session.enable(tmp_path, ["pi", "claude", "codex"], write=False) == {"pi": "changed", "claude": "changed", "codex": "wrapper-only (no config edit)"}
    assert "AGAR_SESSION_TOKEN" not in (tmp_path / ".claude.json").read_text()
    agar_session.enable(tmp_path, ["pi", "claude"], write=True)
    pi = json.loads((tmp_path / ".pi" / "agent" / "mcp.json").read_text())["mcpServers"]["agar"]["headers"]["Authorization"]
    cl = json.loads((tmp_path / ".claude.json").read_text())
    assert pi == '!echo "Bearer ${AGAR_SESSION_TOKEN:-agr_p-1}"' and cl["mcpServers"]["agar"]["headers"]["Authorization"] == "Bearer ${AGAR_SESSION_TOKEN:-agr_c-1}" and cl["x"] == 1
    assert (tmp_path / ".claude.json.bak-agar-sessions").exists()
    assert agar_session.enable(tmp_path, ["pi", "claude"], write=True) == {"pi": "unchanged", "claude": "unchanged"}


def test_enable_refuses_a_token_that_is_unsafe_inside_a_shell_command(tmp_path: Path) -> None:
    (tmp_path / ".pi" / "agent").mkdir(parents=True)
    (tmp_path / ".pi" / "agent" / "mcp.json").write_text(json.dumps({"mcpServers": {"agar": {"url": "u", "headers": {"Authorization": 'Bearer a"; rm -rf ~; "'}}}}))
    assert agar_session.enable(tmp_path, ["pi"], write=True) == {"pi": "no-token"}


def test_shims_resolve_the_real_binary_and_skip_the_wrapper_outside_a_pane(tmp_path: Path) -> None:
    shims, real = tmp_path / "shims", tmp_path / "real"
    real.mkdir()
    (real / "pi").write_text("#!/bin/sh\necho real-pi \"$@\"\n")
    (real / "pi").chmod(0o755)
    agar_session.write_shims(shims, "false")  # `false` as herdr-eng: any call through the wrapper would fail the test
    assert stat.S_IMODE((shims / "pi").stat().st_mode) == 0o755
    env = {"PATH": f"{shims}:{real}:/usr/bin:/bin"}
    out = subprocess.run([str(shims / "pi"), "a", "b"], env=env, capture_output=True, text=True)
    assert out.stdout == "real-pi a b\n"
    inside = subprocess.run([str(shims / "pi"), "a"], env={**env, "HERDR_PANE_ID": "p"}, capture_output=True, text=True)
    assert inside.returncode == 1  # went through `herdr-eng agar-session run` (stand-in `false`)


def test_after_enable_the_wrapper_still_finds_the_parent_and_attaches(agar: Agar, tmp_path: Path) -> None:
    """Rollout order from docs/agar-pane-sessions.md: `enable --write`, then the wrapper. The rewritten config must still
    yield the parent token (for the wrapper's attach and for the badge of an unwrapped pane)."""
    got = wrapped(tmp_path, agar, "w3-1", enabled=True)
    assert got["sid"] and got["label"] == "session:herdr-w3-1"
    cred = agar_badge.config_credential("pi", tmp_path / "home")
    assert cred is not None and cred.token == agar.tokens["owner-pi"]


def test_config_credential_reads_the_enabled_header_forms(tmp_path: Path) -> None:
    (tmp_path / ".pi" / "agent").mkdir(parents=True)
    (tmp_path / ".pi" / "agent" / "mcp.json").write_text(json.dumps({"mcpServers": {"agar": {"url": "https://a.example/mcp", "headers": {"Authorization": "Bearer agr_p-1"}}}}))
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"agar": {"type": "http", "url": "https://a.example/mcp", "headers": {"Authorization": "Bearer agr_c-1"}}}}))
    agar_session.enable(tmp_path, ["pi", "claude"], write=True)
    assert [agar_badge.config_credential(h, tmp_path).token for h in ("pi", "claude")] == ["agr_p-1", "agr_c-1"]


def test_shim_opt_out_accepts_every_value_the_wrapper_accepts(tmp_path: Path) -> None:
    shims, real = tmp_path / "shims", tmp_path / "real"
    real.mkdir()
    (real / "pi").write_text("#!/bin/sh\necho real-pi\n")
    (real / "pi").chmod(0o755)
    eng = tmp_path / "with space" / "herdr-eng"  # stand-in that shows the argv it got
    eng.parent.mkdir()
    eng.write_text('#!/bin/sh\necho eng "$@"\n')
    eng.chmod(0o755)
    agar_session.write_shims(shims, str(eng))
    for off in ("0", "off", "False", "NO"):
        out = subprocess.run([str(shims / "pi")], env={"PATH": f"{shims}:{real}:/usr/bin:/bin", "HERDR_PANE_ID": "p", "AGAR_SESSIONS": off},
                             capture_output=True, text=True)
        assert out.stdout == "real-pi\n", (off, out.stderr)
    inside = subprocess.run([str(shims / "pi")], env={"PATH": f"{shims}:{real}:/usr/bin:/bin", "HERDR_PANE_ID": "p"}, capture_output=True, text=True)
    assert inside.stdout == f"eng agar-session run --harness pi -- {real / 'pi'}\n", inside.stderr  # quoted path: one word
