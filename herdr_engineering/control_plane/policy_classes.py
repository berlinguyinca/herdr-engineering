"""Policy classes: a named, bounded class of actions that executes without a per-action approval card (#1256).

A class is data the operator approves once: a name, the action types it covers, a scope (projects, milestones,
repositories, hosts, services), a spend ceiling, a time window, who created it and its state. Only ALLOW from evaluate at execution time permits
suppressing the approval card. Matching alone provides no authority.

Three rules hold everywhere in here:

* **Fail closed.** An unparsable table, a missing ceiling, an unknown state, an unpriced action, a class that is
  suspended or revoked, a ceiling that cannot be read: every one of them yields ``FALLBACK`` (the card), never a
  silent allow. There is no "close enough" anywhere in the matching path.
* **Pure.** No store, no network, no clock of its own, no execution. The caller supplies ``now``, the spend reader and
  the spend writer. ``evaluate`` returns a decision and never performs the action, so a suspension that lands between
  queueing and execution is honoured: the decision is made at execution time.
* **Widening is recorded, narrowing is free.** A class may be widened (ceiling up, window longer, more action types,
  more scope) only by an operator with a reason, and the widening is stamped on the class and its revision raised.
  It may be narrowed, suspended or revoked at any time, and narrowing never needs a reason.

Scope globs are literal and single-segment (``acme/*`` matches ``acme/app`` and not ``acme/app/inner``), and an empty
scope field means "nothing", never "anything": a class has to spell out what it covers.

Nothing in this module writes a class, executes an action or decides a merge. Persistence, the ``/api/v1`` surface and
the weekly digest delivery are the caller's (see the issue's remaining work).
"""

from __future__ import annotations

import dataclasses
import math
import re
import string
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Final, Literal

# ---------------------------------------------------------------------------------------------------- bounds
#: One recorded spend figure. Anything past this is refused rather than summed into a nonsense ceiling.
MAX_AMOUNT: Final = 1e9
#: Ceiling cap, dollars per class per window.
MAX_CEILING: Final = 1e6
#: Widest and narrowest windows a class may ask for. A class with no window is a standing approval, so there is no
#: "unbounded" spelling here.
MIN_WINDOW_SECONDS: Final = 60.0
MAX_WINDOW_SECONDS: Final = 7 * 86_400.0
#: Entries per list field, so one class cannot carry a table of everything.
MAX_ENTRIES: Final = 200
#: Rows a digest reads at once. The caller pages the audit log; this is the page.
MAX_DIGEST_ROWS: Final = 5000
#: Consecutive refusals of one action type that read as a cluster worth telling the operator about.
FAILURE_CLUSTER: Final = 3
#: A class at or above this share of its ceiling is worth a widen/narrow recommendation.
NEAR_CEILING_SHARE: Final = 0.8
#: The window a proposal asks for. The owner still has to approve it, and run limits live in the action envelope.
PROPOSAL_WINDOW_SECONDS: Final = MAX_WINDOW_SECONDS
#: The smallest ceiling a proposal asks for, so that an action that costs nothing can become a class too.
PROPOSAL_MIN_CEILING: Final = 1.0

#: Target kinds, and the scope field each one is checked against. A target kind with no scope field is never
#: covered, so adding a kind means saying where its scope lives.
TARGET_KINDS: Final = ("project", "milestone", "repo", "host", "service")
#: The scope fields a class may carry, in the order they are read.
SCOPE_FIELDS: Final = ("projects", "milestones", "repos", "hosts", "services")
_SCOPE_FIELD_FOR: Final = {kind: f"{kind}s" for kind in TARGET_KINDS}

STATE_PROPOSED: Final = "proposed"
STATE_ACTIVE: Final = "active"
STATE_SUSPENDED: Final = "suspended"
STATE_REVOKED: Final = "revoked"
STATES: Final = (STATE_PROPOSED, STATE_ACTIVE, STATE_SUSPENDED, STATE_REVOKED)

#: The outcome of one evaluation. ``ALLOW`` means "no card needed"; ``FALLBACK`` means "ask the operator".
ALLOW: Final = "allow"
FALLBACK: Final = "fallback"

_CURRENCY = re.compile(r"[A-Z]{3}\Z")
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_ACTION_TYPE = re.compile(r"[a-z0-9][a-z0-9._:-]{0,63}\Z")
#: A scope entry: literal path segments, with one trailing ``/*`` for a prefix. A bare ``*`` is refused: a class
#: must spell out what it covers, and "everything" is not a scope.
_GLOB = re.compile(r"[a-zA-Z0-9_.-]{1,63}(?:/[a-zA-Z0-9_.-]{1,63})*(?:/\*)?\Z")
#: A concrete target name: no wildcards, so one approval cannot stand for everything.
_CONCRETE = re.compile(r"[a-zA-Z0-9_.-]{1,63}(?:/[a-zA-Z0-9_.-]{1,63})*\Z")
#: An identity: a user, an agent or a host label. Lower-case letters, digits and ``._-:@/``.
_ACTOR = re.compile(r"[a-z0-9][a-z0-9._:/-]{0,63}\Z")
_REASON = re.compile(r"[A-Za-z0-9 ,.;:()'/=_-]{4,200}\Z")


class PolicyClassError(ValueError):
    """A policy class that cannot be trusted. Never a reason to allow an action."""


def _text(value: Any, pattern: re.Pattern, where: str) -> str:
    if pattern in (_CONCRETE, _GLOB) and isinstance(value, str):
        if len(value) > 255 or any(segment in (".", "..") for segment in value.split("/")):
            raise PolicyClassError(f"{where} must contain bounded literal segments")
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise PolicyClassError(f"{where} must be a plain name (got something else)")
    return value


