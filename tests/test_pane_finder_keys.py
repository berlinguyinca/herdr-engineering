"""``panes --install-keys`` merged into copies of a herdr config (never the real one)."""
from __future__ import annotations

import os
import shutil
import stat
import tomllib

import pytest

from herdr_engineering import pane_finder_keys as keys

HERDR = shutil.which("herdr")
needs_herdr = pytest.mark.skipif(HERDR is None, reason="herdr binary not installed")
DEFAULTS = '# help = "prefix+?"\n# zoom = "prefix+z"\n# focus_pane_right = "prefix+l"\n'


def cmds(text):
    return {c["key"]: c for c in tomllib.loads(text).get("keys", {}).get("command", [])}


def test_merge_into_an_empty_config_adds_popup_and_pane_bindings():
    new, chosen = keys.merge("", DEFAULTS, "/bin/herdr-eng")
    assert chosen == {"popup": "prefix+o", "pane": "prefix+shift+o", "update": "prefix+u", "moved": None}
    c = cmds(new)
    assert c["prefix+u"]["type"] == "popup" and c["prefix+u"]["command"] == "/bin/herdr-eng update --wait"
    assert c["prefix+o"]["type"] == "popup" and c["prefix+o"]["width"] == "90%" and c["prefix+o"]["command"].endswith("panes --popup")
    assert c["prefix+shift+o"]["type"] == "pane" and c["prefix+shift+o"]["command"] == "/bin/herdr-eng panes"


def test_the_fabric_update_key_skips_a_chord_the_user_or_herdr_already_binds():
    user = '[[keys.command]]\nkey = "prefix+u"\ntype = "shell"\ncommand = "mine"\n'
    new, chosen = keys.merge(user, DEFAULTS, "herdr-eng")
    assert chosen["update"] == "prefix+alt+u" and cmds(new)["prefix+u"]["command"] == "mine"
    new, chosen = keys.merge(user, DEFAULTS + '# x = "prefix+alt+u"\n# y = "prefix+ctrl+u"\n', "herdr-eng")
    assert chosen["update"] is None and "update --wait" not in new                   # none free: no binding at all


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
    assert chosen == {"popup": "prefix+f", "pane": "prefix+shift+f", "update": "prefix+u",
                      "moved": None}                                                    # the user's own chords: never moved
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


