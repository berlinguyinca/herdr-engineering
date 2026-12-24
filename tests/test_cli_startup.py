"""`herdr-eng` builds and imports only the invoked command, and that shortcut changes nothing a user can see."""
from __future__ import annotations

import argparse
import re
import subprocess
import sys

import pytest

from herdr_engineering import cli


def _commands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    return next(a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction))


def _shown(value: object) -> str:
    """``repr`` without the memory address of a function made afresh by each build."""
    return re.sub(r" at 0x[0-9a-f]+", "", repr(value))


def _describe(parser: argparse.ArgumentParser) -> list:
    """Everything that decides how a command parses and what its help says, nested commands included."""
    out: list = [parser.prog, parser.format_help(), sorted((k, _shown(v)) for k, v in parser._defaults.items())]
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            out.append([(name, _describe(child)) for name, child in action.choices.items()])
        else:
            out.append((type(action).__name__, action.option_strings, action.dest, action.nargs, _shown(action.const),
                        _shown(action.default), _shown(action.type), action.required))
    return out


FULL = _commands(cli._build_parser())


def test_every_command_is_in_exactly_one_help_group():
    grouped = [name for _title, names in cli.COMMAND_GROUPS for name in names]
    assert sorted(grouped) == sorted(FULL)


@pytest.mark.parametrize("name", sorted(FULL))
def test_a_command_built_alone_is_the_command_of_the_whole_tree(name):
    alone = _commands(cli._build_parser(name))
    assert list(alone) == [name]
    assert _describe(alone[name]) == _describe(FULL[name])


def _run(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "herdr_engineering.cli", *argv], capture_output=True, text=True, timeout=60)


def test_help_lists_every_command_under_its_group():
    text = _run("--help").stdout
    for title, names in cli.COMMAND_GROUPS:
        section = text.split(f"\n{title}:\n", 1)[1].split("\n\n", 1)[0]
        assert [line.split()[0] for line in section.splitlines() if line[:3].strip()] == list(names)
        assert all(len(line.split()) == 1 or line[23] == " " for line in section.splitlines()), "help texts share one column"


def test_help_lists_every_top_level_option():
    options = [o for a in cli._build_parser()._actions for o in a.option_strings]
    text = _run("--help").stdout.split("\noptions:\n", 1)[1]
    assert options and all(o in text for o in options)


def test_an_unknown_command_still_names_every_choice():
    done = _run("no-such-command")
    assert done.returncode == 2
    assert all(name in done.stderr for name in FULL)


def test_a_leftover_argument_is_still_refused():
    done = _run("name", "--no-such-flag")
    assert done.returncode == 2
    assert "unrecognized arguments: --no-such-flag" in done.stderr


@pytest.mark.parametrize("argv", [["workflow", "hook", "PreToolUse"], ["name"]])
def test_running_one_command_does_not_import_the_others(argv):
    code = ("import io, sys\nfrom herdr_engineering import cli\nsys.stdin = io.StringIO('{}')\n"
            f"cli.main({argv!r})\n"
            "print(sorted(m for m in sys.modules if m.startswith(('herdr_engineering.supervisor', "
            "'herdr_engineering.side_pane', 'herdr_engineering.fleet_watch', 'yaml'))), file=sys.stderr)")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert done.stderr.strip().splitlines()[-1] == "[]"