def _instant(value: Any, where: str) -> float:
    """A finite, non-negative Unix instant. ``None`` and ``nan`` are refused: an unverifiable time is not a time."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or abs(value) > sys.float_info.max
        or not math.isfinite(value)
        or value < 0
    ):
        raise PolicyClassError(f"{where} must be a finite non-negative timestamp")
    return float(value)


def _amount(value: Any, where: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or abs(value) > sys.float_info.max
        or not math.isfinite(value)
    ):
        raise PolicyClassError(f"{where} must be a finite number")
    if not 0.0 <= value <= MAX_AMOUNT:
        raise PolicyClassError(f"{where} must be between 0 and {MAX_AMOUNT:g}")
    return float(value)


def _entries(value: Any, where: str, pattern: re.Pattern) -> tuple[str, ...]:
    """A bounded list of plain entries, order preserved, duplicates refused.

    A duplicate is refused rather than deduplicated: two spellings of one entry means the table was hand-edited and
    the operator should look at it, not at the matcher.
    """
    if value is None:
        return ()
    if not isinstance(value, (tuple, list)):
        raise PolicyClassError(f"{where} must be a list of names")
    if len(value) > MAX_ENTRIES:
        raise PolicyClassError(f"{where} must hold at most {MAX_ENTRIES} entries")
    out: list[str] = []
    for entry in value:
        if not isinstance(entry, str):
            raise PolicyClassError(f"{where} must hold names, not {type(entry).__name__}")
        name = _text(entry, pattern, where)
        if name in out:
            raise PolicyClassError(f"{where} must not repeat an entry")
        out.append(name)
    return tuple(out)


# ---------------------------------------------------------------------------------------------------- value objects
@dataclass(frozen=True)
class Ceiling:
    """The spend ceiling of one class in one window.

    ``spent_before`` is the spend recorded before its first ceiling increase, so a raised cap
    cannot erase the history that made the raise necessary.
    """

    cap: float
    currency: str = "USD"
    spent_before: float = 0.0

    def __post_init__(self) -> None:
        cap = _amount(self.cap, "spend ceiling")
        if not 0 < cap <= MAX_CEILING:
            raise PolicyClassError(f"a spend ceiling must be positive and at most {MAX_CEILING}")
        object.__setattr__(self, "cap", cap)
        if not isinstance(self.currency, str) or _CURRENCY.fullmatch(self.currency) is None:
            raise PolicyClassError("spend ceiling currency must be a three-letter code")
        object.__setattr__(
            self, "spent_before", _amount(self.spent_before, "spend already recorded")
        )


@dataclass(frozen=True)
class TimeWindow:
    """When a class is in force: from ``started_at`` for ``seconds``, and no longer.

    There is no unbounded spelling. A window that has not started, or that has closed, matches nothing.
    """

    seconds: float | None
    started_at: float | None = None

    def __post_init__(self) -> None:
        if self.seconds is not None:
            if (
                isinstance(self.seconds, bool)
                or not isinstance(self.seconds, (int, float))
                or not MIN_WINDOW_SECONDS <= self.seconds <= MAX_WINDOW_SECONDS
            ):
                raise PolicyClassError(
                    f"window_seconds must be between {MIN_WINDOW_SECONDS:g} and {MAX_WINDOW_SECONDS:g}"
                )
        if self.started_at is not None:
            object.__setattr__(self, "started_at", _instant(self.started_at, "window started_at"))

    def closed(self, now: float) -> float:
        """The instant this window closes. A window with no start never closes on its own, and is refused: such a
        class would be a standing approval with a start date on it."""
        now = _instant(now, "now")
        if self.started_at is None:
            raise PolicyClassError("a time window needs a start instant")
        if self.seconds is None:
            raise PolicyClassError("a time window needs a length")
        return self.started_at + self.seconds

    def covers(self, at: float) -> bool:
        """``at`` inside ``[started_at, started_at + seconds)``. Anything unverified is outside."""
        if self.seconds is None or self.started_at is None:
            return False
        try:
            at = _instant(at, "at")
        except PolicyClassError:
            return False
        return self.started_at <= at < self.closed(at)

    def rolled(self, started_at: float) -> TimeWindow:
        """The same window beginning at ``started_at``. The length is unchanged: rolling a window forward is not
        lengthening it, and a window that never expires is not a window."""
        return TimeWindow(seconds=self.seconds, started_at=_instant(started_at, "started_at"))


@dataclass(frozen=True)
class Scope:
    """What a class may touch, by kind. An empty field means "nothing of that kind", never "everything"."""

    projects: tuple[str, ...] = ()
    milestones: tuple[str, ...] = ()
    repos: tuple[str, ...] = ()
    hosts: tuple[str, ...] = ()
    services: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in SCOPE_FIELDS:
            value = getattr(self, name)
            if value is None:
                raise PolicyClassError(f"scope.{name} cannot be null")
            entries = _entries(value, f"scope.{name}", _GLOB)
            object.__setattr__(self, name, entries)

    def covers(self, kind: str, name: str) -> bool:
        """True when ``kind``/``name`` is inside this scope. An unknown kind is never covered."""
        field_name = _SCOPE_FIELD_FOR.get(kind)
        try:
            _text(name, _CONCRETE, "target name")
        except PolicyClassError:
            return False
        if field_name is None:
            return False
        return _glob_hits(getattr(self, field_name), name)

    def is_empty(self) -> bool:
        return all(not getattr(self, name) for name in SCOPE_FIELDS)


@dataclass(frozen=True)
class Target:
    """One action's target: a kind from ``TARGET_KINDS`` and a name inside it."""

    kind: str
    name: str

    def __post_init__(self) -> None:
        if self.kind not in TARGET_KINDS:
            raise PolicyClassError(f"target kind must be one of {', '.join(TARGET_KINDS)}")
        object.__setattr__(self, "name", _text(self.name, _CONCRETE, "target name"))

    def as_str(self) -> str:
        return f"{self.kind}:{self.name}"

    @staticmethod
    def parse(value: str) -> Target:
        """``"repo:acme/app"`` back to a target. Anything else is refused rather than guessed at."""
        if not isinstance(value, str) or value.count(":") != 1:
            raise PolicyClassError("audit target must read kind:name")
        kind, _, name = value.partition(":")
        return Target(kind, name)


def _glob_hits(patterns: Sequence[str], name: str) -> bool:
    """Literal match, or a single trailing ``/*`` prefix. ``*`` never crosses a ``/`` and never matches nothing."""
    if not isinstance(name, str) or not name:
        return False
    for pattern in patterns:
        if pattern == name:
            return True
        if (
            pattern.endswith("/*")
            and name.startswith(pattern[:-1])
            and "/" not in name[len(pattern) - 1 :]
        ):
            return True
    return False


# ---------------------------------------------------------------------------------------------------- the class
@dataclass(frozen=True)
class _Grant:
    until: float
    action_types: tuple[str, ...]
    scope: Scope
    window: TimeWindow
    ceiling: Ceiling
    project: str | None
    milestone: str | None


@dataclass(frozen=True)
class PolicyClass:
    """One standing approval, spelled out. Everything a matcher needs is here and nothing is optional."""

    name: str
    action_types: tuple[str, ...]
    scope: Scope
    ceiling: Ceiling
    window: TimeWindow
    created_by: str
    created_at: float
    state: str = STATE_PROPOSED
    project: str | None = None
    milestone: str | None = None
    description: str = ""
    revision: int = 0
    widened_at: float | None = None
    widened_by: str | None = None
    widen_reason: str | None = None
    suspended_at: float | None = None
    suspended_by: str | None = None
    revoked_at: float | None = None
    revoked_by: str | None = None
    resumed_at: float | None = None
    prior_grants: tuple[_Grant, ...] = ()
    rejected_proposal: bool = False
    unknown_suspension: bool = False
    suspensions: tuple[tuple[float, float], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _text(self.name, _NAME, "policy class name"))
        object.__setattr__(
            self, "action_types", _entries(self.action_types, "action_types", _ACTION_TYPE)
        )
        if not self.action_types:
            raise PolicyClassError("action_types must name at least one action type")
        if not isinstance(self.scope, Scope):
            raise PolicyClassError("scope must be a Scope")
        if not isinstance(self.ceiling, Ceiling):
            raise PolicyClassError("ceiling must be a Ceiling")
        if not isinstance(self.window, TimeWindow):
            raise PolicyClassError("window must be a TimeWindow")
        object.__setattr__(self, "created_by", _text(self.created_by, _ACTOR, "created_by"))
        object.__setattr__(self, "created_at", _instant(self.created_at, "created_at"))
        if self.state not in STATES:
            raise PolicyClassError(f"state must be one of {', '.join(STATES)}")
        if self.project is not None:
            object.__setattr__(self, "project", _text(self.project, _NAME, "project"))
        if self.milestone is not None:
            _text(self.milestone, _NAME, "milestone")
        if self.description and not isinstance(self.description, str):
            raise PolicyClassError("description must be text")
        if (
            isinstance(self.revision, bool)
            or not isinstance(self.revision, int)
            or self.revision < 0
        ):
            raise PolicyClassError("revision must be a non-negative integer")
        if self.unknown_suspension and self.state != STATE_REVOKED:
            raise PolicyClassError("unresolved suspension requires revoked state")
        if self.rejected_proposal and self.state != STATE_REVOKED:
            raise PolicyClassError("a rejected proposal cannot grant authority")
        if not isinstance(self.prior_grants, tuple) or len(self.prior_grants) != self.revision:
            raise PolicyClassError("incomplete revision history")
        previous = self.created_at
        for grant in self.prior_grants:
            if not isinstance(grant, _Grant) or _instant(grant.until, "grant end") < previous:
                raise PolicyClassError("invalid grant history")
            previous = grant.until
        if any(
            bool(self.prior_grants) != (value is not None)
            for value in (self.widened_at, self.widened_by, self.widen_reason)
        ):
            raise PolicyClassError("widening metadata must match revision history")
        if self.prior_grants and previous != self.widened_at:
            raise PolicyClassError("inconsistent widening history")
        if self.state != STATE_REVOKED and (
            self.revoked_at is not None or self.revoked_by is not None
        ):
            raise PolicyClassError("revocation metadata requires revoked state")
        if self.state not in (STATE_REVOKED, STATE_SUSPENDED) and (
            self.suspended_at is not None or self.suspended_by is not None
        ):
            raise PolicyClassError("suspension metadata conflicts with state")
        for stamp in ("widened_at", "suspended_at", "revoked_at", "resumed_at"):
            value = getattr(self, stamp)
            if value is not None:
                object.__setattr__(self, stamp, _instant(value, stamp))

        if not isinstance(self.suspensions, tuple):
            raise PolicyClassError("invalid suspension history")
        boundary = self.created_at
        for interval in self.suspensions:
            if not isinstance(interval, tuple) or len(interval) != 2:
                raise PolicyClassError("invalid suspension interval")
            start, end = (_instant(v, "suspension") for v in interval)
            if not boundary <= start <= end:
                raise PolicyClassError("unordered suspension interval")
            boundary = end
        if (self.suspensions and boundary != self.resumed_at) or (
            not self.suspensions and self.resumed_at is not None
        ):
            raise PolicyClassError("incomplete suspension history")
        if any(
            stop is not None and stop < boundary for stop in (self.suspended_at, self.revoked_at)
        ):
            raise PolicyClassError("stop predates the latest activation")

    @property
    def retained_boundary(self) -> float | None:
        """The first cap increase retaining this balance. Later increases preserve it unchanged."""
        for grant, following in zip(self.prior_grants, (*self.prior_grants[1:], self)):
            if grant.ceiling.cap != following.ceiling.cap:
                return grant.until
        return None  # Before any increase the opening balance is a floor on total spend.

    @property
    def last_change(self) -> float:
        return max(
            self.created_at,
            self.widened_at or 0,
            self.resumed_at or 0,
            self.suspended_at or 0,
            self.revoked_at or 0,
        )

    def has_started(self, at: float) -> bool:
        """Include completed windows only when authority actually took effect."""
        start = max(self.last_change, self.window.started_at or 0)
        return self.state == STATE_ACTIVE and at >= start and self.window.covers(start)

    def in_force(self, at: float) -> bool:
        instant = _instant(at, "at")
        return self.has_started(instant) and self.window.covers(instant)