@needs_herdr
def test_install_backs_up_writes_atomically_and_dry_run_changes_nothing(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[ui]\ntheme = "x"\n')
    diff, _ = keys.install(cfg, exe="herdr-eng", dry_run=True, reload=False, herdr=HERDR)
    assert "+key = " in diff and cfg.read_text() == '[ui]\ntheme = "x"\n'
    assert not [p for p in tmp_path.iterdir() if ".bak" in p.name]
    keys.install(cfg, exe="herdr-eng", reload=False, herdr=HERDR)
    backups = [p for p in tmp_path.iterdir() if ".bak" in p.name]
    assert len(backups) == 1 and backups[0].read_text() == '[ui]\ntheme = "x"\n'
    assert "prefix+o" in cmds(cfg.read_text()) and not [p for p in tmp_path.iterdir() if p.name.startswith(".tmp")]
    diff, _ = keys.install(cfg, exe="herdr-eng", reload=False, herdr=HERDR)
    assert diff == "" and len([p for p in tmp_path.iterdir() if ".bak" in p.name]) == 1       # second run: no change, no new backup


@needs_herdr
def test_install_creates_a_missing_config(tmp_path):
    cfg = tmp_path / "sub" / "config.toml"
    keys.install(cfg, exe="herdr-eng", reload=False, herdr=HERDR)
    assert set(cmds(cfg.read_text())) == {"prefix+o", "prefix+shift+o", "prefix+u"}
    assert cfg.parent.is_dir() and not list(cfg.parent.glob(".tmp-config-*"))      # written in place, no temp left


# ---- review findings 4, 9, 10, 11
FULL_DEFAULTS = '# open_notification_target = "prefix+o"\n# help = "prefix+?"\n'


def test_keys_header_with_a_trailing_comment_still_gets_the_moved_line_inside_it():
    for header in ("[keys]  # my keys\n", "[keys]# x\n", "[keys]   \n", "[keys]"):
        user = header + ("\n" if not header.endswith("\n") else "") + 'prefix = "ctrl+a"\n'
        new, chosen = keys.merge(user, FULL_DEFAULTS, "herdr-eng")
        assert chosen["moved"] and tomllib.loads(new)["keys"]["open_notification_target"] == "prefix+alt+o", header
        assert tomllib.loads(new)["keys"]["prefix"] == "ctrl+a"
    new, _ = keys.merge("[keys]", FULL_DEFAULTS, "herdr-eng")           # header as the very last line, no newline
    assert tomllib.loads(new)["keys"]["open_notification_target"] == "prefix+alt+o"


def test_run_reports_invalid_toml_and_damaged_blocks_without_a_traceback_or_a_write(tmp_path, capsys):
    from types import SimpleNamespace

    from herdr_engineering import pane_finder as pf
    bad = tmp_path / "config.toml"
    bad.write_text("[keys\nbroken")
    args = SimpleNamespace(install_keys=True, config=str(bad), dry_run=False, no_reload=True)
    assert pf.run(args) == 1 and "not valid TOML" in capsys.readouterr().err
    assert bad.read_text() == "[keys\nbroken" and not [p for p in tmp_path.iterdir() if ".bak" in p.name]


def test_a_begin_marker_without_its_end_refuses_and_keeps_the_rest_of_the_file():
    damaged = f'[ui]\ntheme = "x"\n\n{keys.BEGIN}\n[[keys.command]]\nkey = "prefix+o"\n\n[extra]\nimportant = 1\n'
    with pytest.raises(keys.ConfigError, match="unbalanced"):
        keys.merge(damaged, FULL_DEFAULTS, "herdr-eng")
    with pytest.raises(keys.ConfigError):
        keys.merge(f"{keys.END}\n", FULL_DEFAULTS, "herdr-eng")
    with pytest.raises(keys.ConfigError):
        keys.merge(f"{keys.END}\n{keys.BEGIN}\n", FULL_DEFAULTS, "herdr-eng")


@needs_herdr
def test_install_refuses_when_herdrs_defaults_cannot_be_read_and_writes_nothing(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[ui]\ntheme = "x"\n')
    for herdr in (str(tmp_path / "no-such-herdr"), "/usr/bin/false"):
        with pytest.raises(keys.ConfigError, match="default key bindings"):
            keys.install(cfg, exe="herdr-eng", reload=False, herdr=herdr)
    assert cfg.read_text() == '[ui]\ntheme = "x"\n' and [p.name for p in tmp_path.iterdir()] == ["config.toml"]
    monkeypatch.setenv("HERDR_BIN_PATH", str(tmp_path / "nope"))           # the env override is what install() uses by default
    with pytest.raises(keys.ConfigError):
        keys.install(cfg, exe="herdr-eng", reload=False)
    monkeypatch.setenv("HERDR_BIN_PATH", HERDR)
    keys.install(cfg, exe="herdr-eng", reload=False)
    assert "prefix+o" in cmds(cfg.read_text())


@needs_herdr
def test_install_through_a_symlinked_config_keeps_the_link_and_edits_the_real_file(tmp_path):
    real_dir = tmp_path / "dotfiles"
    real_dir.mkdir()
    real = real_dir / "herdr.toml"
    real.write_text('[ui]\ntheme = "x"\n')
    real.chmod(0o640)
    link = tmp_path / "config.toml"
    link.symlink_to(real)
    keys.install(link, exe="herdr-eng", reload=False, herdr=HERDR)
    assert link.is_symlink() and os.readlink(link) == str(real)
    assert "prefix+o" in cmds(real.read_text()) and stat.S_IMODE(real.stat().st_mode) == 0o640
    assert [p.name for p in real_dir.iterdir() if ".bak" in p.name] and not [p for p in tmp_path.iterdir() if ".bak" in p.name]
