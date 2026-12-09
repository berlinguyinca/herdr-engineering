"""``panes --install-keys`` merged into copies of a herdr config (never the real one)."""
from __future__ import annotations

import tomllib
from pathlib import Path

from herdr_engineering import pane_finder_keys as keys

DEFAULTS = '# help = "prefix+?"\n# zoom = "prefix+z"\n# focus_pane_right = "prefix+l"\n'


def cmds(text):
    return {c["key"]: c for c in tomllib.loads(text).get("keys", {}).get("command", [])}


def test_merge_into_an_empty_config_adds_popup_and_pane_bindings():
    new, chosen = keys.merge("", DEFAULTS, "/bin/herdr-eng")
    assert chosen == {"popup": "prefix+f", "pane": "prefix+shift+f"}
    c = cmds(new)
    assert c["prefix+f"]["type"] == "popup" and c["prefix+f"]["width"] == "90%" and c["prefix+f"]["command"].endswith("panes --popup")
    assert c["prefix+shift+f"]["type"] == "pane" and c["prefix+shift+f"]["command"] == "/bin/herdr-eng panes"


def test_merge_is_idempotent_and_keeps_everything_else():
    user = '[ui]\ntheme = "x"\n\n[keys]\nprefix = "ctrl+a"\n\n[[keys.command]]\nkey = "prefix+alt+g"\ntype = "popup"\ncommand = "lazygit"\n'
    once, _ = keys.merge(user, DEFAULTS, "/bin/herdr-eng")
    twice, chosen = keys.merge(once, DEFAULTS, "/bin/herdr-eng")
    assert once == twice and chosen["popup"] == "prefix+f"
    assert user in once and cmds(once)["prefix+alt+g"]["command"] == "lazygit"
    assert once.count(keys.BEGIN) == 1


def test_a_changed_executable_replaces_the_block_in_place():
    first, _ = keys.merge("# top\n", DEFAULTS, "/old/herdr-eng")
    second, _ = keys.merge(first + "\n[ui]\nx = 1\n", DEFAULTS, "/new/herdr-eng")
    assert "/old/" not in second and "/new/herdr-eng panes" in second and second.index("# top") < second.index(keys.BEGIN) < second.index("[ui]")


def test_taken_keys_are_never_clobbered_a_free_one_is_chosen():
    user = '[keys]\nzoom = "prefix+f"\n\n[[keys.command]]\nkey = "prefix+shift+f"\ntype = "shell"\ncommand = "x"\n'
    new, chosen = keys.merge(user, DEFAULTS, "herdr-eng")
    assert chosen == {"popup": "prefix+alt+f", "pane": "prefix+alt+shift+f"}
    assert cmds(new)["prefix+shift+f"]["command"] == "x"
    new, chosen = keys.merge("", '# thing = "prefix+f"\n', "herdr-eng")           # a herdr default counts as bound
    assert chosen["popup"] == "prefix+alt+f"


def test_install_backs_up_writes_atomically_and_dry_run_changes_nothing(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[ui]\ntheme = "x"\n')
    diff, _ = keys.install(cfg, exe="herdr-eng", dry_run=True, reload=False, herdr="/nonexistent-herdr")
    assert "+key = " in diff and cfg.read_text() == '[ui]\ntheme = "x"\n'
    assert not [p for p in tmp_path.iterdir() if ".bak" in p.name]
    keys.install(cfg, exe="herdr-eng", reload=False, herdr="/nonexistent-herdr")
    backups = [p for p in tmp_path.iterdir() if ".bak" in p.name]
    assert len(backups) == 1 and backups[0].read_text() == '[ui]\ntheme = "x"\n'
    assert "prefix+f" in cmds(cfg.read_text()) and not [p for p in tmp_path.iterdir() if p.name.startswith(".tmp")]
    diff, _ = keys.install(cfg, exe="herdr-eng", reload=False, herdr="/nonexistent-herdr")
    assert diff == "" and len([p for p in tmp_path.iterdir() if ".bak" in p.name]) == 1       # second run: no change, no new backup


def test_install_creates_a_missing_config(tmp_path):
    cfg = tmp_path / "sub" / "config.toml"
    keys.install(cfg, exe="herdr-eng", reload=False, herdr="/nonexistent-herdr")
    assert set(cmds(cfg.read_text())) == {"prefix+f", "prefix+shift+f"}
    assert isinstance(Path(cfg).stat().st_mode, int)