@dataclass(frozen=True)
class ActionRequest:
    """The action being considered. ``estimated_cost`` is ``None`` when nothing has priced it, which is not zero."""

    actor: str
    action_type: str
    target: Target
    estimated_cost: float | None = None
    currency: str = "USD"
    at: float = 0.0
    project: str | None = None
    milestone: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "actor", _text(self.actor, _ACTOR, "actor"))
        object.__setattr__(
            self, "action_type", _text(self.action_type, _ACTION_TYPE, "action_type")
        )
        if not isinstance(self.target, Target):
            raise PolicyClassError("target must be a Target")
        if not isinstance(self.currency, str) or not _CURRENCY.fullmatch(self.currency):
            raise PolicyClassError("currency must be a three-letter code")
        if self.estimated_cost is not None:
            object.__setattr__(
                self, "estimated_cost", _amount(self.estimated_cost, "estimated_cost")
            )
        object.__setattr__(self, "at", _instant(self.at, "at"))
        if self.project is not None:
            object.__setattr__(self, "project", _text(self.project, _NAME, "project"))
        if self.milestone is not None:
            object.__setattr__(self, "milestone", _text(self.milestone, _NAME, "milestone"))


# ---------------------------------------------------------------------------------------------------- matching
@dataclass(frozen=True)
class Match:
    """One class's verdict on one request. ``reasons`` always says why, so a refusal can be audited and shown."""

    class_name: str | None
    matched: bool
    reasons: tuple[str, ...] = ()

    @property
    def blocked(self) -> bool:
        return not self.matched


def match(policy: Any, request: Any) -> Match:
    """Does this one class cover this action? Never raises: an unusable class is reported, not matched.

    A table read off disk is only as good as its last writer, so anything that is not a well-formed class is a
    refusal with the class's name left unknown, never a match.
    """
    if not isinstance(policy, PolicyClass) or not isinstance(request, ActionRequest):
        return Match(None, False, ("invalid class or request",))
    try:
        reasons = _refusals(policy, request)
        name = policy.name
    except (PolicyClassError, TypeError, ValueError, AttributeError, KeyError) as exc:
        return Match(None, False, (f"invalid class: {exc}",))
    return Match(name, not reasons, reasons)


def match_all(policies: Iterable[PolicyClass], request: ActionRequest) -> tuple[Match, ...]:
    """Explanatory matches only. Call evaluate at execution time to enforce spend and currency before suppressing a card."""
    return tuple(match(p, request) for p in policies)


def _refusals(policy: PolicyClass, request: ActionRequest) -> tuple[str, ...]:
    """Why ``policy`` does not cover ``request``. Empty means it does."""
    if policy.state == STATE_SUSPENDED:
        return ("class is suspended",)
    if policy.state == STATE_REVOKED:
        return ("class is revoked",)
    if policy.state == STATE_PROPOSED:
        return ("class is proposed and not approved",)
    if policy.state != STATE_ACTIVE:
        return ("class is not active",)
    if policy.window.started_at is None:
        return ("the class has no window start, so it is not in force at any instant",)
    if not policy.in_force(request.at):
        return (f"the class window does not cover this moment ({request.at:g})",)
    return _scope_refusals(
        policy, request.action_type, request.target, request.project, request.milestone
    )


def _scope_refusals(
    policy: PolicyClass | _Grant,
    action_type: str,
    target: Target,
    project: str | None,
    milestone: str | None,
) -> tuple[str, ...]:
    if action_type not in policy.action_types:
        return (f"action type {action_type} is not covered by this class",)
    if not policy.scope.covers(target.kind, target.name):
        return (f"target {target.as_str()} is outside the class scope",)
    for kind, context, restriction, allowed in (
        ("project", project, policy.project, policy.scope.projects),
        ("milestone", milestone, policy.milestone, policy.scope.milestones),
    ):
        if target.kind == kind:
            if context is not None and context != target.name:
                return (f"{kind} context conflicts with target",)
            context = target.name
        if restriction is not None and context != restriction:
            return (f"{kind} outside class restriction",)
        if allowed and not _glob_hits(allowed, context):
            return (f"{kind} outside class scope",)
    return ()


# ---------------------------------------------------------------------------------------------------- rolling spend
class SpendLedger:
    """Rolling per-class spend: what a class has cost inside its current window.

    The caller supplies the instants. Reads filter the window without discarding charges needed for other instants.
    """

    def __init__(
        self,
        cap: float | None,
        window_seconds: float | None = None,
        started_at: float | None = None,
    ) -> None:
        """Record spend over a rolling window. The cap is metadata.
        Pass any lower authoritative ceiling to evaluate through spend_caps."""
        if cap is None:
            raise PolicyClassError("cap is required: an unknown ceiling is not an unlimited one")
        if window_seconds is None:
            raise PolicyClassError(
                "window_seconds is required: a ledger with no window never rolls over"
            )
        self.cap = _amount(cap, "cap")
        if self.cap <= 0:
            raise PolicyClassError("cap must be greater than zero")
        self.window_seconds = _instant(window_seconds, "window_seconds")
        if not MIN_WINDOW_SECONDS <= self.window_seconds <= MAX_WINDOW_SECONDS:
            raise PolicyClassError(
                f"window_seconds must be between {MIN_WINDOW_SECONDS:g} and {MAX_WINDOW_SECONDS:g}"
            )
        self.started_at = None if started_at is None else _instant(started_at, "started_at")
        self._entries: dict[str, list[tuple[float, float]]] = {}

    def record(self, class_name: str, amount: float, at: float) -> None:
        """Charge ``amount`` to ``class_name`` at ``at``. A non-finite, negative or absurd amount is refused."""
        if not isinstance(class_name, str) or not class_name:
            raise PolicyClassError("a spend entry needs a class name")
        self._entries.setdefault(class_name, []).append(
            (_instant(at, "at"), _amount(amount, "amount"))
        )

    def _inside(self, at: float, now: float) -> bool:
        """An entry counts when it falls in ``[now - window, now]``: never after the instant being enforced, and
        never before the window opened. An entry stamped in the future is not a discount."""
        if at > now:
            return False
        if self.started_at is not None and at < self.started_at:
            return False
        return at >= now - self.window_seconds

    def spend(
        self, class_name: str, at: float | None = None, *, since: float | None = None
    ) -> Fraction:
        """What ``class_name`` has spent inside the window ending at ``at`` (the newest entry, when omitted).

        The sum is bounded by ``MAX_AMOUNT``: a nonsense table cannot inflate a ceiling into an overflow.
        """
        if at is None:
            at = self._latest(class_name)
        if at is None:
            if since is not None:
                raise PolicyClassError("spend coverage requires an end time for an empty ledger")
            return Fraction(0)
        now = _instant(at, "at")
        if self.started_at is not None and now < self.started_at:
            raise PolicyClassError("spend history does not cover this policy window")
        if since is not None:
            since = _instant(since, "since")
            if (
                since > now
                or since < now - self.window_seconds
                or (self.started_at is not None and since < self.started_at)
            ):
                raise PolicyClassError("spend history does not cover this policy window")
        total = sum(
            (
                Fraction(str(v))
                for timestamp, v in self._entries.get(class_name, ())
                if self._inside(timestamp, now) and (since is None or timestamp >= since)
            ),
            Fraction(0),
        )
        return min(total, Fraction(str(MAX_AMOUNT)))

    def _latest(self, class_name: str) -> float | None:
        rows = self._entries.get(class_name)
        return None if not rows else max(r[0] for r in rows)

    def spend_now(self, class_name: str, *, at: float, since: float) -> Fraction:
        """The shape ``evaluate`` calls: spend for one class at one instant."""
        return self.spend(class_name, _instant(at, "at"), since=_instant(since, "since"))


