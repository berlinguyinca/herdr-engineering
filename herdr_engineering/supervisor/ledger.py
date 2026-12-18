"""Token and cost ledger per session, pane, harness and model, split into orchestrators (Opus), executors
(qwen4 on pi) and the rest, so the saving from local models is visible.

Read-only and deterministic. Transcripts come from the same stores `session_history` (behind `summary history`)
reads; claude and pi are parsed here because the model id, which `summary history` drops, is needed, codex goes
through `session_history.read_history` (its record names no model). `agent-mine` carries no token data, so it is
not a source. Prices come from a strict YAML table; a model without a price reports tokens with cost unknown."""

from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from .. import session_history as sh
from .models import PaneRef

DEFAULT_PRICING_FILE = Path(str(resources.files(__package__) / "data" / "supervisor-pricing.default.yaml"))
KINDS = ("input", "cache_write", "cache_read", "output")
_PRICE_KEYS = set(KINDS)
_RULE_KEYS = {"match", "class", "local"} | _PRICE_KEYS
_UNKNOWN_MODEL = "unknown"


class PricingError(ValueError):
    pass


class ModelClass(StrEnum):
    ORCHESTRATOR = "orchestrator"
    EXECUTOR = "executor"
    OTHER = "other"


class CostStatus(StrEnum):
    KNOWN = "known"
    LOCAL = "local"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ModelPrice:
    patterns: tuple[str, ...]
    model_class: ModelClass
    local: bool
    prices: dict[str, float | None]

    def price_for(self, kind: str) -> float | None:
        return self.prices.get(kind)

    def cost(self, tokens: dict[str, int]) -> tuple[float | None, CostStatus]:
        if self.local:
            return 0.0, CostStatus.LOCAL
        total = 0.0
        for kind in KINDS:
            if tokens.get(kind, 0) and self.prices.get(kind) is None:
                return None, CostStatus.UNKNOWN
            total += tokens.get(kind, 0) * (self.prices.get(kind) or 0.0) / 1e6
        if not any(self.prices.get(k) is not None for k in KINDS):
            return None, CostStatus.UNKNOWN
        return total, CostStatus.KNOWN


@dataclass(frozen=True)
class Pricing:
    currency: str
    rules: tuple[ModelPrice, ...]

    def match(self, model: str, provider: str | None = None) -> ModelPrice | None:
        names = [model.lower()] + ([f"{provider}/{model}".lower()] if provider else [])
        return next((r for r in self.rules if any(fnmatch.fnmatchcase(n, p.lower()) for n in names for p in r.patterns)),
                    None)


