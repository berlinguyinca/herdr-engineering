"""Drift watch: has a session wandered away from what it was started for?

Deterministic, no model. The prompts list of `summary history --json` (read through `session_history`) gives the
first prompt, taken as the objective, and the latest ones; a TF-IDF cosine over their words says how much they
share. A session with at least `min_prompts` prompts whose recent window shares little with the objective is
reported with its evidence. A drift already published by `summary publish` (the `<report>.graph.json` sidecar) is
read as-is; this module never runs `summary report` or `publish`."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from .. import session_history as sh
from .models import LOCAL_MACHINE, PaneRef

DEFAULT_MIN_PROMPTS = 10
DEFAULT_WINDOW = 5
DEFAULT_THRESHOLD = 0.10
ADVICE = "consider a fresh session"
_WORD = re.compile(r"[a-z0-9_]{3,}")
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]+$")
_STOP = frozenset("""the and for that this with from into have has had are was were will would should could can not but
you your our out all any now then than also just still more some what when where which while why how too use using used
make made let its them they there their here been being does did done get got add new one two see yet via per""".split())


class DriftSource(StrEnum):
    LEXICAL = "lexical"
    PUBLISHED = "published"


@dataclass(frozen=True)
class DriftFinding:
    source: DriftSource
    prompts_total: int
    advice: str = ADVICE
    similarity: float | None = None
    objective_prompt: int | None = None
    objective: str | None = None
    recent_prompts: list[int] | None = None
    drift_at: int | None = None
    note: str | None = None


def _terms(text: str) -> list[str]:
    return [w for w in _WORD.findall(text.lower()) if w not in _STOP]


def similarity(a: str, b: str, corpus: Sequence[str]) -> float:
    """Cosine of the TF-IDF vectors of `a` and `b`, with idf taken over `corpus` (the session's prompts)."""
    docs = [set(_terms(d)) for d in corpus]
    idf = lambda t: math.log((1 + len(docs)) / (1 + sum(t in d for d in docs))) + 1.0  # noqa: E731
    va, vb = ({t: n * idf(t) for t, n in Counter(_terms(x)).items()} for x in (a, b))
    dot = sum(w * vb.get(t, 0.0) for t, w in va.items())
    norm = math.sqrt(sum(w * w for w in va.values())) * math.sqrt(sum(w * w for w in vb.values()))
    return round(dot / norm, 4) if norm else 0.0


# Prompts that are not the user's own objective: a handoff briefing (herdr-handoff's resume and takeover prompts
# and document headings, a supervisor brief), text a harness injected, a compaction continuation. Matched on the
# prompt's start because history clips each prompt to its first 120 characters.
_BOILERPLATE = re.compile(
    r"^\s*(?:resume (?:this private )?herdr(?:-eng)? handoff|# handoff\b|# supervisor handoff brief|"
    r"first read the full handoff|your briefing is |goal:\s|the handoff briefing|handoff briefing|"
    r"this session is being continued|base directory for this skill|caveat: the messages below|"
    r"\[request interrupted|<[a-z-]+[ >]|continue from where you left off|# \S)", re.IGNORECASE)
# "Read BRIEF.md and carry it out": the objective lives in the file, not in the prompt.
_POINTER = re.compile(r"^\s*(?:read|see|open|follow|carry out)\b[^\n]{0,80}?\S+\.(?:md|txt)\b", re.IGNORECASE)
_SLASH_ONLY = re.compile(r"^\s*/[\w:.-]+(?:\s+\S{1,40})?\s*$")
MIN_OBJECTIVE_TERMS = 6
DEFAULT_MIN_RECENT = 3


def is_real_prompt(text: str, *, min_terms: int = MIN_OBJECTIVE_TERMS) -> bool:
    """A prompt the user wrote about the work: not boilerplate, not a bare slash command, and long enough."""
    return not (_BOILERPLATE.match(text) or _SLASH_ONLY.match(text) or _POINTER.match(text)) and len(_terms(text)) >= min_terms


def _objective(prompts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The first real prompt; None when a prompt without kept text comes before it (it might have been the objective)."""
    for p in sorted(prompts, key=lambda p: p["n"]):
        text = p.get("text")
        if not isinstance(text, str) or not text.strip():
            return None
        if is_real_prompt(text):
            return p
    return None


def assess_history(history: dict[str, Any], *, min_prompts: int = DEFAULT_MIN_PROMPTS, window: int = DEFAULT_WINDOW,
                   threshold: float = DEFAULT_THRESHOLD, min_recent: int = DEFAULT_MIN_RECENT) -> DriftFinding | None:
    """A finding when the recent real prompts share less than `threshold` with the first real prompt, else None.

    Conservative on purpose: the objective is the first real prompt (handoff briefings, injected text, bare slash
    commands and very short prompts are skipped), the session needs `min_prompts` real prompts (prompts whose text
    was not kept count as real, those recognised as boilerplate do not) and the window needs `min_recent` of them."""
    prompts = [p for p in history.get("prompts") or [] if isinstance(p, dict) and isinstance(p.get("n"), int)]
    total = history.get("prompts_total")
    total = total if isinstance(total, int) else len(prompts)
    texts = [p for p in prompts if isinstance(p.get("text"), str) and p["text"].strip()]
    skipped = [p for p in texts if not is_real_prompt(p["text"])]
    first = _objective(prompts)
    if total - len(skipped) < min_prompts or first is None:
        return None
    recent = [p for p in texts if p["n"] > total - window and p["n"] > first["n"] and is_real_prompt(p["text"])]
    if len(recent) < min_recent:
        return None
    corpus = [p["text"] for p in texts]
    score = similarity(first["text"], " ".join(p["text"] for p in recent), corpus)
    if score >= threshold:
        return None
    return DriftFinding(DriftSource.LEXICAL, total, similarity=score, objective_prompt=first["n"],
                        objective=" ".join(first["text"].split())[:160], recent_prompts=[p["n"] for p in recent])


def published_drift(home: Path, agent: str, session_id: str) -> DriftFinding | None:
    """The drift an earlier `summary publish` recorded in its graph sidecar, read-only; None when there is none."""
    if not _SAFE_ID.match(agent) or not _SAFE_ID.match(session_id) or session_id.startswith("."):
        return None
    side = home / ".cache/herdr-engineering/summary" / f"{agent}-{session_id}.md.graph.json"
    try:
        graph = json.loads(side.read_text())
    except (OSError, ValueError):
        return None
    drift = graph.get("drift") if isinstance(graph, dict) else None
    if not isinstance(drift, dict) or not isinstance(drift.get("at"), int):
        return None
    total = graph.get("total_prompts")
    note = drift.get("note")
    return DriftFinding(DriftSource.PUBLISHED, total if isinstance(total, int) else 0, drift_at=drift["at"],
                        note=note if isinstance(note, str) and note else None)


def scan_drift(home: Path, panes: Sequence[PaneRef], *, min_prompts: int = DEFAULT_MIN_PROMPTS,
               window: int = DEFAULT_WINDOW, threshold: float = DEFAULT_THRESHOLD) -> list[dict[str, Any]]:
    """Findings for the local panes with a session id; one row each, a published drift taking precedence."""
    rows: list[dict[str, Any]] = []
    for pane in panes:
        if pane.machine != LOCAL_MACHINE or not pane.session_id:
            continue
        finding = published_drift(home, pane.agent, pane.session_id)
        if finding is None:
            res = sh.resolve(agent=pane.agent, session=pane.session_id, cwd=pane.cwd, home=home)
            if res.path:
                finding = assess_history(sh.read_history(res, home=home, max_events=1), min_prompts=min_prompts,
                                         window=window, threshold=threshold)
        if finding is not None:
            rows.append({"pane": pane.key, "agent": pane.agent, "session": pane.session_id,
                         **{k: v.value if isinstance(v, DriftSource) else v for k, v in finding.__dict__.items()}})
    return rows


def render_drift(rows: list[dict[str, Any]]) -> list[str]:
    lines = []
    for r in rows:
        if r["source"] == DriftSource.PUBLISHED.value:
            evidence = f"published drift graph: drifted at prompt {r['drift_at']}" + (f" ({r['note']})" if r["note"] else "")
        else:
            recent = ", ".join(map(str, r["recent_prompts"]))
            evidence = (f"prompts {recent} share {r['similarity']:.2f} with prompt {r['objective_prompt']} "
                        f"(\"{r['objective'][:80]}\"), {r['prompts_total']} prompts in all")
        lines.append(f"- {r['pane']} ({r['agent']}): {r['advice']}; {evidence}")
    return lines