# ---------------------------------------------------------------------------------------------------- evaluation
@dataclass(frozen=True)
class Decision:
    """What the caller may do with one request. ``ALLOW`` means no card; ``FALLBACK`` means ask the operator.

    There is no field for having done anything: this module never executes.
    """

    request: ActionRequest
    outcome: Literal["allow", "fallback"]
    class_name: str | None
    reasons: tuple[str, ...] = ()
    matched_at: float | None = None

    @property
    def may_run_without_a_card(self) -> bool:
        return self.outcome == ALLOW


def evaluate(
    policies: Iterable[PolicyClass],
    request: ActionRequest,
    *,
    spend: Callable[..., float | Fraction],
    at: float,
    spend_caps: Mapping[str, float] | None = None,
) -> Decision:
    """Decide one request against ``policies``. Pure: reads spend through ``spend(class_name, at=..., since=...)`` and writes
    nothing.

    A class that matches on scope but cannot be priced is reported as a refusal carrying that class's name, so the
    audit row and the card both say which class was in the way. ``spend_caps`` is the caller's authoritative cap
    table (class name -> cap); a class absent from it is refused, because the cap that is enforced is the one the
    caller can prove.
    """
    try:
        at = _instant(at, "at")
    except (PolicyClassError, OverflowError):
        return Decision(request, FALLBACK, None, ("execution time could not be verified",), None)
    refusals: list[tuple[str | None, str]] = []
    table: dict[str, PolicyClass] = {}
    try:
        for policy in policies:
            if not isinstance(policy, PolicyClass) or policy.name in table:
                return Decision(request, FALLBACK, None, ("invalid or duplicate policy class",), at)
            table[policy.name] = policy
    except Exception:
        return Decision(request, FALLBACK, None, ("policy table unavailable",), at)
    for policy in table.values():
        verdict = match(policy, dataclasses.replace(request, at=at))
        if not verdict.matched:
            refusals.extend((policy.name, reason) for reason in verdict.reasons)
            continue
        refusal = _ceiling_refusal(policy, request, spend, at, spend_caps)
        if refusal is not None:
            return Decision(request, FALLBACK, policy.name, (refusal,), at)
        return Decision(request, ALLOW, policy.name, (), at)
    # Nothing matched: the action goes to the operator's card, with every reason collected.
    reasons = tuple(dict.fromkeys(reason for _, reason in refusals)) or (
        "no class covers this action",
    )
    names = tuple(dict.fromkeys(name for name, _ in refusals if name))
    return Decision(request, FALLBACK, names[0] if len(names) == 1 else None, reasons, at)


def _ledger_amount(value: float | Fraction, where: str) -> Fraction:
    if isinstance(value, Fraction):
        if not 0 <= value <= MAX_AMOUNT:
            raise PolicyClassError("invalid ledger amount")
        return value
    return Fraction(str(_amount(value, where)))


def _ceiling_refusal(
    policy: PolicyClass,
    request: ActionRequest,
    spend: Callable[..., float | Fraction],
    at: float,
    spend_caps: Mapping[str, float] | None,
) -> str | None:
    """Why the matched class cannot be allowed to run, or ``None`` when it can."""
    if request.currency != policy.ceiling.currency:
        return "request and class currencies must match"
    if request.estimated_cost is None:
        return "this action has no cost estimate, so its spend cannot be checked"
    try:
        if spend_caps is not None and policy.name not in spend_caps:
            return "the caller has no spend cap on record for this class, so none can be enforced"
        cap = policy.ceiling.cap if spend_caps is None else spend_caps[policy.name]
        cap_value = min(policy.ceiling.cap, _amount(cap, "spend ceiling"))
        spent = _ledger_amount(
            spend(policy.name, at=at, since=max(policy.created_at, policy.window.started_at or 0)),
            "recorded spend",
        )
        retained = Fraction(str(policy.ceiling.spent_before))
        boundary = policy.retained_boundary
        if spent < retained:
            return "the spend reader is missing retained charges"
        if retained and boundary is not None:
            since = max(policy.created_at, policy.window.started_at or 0)
            before = math.nextafter(boundary, -math.inf)
            if before < since:
                return "retained charges have no verifiable historical interval"
            subtotal = _ledger_amount(
                spend(policy.name, at=before, since=since), "retained subtotal"
            )
            if subtotal < retained or subtotal > spent:
                return "the spend reader cannot verify retained charges"
    except (
        Exception
    ):  # A failed budget source must never authorize an action or leak connection details.
        return "the spend ceiling could not be read"
    if not math.isfinite(cap_value) or cap_value <= 0:
        return "the class ceiling is not a positive number"
    if Fraction(str(spent)) + Fraction(str(request.estimated_cost)) > Fraction(str(cap_value)):
        return (
            f"the class ceiling would be exceeded ({spent:g} recorded + "
            f"{request.estimated_cost:g} is over {cap_value:g})"
        )
    return None


def audit_record(
    decision: Decision,
    request: ActionRequest,
) -> dict:
    """The audit row for one decision, allow or fallback. Every execution has one and so does every refusal."""
    if decision.request != request:
        raise PolicyClassError("audit request differs from evaluated request")
    return {
        "class": decision.class_name,
        "action": request.action_type,
        "target": request.target.as_str(),
        "actor": request.actor,
        "at": decision.matched_at if decision.matched_at is not None else request.at,
        "outcome": decision.outcome,
        "cost": request.estimated_cost,
        "currency": request.currency,
        "project": request.project
        or (request.target.name if request.target.kind == "project" else None),
        "milestone": request.milestone
        or (request.target.name if request.target.kind == "milestone" else None),
        "reasons": tuple(decision.reasons),
    }


