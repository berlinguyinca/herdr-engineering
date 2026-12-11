"""Permission sync plans: read-only comparison of harness allow lists against the canonical ai-sync policy. Config
trees are real files under tmp_path; the remote reader is an in-memory class implementing the ConfigSource protocol."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from herdr_engineering.supervisor.permsync import (
    CanonicalAbsent,
    ConfigHarness,
    DirSource,
    PermsyncPlan,
    build_permsync_plan,
    is_hard_escalate,
    load_canonical,
    read_harness_rules,
)

CANON = """posture: no-prompts
allow:
  - "Bash(git status:*)"
  - "Bash(ls:*)"
  - "Agent"
  - "Bash(git push --force:*)"
denyFloor: []
"""


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def sync_repo(tmp_path: Path, text: str = CANON) -> Path:
    write(tmp_path / "sync" / "policy" / "permissions.yaml", text)
    return tmp_path / "sync"


def claude_home(home: Path, allow: list[str]) -> Path:
    write(home / ".claude" / "settings.json", json.dumps({"permissions": {"allow": allow, "deny": []}}))
    return home


class MemorySource:
    """A remote machine's files held in memory; implements ConfigSource."""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = files
        self.reads: list[str] = []

    def read(self, relpath: str) -> str | None:
        self.reads.append(relpath)
        return self.files.get(relpath)


# --- canonical ------------------------------------------------------------------------------------------------------

def test_canonical_absent_is_reported_not_guessed(tmp_path: Path) -> None:
    got = load_canonical(tmp_path / "nowhere")
    assert isinstance(got, CanonicalAbsent) and "policy/permissions.yaml" in got.reason
    plan = build_permsync_plan(got, {"local": DirSource(claude_home(tmp_path / "h", ["Agent"]))})
    assert plan.refused and "refus" in plan.refused.lower() and plan.machines == []


def test_canonical_loads_allow_list(tmp_path: Path) -> None:
    got = load_canonical(sync_repo(tmp_path))
    assert not isinstance(got, CanonicalAbsent) and "Agent" in got.allow


def test_canonical_with_bad_yaml_is_absent_with_reason(tmp_path: Path) -> None:
    got = load_canonical(sync_repo(tmp_path, "allow: [unclosed"))
    assert isinstance(got, CanonicalAbsent) and got.reason


def test_canonical_rejects_unknown_posture_shape(tmp_path: Path) -> None:
    assert isinstance(load_canonical(sync_repo(tmp_path, "allow: 3\n")), CanonicalAbsent)


# --- hard escalate --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("rule", [
    "Bash(git push --force:*)", "Bash(git push -f origin main:*)", "Bash(git push origin main:*)",
    "Bash(sudo *)", "Bash(rm -rf *)", "Bash(rm -fr /x)", "Bash(kubectl apply --prod:*)", "Bash(./deploy.sh production)",
    "Bash(cat ~/.ssh/id_rsa)", "Bash(curl -H 'Authorization: Bearer abc' x)", "Bash(stripe charges create)",
    "Bash(herdr-deploy bender:*)", "Bash(PGPASSWORD=x psql)",
])
def test_hard_escalate_rules_are_recognised(rule: str) -> None:
    assert is_hard_escalate(rule)


@pytest.mark.parametrize("rule", ["Bash(git status:*)", "Agent", "Bash(ls:*)", "mcp__herdr-memory__memory_recall"])
def test_ordinary_rules_are_not_hard_escalate(rule: str) -> None:
    assert not is_hard_escalate(rule)


# --- readers --------------------------------------------------------------------------------------------------------

def test_claude_rules_merge_settings_and_local(tmp_path: Path) -> None:
    write(tmp_path / ".claude" / "settings.json", json.dumps({"permissions": {"allow": ["Agent"]}}))
    write(tmp_path / ".claude" / "settings.local.json", json.dumps({"permissions": {"allow": ["Bash(ls:*)"]}}))
    rules = read_harness_rules(ConfigHarness.CLAUDE, DirSource(tmp_path))
    assert rules.present and rules.allow == {"Agent", "Bash(ls:*)"}


def test_codex_prefix_rules_normalise_to_bash_form(tmp_path: Path) -> None:
    write(tmp_path / ".codex" / "rules" / "default.rules",
          'prefix_rule(pattern=["git", "status"], decision="allow")\n'
          'prefix_rule(pattern=["ls"], decision="allow")\n'
          'prefix_rule(pattern=["rm", "-rf"], decision="prompt")\n')
    rules = read_harness_rules(ConfigHarness.CODEX, DirSource(tmp_path))
    assert rules.allow == {"Bash(git status:*)", "Bash(ls:*)"}


