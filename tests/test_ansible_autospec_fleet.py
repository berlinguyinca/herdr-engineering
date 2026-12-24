"""Structural guards for ansible/tasks/autospec-fleet.yml: the playbook publishes the AutoSpec runtime and neither
installs nor enables the retired autospec-fleet-sync timer (issue #1093). scripts/retire-polling-services.sh disables
that timer, so a playbook that enabled it again would undo the retirement on every fleet-sync run."""
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ANSIBLE = ROOT / "ansible"
TASKS = ANSIBLE / "tasks" / "autospec-fleet.yml"
PLAYBOOK = ANSIBLE / "playbooks" / "fleet-sync.yml"
RETIRE = ROOT / "scripts" / "retire-polling-services.sh"
SYSTEMD = ("ansible.builtin.systemd", "ansible.builtin.systemd_service", "systemd", "systemd_service")


def _tasks():
    return yaml.safe_load(TASKS.read_text())


def _retired_units() -> list[str]:
    block = re.search(r"^TIMERS=\(\n(.*?)^\)", RETIRE.read_text(), re.S | re.M)
    assert block, "retire-polling-services.sh no longer has a TIMERS=( ... ) list"
    return re.findall(r'"([^"]+)"', block.group(1))


def test_the_retirement_script_retires_the_autospec_refresh_timer():
    assert "autospec-fleet-sync" in _retired_units()


def test_the_task_file_still_checks_out_and_publishes_the_runtime():
    tasks = _tasks()
    assert isinstance(tasks, list) and all("name" in t for t in tasks)
    git = next(t["ansible.builtin.git"] for t in tasks if "ansible.builtin.git" in t)
    assert git["version"] == "main" and git["force"] is False
    argv = next(t["ansible.builtin.command"]["argv"] for t in tasks if "ansible.builtin.command" in t)
    assert argv[1].endswith("/scripts/autospec-runtime-install.sh")


def test_the_task_file_manages_no_systemd_unit_and_never_names_the_retired_timer():
    assert "autospec-fleet-sync" not in "\n".join(
        line for line in TASKS.read_text().splitlines() if not line.lstrip().startswith("#"))
    for task in _tasks():
        assert not any(key in task for key in SYSTEMD), task["name"]


def test_fleet_sync_still_includes_the_task_file():
    play = yaml.safe_load(PLAYBOOK.read_text())
    includes = [Path(t["ansible.builtin.include_tasks"]).name for t in play[0]["tasks"]
                if t.get("ansible.builtin.include_tasks")]
    assert "autospec-fleet.yml" in includes


def test_no_ansible_file_installs_or_enables_the_retired_autospec_timer():
    hits = [str(p.relative_to(ROOT)) for p in sorted(ANSIBLE.rglob("*"))
            if p.is_file() and p.suffix in (".yml", ".yaml", ".j2", ".service", ".timer")
            and any("autospec-fleet-sync" in line and not line.lstrip().startswith("#")
                    for line in p.read_text(errors="replace").splitlines())]
    assert hits == []