# ---------------------------------------------------------------------------------------------------- lifecycle
def transition(policy: PolicyClass, state: str, *, actor: str, at: float) -> PolicyClass:
    """Suspend, revoke or resume. Suspend and revoke take effect at once, for queued actions too, because the
    decision is made at execution time and a suspended or revoked class matches nothing.

    A revoked class is terminal: it is never resumed, only replaced by a new class. A resume keeps the original
    window and ceiling, so resuming is not a way to reset a class's history.
    """
    _text(actor, _ACTOR, "actor")
    if _instant(at, "at") < policy.last_change:
        raise PolicyClassError("cannot backdate a policy change")
    if state not in STATES:
        raise PolicyClassError(f"state must be one of {', '.join(STATES)}")
    if state == policy.state:
        raise PolicyClassError(f"the class is already {state}")
    if policy.state == STATE_REVOKED:
        raise PolicyClassError("a revoked class cannot change state; create a new class")
    if state != STATE_REVOKED and policy.state == STATE_PROPOSED:
        raise PolicyClassError(
            "a proposed class needs the operator's explicit approval before it is active"
        )
    if state == STATE_PROPOSED:
        raise PolicyClassError("a class cannot go back to proposed")
    if state == STATE_SUSPENDED:
        return dataclasses.replace(
            policy, state=STATE_SUSPENDED, suspended_at=at, suspended_by=actor
        )
    if state == STATE_REVOKED:
        return dataclasses.replace(
            policy,
            state=STATE_REVOKED,
            revoked_at=at,
            revoked_by=actor,
            rejected_proposal=policy.state == STATE_PROPOSED,
            unknown_suspension=policy.state == STATE_SUSPENDED and policy.suspended_at is None,
        )
    # Resume from suspended: the window and the ceiling the class was created (or last widened) with.
    return dataclasses.replace(
        policy,
        state=STATE_ACTIVE,
        suspended_at=None,
        suspended_by=None,
        resumed_at=at,
        suspensions=policy.suspensions
        + ((policy.suspended_at if policy.suspended_at is not None else policy.last_change, at),),
    )


#: The fields ``widen`` may raise. ``state`` is not among them: suspending and revoking are ``transition``.
WIDENABLE: Final = ("scope", "ceiling", "window", "action_types")


def widen(
    policy: PolicyClass, field_: str, value: Any, *, actor: str, at: float, reason: str
) -> PolicyClass:
    """Raise one bounded field of a class, with a recorded reason and a raised revision.

    Only upward. A narrowing (a lower ceiling, a shorter window, fewer action types, a smaller scope) is refused
    here and belongs in ``transition``/recreation, so a widening can never be mistaken for a tightening.
    """
    _text(actor, _ACTOR, "actor")
    if _instant(at, "at") < policy.last_change:
        raise PolicyClassError("cannot backdate a policy change")
    if not isinstance(reason, str) or not reason.strip() or _REASON.fullmatch(reason) is None:
        raise PolicyClassError("widen needs a reason of 4 to 200 plain characters")
    if policy.state == STATE_SUSPENDED:
        raise PolicyClassError("a suspended class cannot be widened; resume it first")
    if policy.state == STATE_REVOKED:
        raise PolicyClassError("a revoked class cannot be widened; create a new class")
    if policy.state == STATE_PROPOSED:
        raise PolicyClassError("a proposed class cannot be widened; approve it first")
    if field_ not in WIDENABLE:
        raise PolicyClassError(f"widen applies to one of {', '.join(WIDENABLE)}")
    if field_ == "ceiling":
        cap = _amount(value, "new spend ceiling")
        if cap <= policy.ceiling.cap:
            raise PolicyClassError(
                "a widening may only raise the spend ceiling; narrow it by recreating the class"
            )
        changed = dataclasses.replace(
            policy,
            ceiling=dataclasses.replace(
                policy.ceiling,
                cap=cap,
            ),
        )
    elif field_ == "window":
        seconds = _instant(value, "new window seconds")
        if not MIN_WINDOW_SECONDS <= seconds <= MAX_WINDOW_SECONDS:
            raise PolicyClassError(
                f"window_seconds must be between {MIN_WINDOW_SECONDS:g} and {MAX_WINDOW_SECONDS:g}"
            )
        if seconds <= (policy.window.seconds or 0.0):
            raise PolicyClassError(
                "a widening may only lengthen the window; narrow it by recreating the class"
            )
        changed = dataclasses.replace(
            policy, window=dataclasses.replace(policy.window, seconds=seconds)
        )
    elif field_ == "action_types":
        added = _entries(value, "action_types", _ACTION_TYPE)
        missing = tuple(a for a in added if a not in policy.action_types)
        if not missing:
            raise PolicyClassError("a widening must add at least one action type")
        if len(policy.action_types) + len(missing) > MAX_ENTRIES:
            raise PolicyClassError(f"a class may cover at most {MAX_ENTRIES} action types")
        changed = dataclasses.replace(policy, action_types=policy.action_types + missing)
    else:
        # scope: only additions, and a scope may never shrink.
        additions = _scope_additions(policy, value)
        changed = dataclasses.replace(policy, scope=_merge_scope(policy.scope, additions))
        if _effective_scope(changed) == _effective_scope(policy):
            raise PolicyClassError("a widening must add scope")
    return dataclasses.replace(
        changed,
        revision=policy.revision + 1,
        widened_at=at,
        widened_by=actor,
        widen_reason=reason,
        prior_grants=policy.prior_grants
        + (
            _Grant(
                at,
                policy.action_types,
                policy.scope,
                policy.window,
                policy.ceiling,
                policy.project,
                policy.milestone,
            ),
        ),
    )


def _effective_scope(policy: PolicyClass) -> dict[str, tuple[tuple[str, ...], ...]]:
    """Compare reachable targets together with the contexts valid for each target kind.

    A direct project or milestone target supplies its own path. Other requests
    can only supply a plain contextual name, never a path or a wildcard.
    """
    grants = {}
    for field in SCOPE_FIELDS:
        targets = getattr(policy.scope, field)
        if not targets:
            continue
        contexts = []
        for dimension, fixed in (("projects", policy.project), ("milestones", policy.milestone)):
            patterns = getattr(policy.scope, dimension)
            if fixed is not None and patterns and not _glob_hits(patterns, fixed):
                break
            if field == dimension:
                if fixed is not None:
                    targets = (fixed,)
                continue
            allowed = (
                (fixed,) if fixed is not None else tuple(p for p in patterns if _NAME.fullmatch(p))
            )
            if patterns and not allowed:
                break
            contexts.append(allowed)
        else:
            grants[field] = (targets, *contexts)
    return grants


def _already_covered(existing: tuple[str, ...], entry: str) -> bool:
    if _glob_hits(existing, entry):
        return True
    # At the path length boundary only single-character suffixes fit.
    # Otherwise a wildcard includes more two-character targets than the
    # entire class can enumerate, and only an identical glob covers it.
    if len(entry) == 255 and entry.endswith("/*"):
        allowed = string.ascii_letters + string.digits + "_-"  # "." is not a valid segment
        return all(entry[:-1] + suffix in existing for suffix in allowed)
    return False


def _scope_additions(policy: PolicyClass, value: Any) -> dict[str, tuple[str, ...]]:
    """Per-field additions from ``value`` (a mapping of field -> entries, or a list applied to every field)."""
    if isinstance(value, Mapping):
        raw = dict(value)
    elif isinstance(value, Sequence) and not isinstance(value, str):
        entries = _entries(value, "scope", _GLOB)
        raw = {name: entries for name in SCOPE_FIELDS}
    else:
        raise PolicyClassError(
            "widen scope takes a mapping of field to entries, or a list of entries"
        )
    unknown = sorted(set(raw) - set(SCOPE_FIELDS))
    if unknown:
        raise PolicyClassError(f"scope.{unknown[0]} is not a scope field")
    out: dict[str, tuple[str, ...]] = {}
    for name, entries in raw.items():
        if entries is None:
            raise PolicyClassError(f"scope.{name} cannot be null")
        added = _entries(entries, f"scope.{name}", _GLOB)
        existing = getattr(policy.scope, name)
        if (
            name in ("projects", "milestones")
            and added
            and not existing
            and _effective_scope(policy)
        ):
            explicit = policy.project if name == "projects" else policy.milestone
            if not explicit or not _glob_hits(added, explicit):
                raise PolicyClassError(
                    "adding the first contextual restriction would narrow the policy"
                )
        added = tuple(entry for entry in added if not _already_covered(existing, entry))
        if len(existing) + len(added) > MAX_ENTRIES:
            raise PolicyClassError(f"scope.{name} may hold at most {MAX_ENTRIES} entries")
        out[name] = added
    return out


