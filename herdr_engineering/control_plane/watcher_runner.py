"""Supervise one cooperative action registered by a trusted watcher runtime."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from .watcher_admission import INTERRUPTED, Envelope, WatcherGate


class Outcome(StrEnum):
    SUCCEEDED = "succeeded"
    ERROR = "error"
    REVOKED = "revoked"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    UNVERIFIED = "unverified"
    UNAVAILABLE = "unavailable"
    AUTH_FAILED = "auth_failed"
    LAUNCH_FAILED = "launch_failed"


@dataclass(frozen=True)
class Result:
    reason: str
    attempt_id: UUID | None = None
    outcome: Outcome | None = None


type PolicyReader = Callable[[], Envelope | None]
type Operation = Callable[[Envelope, UUID], Awaitable[Outcome]]


async def supervise(
    gate: WatcherGate, operation_id: str, read: PolicyReader, perform: Operation
) -> Result:
    """Read current policy, charge once, monitor revocation and await cleanup.

    The runtime supplies both callbacks. The policy reader is a nonblocking
    local lookup. The operation must propagate cancellation to its resources
    and use a separate connection from the gate. Never retry uncertain results.
    """
    rule = read()
    if not isinstance(rule, Envelope):
        return Result("no_envelope")
    admission = await gate.reserve(rule, operation_id)
    attempt = admission.attempt_id
    if attempt is None:
        return Result(admission.reason)

    async def authorized() -> bool:
        async with asyncio.timeout(1):
            return await gate.current(attempt, rule) and read() == rule

    async def dispatch() -> Outcome:
        try:
            result = await perform(rule, attempt)
            # Only the supervisor may call an attempt interrupted. An operation
            # that says so about itself would escape the repeated-failure check.
            reported = isinstance(result, Outcome) and result.value not in INTERRUPTED
            return result if reported else Outcome.ERROR
        except Exception:
            # No transport messages, credentials or command output enter the ledger.
            return Outcome.ERROR

    async def settle(outcome: Outcome) -> None:
        # A cancelled caller still waits for the receipt, otherwise finished
        # work stays unsettled. A second cancellation abandons it.
        code = None if outcome is Outcome.SUCCEEDED else outcome.value
        receipt = asyncio.create_task(gate.finish(attempt, failure_code=code))
        try:
            await asyncio.shield(receipt)
        except asyncio.CancelledError:
            try:
                await asyncio.wait({receipt})
            except asyncio.CancelledError:
                receipt.cancel()
                await asyncio.gather(receipt, return_exceptions=True)
                raise
            receipt.result()
            raise

    async def monitor() -> Outcome:
        if not await authorized():
            return Outcome.REVOKED
        task = asyncio.create_task(dispatch())
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=0.25)
                if not await authorized():
                    # Work that hangs for its whole window says something about
                    # the target. A withdrawn approval or a late check does not.
                    if done:
                        return Outcome.REVOKED
                    async with asyncio.timeout(1):
                        late = await gate.expired(attempt)
                    return Outcome.EXPIRED if late else Outcome.REVOKED
                if done:
                    # Nobody here cancelled it, so the operation gave up by itself.
                    return Outcome.ERROR if task.cancelled() else task.result()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    outcome = Outcome.CANCELLED
    try:
        outcome = await monitor()
    except Exception:
        # An unavailable authority cannot be treated as permission.
        outcome = Outcome.UNVERIFIED
    finally:
        # Failure to commit the receipt propagates. The reservation stays consumed.
        await settle(outcome)
    return Result(admission.reason, attempt, outcome)
