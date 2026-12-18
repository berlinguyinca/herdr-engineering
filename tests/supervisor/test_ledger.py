"""Token and cost ledger from captured (redacted) transcripts laid out as a real home directory."""

import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from herdr_engineering.cli import _build_parser
from herdr_engineering.supervisor.cli import Services, execute
from herdr_engineering.supervisor.ledger import (
    DEFAULT_PRICING_FILE,
    CostStatus,
    ModelClass,
    PricingError,
    build_ledger,
    load_pricing,
    parse_pricing,
)
from tests.supervisor.memory_fleet import MemoryFleet, make_pane

FIX = Path(__file__).parent / "fixtures" / "transcripts"
NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC).timestamp()
SINCE = 6 * 3600.0  # excludes the 01:00 message in the opus fixture
PRICED = """
version: 1
currency: USD
models:
  - match: ["claude-opus*"]
    class: orchestrator
    input: 10.0
    cache_write: 12.0
    cache_read: 1.0
    output: 50.0
  - match: ["qwen4*"]
    class: executor
    local: true
"""


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    claude = h / ".claude/projects/-work-proj"
    (claude / "sess-opus/subagents").mkdir(parents=True)
    shutil.copy(FIX / "claude_opus_session.jsonl", claude / "sess-opus.jsonl")
    shutil.copy(FIX / "claude_subagent_session.jsonl", claude / "sess-opus/subagents/agent-1.jsonl")
    pi = h / ".pi/agent/sessions/--work-proj--"
    pi.mkdir(parents=True)
    shutil.copy(FIX / "pi_qwen4_session.jsonl", pi / "2026-12-09T11-00-00-000Z_sess-pi.jsonl")
    old = pi / "2026-11-01T11-00-00-000Z_sess-ancient.jsonl"
    shutil.copy(FIX / "pi_qwen4_session.jsonl", old)
    os.utime(old, (NOW - 30 * 86400, NOW - 30 * 86400))  # not touched inside the window: never read
    return h


def rows(ledger):
    return {(r["session"], r["model"]): r for r in ledger["sessions"]}


def test_default_pricing_is_strict_and_prices_nothing_it_does_not_know():
    pricing = load_pricing(DEFAULT_PRICING_FILE)
    assert pricing.match("qwen4").model_class is ModelClass.EXECUTOR
    assert pricing.match("claude-opus-5-5").model_class is ModelClass.ORCHESTRATOR
    assert pricing.match("claude-opus-5-5").price_for("input") is None  # no invented price
    assert pricing.match("gpt-9") is None


@pytest.mark.parametrize("text", [
    "version: 2\nmodels: []", "models: []", "version: 1\nmodels: [{match: [a], class: boss}]",
    "version: 1\nmodels: [{match: [a], class: other, bogus: 1}]",
    "version: 1\nmodels: [{match: [a], class: other, input: -1}]",
    "version: 1\nmodels: [{match: [a], class: other, input: 'ten'}]",
    "version: 1\nmodels: [{match: [a], class: executor, local: true, input: 1.0}]",
    "version: 1\nmodels: [{class: other}]", "version: 1\nextra: 1\nmodels: []", "- not a mapping",
])
def test_pricing_rejects_bad_files(text):
    with pytest.raises(PricingError):
        parse_pricing(text)


def test_tokens_split_by_class_and_cost_follows_the_table(home):
    ledger = build_ledger(home, parse_pricing(PRICED), now=NOW, since_s=SINCE)
    r = rows(ledger)
    opus = r[("sess-opus", "claude-opus-5-5")]
    # msg_A1 counted once although it is repeated on two content blocks; the 01:00 message is outside the window
    assert opus["tokens"] == {"input": 5, "cache_write": 1500, "cache_read": 11000, "output": 300, "total": 12805}
    assert opus["harness"] == "claude" and opus["class"] == "orchestrator" and opus["cost_status"] == "known"
    assert opus["cost_usd"] == pytest.approx((5 * 10 + 1500 * 12 + 11000 * 1 + 300 * 50) / 1e6)
    qwen = r[("sess-pi", "qwen4")]
    assert qwen["tokens"]["input"] == 39773 and qwen["tokens"]["cache_read"] == 100
    assert qwen["class"] == "executor" and qwen["cost_status"] == "local" and qwen["cost_usd"] == 0.0
    assert ("sess-ancient", "qwen4") not in r


