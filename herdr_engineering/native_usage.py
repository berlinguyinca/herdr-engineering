"""Produce private native reports from an operator-scoped control-plane usage stream."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .control_plane import usage_spend
from .control_plane.repo import _usage_int
from .native_reports import _account, _label

if TYPE_CHECKING:
    from .control_plane.repo import ControlPlaneRepo


def _ordered_usage(streams, arrivals):
    """Merge by receipt order, keeping only one offset per stream in the normal case."""
    offsets = {}
    irregular = {}
    for kind, entity, sequence in arrivals:
        stream_key = (kind, entity)
        stream = streams.get(stream_key, ())
        index = offsets.get(stream_key, 0)
        if index >= len(stream):
            continue
        if stream_key not in irregular and stream[index].get("sequence") == sequence:
            offsets[stream_key] = index + 1
            yield stream[index]
            continue
        # Only out-of-order streams need sequence buckets. Reversing keeps
        # equal-sequence occurrences in their original order when popped.
        if stream_key not in irregular:
            buckets = {}
            for event in reversed(stream[index:]):
                buckets.setdefault(event.get("sequence"), []).append(event)
            irregular[stream_key] = buckets
        entries = irregular[stream_key].get(sequence)
        if entries:
            yield entries.pop()


def account_report(
    repo: ControlPlaneRepo,
    scopes: list[dict],
    pricing: dict,
    *,
    as_of: datetime | None = None,
    retention_days: int = 30,
) -> list[dict[str, Any]]:
    """Only configured project, source and key triples can contribute to a report."""
    end = as_of or datetime.now(UTC)
    if end.tzinfo is None or not isinstance(scopes, list) or len(scopes) > 128:
        raise ValueError("Expected explicit scopes and a timezone-aware cutoff")
    start = end.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
        days=29
    )
    if type(retention_days) is not int or not 1 <= retention_days <= 30:
        raise ValueError("Invalid report retention")
    start = max(start, end.astimezone(UTC) - timedelta(days=retention_days))
    prices = usage_spend.usage_prices_config(pricing)
    by_scope, output = _sources(scopes)
    days: dict[tuple, dict] = {}
    seen: set[str] = set()
    # The token stream key can be a request ID. Only the explicit
    # project/source/key tuple in the record identifies an account.
    with repo._event_lock:
        streams = {
            key: tuple(stream) for key, stream in repo._events.items() if key[0] == "token_usage"
        }
        arrivals = [key for key in repo._event_order if key[0] == "token_usage"]
    snapshot = _ordered_usage(streams, arrivals)
    for event in snapshot:
        if event.get("event_type") not in ("token_usage.recorded", "TokenUsageRecorded"):
            continue
        data = event.get("payload")
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (ValueError, RecursionError):
                continue
        if not isinstance(data, dict):
            continue
        # The request ledger is fleet-wide. A duplicate cannot be reassigned
        # to a different account, even if only the later account is mapped.
        request = data.get("request_id")
        if isinstance(request, str) and 0 < len(request) <= 128:
            if request in seen:
                continue
            seen.add(request)
        scope_key = (data.get("project"), data.get("source"), data.get("key_id"))
        if not all(isinstance(x, str) for x in scope_key) or scope_key not in by_scope:
            continue
        try:
            at = datetime.fromisoformat(event.get("source_timestamp"))
            if at.tzinfo is None:
                continue
            at = at.astimezone(UTC)
        except (OverflowError, ValueError, TypeError):
            continue
        if not start <= at <= end:
            continue
        label = by_scope[scope_key]
        date = at.astimezone(UTC).date().isoformat()
        cell = days.setdefault((label, date), dict(date=date, input=0, output=0, estimated_usd=0.0))
        tokens = {}
        for kind in ("input", "output", "cache_read"):
            raw = data.get(kind + "_tokens")
            tokens[kind] = raw if type(raw) is int and raw >= 0 else _usage_int(raw)
        for direction in ("input", "output"):
            count = tokens[direction]
            if count is not None:
                total = cell[direction] + count
                if total >= 2**63:
                    cell["estimated_usd"] = None
                cell[direction] = min(total, 2**63 - 1)
            else:
                cell["estimated_usd"] = None
        if data.get("schema") == 2 and data.get("usage_known") is not True:
            cell["estimated_usd"] = None
        model = data.get("model")
        price = usage_spend.price_for(prices, model) if isinstance(model, str) else None
        if price is None or tokens["cache_read"] is None or tokens["cache_read"] >= 2**63:
            cell["estimated_usd"] = None
        elif cell["estimated_usd"] is not None:
            cell["estimated_usd"] += usage_spend.cost(
                price, tokens, cached_in_input=scope_key[1] == "llm-proxy"
            )
    for (label, _), cell in sorted(days.items()):
        if cell["estimated_usd"] is not None:
            cell["estimated_usd"] = round(cell["estimated_usd"], 6)
        output[label]["days"].append(cell)
    return [_account(row) for _, row in sorted(output.items())]


def publish_report(path: Path, owner: str, accounts: list[dict]) -> None:
    """Replace one dedicated file atomically, refusing shared files and unrelated exports."""
    if not owner or len(accounts) > 128:
        raise ValueError("Owner and bounded accounts required")
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o077:
        raise ValueError("Expected an owner-only directory")
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Another report publication is active") from exc
        if not os.path.samestat(parent, os.fstat(fd)):
            raise ValueError("Report directory changed")
        _publish_locked(path, owner, accounts)
    finally:
        os.close(fd)


def _publish_locked(path: Path, owner: str, accounts: list[dict]) -> None:
    if path.is_symlink():
        raise ValueError("Expected dedicated report")
    meta = None
    if path.exists():
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
                raise ValueError("Expected a private report")
            previous = stream.read(1_000_001)
            if meta.st_size > 1_000_000 or len(previous) > 1_000_000:
                raise ValueError("Existing report exceeds the size limit")
            prior = json.loads(previous)
            if (
                not isinstance(prior, dict)
                or set(prior) != {"owner", "accounts"}
                or prior["owner"] != owner
                or not isinstance(prior["accounts"], list)
                or any(
                    not isinstance(a, dict)
                    or not {"provider", "account", "days"} <= a.keys()
                    or _account(a) != a
                    for a in prior["accounts"]
                )
            ):
                raise ValueError("Unexpected report owner or contents")
    raw = json.dumps(
        {"owner": owner, "accounts": [_account(a) for a in accounts]}, allow_nan=False
    ).encode()
    if len(raw) > 1000000:
        raise ValueError("Report too large")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            if meta is None:
                try:
                    os.link(temp, path)
                except FileExistsError as exc:
                    raise ValueError("Report destination appeared during export") from exc
            else:
                if (
                    not os.path.samestat(path.lstat(), meta)
                    or path.lstat().st_ctime_ns != meta.st_ctime_ns
                ):
                    raise ValueError("Report destination changed during export")
                os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _sources(scopes: list[dict]) -> tuple[dict, dict]:
    by_scope = {}
    output: dict[tuple[str, str], dict] = {}
    for scope in scopes:
        if not isinstance(scope, dict):
            raise ValueError("Invalid account mapping")
        identity = tuple(scope.get(k) for k in ("project", "source", "key_id"))
        if any(_label(value) != value for value in identity):
            raise ValueError("Identifiers must match exactly")
        if identity in by_scope or identity[1] not in ("llm-proxy", "llm-gateway"):
            raise ValueError("Duplicate or unsupported source")
        row = _account({**scope, "days": []})
        label = (row["provider"], row["account"])
        if any(identity[2].casefold() == value.casefold() for value in label):
            raise ValueError("Choose a public alias")
        if label in output and output[label] != row:
            raise ValueError("Inconsistent quota for alias")
        output[label] = row
        by_scope[identity] = label
    identifiers = {value.casefold() for key in by_scope for value in (key[0], key[2])}
    if any(ident in name.casefold() for pair in output for name in pair for ident in identifiers):
        raise ValueError("Choose a public alias")
    return by_scope, output


@dataclass(frozen=True)
class NativeUsageExport:
    path: Path
    owner: str
    scopes: list[dict]
    pricing: dict
    retention_days: int

    @classmethod
    def configure(cls, raw: object, pricing: dict, retention_days: int) -> NativeUsageExport | None:
        if raw is None:
            return None
        try:
            if not isinstance(raw, dict) or set(raw) != {"path", "owner", "accounts"}:
                raise ValueError
            if type(retention_days) is not int or retention_days < 1:
                raise ValueError
            path = Path(raw["path"])
            owner = _label(raw["owner"])
            if owner != raw["owner"]:
                raise ValueError("Owner must match exactly")
            scopes = raw["accounts"]
            if (
                not path.is_absolute()
                or not isinstance(scopes, list)
                or not 1 <= len(scopes) <= 128
            ):
                raise ValueError
            if any(
                not isinstance(s, dict)
                or set(s)
                - {
                    "project",
                    "source",
                    "key_id",
                    "provider",
                    "account",
                    "session_remaining_percent",
                    "weekly_remaining_percent",
                }
                for s in scopes
            ):
                raise ValueError
            _, labels = _sources(scopes)
            if any(owner.casefold() == name.casefold() for pair in labels for name in pair):
                raise ValueError
            usage_spend.usage_prices_config(pricing)
            return cls(path, owner, scopes, pricing, min(30, retention_days))
        except (ValueError, KeyError, TypeError):
            raise ValueError("Invalid control_plane.native_usage mapping") from None

    def refresh(self, repo: ControlPlaneRepo, *, as_of: datetime | None = None) -> None:
        now = as_of or datetime.now(UTC)
        rows = account_report(
            repo, self.scopes, self.pricing, as_of=now, retention_days=self.retention_days
        )
        for row in rows:
            row["generated_at"] = now.isoformat()
            row["retention_days"] = self.retention_days
        publish_report(self.path, self.owner, rows)