def test_opencode_permission_allow_entries(tmp_path: Path) -> None:
    write(tmp_path / ".config" / "opencode" / "opencode.json",
          json.dumps({"permission": {"bash": {"git status*": "allow", "rm *": "deny"}}}))
    rules = read_harness_rules(ConfigHarness.OPENCODE, DirSource(tmp_path))
    assert rules.allow == {"Bash(git status:*)"}


def test_pi_has_no_permission_surface(tmp_path: Path) -> None:
    write(tmp_path / ".pi" / "agent" / "settings.json", json.dumps({"defaultModel": "x"}))
    rules = read_harness_rules(ConfigHarness.PI, DirSource(tmp_path))
    assert rules.present and rules.allow == set() and rules.note


def test_missing_and_garbage_files_are_not_present(tmp_path: Path) -> None:
    assert not read_harness_rules(ConfigHarness.CLAUDE, DirSource(tmp_path)).present
    write(tmp_path / ".claude" / "settings.json", "{nope")
    got = read_harness_rules(ConfigHarness.CLAUDE, DirSource(tmp_path))
    assert not got.present and got.note


def test_credential_files_are_never_read(tmp_path: Path) -> None:
    src = MemorySource({})
    for h in ConfigHarness:
        read_harness_rules(h, src)
    assert src.reads and not any(("auth" in r or "token" in r or "credential" in r) for r in src.reads)


# --- the diff -------------------------------------------------------------------------------------------------------

def test_plan_adds_missing_canonical_rules_and_never_hard_escalate_ones(tmp_path: Path) -> None:
    canon = load_canonical(sync_repo(tmp_path))
    src = DirSource(claude_home(tmp_path / "h", ["Agent"]))
    plan = build_permsync_plan(canon, {"local": src})
    entry = next(m for m in plan.machines if m.harness is ConfigHarness.CLAUDE)
    assert set(entry.add) == {"Bash(git status:*)", "Bash(ls:*)"}
    assert "Bash(git push --force:*)" not in entry.add
    assert plan.canonical_hard_escalate == ["Bash(git push --force:*)"]


def test_plan_never_broadens_beyond_canonical(tmp_path: Path) -> None:
    canon = load_canonical(sync_repo(tmp_path))
    plan = build_permsync_plan(canon, {"local": DirSource(claude_home(tmp_path / "h", []))})
    allowed = set(canon.allow)
    for m in plan.machines:
        assert set(m.add) <= allowed


def test_extra_hard_escalate_rule_is_proposed_for_removal_other_extras_reported(tmp_path: Path) -> None:
    canon = load_canonical(sync_repo(tmp_path))
    home = claude_home(tmp_path / "h", ["Agent", "Bash(sudo *)", "Bash(make test:*)"])
    entry = next(m for m in build_permsync_plan(canon, {"local": DirSource(home)}).machines
                 if m.harness is ConfigHarness.CLAUDE)
    assert entry.remove == ["Bash(sudo:*)"]  # reported in the normalised spelling
    assert entry.harness_specific == ["Bash(make test:*)"]


def test_credential_bearing_rules_are_masked_everywhere(tmp_path: Path) -> None:
    canon = load_canonical(sync_repo(tmp_path))
    secret = "Bash(PGPASSWORD=hunter2 psql -h x)"
    home = claude_home(tmp_path / "h", [secret])
    plan = build_permsync_plan(canon, {"local": DirSource(home)})
    blob = json.dumps(plan.to_dict())
    assert "hunter2" not in blob
    entry = next(m for m in plan.machines if m.harness is ConfigHarness.CLAUDE)
    assert entry.credential_rules == 1 and secret not in entry.remove + entry.harness_specific


def test_non_bash_rules_are_not_proposed_to_codex(tmp_path: Path) -> None:
    canon = load_canonical(sync_repo(tmp_path))
    write(tmp_path / "h" / ".codex" / "rules" / "default.rules", 'prefix_rule(pattern=["ls"], decision="allow")\n')
    plan = build_permsync_plan(canon, {"local": DirSource(tmp_path / "h")})
    entry = next(m for m in plan.machines if m.harness is ConfigHarness.CODEX)
    assert entry.add == ["Bash(git status:*)"] and "Agent" not in entry.add


