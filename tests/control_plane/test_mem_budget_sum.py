"""Container memory limits sum to at most 8 GiB (issue #1071).

The design's budget (docs/specs/2026-12-05-control-plane-memory-design.md section 3) is a hard ceiling on the
WHOLE fabric stack: "the container limits sum to at most 8 GiB". That is a property of the compose files --
which is where Docker reads ``mem_limit`` from -- so that is what is measured here.

Resolve compose substitutions from the operator budget example and exclude the W4a
safety caps against the budget. Section 3 is explicit that W4a caps "may sum to more than 8 GiB" because they
exist to stop a runaway taking the host; only budget-sized limits are held to 8 GiB, and only once W2/W3 have
met their numbers. Conflating the two would make this test assert the wrong invariant.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

COMPOSE_DIR = Path(__file__).resolve().parents[2] / "deploy" / "control-plane"
MAX_BUDGET_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB

#: Docker memory suffixes. compose accepts b/k/m/g (and t/p), binary units.
_UNITS = {"b": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4, "p": 1024 ** 5}

#: The optional Hindsight stack. It runs under a compose profile, so it is not part of the fabric stack that
#: the 8 GiB ceiling describes -- counting it would make the budget unreachable by construction.
OPTIONAL_PROFILES = ("memory",)


def parse_mem_limit(value: str) -> int:
    """Bytes for a Docker mem_limit string. 0 means "no limit" and is reported as 0."""
    if value is None:
        return 0
    text = str(value).strip().lower()
    if text in ("", "0"):
        return 0
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([bkmgtp]?)i?b?", text)
    if not match:
        raise ValueError(f"cannot read a memory limit from {value!r}")
    number, unit = match.groups()
    return int(float(number) * _UNITS.get(unit or "b", 1))


def _services(path: Path) -> dict:
    import yaml

    return (yaml.safe_load(path.read_text()) or {}).get("services") or {}


def _is_optional(service: dict) -> bool:
    """True when the service only runs under a profile that is off by default."""
    profiles = service.get("profiles") or []
    return any(p in OPTIONAL_PROFILES for p in profiles)


def _require_core_limits(limits: set[str]) -> None:
    required = {"compose.yaml:postgres", "compose.yaml:control-plane-web", "compose.yaml:control-plane-worker"}
    assert required <= limits, f"missing core limits: {sorted(required - limits)}"


def _bounded_limit(value: str) -> int:
    size = parse_mem_limit(value)
    assert size > 0, f"unlimited service budget: {value}"
    return size


def _literal_limits() -> dict[str, tuple[str, int]]:
    """Resolve the operator example into the budgeted compose limits."""
    values = _example_values()
    found: dict[str, tuple[str, int]] = {}
    for path in sorted(COMPOSE_DIR.glob("compose*.yaml")):
        if path.name == "compose.summary.yaml":
            continue
        for name, service in _services(path).items():
            limit = service.get("mem_limit")
            if limit is None or _is_optional(service):
                continue
            if isinstance(limit, str) and "${" in limit:
                var = re.fullmatch(r"\$\{(\w+)(?::-\d+)?\}", limit)
                assert var, limit
                limit = values[var[1]]
            found[f"{path.name}:{name}"] = (str(limit), _bounded_limit(str(limit)))
    _require_core_limits(set(found))
    return found


def _substituted_limits() -> dict[str, str]:
    """Services whose limit comes from the environment, with their substitution expression."""
    found: dict[str, str] = {}
    for path in sorted(COMPOSE_DIR.glob("compose*.yaml")):
        for name, service in _services(path).items():
            limit = service.get("mem_limit")
            if isinstance(limit, str) and "${" in limit:
                found[f"{path.name}:{name}"] = limit
    return found


def test_the_compose_files_exist():
    assert COMPOSE_DIR.is_dir(), f"Missing {COMPOSE_DIR}"
    assert list(COMPOSE_DIR.glob("compose*.yaml")), "no compose files found"


def test_every_literal_limit_parses():
    """A limit Docker can read must be a limit this test can read; an unreadable one would be silently 0."""
    unparsed = []
    for path in sorted(COMPOSE_DIR.glob("compose*.yaml")):
        for name, service in _services(path).items():
            limit = service.get("mem_limit")
            if limit is None or isinstance(limit, str) and "${" in limit:
                continue
            try:
                parse_mem_limit(limit)
            except ValueError as exc:
                unparsed.append(f"{path.name}:{name} -> {exc}")
    assert unparsed == [], "unparseable mem_limit values: " + "; ".join(unparsed)


def test_the_literal_limits_sum_within_the_8gib_budget():
    """The budget is a property of the deployment, so it is checked on the deployment."""
    limits = _literal_limits()
    assert limits, "no literal mem_limit found, so this test would prove nothing"
    total = sum(bytes_ for _, bytes_ in limits.values())
    breakdown = ", ".join(f"{n}={v}" for n, (v, _) in sorted(limits.items()))
    assert total <= MAX_BUDGET_BYTES, (
        f"container limits sum to {total / 1024**3:.2f} GiB, over the 8 GiB budget: {breakdown}")


def _example_values() -> dict[str, str]:
    """The raw KEY=VALUE pairs of mem-budget.env.example."""
    values = {}
    for line in (COMPOSE_DIR / "mem-budget.env.example").read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def test_limits_include_the_standalone_prewarm():
    values = _example_values()
    assert set(values) == {"FABRIC_MEM_LIMIT_" + name for name in ("POSTGRES", "WEB", "WORKER", "PREWARM")}
    assert _bounded_limit(values["FABRIC_MEM_LIMIT_PREWARM"]) == 1024 ** 3
    assert sum(_bounded_limit(value) for value in values.values()) <= MAX_BUDGET_BYTES
    assert "--checkpoint-memory" in (COMPOSE_DIR / "mem-budget.env.example").read_text()
    assert "--checkpoint-memory)" in (COMPOSE_DIR / "deploy.sh").read_text()


def test_the_budget_env_example_matches_the_compose_variables():
    """mem-budget.env.example must name the variables compose.yaml actually substitutes.

    It is the operator-facing copy-and-adjust file, so if it invents names compose never reads, following it
    changes nothing -- the limits stay at their ``:-0`` default.
    """
    example = COMPOSE_DIR / "mem-budget.env.example"
    if not example.exists():
        pytest.skip("mem-budget.env.example not present")

    defined = set(_example_values())

    used = {
        m.group(1)
        for expr in _substituted_limits().values()
        for m in [re.match(r"\$\{([A-Z_][A-Z0-9_]*)", expr)] if m
    }
    assert used, "compose.yaml substitutes no memory variables, so this check is moot"
    missing = used - defined
    assert not missing, (
        f"compose.yaml reads {sorted(missing)} but mem-budget.env.example does not define them; "
        f"the example defines {sorted(defined)} instead")
    assert defined - used == {"FABRIC_MEM_LIMIT_PREWARM"}


def test_an_unbounded_core_service_is_reported():
    """A core service with no limit is the real risk: it is the one that can take the host.

    The ``:-0`` default means "unlimited". That is deliberate for a dev checkout, so this records the state
    rather than failing -- but it must stay visible, because the budget cannot be enforced while the core
    services are unbounded.
    """
    unbounded = [
        name for name, expr in _substituted_limits().items()
        if re.search(r":-?0\}$|^\$\{[A-Z_]+\}$", expr)
    ]
    known = {"compose.yaml:postgres", "compose.yaml:control-plane-web", "compose.yaml:control-plane-worker"}
    assert not set(unbounded) - known, f"new unbounded core services: {sorted(set(unbounded) - known)}"


def test_the_optional_hindsight_stack_is_excluded_deliberately():
    """Hindsight runs under a profile; including it would put the budget out of reach by construction."""
    included = {n for n in _literal_limits() if "hindsight" in n.lower()}
    assert not included, f"the optional hindsight stack is being counted against the budget: {included}"


@pytest.mark.parametrize("text,expected", [
    ("0", 0), ("512m", 512 * 1024 ** 2), ("3g", 3 * 1024 ** 3),
    ("1024k", 1024 * 1024), ("1g", 1024 ** 3), ("2147483648", 2147483648),
])
def test_parse_mem_limit(text, expected):
    assert parse_mem_limit(text) == expected


@pytest.mark.parametrize("text", ["abc", "12x", "-1g", "1e9", "512 mb", "m", "0x10"])
def test_an_unreadable_limit_is_an_error_not_a_zero(text):
    """Silently reading a typo as 0 would make the budget check pass on a deployment with no limits."""
    with pytest.raises(ValueError):
        parse_mem_limit(text)


@pytest.mark.parametrize("text", [None, ""])
def test_no_limit_is_zero_and_is_not_an_error(text):
    """Absent and 0 both mean "unlimited" -- that is a deployment fact, not a malformed value."""
    assert parse_mem_limit(text) == 0


def test_core_limits_are_resolved_and_summary_safety_cap_is_excluded():
    limits = _literal_limits()
    assert limits["compose.yaml:postgres"][1] > 0
    assert not any(name.startswith("compose.summary.yaml:") for name in limits)


def test_missing_core_limit_is_rejected():
    with pytest.raises(AssertionError, match="control-plane-worker"):
        _require_core_limits({"compose.yaml:postgres", "compose.yaml:control-plane-web"})


def test_literal_unlimited_core_budget_is_rejected():
    with pytest.raises(AssertionError):
        _bounded_limit("0")