def test_unknown_model_reports_tokens_with_unknown_cost(home):
    ledger = build_ledger(home, parse_pricing(PRICED), now=NOW, since_s=SINCE)
    mystery = rows(ledger)[("sess-pi", "mystery-9b")]
    assert mystery["tokens"]["total"] == 440 and mystery["class"] == "other"
    assert mystery["cost_status"] == "unknown" and mystery["cost_usd"] is None
    sonnet = rows(ledger)[("sess-opus", "claude-sonnet-5")]  # the subagent file belongs to its parent session
    assert sonnet["tokens"]["output"] == 120 and sonnet["cost_status"] == "unknown"
    assert set(ledger["unknown_models"]) == {"mystery-9b", "claude-sonnet-5"}


def test_aggregates_and_local_share(home):
    ledger = build_ledger(home, parse_pricing(PRICED), now=NOW, since_s=SINCE)
    by = ledger["by_class"]
    assert by["orchestrator"]["tokens"]["total"] == 12805 and by["orchestrator"]["cost_usd"] > 0
    assert by["executor"]["tokens"]["total"] == 39773 + 418 + 100 and by["executor"]["cost_usd"] == 0.0
    assert by["other"]["tokens"]["total"] == 440 + 10 + 10 + 50 + 70 and by["other"]["cost_usd"] is None
    assert by["other"]["unpriced_tokens"] == by["other"]["tokens"]["total"]
    assert ledger["totals"]["tokens"]["total"] == sum(c["tokens"]["total"] for c in by.values())
    assert ledger["executor_token_share"] == pytest.approx(by["executor"]["tokens"]["total"]
                                                           / ledger["totals"]["tokens"]["total"], abs=1e-4)
    assert ledger["by_harness"]["pi"]["tokens"]["total"] > 0 and "qwen4" in ledger["by_model"]


def test_partial_prices_make_the_cost_unknown_not_zero():
    pricing = parse_pricing("version: 1\nmodels: [{match: ['claude-opus*'], class: orchestrator, input: 10.0}]")
    price = pricing.match("claude-opus-5-5")
    assert price.cost({"input": 100, "cache_write": 0, "cache_read": 0, "output": 0}) == (pytest.approx(0.001),
                                                                                         CostStatus.KNOWN)
    assert price.cost({"input": 100, "cache_write": 0, "cache_read": 0, "output": 5}) == (None, CostStatus.UNKNOWN)


def test_pane_is_attached_to_its_session(home):
    pane = make_pane("w1:p7", agent="pi", session="sess-pi")
    ledger = build_ledger(home, parse_pricing(PRICED), now=NOW, since_s=SINCE, panes=[pane])
    assert rows(ledger)[("sess-pi", "qwen4")]["pane"] == "local/w1:p7"
    assert rows(ledger)[("sess-opus", "claude-opus-5-5")]["pane"] is None


def test_cli_ledger_json_and_text(home, tmp_path, capsys):
    pricing = tmp_path / "pricing.yaml"
    pricing.write_text(PRICED)
    fleet = MemoryFleet()
    fleet.add(make_pane("w1:p7", agent="pi", session="sess-pi"), "idle")

    def run(argv):
        args = _build_parser().parse_args(["supervisor", "ledger", "--pricing", str(pricing), "--since", "6h", *argv])
        code = execute(args, Services(fleet=fleet, state=tmp_path / "state", home=home, clock=lambda: NOW))
        return code, capsys.readouterr().out

    code, out = run(["--json"])
    data = json.loads(out)
    assert code == 0 and data["by_class"]["executor"]["cost_usd"] == 0.0 and data["window"]["since_s"] == 21600
    code, out = run([])
    assert code == 0 and "executor" in out and "unknown" in out and "qwen4" in out
    args = _build_parser().parse_args(["supervisor", "ledger", "--pricing", str(tmp_path / "missing.yaml")])
    assert execute(args, Services(fleet=fleet, state=tmp_path / "state", home=home, clock=lambda: NOW)) == 2


def test_digest_includes_the_ledger_when_a_home_is_given(home, tmp_path, capsys):
    args = _build_parser().parse_args(["supervisor", "digest", "--json", "--since", "6h"])
    execute(args, Services(fleet=MemoryFleet(), state=tmp_path / "state", home=home, clock=lambda: NOW))
    assert json.loads(capsys.readouterr().out)["ledger"]["by_class"]["executor"]["cost_usd"] == 0.0
    args = _build_parser().parse_args(["supervisor", "digest", "--since", "6h"])
    execute(args, Services(fleet=MemoryFleet(), state=tmp_path / "state", home=home, clock=lambda: NOW))
    assert "## Token usage" in capsys.readouterr().out