def _merge_scope(current: Scope, additions: Mapping[str, tuple[str, ...]]) -> Scope:
    merged = {name: tuple(getattr(current, name)) for name in SCOPE_FIELDS}
    for name, added in additions.items():
        merged[name] = tuple(dict.fromkeys(merged[name] + added))
    return Scope(**merged)


# ---------------------------------------------------------------------------------------------------- parsing
_KEYS = frozenset(
    {
        "name",
        "action_types",
        "scope",
        "spend_ceiling",
        "window_seconds",
        "currency",
        "started_at",
        "created_by",
        "created_at",
        "state",
        "project",
        "milestone",
        "description",
    }
)
_SCOPE_KEYS = frozenset(SCOPE_FIELDS)


def parse_policy_classes(raw: Any, *, now: float | None = None) -> tuple[PolicyClass, ...]:
    """Validate the stored table (``control_plane.policy_classes``, alongside the agent rules config) into classes.

    A missing ceiling, a missing window or an unknown key is refused: those are exactly the fields that would turn a
    bounded class into an open-ended standing approval. ``now`` is only used to reject a class whose window closed
    before it was even read, and is optional so a caller may load the table without a clock.
    """
    if raw is None:
        return ()
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise PolicyClassError("policy_classes must be a list of classes")
    if len(raw) > MAX_ENTRIES:
        raise PolicyClassError(f"policy_classes must hold at most {MAX_ENTRIES} classes")
    out: list[PolicyClass] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw):
        where = f"policy_classes[{i}]"
        if not isinstance(entry, Mapping):
            raise PolicyClassError(f"{where} must be a mapping")
        unknown = sorted(str(k) for k in set(entry) - _KEYS)
        if unknown:
            raise PolicyClassError(f"{where} has an unknown key: {unknown[0]}")
        for required in ("spend_ceiling", "window_seconds"):
            if entry.get(required) is None:
                raise PolicyClassError(
                    f"{where}.{required} is required: a class without one is not bounded"
                )
        name = _text(entry.get("name"), _NAME, f"{where}.name")
        if name in seen:
            raise PolicyClassError(f"{where}.name repeats {name}; class names are unique")
        seen.add(name)
        scope_raw = entry.get("scope", {})
        if not isinstance(scope_raw, Mapping):
            raise PolicyClassError(f"{where}.scope must be a mapping")
        if any(value is None for value in scope_raw.values()):
            raise PolicyClassError(f"{where}.scope entries cannot be null")
        if sorted(str(k) for k in set(scope_raw) - _SCOPE_KEYS):
            raise PolicyClassError(f"{where}.scope has an unknown key")
        out.append(
            PolicyClass(
                name=name,
                action_types=_entries(
                    entry.get("action_types"), f"{where}.action_types", _ACTION_TYPE
                ),
                scope=Scope(
                    **{f: _entries(scope_raw.get(f), f"scope.{f}", _GLOB) for f in SCOPE_FIELDS}
                ),
                ceiling=Ceiling(
                    cap=_amount(entry["spend_ceiling"], f"{where}.spend_ceiling"),
                    currency=entry.get("currency", "USD"),
                ),
                window=TimeWindow(
                    seconds=_instant(entry["window_seconds"], f"{where}.window_seconds"),
                    started_at=_instant(entry.get("started_at"), f"{where}.started_at")
                    if "started_at" in entry
                    else _instant(entry.get("created_at"), f"{where}.created_at"),
                ),
                created_by=_text(entry.get("created_by"), _ACTOR, f"{where}.created_by"),
                created_at=_instant(entry.get("created_at"), f"{where}.created_at"),
                state=entry.get("state", STATE_PROPOSED),
                project=entry.get("project"),
                milestone=entry.get("milestone"),
                description=entry.get("description") or "",
            )
        )
    if now is not None:
        at = _instant(now, "now")
        if any(at >= p.window.closed(at) for p in out):
            raise PolicyClassError("policy_classes contains an expired window")
    return tuple(out)


# ---------------------------------------------------------------------------------------------------- views
def class_view(
    policy: PolicyClass,
    *,
    spend: float | Fraction | None = None,
    retained_subtotal: float | Fraction | None = None,
    at: float | None = None,
    cap: float | None = None,
) -> dict:
    """The shape the API and the digest serve. ``remaining`` is ``None`` for anything not in force: a suspended or
    revoked class has no budget to speak of."""
    effective = policy.ceiling.cap if cap is None else min(policy.ceiling.cap, _amount(cap, "cap"))
    active = at is not None and policy.in_force(at)
    spend = None if spend is None else _ledger_amount(spend, "recorded spend")
    remaining = None
    boundary = policy.retained_boundary
    retained = Fraction(str(policy.ceiling.spent_before))
    verified = (
        not retained
        or boundary is None
        or (
            boundary > max(policy.created_at, policy.window.started_at or 0)
            and retained_subtotal is not None
            and spend is not None
            and retained <= _ledger_amount(retained_subtotal, "retained subtotal") <= spend
        )
    )
    if active and verified and spend is not None and spend >= retained:
        exact = max(0, Fraction(str(effective)) - Fraction(str(spend)))
        remaining = float(exact)
        if Fraction(str(remaining)) > exact:
            remaining = math.nextafter(remaining, 0.0)
    return {
        "name": policy.name,
        "project": policy.project,
        "milestone": policy.milestone,
        "description": policy.description,
        "action_types": tuple(policy.action_types),
        "state": policy.state,
        "active": active,
        "scope": {name: tuple(getattr(policy.scope, name)) for name in SCOPE_FIELDS},
        "ceiling": effective,
        "currency": policy.ceiling.currency,
        "spend": float(spend) if spend is not None else None,
        "remaining": remaining,
        "window": {
            "seconds": policy.window.seconds,
            "started_at": policy.window.started_at,
            "closed_at": None
            if policy.window.seconds is None or policy.window.started_at is None
            else (policy.window.started_at + policy.window.seconds),
        },
        "created_by": policy.created_by,
        "created_at": policy.created_at,
        "revision": policy.revision,
        "widened_at": policy.widened_at,
        "widened_by": policy.widened_by,
        "widen_reason": policy.widen_reason,
        "suspended_at": policy.suspended_at,
        "suspended_by": policy.suspended_by,
        "revoked_at": policy.revoked_at,
        "resumed_at": policy.resumed_at,
        "suspensions": policy.suspensions,
        "revoked_by": policy.revoked_by,
        "at": at,
    }


# ---------------------------------------------------------------------------------------------------- proposals
@dataclass(frozen=True)
class ClassProposal:
    """The narrowest class that covers one approval, offered to the operator for confirmation.

    It is a proposal: ``state`` is ``proposed``, it matches nothing until a person confirms it, and it covers only
    the action types and targets that were actually approved. A proposal for "everything" is not a thing this module
    can make.
    """

    name: str
    action_types: tuple[str, ...]
    scope: Scope
    ceiling: Ceiling
    window: TimeWindow
    created_by: str
    created_at: float
    project: str
    milestone: str | None
    proposal_id: str
    approval_id: str
    state: str = STATE_PROPOSED
    approved: bool = False

    def __post_init__(self) -> None:
        if self.state != STATE_PROPOSED or self.approved:
            raise PolicyClassError("a class proposal is never approved and never active")


