"""`sweep capacity`: footer parsing against real captured panes, closed-enum reasons, per-host counts, rendering and the CLI."""
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from herdr_engineering import fleet_capacity as cap
from herdr_engineering import fleet_sweep as fsw
from herdr_engineering.fleet_capacity import CapacityReason as R
from tests.test_fleet_sweep import ROOT
from tests.test_fleet_triage import SAMPLES, sample


def row(pane_id="w1:p1", status="idle", agent="claude", host="local"):
    return fsw.PaneRow(host=host, agent=agent, status=fsw.PaneStatus(status), cwd="/r", title="t", label="", pane_id=pane_id,
                       session_id=None, handoff_id=None)


# ---- footer parsing ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name,used,source,model", [
    ("codex_idle.txt", 19.0, cap.ContextSource.CONTEXT_LEFT, "GPT-6-Astra"),
    ("codex_usage_limit.txt", 24.0, cap.ContextSource.CONTEXT_LEFT, "GPT-6-Astra"),
    ("pi_retryable_error.txt", 62.0, cap.ContextSource.CTX_FRACTION, "metabolomics/qwen4"),
    ("synthetic_pi_stream_ended_loop.txt", 62.0, cap.ContextSource.CTX_FRACTION, "metabolomics/qwen4"),
])
def test_real_footers_give_context_and_model(name, used, source, model):
    got = cap.parse_footer(sample(name))
    assert (got.context_used_pct, got.source, got.model) == (used, source, model)


@pytest.mark.parametrize("name", ["claude_idle.txt", "claude_done.txt", "claude_login_prompt.txt", "pi_idle.txt"])
def test_a_footer_without_a_figure_stays_unknown_not_zero(name):
    got = cap.parse_footer(sample(name))
    assert got.context_used_pct is None or got.source is not None
    if name.startswith("claude"):
        assert got.context_used_pct is None and got.model is None        # "Context: this session is long" is prose, not a figure


@pytest.mark.parametrize("text,used", [
    ("Context left until auto-compact: 12%", 88.0),
    ("Context used: 41%", 41.0),
    ("73% context used", 73.0),
    ("62% of context full", 62.0),
    ("ctx 81k/131k 62%", 62.0),
    ("Context 140% left", None),                 # not a percentage
    ("Context -5% left", None),
    ("the context 50% rule", None),               # prose
    ("", None), (None, None),
])
def test_conservative_patterns(text, used):
    assert cap.parse_footer(text).context_used_pct == used


def test_only_the_footer_is_read_not_old_scrollback_and_ansi_is_stripped():
    old = "Context 10% left\n" + "\n".join(f"line {i}" for i in range(30))
    assert cap.parse_footer(old).context_used_pct is None
    assert cap.parse_footer("\x1b[2mContext 60% left\x1b[0m\r\n").context_used_pct == 40.0
    assert cap.parse_footer("Context 60% left\nContext 20% left\n").context_used_pct == 80.0        # the bottom-most figure wins


# ---- reasons -------------------------------------------------------------------------------------------------------
def test_handoff_candidate_over_threshold_only():
    over = cap.assess(row(status="working"), "GPT-6 medium · Context 40% left · ~/x")
    at = cap.assess(row(status="working"), "GPT-6 medium · Context 50% left · ~/x")
    assert R.HANDOFF_CANDIDATE in over.reasons and R.HANDOFF_CANDIDATE not in at.reasons       # 50% used is not over 50%
    assert "handoff" in over.recommendation and "advice only" in over.recommendation
    assert cap.assess(row(status="working"), "Context 40% left", cap.CapacityConfig(handoff_at=70)).reasons == ()


def test_idle_pane_holding_context():
    idle = cap.assess(row(status="idle"), "Context 60% left")
    done = cap.assess(row(status="done"), "Context 60% left")
    busy = cap.assess(row(status="working"), "Context 60% left")
    small = cap.assess(row(status="idle"), "Context 90% left")
    assert R.IDLE_HOLDING_CONTEXT in idle.reasons and R.IDLE_HOLDING_CONTEXT in done.reasons
    assert R.IDLE_HOLDING_CONTEXT not in busy.reasons and small.reasons == ()


def test_usage_limit_hint_and_warning_are_different_reasons_with_redacted_evidence():
    hit = cap.assess(row(), sample("codex_usage_limit.txt"))
    warn = cap.assess(row(), sample("codex_idle.txt"))
    assert R.USAGE_LIMIT_HINT in hit.reasons and R.LIMIT_WARNING not in hit.reasons and "limit" in hit.evidence.lower()
    assert R.LIMIT_WARNING in warn.reasons and R.USAGE_LIMIT_HINT not in warn.reasons and "3% left" in warn.evidence
    secret = "you hit your weekly limit ghp_" + "A1b2C3d4E5" * 4
    assert "A1b2C3d4E5A1b2C3d4E5" not in cap.assess(row(), secret).evidence


def test_no_tail_means_unknown_everything_and_no_reasons():
    c = cap.assess(row(), None)
    assert (c.context_used_pct, c.model, c.reasons, c.recommendation) == (None, None, (), "")