def _number(rule_id: str, key: str, value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise PricingError(f"rule {rule_id}: {key} must be a non-negative number or null")
    return float(value)


def _rule(raw: Any, index: int) -> ModelPrice:
    if not isinstance(raw, dict):
        raise PricingError(f"rule {index}: must be a mapping")
    if unknown := set(raw) - _RULE_KEYS:
        raise PricingError(f"rule {index}: unknown keys {sorted(unknown)}")
    match = raw.get("match")
    if not isinstance(match, list) or not match or not all(isinstance(m, str) and m for m in match):
        raise PricingError(f"rule {index}: match must be a non-empty list of patterns")
    try:
        model_class = ModelClass(raw.get("class"))
    except ValueError:
        raise PricingError(f"rule {index}: class must be one of {[c.value for c in ModelClass]}") from None
    local = raw.get("local", False)
    if not isinstance(local, bool):
        raise PricingError(f"rule {index}: local must be true or false")
    prices = {k: _number(str(index), k, raw.get(k)) for k in KINDS}
    if local and any(v is not None for v in prices.values()):
        raise PricingError(f"rule {index}: a local model has no prices")
    return ModelPrice(tuple(match), model_class, local, prices)


def parse_pricing(text: str) -> Pricing:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PricingError(f"not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise PricingError("the pricing file must be a mapping")
    if unknown := set(data) - {"version", "currency", "models"}:
        raise PricingError(f"unknown top-level keys {sorted(unknown)}")
    if data.get("version") != 1:
        raise PricingError("version must be 1")
    if not isinstance(data.get("models"), list):
        raise PricingError("models must be a list")
    return Pricing(str(data.get("currency", "USD")), tuple(_rule(r, i) for i, r in enumerate(data["models"], 1)))


def user_pricing_file() -> Path:
    return Path.home() / ".config" / "herdr-eng" / "supervisor-pricing.yaml"


def load_pricing(path: Path | str | None = None) -> Pricing:
    """`path`, else the user's pricing file when present, else the packaged default."""
    target = Path(path) if path else (user_pricing_file() if user_pricing_file().is_file() else DEFAULT_PRICING_FILE)
    try:
        return parse_pricing(target.read_text())
    except OSError as exc:
        raise PricingError(f"cannot read {target}: {exc}") from exc
    except PricingError as exc:
        raise PricingError(f"{target}: {exc}") from exc


# --- reading transcripts ---------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Usage:
    harness: str
    session: str
    model: str
    provider: str | None
    ts: str | None
    tokens: dict[str, int]


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _lines(path: Path) -> Iterator[dict[str, Any]]:
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"usage"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield row
    except OSError:
        return


def _claude_usage(path: Path, session: str, seen: set[str]) -> Iterator[Usage]:
    for d in _lines(path):
        msg = d.get("message")
        u = msg.get("usage") if isinstance(msg, dict) else None
        if d.get("type") != "assistant" or not isinstance(u, dict):
            continue
        mid = msg.get("id")
        if isinstance(mid, str):
            if mid in seen:  # one message is repeated on each of its content blocks
                continue
            seen.add(mid)
        tokens = {"input": _int(u.get("input_tokens")), "cache_write": _int(u.get("cache_creation_input_tokens")),
                  "cache_read": _int(u.get("cache_read_input_tokens")), "output": _int(u.get("output_tokens"))}
        if any(tokens.values()):
            yield Usage("claude", session, str(msg.get("model") or _UNKNOWN_MODEL), None,
                        sh.normalize_ts(d.get("timestamp")), tokens)


def _pi_usage(path: Path, session: str) -> Iterator[Usage]:
    for d in _lines(path):
        m = d.get("message")
        u = m.get("usage") if isinstance(m, dict) else None
        if d.get("type") != "message" or not isinstance(m, dict) or m.get("role") != "assistant" \
                or not isinstance(u, dict):
            continue
        tokens = {"input": _int(u.get("input")), "cache_write": _int(u.get("cacheWrite")),
                  "cache_read": _int(u.get("cacheRead")), "output": _int(u.get("output"))}
        if any(tokens.values()):
            provider = m.get("provider")
            yield Usage("pi", session, str(m.get("model") or _UNKNOWN_MODEL),
                        provider if isinstance(provider, str) else None, sh.normalize_ts(d.get("timestamp")), tokens)


def _codex_usage(path: Path, home: Path) -> Iterator[Usage]:
    session = path.stem.split("-", 6)[-1]
    history = sh.read_history(sh.Resolution(agent="codex", path=str(path), session_id=session, method="explicit"),
                              home=home, max_events=1)
    for row in history.get("usage", []):
        yield Usage("codex", session, _UNKNOWN_MODEL, None, row.get("ts"),
                    {"input": _int(row.get("fresh")), "cache_write": 0, "cache_read": _int(row.get("cached")),
                     "output": 0})


def _transcripts(home: Path, cutoff: float) -> Iterator[tuple[str, Path]]:
    for harness, rel in (("claude", ".claude/projects"), ("pi", ".pi/agent/sessions"), ("codex", ".codex/sessions")):
        root = home / rel
        for path in sorted(root.rglob("*.jsonl")) if root.is_dir() else []:
            try:
                if path.stat().st_mtime >= cutoff:
                    yield harness, path
            except OSError:
                continue


def _usages(home: Path, cutoff: float) -> Iterator[Usage]:
    seen: set[str] = set()
    for harness, path in _transcripts(home, cutoff):
        if harness == "claude":
            parts = path.parts
            session = parts[parts.index("subagents") - 1] if "subagents" in parts else path.stem
            yield from _claude_usage(path, session, seen)
        elif harness == "pi":
            yield from _pi_usage(path, path.stem.split("_", 1)[-1])
        else:
            yield from _codex_usage(path, home)


# --- aggregation -----------------------------------------------------------------------------------------------

def _zero() -> dict[str, int]:
    return {**dict.fromkeys(KINDS, 0), "total": 0}


def _add(into: dict[str, int], tokens: dict[str, int]) -> None:
    for k in KINDS:
        into[k] += tokens[k]
    into["total"] += sum(tokens[k] for k in KINDS)


def _bucket() -> dict[str, Any]:
    return {"tokens": _zero(), "cost_usd": 0.0, "unpriced_tokens": 0, "priced": False}


def _fold(bucket: dict[str, Any], row: dict[str, Any]) -> None:
    _add(bucket["tokens"], row["tokens"])
    if row["cost_usd"] is None:
        bucket["unpriced_tokens"] += row["tokens"]["total"]
    else:
        bucket["cost_usd"] += row["cost_usd"]
        bucket["priced"] = True


def _finish(bucket: dict[str, Any]) -> dict[str, Any]:
    cost = round(bucket["cost_usd"], 6) if bucket["priced"] else None
    return {"tokens": bucket["tokens"], "cost_usd": cost, "unpriced_tokens": bucket["unpriced_tokens"]}


def build_ledger(home: Path, pricing: Pricing, *, now: float, since_s: float,
                 panes: Sequence[PaneRef] = ()) -> dict[str, Any]:
    cutoff = now - since_s
    floor = sh.normalize_ts(cutoff)
    pane_of = {p.session_id: p.key for p in panes if p.session_id}
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for u in _usages(home, cutoff):
        if u.ts is not None and floor is not None and u.ts < floor:
            continue
        row = grouped.setdefault((u.harness, u.session, u.model), {"provider": u.provider, "tokens": _zero(),
                                                                    "messages": 0})
        _add(row["tokens"], u.tokens)
        row["messages"] += 1
    sessions: list[dict[str, Any]] = []
    buckets: dict[str, dict[str, dict[str, Any]]] = {"by_class": {}, "by_harness": {}, "by_model": {}}
    total, unknown_models = _bucket(), set()
    for (harness, session, model), g in sorted(grouped.items()):
        price = pricing.match(model, g["provider"])
        model_class = price.model_class if price else ModelClass.OTHER
        cost, status = price.cost(g["tokens"]) if price else (None, CostStatus.UNKNOWN)
        if status is CostStatus.UNKNOWN:
            unknown_models.add(model)
        row = {"session": session, "pane": pane_of.get(session), "harness": harness, "model": model,
               "class": model_class.value, "tokens": g["tokens"], "messages": g["messages"],
               "cost_status": status.value, "cost_usd": None if cost is None else round(cost, 6)}
        sessions.append(row)
        for name, key in (("by_class", model_class.value), ("by_harness", harness), ("by_model", model)):
            _fold(buckets[name].setdefault(key, _bucket()), row)
        _fold(total, row)
    totals = _finish(total)
    executor = buckets["by_class"].get(ModelClass.EXECUTOR.value)
    share = (executor["tokens"]["total"] / totals["tokens"]["total"]
             if executor and totals["tokens"]["total"] else 0.0)
    return {"window": {"since_s": since_s, "from": cutoff, "to": now}, "currency": pricing.currency,
            "sessions": sessions, "totals": totals,
            **{name: {k: _finish(b) for k, b in group.items()} for name, group in buckets.items()},
            "unknown_models": sorted(unknown_models), "executor_token_share": round(share, 4)}


_TOKEN = re.compile(r"(\d)(?=(\d{3})+$)")


def _n(value: int) -> str:
    return _TOKEN.sub(r"\1,", str(value))


def _cost(bucket: dict[str, Any]) -> str:
    cost = bucket["cost_usd"]
    base = "unknown" if cost is None else f"{cost:.2f}"
    return base + (f" (+{_n(bucket['unpriced_tokens'])} tokens unpriced)" if cost is not None and bucket["unpriced_tokens"]
                   else "")


def render_ledger(ledger: dict[str, Any], *, heading: str = "# Token ledger") -> str:
    hours = ledger["window"]["since_s"] / 3600
    lines = [f"{heading} (last {hours:.1f}h, {ledger['currency']})", "",
             f"Total {_n(ledger['totals']['tokens']['total'])} tokens, cost {_cost(ledger['totals'])}; "
             f"executors ran {ledger['executor_token_share'] * 100:.1f}% of the tokens", ""]
    lines += [f"- {c}: {_n(b['tokens']['total'])} tokens, cost {_cost(b)}" for c, b in ledger["by_class"].items()] \
        or ["- no usage in the window"]
    lines += ["", "By model:"] + [f"- {m}: {_n(b['tokens']['total'])} tokens, cost {_cost(b)}"
                                 for m, b in ledger["by_model"].items()]
    if ledger["unknown_models"]:
        lines += ["", "Cost unknown (no price in the table): " + ", ".join(ledger["unknown_models"])]
    return "\n".join(lines) + "\n"
