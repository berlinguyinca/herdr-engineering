"""Drift watch: lexical topic shift from the prompts list of `summary history --json`, plus a published drift graph."""

import json
from pathlib import Path

from herdr_engineering.cli import _build_parser
from herdr_engineering.supervisor.cli import Services, execute
from herdr_engineering.supervisor.drift import (
    DriftSource,
    assess_history,
    is_real_prompt,
    published_drift,
    similarity,
)
from tests.supervisor.memory_fleet import MemoryFleet, make_pane

HIST = Path(__file__).parent / "fixtures" / "history"
NOW = 1796817600.0


def load(name):
    return json.loads((HIST / f"{name}.json").read_text())


def test_similarity_is_zero_for_disjoint_topics_and_high_for_the_same_one():
    corpus = ["fix kafka consumer offset commit retry", "redesign landing page hero banner typography"]
    assert similarity("fix kafka consumer offset", "redesign landing page hero", corpus) == 0.0
    assert similarity("fix kafka consumer offset commit", "kafka consumer offset retry", corpus) > 0.4
    assert similarity("", "anything here", corpus) == 0.0


def test_drifted_session_is_flagged_with_evidence():
    finding = assess_history(load("drifted"), min_prompts=10, window=5, threshold=0.10)
    assert finding is not None and finding.source is DriftSource.LEXICAL
    assert finding.similarity < 0.10 and finding.prompts_total == 12
    assert finding.recent_prompts == [10, 11, 12]  # the last five prompts, minus 8 and 9 which carry no text
    assert finding.objective_prompt == 1 and "Kafka" in finding.objective
    assert "fresh session" in finding.advice


def test_steady_session_is_not_flagged():
    assert assess_history(load("steady"), min_prompts=10, window=5, threshold=0.10) is None


def test_short_session_is_never_flagged_whatever_it_says():
    assert assess_history(load("short"), min_prompts=10, window=5, threshold=0.10) is None
    assert assess_history(load("short"), min_prompts=6, window=3, threshold=0.10) is not None


def test_no_text_for_the_objective_means_no_verdict():
    history = load("drifted")
    del history["prompts"][0]["text"]
    assert assess_history(history, min_prompts=10, window=5, threshold=0.10) is None


def test_published_graph_drift_is_read_not_recomputed(tmp_path):
    cache = tmp_path / ".cache/herdr-engineering/summary"
    cache.mkdir(parents=True)
    graph = {"total_prompts": 12, "segments": [], "totals": {}, "drift": {"at": 7, "note": "moved to landing page work"}}
    (cache / "pi-sess-drift.md.graph.json").write_text(json.dumps(graph))
    (cache / "pi-sess-steady.md.graph.json").write_text(json.dumps({**graph, "drift": None}))
    (cache / "pi-sess-broken.md.graph.json").write_text("{not json")
    found = published_drift(tmp_path, "pi", "sess-drift")
    assert found is not None and found.source is DriftSource.PUBLISHED
    assert found.drift_at == 7 and found.note == "moved to landing page work" and found.prompts_total == 12
    assert published_drift(tmp_path, "pi", "sess-steady") is None
    assert published_drift(tmp_path, "pi", "sess-broken") is None
    assert published_drift(tmp_path, "pi", "sess-missing") is None
    assert published_drift(tmp_path, "pi", "../etc") is None


def _pi_record(path: Path, texts: list[str]) -> None:
    lines = [{"type": "message", "id": f"u{i}", "timestamp": f"2026-12-09T09:{i:02d}:00.000Z",
              "message": {"role": "user", "content": t}} for i, t in enumerate(texts, 1)]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")


def _digest(tmp_path, home, panes, capsys, *extra):
    fleet = MemoryFleet()
    for p in panes:
        fleet.add(p, "idle")
    args = _build_parser().parse_args(["supervisor", "digest", "--json", "--since", "24h", *extra])
    execute(args, Services(fleet=fleet, state=tmp_path / "state", home=home, clock=lambda: NOW))
    return json.loads(capsys.readouterr().out)