def propose_from_approval(
    approval: Mapping[str, Any], *, history: Iterable[Mapping[str, Any]], now: float
) -> ClassProposal:
    """Turn one approval into the narrowest proposed class that covers it.

    The scope is exactly the approved targets (no globs, no widening to siblings), the action types are exactly the
    approved ones, the window uses the proposal default, and the ceiling is what the approved actions of this
    target have actually cost so far, but never less than ``PROPOSAL_MIN_CEILING``.
    """
    at = _instant(now, "now")
    if _instant(approval.get("at"), "approval time") > at:
        raise PolicyClassError("future approval")
    approval_id = _text(approval.get("id"), _NAME, "approval id")
    action_type = _text(approval.get("action_type"), _ACTION_TYPE, "approval action_type")
    target = approval.get("target")
    if not isinstance(target, Target):
        raise PolicyClassError("approval target must be a Target")
    project = _text(approval.get("project"), _NAME, "approval project")
    milestone = approval.get("milestone")
    if milestone is not None:
        _text(milestone, _NAME, "approval milestone")
    if target.kind == "project" and target.name != project:
        raise PolicyClassError("project target differs from approval scope")
    if target.kind == "milestone" and milestone is not None and milestone != target.name:
        raise PolicyClassError("milestone target differs from approval scope")
    cost = approval.get("cost")
    if cost is None:
        raise PolicyClassError("an approval without a cost estimate cannot set a spend ceiling")
    cost = _amount(cost, "approval cost")

    scope_field = _SCOPE_FIELD_FOR[target.kind]
    fields = {scope_field: (target.name,)}
    action_types: set[str] = {action_type}
    if cost > MAX_CEILING:
        raise PolicyClassError("approval cost exceeds the maximum class ceiling")
    total = cost
    # A proposal is for one exact action. Past approvals may inform its
    # single-action ceiling, never introduce a different action or target.
    for row in history:
        if (
            row.get("target") == target
            and row.get("project") == project
            and (
                row.get("milestone") in (None, target.name)
                if target.kind == "milestone"
                else row.get("milestone") == milestone
            )
            and row.get("action_type") == action_type
            and row.get("currency", "USD") == approval.get("currency", "USD")
            and row.get("cost") is not None
            and row.get("at") is not None
            and _instant(row["at"], "history time") <= at
        ):
            total = max(total, _amount(row["cost"], "history cost"))
    total = min(max(total, PROPOSAL_MIN_CEILING), MAX_CEILING)

    return ClassProposal(
        name=_proposal_name(action_types, target),
        action_types=tuple(sorted(action_types)),
        scope=Scope(**fields),
        ceiling=Ceiling(cap=total, currency=approval.get("currency", "USD")),
        window=TimeWindow(seconds=PROPOSAL_WINDOW_SECONDS, started_at=at),
        created_by=_text(approval.get("actor", "operator"), _ACTOR, "proposal created_by"),
        created_at=at,
        project=project,
        milestone=milestone,
        proposal_id=f"classproposal-{approval_id}",
        approval_id=approval_id,
    )


def _proposal_name(action_types: Iterable[str], target: Target) -> str:
    stem = _ACTION_TYPE.fullmatch(next(iter(action_types))) or _ACTION_TYPE.fullmatch("action")
    base = (stem.group(0) if stem else "action").replace(".", "-").replace(":", "-")
    name = f"{base}-{target.kind}-{target.name}".replace("/", "-").replace("*", "")
    name = re.sub(r"[^a-z0-9._-]", "-", name.lower()).strip("-.")
    return _text(name[:64] or "action-class", _NAME, "proposed class name")


# ---------------------------------------------------------------------------------------------------- digest input
@dataclass(frozen=True)
class _Row:
    class_name: str | None
    action: str
    target: str
    actor: str
    outcome: str
    cost: float
    at: float
    reasons: tuple[str, ...]
    currency: str
    project: str | None
    milestone: str | None


def _row(raw: Any, where: str) -> _Row:
    """One audit row, validated. A row that cannot be read is refused rather than counted as something else."""
    if not isinstance(raw, Mapping):
        raise PolicyClassError(f"audit row {where} must be a mapping")
    unknown = sorted(
        str(k)
        for k in set(raw)
        - {
            "class",
            "action",
            "target",
            "actor",
            "outcome",
            "cost",
            "at",
            "reasons",
            "currency",
            "project",
            "milestone",
        }
    )
    if unknown:
        raise PolicyClassError(f"audit row {where} has an unknown key: {unknown[0]}")
    class_name = raw.get("class")
    if class_name is not None and not isinstance(class_name, str):
        raise PolicyClassError(f"audit row {where}.class must be a class name or null")
    action = _text(raw.get("action"), _ACTION_TYPE, f"audit row {where}.action")
    target = raw.get("target")
    if not isinstance(target, str):
        raise PolicyClassError(f"audit row {where}.target must be a string")
    parsed_target = Target.parse(target)
    actor = _text(raw.get("actor"), _ACTOR, f"audit row {where}.actor")
    outcome = raw.get("outcome")
    if outcome == ALLOW or class_name is not None:
        class_name = _text(class_name, _NAME, f"audit row {where}.class")
    if outcome not in (ALLOW, FALLBACK):
        raise PolicyClassError(f"audit row {where}.outcome must be allow or fallback")
    cost = raw.get("cost")
    if cost is None and outcome == ALLOW:
        raise PolicyClassError("an allowed audit row requires a known cost")
    if cost is None:
        cost = 0.0
    at = _instant(raw.get("at"), f"audit row {where}.at")
    reasons = raw.get("reasons") or ()
    if isinstance(reasons, str) or not isinstance(reasons, Sequence):
        raise PolicyClassError(f"audit row {where}.reasons must be a list")
    currency = raw.get("currency", "USD")
    if not isinstance(currency, str) or _CURRENCY.fullmatch(currency) is None:
        raise PolicyClassError(f"audit row {where}.currency must be a three-letter code")

    def context(kind: str) -> str | None:
        explicit = raw.get(kind)
        if parsed_target.kind == kind:
            if explicit is None or explicit == parsed_target.name:
                return parsed_target.name
            if outcome == ALLOW:
                raise PolicyClassError("audit target conflicts with scope")
        return None if explicit is None else _text(explicit, _NAME, f"audit row {where}.{kind}")

    return _Row(
        class_name,
        action,
        target,
        actor,
        outcome,
        _amount(cost, f"audit row {where}.cost"),
        at,
        tuple(str(r) for r in reasons),
        currency,
        context("project"),
        context("milestone"),
    )


def audit_digest(
    rows: Iterable[Mapping[str, Any]],
    *,
    classes: Iterable[PolicyClass] = (),
    seen_targets: Iterable[tuple[str, str]] = (),
    now: float | None = None,
) -> dict:
    """What the weekly digest renders: executions and spend per class per project, anomalies, and widen/narrow
    recommendations. Pure, and the caller delivers it (in-app and as a digest entry, never as per-event pings).

    ``seen_targets`` is the operator's record of targets already executed inside each class, so a target appearing for
    the first time can be called out. ``now`` defaults to the newest row, so a digest never reads the wall clock.
    """
    parsed = []
    for i, row in enumerate(rows):
        if i >= MAX_DIGEST_ROWS:
            raise PolicyClassError(
                f"audit_digest reads at most {MAX_DIGEST_ROWS} rows; use audit_digest_pages for larger logs"
            )
        parsed.append(_row(row, f"#{i}"))
    return _digest(sorted(parsed, key=lambda item: item.at), classes, seen_targets, now)


def audit_digest_pages(
    pages: Iterable[Iterable[Mapping[str, Any]]],
    *,
    classes: Iterable[PolicyClass] = (),
    seen_targets: Iterable[tuple[str, str]] = (),
    now: float | None = None,
) -> dict:
    """Consume consecutive, nonoverlapping pages in ascending execution order, issuing advice once."""

    def ordered() -> Iterable[_Row]:
        for page_number, page in enumerate(pages):
            for index, row in enumerate(page):
                if index >= MAX_DIGEST_ROWS:
                    raise PolicyClassError("audit page exceeds the row limit")
                yield _row(row, f"page {page_number} #{index}")

    return _digest(ordered(), classes, seen_targets, now)