def test_machines_compared_and_unreadable_machine_reported(tmp_path: Path) -> None:
    canon = load_canonical(sync_repo(tmp_path))
    remote = MemorySource({".claude/settings.json": json.dumps({"permissions": {"allow": ["Agent", "Bash(ls:*)",
                                                                                          "Bash(git status:*)"]}})})
    plan = build_permsync_plan(canon, {"local": DirSource(claude_home(tmp_path / "h", [])), "beast": remote,
                                       "gone": None})
    by = {(m.machine, m.harness): m for m in plan.machines}
    assert by[("beast", ConfigHarness.CLAUDE)].add == [] and by[("beast", ConfigHarness.CLAUDE)].in_sync
    assert by[("local", ConfigHarness.CLAUDE)].add
    assert plan.unreachable == ["gone"]


def test_plan_json_round_trip_and_determinism(tmp_path: Path) -> None:
    canon = load_canonical(sync_repo(tmp_path))
    src = {"local": DirSource(claude_home(tmp_path / "h", ["Agent"]))}
    one, two = build_permsync_plan(canon, src), build_permsync_plan(canon, src)
    assert one.to_dict() == two.to_dict()
    assert PermsyncPlan.from_dict(json.loads(json.dumps(one.to_dict()))).to_dict() == one.to_dict()


def test_planning_writes_nothing(tmp_path: Path) -> None:
    canon = load_canonical(sync_repo(tmp_path))
    home = claude_home(tmp_path / "h", ["Agent"])
    before = sorted((p, p.stat().st_mtime_ns) for p in tmp_path.rglob("*") if p.is_file())
    build_permsync_plan(canon, {"local": DirSource(home)})
    assert before == sorted((p, p.stat().st_mtime_ns) for p in tmp_path.rglob("*") if p.is_file())


# --- CLI ------------------------------------------------------------------------------------------------------------

def _run(argv: list[str], tmp_path: Path, capsys, sources=None) -> tuple[int, str, str]:  # noqa: ANN001
    from herdr_engineering.supervisor.cli import Services, execute, register
    from tests.supervisor.memory_fleet import MemoryFleet

    parser = argparse.ArgumentParser()
    register(parser.add_subparsers(dest="cmd"))
    svc = Services(fleet=MemoryFleet(), state=tmp_path / "state", load_context=lambda p: None,
                   clock=lambda: 1000.0, config_sources=sources)
    code = execute(parser.parse_args(["supervisor", *argv]), svc)
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def test_cli_plan_local_only_json(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    repo = sync_repo(tmp_path)
    home = claude_home(tmp_path / "h", ["Agent"])
    code, out, _ = _run(["permsync", "plan", "--json", "--local-only", "--sync-repo", str(repo), "--home", str(home)],
                        tmp_path, capsys)
    data = json.loads(out)
    assert code == 0 and data["refused"] is None
    assert any(m["machine"] == "local" and m["add"] for m in data["machines"])


def test_cli_plan_refuses_without_canonical_policy(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    code, out, err = _run(["permsync", "plan", "--local-only", "--sync-repo", str(tmp_path / "none"),
                           "--home", str(tmp_path)], tmp_path, capsys)
    assert code != 0 and "refus" in (out + err).lower() and "policy/permissions.yaml" in (out + err)


def test_cli_plan_refusal_exits_nonzero_in_json_mode_too(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    code, out, _ = _run(["permsync", "plan", "--json", "--local-only", "--sync-repo", str(tmp_path / "none"),
                         "--home", str(tmp_path)], tmp_path, capsys)
    assert code != 0 and json.loads(out)["refused"]


def test_cli_plan_reads_saved_machines_through_injected_sources(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    from tests.supervisor.memory_fleet import MemoryFleet  # noqa: F401

    repo = sync_repo(tmp_path)
    remote = MemorySource({".claude/settings.json": json.dumps({"permissions": {"allow": ["Agent"]}})})
    seen: list[str] = []

    def sources(machine: str):  # noqa: ANN202
        seen.append(machine)
        return remote

    code, out, _ = _run(["permsync", "plan", "--json", "--sync-repo", str(repo), "--home", str(tmp_path / "h"),
                         "--machines", "beast"], tmp_path, capsys, sources)
    assert code == 0 and seen == ["beast"]
    assert any(m["machine"] == "beast" for m in json.loads(out)["machines"])


def test_cli_apply_is_a_refusing_stub_that_points_at_ai_sync(tmp_path: Path, capsys) -> None:  # noqa: ANN001
    code, out, err = _run(["permsync", "apply"], tmp_path, capsys)
    assert code != 0 and "ai-sync" in err and "allow_apply" in err


def test_policy_permsync_default_is_off() -> None:
    from herdr_engineering.supervisor.policy import load_policy

    assert load_policy(None).permsync.allow_apply is False
