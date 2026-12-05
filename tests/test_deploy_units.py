"""Every tracked systemd unit parses; new units take no Environment=/EnvironmentFile= (YAML config only)."""
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UNITS = sorted(ROOT / p for p in subprocess.run(
    ["git", "ls-files", "*.service", "*.timer"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split())
UNITS = sorted(set(UNITS) | set((ROOT / "deploy").rglob("*.service")) | set((ROOT / "deploy").rglob("*.timer")))
# Units that predate the "YAML config only, no environment variables" rule. Frozen: do not add to this list.
LEGACY_ENVIRONMENT = frozenset({
    "deploy/control-plane/herdr-ci-report-relay.service",   # PYTHONPATH + optional key env file (ci_report_relay)
    "deploy/herdr-cp-feed-plugin/herdr-cp-sessions.service",
    "deploy/mission-feed/herdr-eng-mission-feed.service",
    "deploy/mission-feed/herdr-service-metadata.service",
    "scripts/herdr-eng-build-cleanup.service",
    "scripts/herdr-eng-fleet-update.service",
})


def parse_unit(path: Path) -> dict[str, list[tuple[str, str]]]:
    """Minimal systemd unit parser: [Section] headers, Key=Value lines, comments, backslash continuations."""
    sections: dict[str, list[tuple[str, str]]] = {}
    current = None
    pending = ""
    for n, raw in enumerate(path.read_text().splitlines(), 1):
        line = pending + raw.strip()
        pending = ""
        if line.endswith("\\"):
            pending = line[:-1] + " "
            continue
        if not line or line[0] in "#;":
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections.setdefault(current, [])
            continue
        key, sep, value = line.partition("=")
        assert sep and key.strip() and " " not in key.strip(), f"{path}:{n}: not Key=Value: {raw!r}"
        assert current is not None, f"{path}:{n}: setting before any [Section]"
        sections[current].append((key.strip(), value.strip()))
    assert not pending, f"{path}: dangling line continuation"
    return sections


def test_units_are_found():
    assert len(UNITS) >= 10


@pytest.mark.parametrize("unit", UNITS, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_unit_parses(unit):
    s = parse_unit(unit)
    assert "Unit" in s, f"{unit} has no [Unit]"
    if unit.suffix == ".service":
        assert any(k == "ExecStart" for k, _ in s.get("Service", [])), f"{unit} has no ExecStart"
    else:
        assert "Timer" in s, f"{unit} has no [Timer]"
        target = dict(s["Timer"]).get("Unit", unit.with_suffix(".service").name)
        assert (unit.parent / target).exists(), f"{unit} triggers missing {target}"


@pytest.mark.parametrize("unit", [u for u in UNITS if u.suffix == ".timer"], ids=lambda p: str(p.relative_to(ROOT)))
def test_persistent_timers_have_a_calendar_trigger(unit):
    """Persistent= only applies to OnCalendar=. Combined with OnBootSec= it leaves a stamp file, and a timer
    started after its boot delay then never fires again (herdr-gateway-monitor stopped that way after a reboot)."""
    timer = parse_unit(unit)["Timer"]
    if dict(timer).get("Persistent", "false").lower() in ("true", "yes", "1", "on"):
        keys = {k for k, _ in timer}
        assert "OnCalendar" in keys, f"{unit}: Persistent=true without OnCalendar="
        assert not keys & {"OnBootSec", "OnStartupSec"}, f"{unit}: Persistent=true with a boot-relative trigger"


@pytest.mark.parametrize("unit", UNITS, ids=lambda p: str(p.relative_to(ROOT)))
def test_units_read_no_environment(unit):
    rel = str(unit.relative_to(ROOT))
    keys = {k for sec in parse_unit(unit).values() for k, _ in sec}
    uses_env = bool(keys & {"Environment", "EnvironmentFile", "PassEnvironment"})
    if rel in LEGACY_ENVIRONMENT:
        return
    assert not uses_env, f"{rel}: configuration comes from YAML, never Environment=/EnvironmentFile="


def test_legacy_environment_list_is_not_stale():
    assert all((ROOT / p).exists() for p in LEGACY_ENVIRONMENT)
