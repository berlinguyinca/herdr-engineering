"""Structural guard for ansible/tasks/summary-skill.yml.

The task runs `herdr_engineering.cli summary install` on every fleet host. The CLI imports
PyYAML at startup (fleet_watch.core), so a bare `python3` fails wherever the host's own
interpreter has no PyYAML: Homebrew's python3 on the Macs did, and fleet update 2026-12-11
failed this task on mac and bigmac with `ModuleNotFoundError: No module named 'yaml'`.
"""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / "ansible" / "tasks" / "summary-skill.yml"
VENV_PYTHON = "{{ fleet_home }}/.venvs/herdr-engineering/bin/python"


def _install_task():
    block = yaml.safe_load(TASKS.read_text())[0]["block"]
    return next(t for t in block if "ansible.builtin.command" in t
                and "summary" in t["ansible.builtin.command"]["argv"])


def test_summary_install_runs_on_the_shared_venv_interpreter():
    argv = _install_task()["ansible.builtin.command"]["argv"]
    assert argv[0] == VENV_PYTHON, argv
    assert argv[1:3] == ["-m", "herdr_engineering.cli"], argv


def test_summary_install_still_runs_the_selected_release_code():
    env = _install_task()["environment"]
    assert env["PYTHONPATH"] == "{{ herdr_engineering_checkout }}"


def test_the_cli_really_needs_pyyaml_at_import():
    # If this stops being true the venv requirement could be relaxed; keep the reason honest.
    core = (ROOT / "herdr_engineering" / "fleet_watch" / "core.py").read_text()
    assert "\nimport yaml\n" in core
