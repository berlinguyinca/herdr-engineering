"""``herdr-eng handoff auto install|uninstall|check``: real files under a temp HOME, real CLI subprocess."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from herdr_engineering import handoff_auto_setup as auto_setup
from herdr_engineering.handoff_auto_setup import HOOK_MARKER, HOOKS, START_COMMAND, STOP_COMMAND

REPO = str(Path(__file__).resolve().parents[1])
LEGACY_COMMAND = ('[ -x "$HOME/.local/bin/herdr-eng" ] && "$HOME/.local/bin/herdr-eng" handoff context-hook claude '
                  '|| true # herdr-handoff-auto')
LEGACY = {"hooks": [{"type": "command", "command": LEGACY_COMMAND}]}
START = {"hooks": [{"type": "command", "command": START_COMMAND}]}
STOP = {"hooks": [{"type": "command", "command": STOP_COMMAND}]}
ALL = {"SubagentStart": [START], "SubagentStop": [STOP]}


def cli(home: Path, *argv: str, env: dict[str, str] | None = None) -> tuple[int, dict]:
    """The hook tests run with the controller switched off globally, so its state (and the real Herdr) stays out of them."""
    code = "import sys; from herdr_engineering import cli; sys.exit(cli.main(sys.argv[1:]))"
    base = {"PATH": "/usr/bin:/bin", "HOME": str(home), "PYTHONPATH": REPO, "HERDR_HANDOFF_AUTO": "0"}
    p = subprocess.run([sys.executable, "-c", code, "handoff", "auto", *argv, "--home", str(home), "--json"], cwd=REPO,
                       env={**base, **(env or {})}, capture_output=True, text=True, timeout=60)
    return p.returncode, json.loads(p.stdout)


def hook_results(out: dict) -> list[dict]:
    return [r for r in out["results"] if r["target"] not in ("controller", "side pane") and not r["target"].startswith("herdr integration")]


def settings_path(home: Path) -> Path:
    return home / ".claude/settings.json"


def action(out: dict) -> str:
    """The single action all hook items share (fails if they differ)."""
    actions = {r["action"] for r in hook_results(out)}
    assert len(hook_results(out)) in (1, 2, 3) and len(actions) == 1, out
    return actions.pop()


def actions(out: dict) -> list[str]:
    return [r["action"] for r in hook_results(out)]


def test_command_matches_documented_snippet() -> None:
    assert HOOK_MARKER == "herdr-handoff-auto"
    assert START_COMMAND == ('[ -x "$HOME/.local/bin/herdr-eng" ] && "$HOME/.local/bin/herdr-eng" handoff subagent-hook start '
                             '|| true # herdr-handoff-auto')
    assert STOP_COMMAND == START_COMMAND.replace("hook start", "hook stop")


def test_install_into_missing_settings(tmp_path: Path) -> None:
    rc, out = cli(tmp_path, "install")
    assert rc == 0 and action(out) == "installed"
    assert json.loads(settings_path(tmp_path).read_text()) == {"hooks": ALL}


def test_install_into_empty_file(tmp_path: Path) -> None:
    settings_path(tmp_path).parent.mkdir(parents=True)
    settings_path(tmp_path).write_text("")
    assert action(cli(tmp_path, "install")[1]) == "installed"
    assert json.loads(settings_path(tmp_path).read_text())["hooks"] == ALL


def test_install_preserves_other_hooks_keys_and_order(tmp_path: Path) -> None:
    other = {"matcher": "x", "hooks": [{"type": "command", "command": "echo hi"}]}
    start = {"model": "opus", "hooks": {"SessionStart": [other], "UserPromptSubmit": [other]}, "env": {"A": "1"}}
    settings_path(tmp_path).parent.mkdir(parents=True)
    settings_path(tmp_path).write_text(json.dumps(start, indent=4) + "\n")
    assert action(cli(tmp_path, "install")[1]) == "installed"
    text = settings_path(tmp_path).read_text()
    data = json.loads(text)
    assert list(data) == ["model", "hooks", "env"]
    assert data["hooks"]["SessionStart"] == [other]
    assert data["hooks"]["UserPromptSubmit"] == [other]
    assert data["hooks"]["SubagentStart"] == [START] and data["hooks"]["SubagentStop"] == [STOP]
    assert data["env"] == {"A": "1"} and text.splitlines()[1].startswith("    \"")


def test_second_install_is_idempotent(tmp_path: Path) -> None:
    cli(tmp_path, "install")
    before = settings_path(tmp_path).read_bytes()
    rc, out = cli(tmp_path, "install")
    assert rc == 0 and action(out) == "unchanged"
    assert settings_path(tmp_path).read_bytes() == before


def test_hand_added_identical_entry_not_duplicated(tmp_path: Path) -> None:
    settings_path(tmp_path).parent.mkdir(parents=True)
    raw = json.dumps({"hooks": ALL}, indent=2) + "\n"
    settings_path(tmp_path).write_text(raw)
    assert action(cli(tmp_path, "install")[1]) == "unchanged"
    assert settings_path(tmp_path).read_text() == raw


def test_marked_entry_with_other_command_is_preserved(tmp_path: Path) -> None:
    custom = {"hooks": [{"type": "command", "command": f"my-own-thing # {HOOK_MARKER}"}]}
    settings_path(tmp_path).parent.mkdir(parents=True)
    raw = json.dumps({"hooks": {"SubagentStart": [custom], "SubagentStop": [custom]}}) + "\n"
    settings_path(tmp_path).write_text(raw)
    assert action(cli(tmp_path, "install")[1]) == "preserved"
    assert settings_path(tmp_path).read_text() == raw


def test_uninstall_removes_only_marked_entry(tmp_path: Path) -> None:
    other = {"hooks": [{"type": "command", "command": "echo hi"}]}
    settings_path(tmp_path).parent.mkdir(parents=True)
    settings_path(tmp_path).write_text(json.dumps({"model": "m", "hooks": {"UserPromptSubmit": [other, LEGACY], "SubagentStart": [START], "SubagentStop": [other, STOP], "Stop": [other]}}, indent=2))
    rc, out = cli(tmp_path, "uninstall")
    assert rc == 0 and action(out) == "removed" and len(out["results"]) == 3
    assert json.loads(settings_path(tmp_path).read_text()) == {"model": "m", "hooks": {"UserPromptSubmit": [other], "SubagentStop": [other], "Stop": [other]}}
    assert action(cli(tmp_path, "uninstall")[1]) == "unchanged"


def test_uninstall_drops_empty_containers(tmp_path: Path) -> None:
    cli(tmp_path, "install")
    assert action(cli(tmp_path, "uninstall")[1]) == "removed"
    assert json.loads(settings_path(tmp_path).read_text()) == {}


def test_invalid_json_is_refused_and_untouched(tmp_path: Path) -> None:
    settings_path(tmp_path).parent.mkdir(parents=True)
    raw = b'{"hooks": {oops'
    settings_path(tmp_path).write_bytes(raw)
    for verb in ("install", "uninstall", "check"):
        rc, out = cli(tmp_path, verb)
        assert rc == 1 and action(out) == "refused"
        assert settings_path(tmp_path).read_bytes() == raw


def test_check_ok_and_missing(tmp_path: Path) -> None:
    rc, out = cli(tmp_path, "check")
    assert rc == 1 and action(out) == "missing"
    cli(tmp_path, "install")
    rc, out = cli(tmp_path, "check")
    assert rc == 0 and action(out) == "ok"


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    assert action(cli(tmp_path, "install", "--dry-run")[1]) == "installed"
    assert not settings_path(tmp_path).exists()


def test_old_install_is_migrated_to_the_two_subagent_entries(tmp_path: Path) -> None:
    settings_path(tmp_path).parent.mkdir(parents=True)
    settings_path(tmp_path).write_text(json.dumps({"hooks": {"UserPromptSubmit": [LEGACY]}}))
    rc, out = cli(tmp_path, "check")
    assert rc == 1 and actions(out) == ["missing", "missing", "stale"]
    assert "herdr-eng handoff auto install" in out["results"][2]["detail"]
    rc, out = cli(tmp_path, "install")
    assert rc == 0 and actions(out) == ["installed", "installed", "removed"]
    assert json.loads(settings_path(tmp_path).read_text()) == {"hooks": ALL}
    assert actions(cli(tmp_path, "check")[1]) == ["ok", "ok"]


def test_check_missing_when_only_one_event_lacks_entry(tmp_path: Path) -> None:
    settings_path(tmp_path).parent.mkdir(parents=True)
    settings_path(tmp_path).write_text(json.dumps({"hooks": {"SubagentStart": [START]}}))
    rc, out = cli(tmp_path, "check")
    assert rc == 1 and actions(out) == ["ok", "missing"]


def test_uninstall_removes_subagent_entries_too(tmp_path: Path) -> None:
    cli(tmp_path, "install")
    assert actions(cli(tmp_path, "uninstall")[1]) == ["removed"] * 2
    assert json.loads(settings_path(tmp_path).read_text()) == {}


# --- install_subagent_hooks: SubagentStart/SubagentStop only, real files under .herdr-test/home/ ---------------------
TEST_HOME = Path(REPO) / ".herdr-test" / "home"


@pytest.fixture
def home():
    shutil.rmtree(TEST_HOME, ignore_errors=True)
    (TEST_HOME / ".claude").mkdir(parents=True)  # Claude Code is present on this host
    yield TEST_HOME
    shutil.rmtree(TEST_HOME, ignore_errors=True)


def test_install_subagent_hooks_writes_start_and_stop_only(home: Path) -> None:
    items = auto_setup.install_subagent_hooks(home)
    assert [i.action for i in items] == ["installed", "installed"]
    assert json.loads(settings_path(home).read_text()) == {"hooks": {"SubagentStart": [START], "SubagentStop": [STOP]}}
    assert [i.action for i in auto_setup.check(home)] == ["ok", "ok"]
    assert {i.action for i in auto_setup.uninstall(home)} == {"removed"}
    assert json.loads(settings_path(home).read_text()) == {}


NO_CLAUDE_PATH = "/nonexistent-herdr-test-bin"


def test_install_subagent_hooks_skips_and_writes_nothing_without_claude_code(tmp_path: Path) -> None:
    items = auto_setup.install_subagent_hooks(tmp_path, path=NO_CLAUDE_PATH)
    assert [i.action for i in items] == ["skipped"]
    assert not (tmp_path / ".claude").exists()


def test_install_subagent_hooks_installs_when_claude_is_on_path(tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "claude"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    assert [i.action for i in auto_setup.install_subagent_hooks(home, path=str(bindir))] == ["installed", "installed"]


@pytest.mark.parametrize("action", ["uninstall", "check"])
def test_cli_subagents_only_is_an_argparse_error_for_other_actions(tmp_path: Path, action: str) -> None:
    code = "import sys; from herdr_engineering import cli; sys.exit(cli.main(sys.argv[1:]))"
    p = subprocess.run([sys.executable, "-c", code, "handoff", "auto", action, "--subagents-only", "--home", str(tmp_path)], cwd=REPO,
                       env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PYTHONPATH": REPO}, capture_output=True, text=True, timeout=60)
    assert p.returncode == 2 and "--subagents-only" in p.stderr


def test_second_install_is_noop(home: Path) -> None:
    auto_setup.install_subagent_hooks(home)
    before = settings_path(home).read_bytes()
    assert [i.action for i in auto_setup.install_subagent_hooks(home)] == ["unchanged", "unchanged"]
    assert settings_path(home).read_bytes() == before


def test_foreign_hooks_untouched(home: Path) -> None:
    other = {"matcher": "x", "hooks": [{"type": "command", "command": "echo hi"}]}
    settings_path(home).parent.mkdir(parents=True, exist_ok=True)
    settings_path(home).write_text(json.dumps({"model": "m", "hooks": {"SubagentStart": [other], "Stop": [other]}}, indent=2))
    auto_setup.install_subagent_hooks(home)
    data = json.loads(settings_path(home).read_text())
    assert data["model"] == "m" and data["hooks"]["Stop"] == [other]
    assert data["hooks"]["SubagentStart"] == [other, START] and data["hooks"]["SubagentStop"] == [STOP]
    assert "UserPromptSubmit" not in data["hooks"]


def test_invalid_json_not_rewritten(home: Path) -> None:
    settings_path(home).parent.mkdir(parents=True, exist_ok=True)
    raw = b'{"hooks": {oops'
    settings_path(home).write_bytes(raw)
    assert [i.action for i in auto_setup.install_subagent_hooks(home)] == ["refused"]
    assert settings_path(home).read_bytes() == raw


def test_cli_subagents_only_installs_just_the_two_hooks(home: Path) -> None:
    rc, out = cli(home, "install", "--subagents-only")
    assert rc == 0 and actions(out) == ["installed", "installed"]
    assert set(json.loads(settings_path(home).read_text())["hooks"]) == {"SubagentStart", "SubagentStop"}


def _installed_command(home: Path, event: str) -> str:
    return json.loads(settings_path(home).read_text())["hooks"][event][0]["hooks"][0]["command"]


def _run_hook(home: Path, event: str, payload: str, state: Path, bin_exists: bool) -> subprocess.CompletedProcess:
    bindir = home / ".local/bin"
    bindir.mkdir(parents=True, exist_ok=True)
    wrapper = bindir / "herdr-eng"
    if bin_exists:
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" -c "import sys; from herdr_engineering import cli; sys.exit(cli.main(sys.argv[1:]))" "$@"\n')
        wrapper.chmod(0o755)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "PYTHONPATH": REPO, "HERDR_PANE_ID": "w1:p1", "HERDR_ENGINEERING_STATE": str(state)}
    return subprocess.run(["sh", "-c", _installed_command(home, event)], input=payload, env=env, capture_output=True, text=True, timeout=60)


def test_installed_start_hook_registers_agent(home: Path) -> None:
    auto_setup.install_subagent_hooks(home)
    state = home / "state"
    payload = json.dumps({"agent_id": "a1", "agent_type": "general-purpose"})
    done = _run_hook(home, "SubagentStart", payload, state, bin_exists=True)
    assert done.returncode == 0 and done.stdout == "" and done.stderr == ""
    assert (state / "subagents" / "w1:p1" / "a1").is_file()
    done = _run_hook(home, "SubagentStop", payload, state, bin_exists=True)
    assert done.returncode == 0 and not (state / "subagents" / "w1:p1" / "a1").exists()


def test_installed_hooks_exit_zero_silently_when_binary_is_missing(home: Path) -> None:
    auto_setup.install_subagent_hooks(home)
    for event in ("SubagentStart", "SubagentStop"):
        done = _run_hook(home, event, "{}", home / "state", bin_exists=False)
        assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
        assert not (home / "state").exists()


def test_install_sh_has_the_subagent_hooks_step() -> None:
    script = (Path(REPO) / "scripts/install.sh").read_text()
    assert 'WITH_SUBAGENT_HOOKS="${HERDR_INSTALL_SUBAGENT_HOOKS:-1}"' in script
    assert "--no-subagent-hooks) WITH_SUBAGENT_HOOKS=0" in script
    assert "handoff auto install --subagents-only" in script
    assert subprocess.run(["bash", "-n", str(Path(REPO) / "scripts/install.sh")]).returncode == 0


# --- retiring the 50% context reminder hook (UserPromptSubmit, `handoff context-hook`) ------------------------------
def test_hooks_map_has_only_subagent_events() -> None:
    assert set(HOOKS) == {"SubagentStart", "SubagentStop"}
    assert not hasattr(auto_setup, "HOOK_EVENT") and not hasattr(auto_setup, "HOOK_COMMAND")


def test_install_removes_legacy_userpromptsubmit_hook(tmp_path: Path) -> None:
    foreign = {"matcher": "x", "hooks": [{"type": "command", "command": "echo hi"}]}
    settings_path(tmp_path).parent.mkdir(parents=True)
    settings_path(tmp_path).write_text(json.dumps({"model": "m", "hooks": {"UserPromptSubmit": [LEGACY, foreign]}}, indent=2))
    rc, out = cli(tmp_path, "install")
    assert rc == 0 and actions(out) == ["installed", "installed", "removed"]
    assert json.loads(settings_path(tmp_path).read_text()) == {"model": "m", "hooks": {"UserPromptSubmit": [foreign], **ALL}}
    backup = tmp_path / ".local/share/herdr-engineering/handoff/backups/settings.json.bak"
    assert json.loads(backup.read_text())["hooks"]["UserPromptSubmit"] == [LEGACY, foreign]


def test_legacy_migration_is_idempotent_and_writes_no_second_backup(tmp_path: Path) -> None:
    settings_path(tmp_path).parent.mkdir(parents=True)
    settings_path(tmp_path).write_text(json.dumps({"hooks": {"UserPromptSubmit": [LEGACY]}}))
    cli(tmp_path, "install")
    before = settings_path(tmp_path).read_bytes()
    backups = tmp_path / ".local/share/herdr-engineering/handoff/backups"
    seen = sorted(p.name for p in backups.iterdir())
    rc, out = cli(tmp_path, "install")
    assert rc == 0 and action(out) == "unchanged"
    assert settings_path(tmp_path).read_bytes() == before and sorted(p.name for p in backups.iterdir()) == seen


def test_legacy_removal_touches_only_the_marked_context_hook_command(tmp_path: Path) -> None:
    hand_edited = {"hooks": [{"type": "command", "command": "my-reminder # herdr-handoff-auto"}]}
    unmarked = {"hooks": [{"type": "command", "command": "herdr-eng handoff context-hook claude"}]}
    mixed = {"hooks": [{"type": "command", "command": "echo keep"}, {"type": "command", "command": LEGACY_COMMAND}]}
    settings_path(tmp_path).parent.mkdir(parents=True)
    settings_path(tmp_path).write_text(json.dumps({"hooks": {"UserPromptSubmit": [hand_edited, unmarked, mixed]}}))
    cli(tmp_path, "install")
    kept = [hand_edited, unmarked, {"hooks": [{"type": "command", "command": "echo keep"}]}]
    assert json.loads(settings_path(tmp_path).read_text())["hooks"]["UserPromptSubmit"] == kept
    assert cli(tmp_path, "check")[0] == 0


def test_subagents_only_install_also_removes_the_legacy_hook(home: Path) -> None:
    settings_path(home).write_text(json.dumps({"hooks": {"UserPromptSubmit": [LEGACY]}}))
    assert [i.action for i in auto_setup.install_subagent_hooks(home)] == ["installed", "installed", "removed"]
    assert json.loads(settings_path(home).read_text()) == {"hooks": ALL}


def test_legacy_removal_is_not_run_by_import_or_dry_run(tmp_path: Path) -> None:
    settings_path(tmp_path).parent.mkdir(parents=True)
    raw = json.dumps({"hooks": {"UserPromptSubmit": [LEGACY]}})
    settings_path(tmp_path).write_text(raw)
    assert "removed" in actions(cli(tmp_path, "install", "--dry-run")[1])
    assert settings_path(tmp_path).read_text() == raw


# --- the controller and side pane items of `check` -------------------------------------------------------------------
NO_HERDR = {"HERDR_BIN": "/nonexistent/herdr", "HERDR_HANDOFF_AUTO": "1"}


def _items(out: dict) -> dict[str, dict]:
    return {r["target"]: r for r in out["results"] if r["target"] in ("controller", "side pane")}


def test_check_fails_with_the_fix_when_no_controller_is_linked_or_running(tmp_path: Path) -> None:
    cli(tmp_path, "install")
    rc, out = cli(tmp_path, "check", env={**NO_HERDR, "HERDR_ENGINEERING_STATE": str(tmp_path / "st")})
    items = _items(out)
    assert rc == 1 and items["controller"]["action"] == "missing"
    assert "herdr-eng handoff controller link" in items["controller"]["detail"]
    assert "herdr-eng handoff controller run" in items["controller"]["detail"] or "herdr-eng handoff controller link" in items["controller"]["detail"]
    assert items["side pane"]["action"] == "skipped"
    assert actions(out) == ["ok", "ok"]


def test_check_passes_when_the_controller_is_switched_off_on_purpose(tmp_path: Path) -> None:
    cli(tmp_path, "install")
    rc, out = cli(tmp_path, "check", env={**NO_HERDR, "HERDR_HANDOFF_AUTO": "0"})
    assert rc == 0 and _items(out)["controller"]["action"] == "ok" and "switched off" in _items(out)["controller"]["detail"]


def test_check_passes_while_a_controller_holds_the_lock(tmp_path: Path) -> None:
    from herdr_engineering.handoff_controller.run import ControllerLock
    cli(tmp_path, "install")
    lock = ControllerLock(tmp_path / "st")
    assert lock.acquire()
    try:
        rc, out = cli(tmp_path, "check", env={**NO_HERDR, "HERDR_ENGINEERING_STATE": str(tmp_path / "st")})
    finally:
        lock.release()
    assert rc == 0 and _items(out)["controller"]["action"] == "ok" and "running" in _items(out)["controller"]["detail"]


def test_controller_link_without_herdr_is_skipped_and_writes_nothing(tmp_path: Path) -> None:
    code = "import sys; from herdr_engineering import cli; sys.exit(cli.main(sys.argv[1:]))"
    done = subprocess.run([sys.executable, "-c", code, "handoff", "controller", "link", "--herdr-bin", "/nonexistent/herdr",
                           "--herdr-eng", "/abs/herdr-eng"], cwd=REPO, capture_output=True, text=True, timeout=60,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PYTHONPATH": REPO})
    assert done.returncode == 0 and "skipped" in done.stdout and "not installed" in done.stdout
    assert not (tmp_path / ".local").exists()


def test_install_sh_links_the_handoff_plugins_with_an_opt_out() -> None:
    script = (Path(REPO) / "scripts/install.sh").read_text()
    assert 'WITH_HANDOFF_PLUGINS="${HERDR_INSTALL_HANDOFF_PLUGINS:-1}"' in script
    assert "--no-handoff-plugins) WITH_HANDOFF_PLUGINS=0" in script
    link = script.index("handoff controller link")
    assert script.index("handoff auto install --subagents-only") < link           # after the hook steps
    assert '--herdr-eng "$VENV/bin/herdr-eng"' in script                           # the absolute path the plugins run
    assert '--stable-link "$LINK_DIR/herdr-eng"' in script and "--editable" in script  # the stable entry point, and the checkout says so
    after = script[link:script.index("# --- 7d.")]
    assert "next Herdr start" in after and "herdr-eng handoff controller run" in after  # said right after linking
    assert script.rindex("handoff auto check") > link                              # the end prints the controller check
    assert "--no-handoff-plugins" in subprocess.run(["bash", str(Path(REPO) / "scripts/install.sh"), "--help"], capture_output=True,
                                                    text=True, timeout=30, env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"}).stdout
    assert subprocess.run(["bash", "-n", str(Path(REPO) / "scripts/install.sh")]).returncode == 0