def test_digest_lists_drifted_panes_from_real_transcripts(tmp_path, capsys):
    home = tmp_path / "home"
    texts = [t["text"] for t in load("drifted")["prompts"] if "text" in t]
    sessions = home / ".pi/agent/sessions/--work-proj--"
    _pi_record(sessions / "2026-12-09T09-00-00-000Z_sess-drift.jsonl", texts)
    _pi_record(sessions / "2026-12-09T09-00-00-000Z_sess-steady.jsonl", [t["text"] for t in load("steady")["prompts"]])
    panes = [make_pane("w1:p1", agent="pi", session="sess-drift"), make_pane("w1:p2", agent="pi", session="sess-steady")]
    data = _digest(tmp_path, home, panes, capsys, "--drift-min-prompts", "10")
    assert [d["pane"] for d in data["drift"]] == ["local/w1:p1"]
    d = data["drift"][0]
    assert d["source"] == "lexical" and d["similarity"] < 0.10 and d["objective_prompt"] == 1 and d["recent_prompts"]
    quiet = _digest(tmp_path, home, panes, capsys, "--drift-min-prompts", "50")
    assert quiet["drift"] == []


def test_digest_markdown_says_consider_a_fresh_session(tmp_path, capsys):
    home = tmp_path / "home"
    _pi_record(home / ".pi/agent/sessions/--work-proj--/2026-12-09T09-00-00-000Z_sess-drift.jsonl",
               [t["text"] for t in load("drifted")["prompts"] if "text" in t])
    fleet = MemoryFleet()
    fleet.add(make_pane("w1:p1", agent="pi", session="sess-drift"), "idle")
    args = _build_parser().parse_args(["supervisor", "digest", "--since", "24h", "--drift-min-prompts", "8"])
    execute(args, Services(fleet=fleet, state=tmp_path / "state", home=home, clock=lambda: NOW))
    out = capsys.readouterr().out
    assert "## Drift watch" in out and "consider a fresh session" in out and "local/w1:p1" in out


def test_handoff_briefing_is_not_taken_as_the_objective():
    finding = assess_history(load("handoff_first_drifted"), min_prompts=10, window=5, threshold=0.10)
    assert finding is not None and finding.objective_prompt == 2 and "offset commit loss" in finding.objective


def test_handoff_first_session_that_stays_on_topic_is_not_flagged():
    assert assess_history(load("handoff_first_steady"), min_prompts=10, window=5, threshold=0.10) is None


def test_session_of_a_handoff_and_chatter_has_no_objective_and_is_not_flagged():
    assert assess_history(load("handoff_only"), min_prompts=10, window=5, threshold=0.10) is None


def test_slash_commands_and_short_acks_are_not_real_prompts():
    assert assess_history(load("slash_first"), min_prompts=10, window=5, threshold=0.10) is None
    for text in ("/compact", "/review-pr 12", "ok", "continue please", "yes do it"):
        assert not is_real_prompt(text)
    assert is_real_prompt("Fix the flaky retry logic in the Kafka consumer so offset commits survive rebalance")


def test_file_pointers_and_injected_skill_text_are_not_objectives():
    assert not is_real_prompt("Read TEST-BRIEF-4.md in this folder and carry it out now.")
    assert not is_real_prompt("Read ~/.herdr-handoffs/shepherd-app-followups.md and do items 1-4 in this repo")
    assert not is_real_prompt("# Claude in Chrome browser automation You have access to browser automation tools")


def test_too_few_real_prompts_in_the_window_is_not_flagged():
    history = load("handoff_first_drifted")
    for p in history["prompts"][-4:]:
        p["text"] = "ok"
    assert assess_history(history, min_prompts=10, window=5, threshold=0.10) is None
