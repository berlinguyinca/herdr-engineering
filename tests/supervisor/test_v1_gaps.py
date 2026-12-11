"""v1 gaps found in the first report: packaged default policy, usage-limit vs payments, unsent input,
login prompts on stale panes."""

import fnmatch
import tomllib
from importlib import resources
from pathlib import Path

from herdr_engineering.attention import AttentionCenter
from herdr_engineering.cli import _build_parser
from herdr_engineering.supervisor import policy as policy_mod
from herdr_engineering.supervisor.act import ActResult, EscalationLedger, act
from herdr_engineering.supervisor.audit import AuditLog
from herdr_engineering.supervisor.classify import classify
from herdr_engineering.supervisor.cli import Services, execute
from herdr_engineering.supervisor.models import Finding, Harness, PromptKind, Verdict
from herdr_engineering.supervisor.policy import (
    DEFAULT_POLICY_FILE,
    load_policy,
    resolve_policy_path,
)
from herdr_engineering.supervisor.scan import ScannedPane, evaluate
from tests.supervisor.memory_fleet import MemoryFleet, make_pane

FIX = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parents[2]


def fx(name):
    return (FIX / name).read_text()


# --- a. the default policy ships in the wheel ---------------------------------------------------

def test_default_policy_is_package_data():
    packaged = resources.files("herdr_engineering.supervisor") / "data" / "supervisor-policy.default.yaml"
    assert packaged.is_file()
    assert Path(str(packaged)) == DEFAULT_POLICY_FILE
    patterns = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"][
        "herdr_engineering"]
    assert any(fnmatch.fnmatch("supervisor/data/supervisor-policy.default.yaml", p) for p in patterns)
    assert not (ROOT / "config" / "supervisor-policy.default.yaml").exists()


def test_user_policy_overrides_default_and_init_never_overwrites(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    user = policy_mod.user_policy_file()
    assert user == tmp_path / ".config/herdr-eng/supervisor-policy.yaml"
    assert resolve_policy_path() == DEFAULT_POLICY_FILE
    assert policy_mod.init_user_policy() is True
    assert user.read_text() == DEFAULT_POLICY_FILE.read_text()
    assert resolve_policy_path() == user
    user.write_text("version: 1\nrules: []\n")
    assert policy_mod.init_user_policy() is False
    assert user.read_text() == "version: 1\nrules: []\n"
    assert load_policy().rules == ()


def test_policy_init_cli(tmp_path, capsys):
    dest = tmp_path / "p" / "policy.yaml"
    args = _build_parser().parse_args(["supervisor", "policy", "init", "--to", str(dest)])
    services = Services(fleet=MemoryFleet(), state=tmp_path / "s", load_context=lambda p: None)
    assert execute(args, services) == 0 and dest.is_file()
    assert "wrote" in capsys.readouterr().out
    dest.write_text("keep me")
    assert execute(args, services) == 0 and dest.read_text() == "keep me"
    assert "exists" in capsys.readouterr().out


# --- b. usage-limit banners are not payment prompts -----------------------------------------------

def decide_for(screen, harness=Harness.CLAUDE, agent="claude"):
    pane = make_pane(agent=agent)
    [finding] = evaluate([ScannedPane(pane, screen)], load_policy(DEFAULT_POLICY_FILE))
    return finding


def test_usage_limit_banner_is_its_own_kind_and_rule():
    f = decide_for(fx("synthetic_claude_usage_limit_banner.txt"))
    assert (f.kind, f.verdict, f.rule_id) == (PromptKind.USAGE_LIMIT, Verdict.ESCALATE, "escalate-usage-limit")
    codex = decide_for(fx("codex_usage_limit.txt"), agent="codex")
    assert (codex.kind, codex.rule_id) == (PromptKind.USAGE_LIMIT, "escalate-usage-limit")


def test_payments_rule_is_for_real_prompts_only():
    policy = load_policy(DEFAULT_POLICY_FILE)
    pane = make_pane()
    real = policy.decide(pane, PromptKind.PERMISSION, "stripe charges create --amount 5")
    assert real.rule_id == "escalate-payments"
    banner = policy.decide(pane, PromptKind.USAGE_LIMIT, "You've hit your limit; purchase more credits")
    assert banner.rule_id == "escalate-usage-limit"
    error = policy.decide(pane, PromptKind.ERROR_STALL, "retry; invoice mentioned")
    assert error.rule_id != "escalate-payments"


# --- c. typed-but-unsent composer text ---------------------------------------------------------------

def test_unsent_composer_text_is_ignored_not_none():
    c = classify(fx("synthetic_claude_unsent_input.txt"), Harness.CLAUDE)
    assert c.kind is PromptKind.UNSENT_INPUT and c.proposed_keys == ()
    f = decide_for(fx("synthetic_claude_unsent_input.txt"))
    assert (f.verdict, f.rule_id) == (Verdict.IGNORE, "ignore-unsent-input")


def test_codex_unsent_text():
    screen = "• Done.\n\n› run the tests please\n\n  GPT-6 medium · Context 76% left · ~/p\n"
    assert classify(screen, Harness.CODEX).kind is PromptKind.UNSENT_INPUT


def test_empty_composer_stays_idle():
    assert classify(fx("claude_idle.txt"), Harness.CLAUDE).kind is PromptKind.DONE_IDLE


# --- d. login prompts on stale panes ----------------------------------------------------------------

def test_login_prompt_is_auth_required_even_with_an_old_error_above():
    assert classify(fx("claude_login_prompt.txt"), Harness.CLAUDE).kind is PromptKind.AUTH_REQUIRED
    stale = classify(fx("synthetic_claude_stale_login_old_error.txt"), Harness.CLAUDE)
    assert stale.kind is PromptKind.AUTH_REQUIRED
    f = decide_for(fx("synthetic_claude_stale_login_old_error.txt"))
    assert (f.verdict, f.rule_id) == (Verdict.ESCALATE, "escalate-auth-required")


def test_auth_required_escalates_once_per_pane_even_when_the_text_changes(tmp_path):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), fx("claude_login_prompt.txt"))
    attention = AttentionCenter()
    audit = AuditLog(tmp_path / "audit.jsonl")
    ledger = EscalationLedger(tmp_path / "ledger.json")

    def finding(screen):
        c = classify(screen, pane.harness)
        return Finding(pane, c.kind, c.excerpt, (), Verdict.ESCALATE, "escalate-auth-required", "login", c.action)

    first = act(finding(fx("claude_login_prompt.txt")), apply=True, screens=fleet, sink=fleet, audit=audit,
                attention=attention, ledger=ledger)
    changed = fx("claude_login_prompt.txt").replace("REDACTED", "OTHERSTATE")
    second = act(finding(changed), apply=True, screens=fleet, sink=fleet, audit=audit, attention=attention,
                 ledger=EscalationLedger(tmp_path / "ledger.json"))  # a new process reads the same file
    assert first.result is ActResult.ESCALATED and second.result is ActResult.ALREADY_ESCALATED
    assert len(attention.open_items()) == 1 and fleet.sent == []
    assert [r["result"] for r in audit.read()] == ["escalated"]


def test_ledger_entries_expire(tmp_path):
    now = [1000.0]
    ledger = EscalationLedger(tmp_path / "l.json", ttl_s=60, clock=lambda: now[0])
    pane = make_pane()
    f = Finding(pane, PromptKind.AUTH_REQUIRED, "x", (), Verdict.ESCALATE, "r", "why")
    assert not ledger.already(f)
    ledger.mark(f)
    assert ledger.already(f)
    now[0] += 61
    assert not ledger.already(f)
