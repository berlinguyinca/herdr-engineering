"""Read-only cluster capacity next to the reservations. Never submits, holds, releases or cancels anything.

A cluster that could not be read is ``stale`` or ``unavailable``, never a zero. A zero means the cluster answered
and has nothing free.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

from . import cluster_reservations as reservations
from .slurm_placement import SinfoRow, _ssh_runner, sinfo_row

FRESH = timedelta(seconds=60)
STALE = timedelta(minutes=15)
RESOURCES = reservations.RESOURCES


def _free(row: SinfoRow) -> dict[str, int] | None:
    """What this node confirms as free, or None when its numbers do not add up."""
    memory, size = row.free_memory.strip(), row.memory.strip().rstrip("+")
    if (
        row.allocated + row.idle + row.other != row.total
        or not (memory.isascii() and memory.isdigit())
        or not (size.isascii() and size.isdigit())
    ):
        return None
    # sinfo does not say which GPUs are in use, so only a node without any allocated CPU confirms its GPUs.
    return {
        "cpus": row.idle,
        "memory_mib": min(int(memory), int(size)),
        "gpus": 0 if row.allocated else row.gpu_total,
    }


def _total(nodes: dict[str, dict[str, int]]) -> dict[str, int]:
    return {key: sum(free[key] for free in nodes.values()) for key in RESOURCES}


def observe(text: str) -> dict[str, Any]:
    """Free capacity in one ``sinfo`` answer. A node in several partitions counts once for the cluster.

    Only responding ``idle``, ``mixed`` and ``planned`` nodes in an open partition count. A node planned for a queued
    job is printed as ``planned`` or with the suffix ``-``. Its idle CPUs are still free, so it counts, and
    ``nodes.planned`` says how many such nodes there are. Lines that cannot be read or contradict themselves add
    nothing and are counted in ``skipped_rows``. Raises ValueError when the answer confirms neither free nor used
    capacity, because that is not a zero.
    """
    known: set[str] = set()
    planned: set[str] = set()
    usable: dict[str, dict[str, int]] = {}
    unconfirmed: dict[str, int] = {}
    partitions: dict[str, dict[str, Any]] = {}
    foreign = 0
    for line in filter(str.strip, text.splitlines()):
        row = sinfo_row(line)
        if row is None:
            foreign += 1
            continue
        part = partitions.setdefault(row.partition, {"up": row.up, "nodes": {}, "doubtful": 0})
        if not row.up or row.state.removesuffix("-") not in ("idle", "mixed", "planned"):
            known.add(row.node)
            continue
        free = _free(row)
        if free is None:
            part["doubtful"] += 1
            continue
        known.add(row.node)
        part["nodes"][row.node] = usable[row.node] = free
        if row.state == "planned" or row.state.endswith("-"):
            planned.add(row.node)
        if row.allocated:
            unconfirmed[row.node] = row.gpu_total
    doubtful = sum(part["doubtful"] for part in partitions.values())
    if not known or (doubtful and not usable):
        raise ValueError("the sinfo answer confirms no capacity")
    return {
        "free": _total(usable),
        "gpus_unconfirmed": sum(unconfirmed.values()),
        "nodes": {"usable": len(usable), "planned": len(planned), "total": len(known)},
        "skipped_rows": foreign + doubtful,
        "partitions": [
            {
                "name": name,
                "up": part["up"],
                "usable_nodes": len(part["nodes"]),
                "skipped_rows": part["doubtful"],
                "free": _total(part["nodes"]) if part["nodes"] or not part["doubtful"] else None,
            }
            for name, part in sorted(partitions.items())
        ],
    }


class CapacityReader:
    """The last answer of every configured cluster, asked again after ``FRESH``."""

    def __init__(
        self,
        clusters: list[dict[str, Any]],
        *,
        runner: Callable[[str], str] = _ssh_runner,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self._clusters, self._runner, self._clock = clusters, runner, clock
        self._locks = {cluster["id"]: threading.Lock() for cluster in clusters}
        self._tried: dict[str, datetime] = {}
        self._good: dict[str, tuple[datetime, dict[str, Any]]] = {}

    def read(self) -> list[dict[str, Any]]:
        if not self._clusters:
            return []
        with ThreadPoolExecutor(max_workers=len(self._clusters)) as pool:
            return list(pool.map(self._cluster, self._clusters))

    def _cluster(self, cluster: dict[str, Any]) -> dict[str, Any]:
        name = cluster["id"]
        with self._locks[name]:  # one question at a time, so readers never pile up on a login host
            tried = self._tried.get(name)
            if tried is None or self._clock() - tried >= FRESH:
                try:
                    seen = observe(self._runner(cluster["login_host"]))
                    self._good[name] = (self._clock(), seen)
                except Exception:  # noqa: BLE001 - the age of the last good answer reports the failure
                    pass
                self._tried[name] = self._clock()
            good = self._good.get(name)
            attempt = self._tried[name]
        now = self._clock()
        status, observation = "unavailable", None
        if good and now - good[0] < STALE:
            status = "fresh" if good[0] >= attempt or now - good[0] < FRESH else "stale"
            observation = good[1]
        return {
            "alias": name,
            "label": cluster["label"],
            "status": status,
            "observed_at": good[0].isoformat() if good else None,
            "observation": observation,
        }


def _held(usage: dict[str, int]) -> dict[str, int]:
    return {key: int(usage.get(key, 0)) for key in ("jobs", *RESOURCES)}


def _reservation(cap: dict[str, Any], held: dict[str, int], now: datetime) -> dict[str, Any]:
    return {
        "window": cap["window"],
        "open": reservations.open_at(cap["window"], now),
        "limits": {key: cap[key] for key in RESOURCES},
        "held": held,
        "remaining": {key: max(cap[key] - held[key], 0) for key in RESOURCES},
    }


def combine(
    observed: list[dict[str, Any]], saved: dict[str, Any] | None, now: datetime
) -> dict[str, Any]:
    """Observed clusters first, then reserved or held ones nobody configured for reading.

    ``unreserved_holds`` are the open holds of a cluster without a reservation: removing a cluster from the policy
    does not release them, and they still count towards the global job limit. ``saved`` None: storage failed.
    """
    caps = saved["policy"]["clusters"] if saved else {}
    usage = saved["usage"] if saved else {}
    rows = [dict(row) for row in observed]
    for alias in sorted({*caps, *usage} - {row["alias"] for row in rows}):
        rows.append(
            {
                "alias": alias,
                "label": alias,
                "status": "not_configured",
                "observed_at": None,
                "observation": None,
            }
        )
    for row in rows:
        cap, used = caps.get(row["alias"]), usage.get(row["alias"])
        row["reservation"] = _reservation(cap, _held(used or {}), now) if cap else None
        row["unreserved_holds"] = _held(used) if used and not cap else None
    return {
        "as_of": now.isoformat(),
        "reservations": "available" if saved else "unavailable",
        "global_jobs": {
            "limit": saved["policy"]["global_jobs"],
            "held": sum(row["jobs"] for row in usage.values()),
        }
        if saved
        else None,
        "clusters": rows,
    }


def route(handler, server):
    if (
        not server._keys
        or len(handler.headers.get_all("X-API-Key") or []) != 1
        or handler._role() not in ("operator", "viewer")
    ):
        return handler._deny(403, "authenticated scheduler access required")
    if "?" in handler.path:
        return handler._deny(400, "unsupported capacity request")
    observed = server.capacity_reader.read()
    source = server.repo._durable_history

    async def execute():
        pool = await source._get_pool()
        async with pool.acquire(timeout=5) as conn:
            return await reservations.snapshot(conn)

    try:
        saved = source.run(execute())
    except Exception:  # noqa: BLE001 - observed capacity stays readable without the reservation storage
        saved = None
    return handler._json(combine(observed, saved, datetime.now(UTC)))