# ---- per host ------------------------------------------------------------------------------------------------------
def test_counts_per_host_and_harness_and_unreachable_hosts_are_listed():
    ok = fsw.HostResult(fsw.Host("local", None), fsw.HostStatus.OK, panes=[row("a", agent="claude"), row("b", agent="codex"), row("c", agent="claude")])
    down = fsw.HostResult(fsw.Host("beast", "beast"), fsw.HostStatus.UNREACHABLE, error="did not answer")
    hosts, panes = cap.build([ok, down], {("local", "b"): "GPT-6 · Context 10% left"})
    assert [(h.host, h.pane_count, h.by_harness, h.flagged) for h in hosts] == [("local", 3, {"claude": 2, "codex": 1}, 1), ("beast", 0, {}, 0)]
    text = cap.render(hosts, panes)
    assert "claude 2, codex 1" in text and "BEAST" not in text and "beast: UNREACHABLE - did not answer" in text
    assert "unknown" in text and "handoff_candidate" in text and "context unknown for 2 pane(s)" in text
    doc = cap.to_document(hosts, panes, cap.CapacityConfig(), "2026-12-18T00:00:00Z")
    assert doc["handoff_candidates"] == ["local/b"] and doc["thresholds"]["handoff_at"] == 50
    json.dumps(doc)


def test_render_without_panes():
    assert "no agent panes" in cap.render([], [])


# ---- collection and CLI against a real program standing in for herdr ------------------------------------------------
def fake_herdr(tmp_path: Path, panes: list[dict], tails: dict[str, str]) -> Path:
    (tmp_path / "tails").mkdir(exist_ok=True)
    for pid, text in tails.items():
        (tmp_path / "tails" / pid).write_text(text)
    (tmp_path / "panes.json").write_text(json.dumps({"result": {"panes": panes}}))
    script = tmp_path / "herdr"
    script.write_text(f"""#!/bin/sh
case "$1 $2" in
  "pane list") echo "$1 $2" >> {tmp_path}/verbs.log; cat {tmp_path}/panes.json ;;
  "pane read") echo "$1 $2" >> {tmp_path}/verbs.log; cat {tmp_path}/tails/"$3" 2>/dev/null ;;
  "machine list") echo "$1 $2" >> {tmp_path}/verbs.log; echo '[]' ;;
  *) echo "$1 $2" >> {tmp_path}/verbs.log; exit 1 ;;
esac
""")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def cli(*args, herdr):
    env = dict(os.environ, HERDR_BIN_PATH=str(herdr))
    return subprocess.run([sys.executable, "-m", "herdr_engineering.cli", *args], capture_output=True, text=True, cwd=ROOT, timeout=120,
                          check=False, env=env)


PANES = [{"agent": "codex", "agent_status": "idle", "pane_id": "w1:p1", "cwd": "/r"},
         {"agent": "claude", "agent_status": "working", "pane_id": "w1:p2", "cwd": "/r"},
         {"agent": "shell", "pane_id": "w1:p3", "cwd": "/r"}]


def test_cli_capacity_text_and_json(tmp_path):
    herdr = fake_herdr(tmp_path, PANES, {"w1:p1": "stuff\nGPT-6-Astra medium · Context 30% left · ~/r\n"})
    done = cli("sweep", "capacity", herdr=herdr)
    assert done.returncode == 0 and "handoff_candidate" in done.stdout and "GPT-6-Astra" in done.stdout and "handoff" in done.stdout
    doc = json.loads(cli("sweep", "capacity", "--json", herdr=herdr).stdout)
    assert doc["hosts"][0]["pane_count"] == 2 and doc["handoff_candidates"] == ["local/w1:p1"]
    pane = next(p for p in doc["panes"] if p["pane_id"] == "w1:p2")
    assert pane["context_used_pct"] is None and pane["model"] is None
    strict = json.loads(cli("sweep", "capacity", "--json", "--handoff-at", "80", herdr=herdr).stdout)
    assert strict["handoff_candidates"] == []


def test_cli_capacity_unknown_host_and_unreachable_herdr(tmp_path):
    herdr = fake_herdr(tmp_path, PANES, {})
    assert cli("sweep", "capacity", "--host", "nope", herdr=herdr).returncode == 2
    done = cli("sweep", "capacity", herdr=tmp_path / "does-not-exist")
    assert done.returncode == 0 and ("ERROR" in done.stdout or "UNREACHABLE" in done.stdout)


def test_capacity_never_writes_into_a_pane(tmp_path):
    """The fake herdr rejects every verb except `pane list`, `pane read` and `machine list`: a write would exit 1 and show up."""
    herdr = fake_herdr(tmp_path, PANES, {})
    assert cli("sweep", "capacity", herdr=herdr).returncode == 0
    called = set((tmp_path / "verbs.log").read_text().splitlines())
    assert called and called <= {"pane list", "pane read", "machine list"}


@pytest.mark.parametrize("reason,fragment", [
    (R.HANDOFF_CANDIDATE, "handoff"), (R.IDLE_HOLDING_CONTEXT, "idle"), (R.USAGE_LIMIT_HINT, "usage limit hit"),
    (R.LIMIT_WARNING, "close")])
def test_each_reason_has_its_own_advice_and_no_reason_has_none(reason, fragment):
    def mk(*rs):
        return cap.PaneCapacity("local", "w1:p1", "pi", "idle", None, None, None, tuple(rs))
    assert fragment in mk(reason).recommendation
    assert mk().recommendation == ""
