"""One isolated checkpoint materializer per pass. No migration or live web snapshot."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys

from .projection_refresh import REFRESH_INTERVAL

log = logging.getLogger(__name__)


def publisher_mode(cp):
    mode = cp.get("checkpoint_publisher", "worker")
    if mode not in ("worker", "job"):
        raise ValueError("checkpoint_publisher must be worker or job")
    if mode == "job" and (not isinstance(cp.get("pg_dsn"), str) or not cp["pg_dsn"].strip()):
        raise ValueError("checkpoint_publisher job requires pg_dsn")
    return mode


def _materialize(request):
    from .projection_recovery import checkpoint_budgets
    from .projection_refresh import checkpoint_is_current, refresh_checkpoint

    dsn = request["dsn"]
    options = request["policy"]
    if options.get("checkpoint_budgets") is not None:
        options["checkpoint_budgets"] = checkpoint_budgets(options["checkpoint_budgets"])
    identity = {
        k: options.get(k) for k in ("host_aliases", "inspector_limits", "checkpoint_budgets")
    }
    if request["skip_current"] and checkpoint_is_current(dsn, **identity):
        return {"outcome": "skipped"}
    # The publisher lock, writer fence, detached validation and retention are
    # the existing projection recovery path. Never publish the compact web copy.
    result = refresh_checkpoint(dsn, **options)
    return {"outcome": "published", "frontier": result["recovery_info"]["frontier"]}


def _main():
    try:
        receipt = _materialize(json.load(sys.stdin))
    except Exception as exc:
        print(json.dumps({"error": type(exc).__name__}))
        return 1
    print(json.dumps(receipt))
    return 0


async def run_job(dsn, *, skip_current=False, **policy):
    budgets = policy.get("checkpoint_budgets")
    if budgets is not None:
        policy["checkpoint_budgets"] = {k: v for k, v in budgets._asdict().items() if v is not None}
    payload = json.dumps(
        {"dsn": dsn, "policy": policy, "skip_current": skip_current}, allow_nan=False
    ).encode()
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-m",
        "herdr_engineering.control_plane.checkpoint_job",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await child.communicate(payload)
    finally:
        if child.returncode is None:
            try:
                child.terminate()
                await asyncio.wait_for(child.wait(), timeout=5)
            except TimeoutError:
                child.kill()
            except ProcessLookupError:
                pass
            await child.wait()
    try:
        receipt = json.loads(output)
        outcome = receipt.get("outcome")
    except (ValueError, AttributeError):
        raise RuntimeError("invalid checkpoint job receipt") from None
    if child.returncode or outcome not in ("skipped", "published"):
        error = receipt.get("error")
        raise RuntimeError(
            error
            if isinstance(error, str) and re.fullmatch("[A-Za-z_]{1,64}", error)
            else "checkpoint job failed"
        )
    result = {"pid": child.pid, "outcome": outcome}
    if outcome == "published":
        if type(receipt.get("frontier")) is not int or receipt["frontier"] < 0:
            raise RuntimeError("missing checkpoint frontier")
        result["frontier"] = receipt["frontier"]
    log.info("checkpoint job %s pid=%d", outcome, child.pid)
    return result


def publish_job(dsn, **policy):
    """Blocking adapter used by the existing compaction and archive hooks."""
    return asyncio.run(run_job(dsn, **policy))


async def periodic(dsn, stop, **policy):
    while not stop.is_set():
        try:
            await run_job(dsn, skip_current=True, **policy)
        except Exception as exc:
            log.warning("checkpoint job failed (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=REFRESH_INTERVAL)
        except TimeoutError:
            pass


if __name__ == "__main__":
    raise SystemExit(_main())