def _digest(
    rows: Iterable[_Row],
    classes: Iterable[PolicyClass],
    seen_targets: Iterable[tuple[str, str]],
    now: float | None,
) -> dict:
    now = None if now is None else _instant(now, "now")
    newest = None
    count = 0
    classes = tuple(classes)
    policies = {policy.name: policy for policy in classes}
    if len(policies) != len(classes):
        raise PolicyClassError("duplicate policy class name")
    by_class: dict[tuple[str | None, str | None, str | None, bool], dict] = {}
    totals = {}
    streaks = {}
    clusters = []
    historical_overruns = set()
    before_raise = {}
    boundaries = {p.name: p.retained_boundary for p in classes}
    for r in rows:
        if newest is not None and r.at < newest:
            raise PolicyClassError("audit rows are out of order")
        if now is not None and r.at > now:
            raise PolicyClassError("future execution in audit history")
        newest = r.at
        count += 1
        policy = policies.get(r.class_name)
        currency = policy.ceiling.currency if policy else None
        total = totals.setdefault(
            r.class_name,
            {"class": r.class_name, "spend": Fraction(0), "currency": currency, "executions": 0},
        )
        current = policy is not None and r.at >= policy.created_at and policy.window.covers(r.at)
        if r.outcome == ALLOW and (policy is None or r.at >= policy.created_at):
            if policy is not None and (
                policy.state == STATE_PROPOSED
                or policy.rejected_proposal
                or policy.unknown_suspension
                or (policy.state == STATE_SUSPENDED and policy.suspended_at is None)
                or (policy.state == STATE_REVOKED and policy.revoked_at is None)
                or any(start <= r.at < end for start, end in policy.suspensions)
                or any(
                    stop is not None and r.at >= stop
                    for stop in (policy.suspended_at, policy.revoked_at)
                )
            ):
                raise PolicyClassError("execution recorded while policy inactive")
            grant = (
                next((g for g in policy.prior_grants if r.at < g.until), policy) if policy else None
            )
            if grant is not None and not grant.window.covers(r.at):
                raise PolicyClassError("execution outside effective window")
            if grant is not None and _scope_refusals(
                grant, r.action, Target.parse(r.target), r.project, r.milestone
            ):
                raise PolicyClassError("execution conflicts with configured policy scope")
            if total["currency"] is not None and total["currency"] != r.currency:
                raise PolicyClassError("currency mismatch for class")
            total["currency"] = r.currency
            total["executions"] += 1
            total["spend"] += Fraction(str(r.cost))
            if policy is not None and (
                boundaries[policy.name] is None or r.at < boundaries[policy.name]
            ):
                before_raise[policy.name] = total["spend"]
            if grant is not None:
                effective_spend = total["spend"]
                if boundaries[policy.name] is not None and r.at >= boundaries[policy.name]:
                    effective_spend += max(
                        0,
                        Fraction(str(policy.ceiling.spent_before))
                        - before_raise.get(policy.name, Fraction(0)),
                    )
                if effective_spend > Fraction(str(grant.ceiling.cap)):
                    historical_overruns.add(r.class_name)
        last, streak = streaks.get(r.class_name, (None, 0))
        streak = (streak + 1 if last == r.action else 1) if r.outcome == FALLBACK else 0
        streaks[r.class_name] = r.action, streak
        if streak == FAILURE_CLUSTER:
            clusters.append(
                f"failure cluster: {streak} consecutive refusals of {r.action} under {r.class_name or 'no class'}"
            )
        group_currency = currency if current else r.currency
        key = (r.class_name, r.project, group_currency, current)
        cell = by_class.setdefault(
            key,
            {
                "class": r.class_name,
                "project": r.project,
                "executions": 0,
                "spend": Fraction(0),
                "currency": None,
                "targets": set(),
                "actions": set(),
                "fallbacks": 0,
                "last_at": None,
            },
        )
        if r.outcome == ALLOW:
            if cell["currency"] is not None and cell["currency"] != r.currency:
                raise PolicyClassError("currency mismatch in audit entries")
            cell["currency"] = r.currency
            cell["executions"] += 1
            cell["spend"] = cell["spend"] + Fraction(str(r.cost))
            cell["targets"].add(r.target)
            cell["actions"].add(r.action)
            cell["last_at"] = r.at if cell["last_at"] is None else max(cell["last_at"], r.at)
        else:
            cell["fallbacks"] += 1
    now = newest if now is None else now
    caps = {c.name: c.ceiling.cap for c in classes if c.ceiling.cap is not None}
    used = {key[0] for key in by_class}
    for name in caps.keys() - used:
        by_class[name, None, policies[name].ceiling.currency, True] = {
            "class": name,
            "project": None,
            "executions": 0,
            "spend": 0.0,
            "currency": next(p.ceiling.currency for p in classes if p.name == name),
            "targets": set(),
            "actions": set(),
            "fallbacks": 0,
            "last_at": None,
        }
    known = set(seen_targets)
    anomalies: list[str] = clusters
    summaries = []
    incomplete = set()
    for policy in classes:
        name = policy.name
        total = totals.get(
            name,
            {
                "class": name,
                "spend": Fraction(0),
                "executions": 0,
                "currency": policy.ceiling.currency,
            },
        )
        if total["currency"] != policy.ceiling.currency:
            raise PolicyClassError("currency mismatch for configured class")
        retained = Fraction(str(policy.ceiling.spent_before))
        if retained > Fraction(str((policy.prior_grants or (policy,))[0].ceiling.cap)):
            historical_overruns.add(name)
        missing = retained - before_raise.get(name, Fraction(0))
        if missing > 0:
            incomplete.add(name)
            anomalies.append(f"{name} audit history is missing retained spend")
            total = {**total, "spend": total["spend"] + missing}
        near = total["spend"] >= Fraction(str(NEAR_CEILING_SHARE)) * Fraction(str(caps[name]))
        if name in historical_overruns or total["spend"] > Fraction(str(caps[name])):
            incomplete.add(name)
            anomalies.append(f"{name} exceeded its approved ceiling. Check the execution history.")
        elif near:
            anomalies.append(f"{name} reached {total['spend']:g} of its {caps[name]:g} ceiling")
        summaries.append({**total, "spend": float(total["spend"]), "near_ceiling": near})
    flagged = {r["class"] for r in summaries if r["near_ceiling"]}
    views: list[dict] = []
    for (class_name, project, _, current), cell in sorted(
        by_class.items(), key=lambda kv: tuple(map(str, kv[0]))
    ):
        cap = caps.get(class_name) if current else None
        near = current and class_name in flagged
        views.append(
            {
                **{k: v for k, v in cell.items() if k not in ("targets", "actions")},
                "spend": float(cell["spend"]),
                "targets": sorted(cell["targets"]),
                "actions": sorted(cell["actions"]),
                "ceiling_cap": cap,
                "near_ceiling": bool(near),
            }
        )
        if class_name is not None:
            for target in sorted(cell["targets"]):
                if (class_name, target) not in known:
                    known.add((class_name, target))
                    anomalies.append(f"first-time target {target} executed inside {class_name}")
    recommendations = _recommend(
        [
            r
            for r in summaries
            if r["class"] not in incomplete
            and now is not None
            and policies[r["class"]].has_started(now)
        ],
        caps,
        now,
    )
    return {
        "now": now,
        "rows": count,
        "classes": views,
        "totals": summaries,
        "anomalies": anomalies,
        "recommendations": recommendations,
        "empty": not count,
    }


def _recommend(
    views: Sequence[Mapping[str, Any]], caps: Mapping[str, float], now: float
) -> list[dict]:
    """Data-driven widen/narrow suggestions. A recommendation is advice for the operator, never a change."""
    out: list[dict] = []
    for view in views:
        class_name = view["class"]
        if class_name is None:
            continue
        cap = caps.get(class_name)
        if view["executions"] == 0:
            out.append(
                {
                    "class": class_name,
                    "direction": "narrow",
                    "why": "the class executed nothing in the window",
                    "evidence": {"executions": 0},
                }
            )
        elif view["near_ceiling"] and cap is not None:
            out.append(
                {
                    "class": class_name,
                    "direction": "widen",
                    "why": f"spend reached {view['spend']:g} of the {cap:g} ceiling",
                    "evidence": {"spend": view["spend"], "cap": cap},
                }
            )
    return out
