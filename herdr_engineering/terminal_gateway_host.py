"""One reading of how this computer is doing, for the terminal gateway or, over SSH, for the gateway of another computer."""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import UTC, datetime
from typing import Any

from .host_metrics import DEFAULT_AGENT_BINARIES, HostSampler

log = logging.getLogger(__name__)


def _agent_binaries() -> tuple[str, ...]:
    """The process names that count as agents: ``fabric.agent_binaries``, as the fabric agent reads it."""
    try:
        from .config import load_config
        from .fabric_agent import parse_agent_binaries

        return parse_agent_binaries((load_config().get("fabric") or {}).get("agent_binaries"))
    except Exception as exc:  # noqa: BLE001 - a broken fabric section never hides this computer's numbers
        log.warning("fabric.agent_binaries could not be read: %s", type(exc).__name__)
        return DEFAULT_AGENT_BINARIES


def _present(value: Any) -> Any:
    """``value`` without what is unknown (``None``) and without the sampler's own ``_`` keys."""
    if isinstance(value, dict):
        return {k: _present(v) for k, v in value.items() if v is not None and not k.startswith("_")}
    return [_present(v) for v in value] if isinstance(value, list) else value


def new_sampler() -> HostSampler:
    return HostSampler(agent_binaries=_agent_binaries(), use_sudo=False)


def read_host(sampler: HostSampler, prime: float | None) -> dict[str, Any]:
    """CPU and network are rates between two readings: with ``prime`` the first is taken now, that many seconds before."""
    if prime is not None:
        sampler.prime()
        time.sleep(prime)
    found = sampler.sample()
    if not found:
        raise RuntimeError("nothing could be read")
    return _present({**found, "at": datetime.now(UTC).isoformat(), "cores": os.cpu_count()})


def command(arguments: list[str]) -> int:
    """The far end of ``GET /v1/host``: the reading as one JSON object."""
    print(json.dumps(read_host(new_sampler(), 1.0)))
    return 0
