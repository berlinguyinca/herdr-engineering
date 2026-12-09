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
    assert chosen == {"popup": "prefix+o", "pane": "prefix+shift+o", "moved": None}
    c = cmds(new)
    assert c["prefix+o"]["type"] == "popup" and c["prefix+o"]["width"] == "90%" and c["prefix+o"]["command"].endswith("panes --popup")
    assert c["prefix+shift+o"]["type"] == "pane" and c["prefix+shift+o"]["command"] == "/bin/herdr-eng panes"


def test_merge_is_idempotent_and_keeps_everything_else():
    user = '[ui]\ntheme = "x"\n\n[keys]\nprefix = "ctrl+a"\n\n[[keys.command]]\nkey = "prefix+alt+g"\ntype = "popup"\ncommand = "lazygit"\n'
    once, _ = keys.merge(user, DEFAULTS, "/bin/herdr-eng")
    twice, chosen = keys.merge(once, DEFAULTS, "/bin/herdr-eng")
    assert once == twice and chosen["popup"] == "prefix+o"
    assert user in once and cmds(once)["prefix+alt+g"]["command"] == "lazygit"
    assert once.count(keys.BEGIN) == 1


def test_a_changed_executable_replaces_the_block_in_place():
    first, _ = keys.merge("# top\n", DEFAULTS, "/old/herdr-eng")
    second, _ = keys.merge(first + "\n[ui]\nx = 1\n", DEFAULTS, "/new/herdr-eng")
    assert "/old/" not in second and "/new/herdr-eng panes" in second and second.index("# top") < second.index(keys.BEGIN) < second.index("[ui]")


def test_taken_keys_are_never_clobbered_a_free_one_is_chosen():
    user = '[keys]\nzoom = "prefix+o"\n\n[[keys.command]]\nkey = "prefix+shift+o"\ntype = "shell"\ncommand = "x"\n'
    new, chosen = keys.merge(user, DEFAULTS, "herdr-eng")
    assert chosen == {"popup": "prefix+f", "pane": "prefix+shift+f", "moved": None}     # the user's own chords: never moved
    assert cmds(new)["prefix+shift+o"]["command"] == "x"
    new, chosen = keys.merge("", '# thing = "prefix+f"\n# other = "prefix+o"\n# third = "prefix+alt+o"\n', "herdr-eng")
    assert chosen["popup"] == "prefix+o" and chosen["moved"] == ("other", "prefix+o", "prefix+ctrl+o")


HERDR_O = DEFAULTS + '# open_notification_target = "prefix+o"\n'


def test_herdr_default_on_prefix_o_is_moved_without_a_keys_table():
    new, chosen = keys.merge('[ui]\ntheme = "x"\n', HERDR_O, "herdr-eng")
    assert chosen["popup"] == "prefix+o" and chosen["moved"] == ("open_notification_target", "prefix+o", "prefix+alt+o")
    data = tomllib.loads(new)
    assert data["keys"]["open_notification_target"] == "prefix+alt+o" and "prefix+o" in cmds(new)
    assert keys.merge(new, HERDR_O, "herdr-eng")[0] == new                              # idempotent


def test_herdr_default_on_prefix_o_is_moved_inside_an_existing_keys_table():
    user = '[keys]\nprefix = "ctrl+a"\n\n[ui]\ntheme = "x"\n'
    new, chosen = keys.merge(user, HERDR_O, "herdr-eng")
    data = tomllib.loads(new)
    assert data["keys"]["prefix"] == "ctrl+a" and data["keys"]["open_notification_target"] == "prefix+alt+o"
    assert new.count("open_notification_target") == 1 and keys.merge(new, HERDR_O, "herdr-eng")[0] == new
    assert keys.strip_block(new).rstrip() + "\n" == user                                                # everything we added is marked


def test_an_action_the_user_rebound_keeps_prefix_o_free_without_moving_it():
    user = '[keys]\nopen_notification_target = "prefix+n"\n'
    new, chosen = keys.merge(user, HERDR_O, "herdr-eng")
    # herdr's default chord list still lists prefix+o, so it is treated as taken; nothing of the user's is rewritten
    assert chosen["moved"] is None and tomllib.loads(new)["keys"]["open_notification_target"] == "prefix+n"


def test_install_backs_up_writes_atomically_and_dry_run_changes_nothing(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[ui]\ntheme = "x"\n')
    diff, _ = keys.install(cfg, exe="herdr-eng", dry_run=True, reload=False, herdr="/nonexistent-herdr")
    assert "+key = " in diff and cfg.read_text() == '[ui]\ntheme = "x"\n'
    assert not [p for p in tmp_path.iterdir() if ".bak" in p.name]
    keys.install(cfg, exe="herdr-eng", reload=False, herdr="/nonexistent-herdr")
    backups = [p for p in tmp_path.iterdir() if ".bak" in p.name]
    assert len(backups) == 1 and backups[0].read_text() == '[ui]\ntheme = "x"\n'
    assert "prefix+o" in cmds(cfg.read_text()) and not [p for p in tmp_path.iterdir() if p.name.startswith(".tmp")]
    diff, _ = keys.install(cfg, exe="herdr-eng", reload=False, herdr="/nonexistent-herdr")
    assert diff == "" and len([p for p in tmp_path.iterdir() if ".bak" in p.name]) == 1       # second run: no change, no new backup


def test_install_creates_a_missing_config(tmp_path):
    cfg = tmp_path / "sub" / "config.toml"
    keys.install(cfg, exe="herdr-eng", reload=False, herdr="/nonexistent-herdr")
    assert set(cmds(cfg.read_text())) == {"prefix+o", "prefix+shift+o"}
    assert isinstance(Path(cfg).stat().st_mode, int)
