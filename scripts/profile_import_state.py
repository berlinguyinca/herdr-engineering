"""Measure Python allocations while importing a trusted offline HerdR checkpoint.

Run python -m scripts.profile_import_state CAPSULE [--json PATH]. The table
shows net allocation per phase and approximate reachable size per structure.
Shared objects can appear under more than one structure. Do not sum the rows.
The profiler needs extra memory for the decoded state and tracing data.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import threading
import time
import tracemalloc
import zlib
from collections import deque
from dataclasses import asdict, dataclass
from itertools import chain
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # run as a script: make the checkout importable
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from herdr_engineering.control_plane.projection_checkpoint import CORE_FIELDS, restore_projection  # noqa: E402
from herdr_engineering.control_plane.projection_store import (  # noqa: E402
    SECTION_MAGIC,
    CheckpointInvalid,
    _inflate_bounded,
    decode_checkpoint,
)
from herdr_engineering.control_plane.repo import ControlPlaneRepo  # noqa: E402

#: Long-lived structures named in the spec's W2 table (``repo.py``).
STRUCTURES = (
    ("_events", "event streams (bounded)"),
    ("_event_order", "event order index"),
    ("_agent_identity_history", "agent identity history"),
    ("_collab_replay", "collab replay"),
    ("_missions", "missions"),
    ("_sessions", "sessions"),
    ("_hosts", "hosts"),
    ("_services", "services"),
    ("_artifacts", "artifacts"),
    ("_blobs", "blobs"),
    ("_test_runs", "test runs"),
    ("_reviews", "reviews"),
    ("_pull_requests", "pull requests"),
    ("_token_usage", "token usage"),
    ("_resource_usage", "resource usage"),
    ("_stage_runs", "stage runs"),
    ("_scheduler_observations", "scheduler observations"),
    ("_scheduler_reservations", "scheduler reservations"),
    ("_checkpoint_host_projection", "host projection"),
)


@dataclass(frozen=True)
class PhaseStat:
    """Signed change in traced bytes, current traced total and resident memory at a boundary."""

    phase: str
    allocated_bytes: int
    retained_bytes: int
    rss_bytes: int
    seconds: float


@dataclass(frozen=True)
class StructureStat:
    """Retained size of one long-lived repository structure, measured on the restored repo."""

    name: str
    description: str
    retained_bytes: int
    items: int


def _resident_bytes() -> int:
    """Resident set size of this process in bytes, or 0 where the platform does not report one.

    ``tracemalloc`` sees Python allocations only; the C-level buffers (zlib inflate, psycopg2, the
    socket layer) are invisible to it. RSS at each phase boundary is the cross-check on that blind
    spot, and it is reported beside the tracer's numbers rather than folded into them.
    """
    try:
        with open("/proc/self/statm", "rb") as handle:  # Linux only; elsewhere RSS is simply absent
            resident_pages = int(handle.read().split()[1])
    except (OSError, IndexError, ValueError):
        return 0
    return resident_pages * os.sysconf("SC_PAGE_SIZE")


def _retained_size(value, seen: set | None = None) -> tuple[int, int]:
    """Measure each reachable container, key and value once per structure."""
    if seen is None:
        seen = set()
    marker = id(value)
    if marker in seen:
        return 0, 0
    seen.add(marker)
    size, items = sys.getsizeof(value), 1
    children = ()
    if isinstance(value, dict):
        children = chain(value.keys(), value.values())
    elif isinstance(value, (list, tuple, set, frozenset, deque)):
        children = value
    for child in children:
        step, count = _retained_size(child, seen)
        size += step
        items += count
    return size, items


class _PhaseRecorder(logging.Handler):
    """Observe the real _BootPhases log without replacing the reducer or its timer."""

    def __init__(self):
        super().__init__()
        self.owner = threading.get_ident()
        self.stats: list[PhaseStat] = []
        self.previous = tracemalloc.get_traced_memory()[0]
        self.last_time = time.monotonic()

    def boundary(self, phase: str) -> None:
        current = tracemalloc.get_traced_memory()[0]
        now = time.monotonic()
        self.stats.append(
            PhaseStat(
                phase, current - self.previous, current, _resident_bytes(), now - self.last_time
            )
        )
        self.previous, self.last_time = current, now

    def emit(self, record: logging.LogRecord) -> None:
        args = record.args
        if (
            record.thread == self.owner
            and isinstance(args, tuple)
            and len(args) == 4
            and args[0] == "import_state"
            and record.msg.startswith("boot %s:")
        ):
            self.boundary(args[1])


def read_capsule(capsule_path: str | Path) -> dict[str, Any]:
    """Use the production decoder. Only sectioned files include their own digest."""
    packed = Path(capsule_path).read_bytes()
    try:
        if packed.startswith(SECTION_MAGIC):
            checksum = packed[-64:].decode("ascii")
        else:
            # A standalone legacy blob lacks a stored checksum. Validate compression
            # and length before deriving the digest required by the decoder.
            checksum = hashlib.sha256(_inflate_bounded(packed)).hexdigest()
        return decode_checkpoint(packed, checksum)
    except (UnicodeError, zlib.error) as exc:
        raise CheckpointInvalid("invalid capsule encoding") from exc


def profile(capsule_path: str | Path, *, repo: ControlPlaneRepo | None = None) -> list[PhaseStat]:
    """Profile a checkpoint-only restore, without rows from an external database.

    The first phase includes preparation before import_state. The tail includes
    restoring the other checkpoint owners after the final repo phase.
    """
    capsule = read_capsule(capsule_path)
    state = capsule.get("repo")
    if not isinstance(state, dict):
        raise CheckpointInvalid("capsule has no 'repo' section to import")
    target = repo if repo is not None else ControlPlaneRepo()
    logger = logging.getLogger(ControlPlaneRepo.__module__)
    level = logger.level
    started_here = not tracemalloc.is_tracing()
    if started_here:
        tracemalloc.start()
    recorder = _PhaseRecorder()
    try:
        logger.addHandler(recorder)
        if not logger.isEnabledFor(logging.INFO):
            logger.setLevel(logging.INFO)
        restore_projection(
            target,
            capsule,
            full_streams={},
            tail_rows=[],
            structured={name: [] for name in CORE_FIELDS},
            coverage=capsule["coverage"],
        )
        if not recorder.stats:
            raise RuntimeError(
                "No import_state boundaries observed. Check the repository logging settings."
            )
        recorder.boundary("tail")
        return recorder.stats
    finally:
        logger.removeHandler(recorder)
        logger.setLevel(level)
        recorder.close()
        if started_here:
            tracemalloc.stop()


def structure_stats(repo: ControlPlaneRepo) -> list[StructureStat]:
    """Retained size and item count of the long-lived structures on a restored repo, largest first."""
    stats = []
    for name, description in STRUCTURES:
        value = getattr(repo, name, None)
        size, items = _retained_size(value)
        stats.append(
            StructureStat(name=name, description=description, retained_bytes=size, items=items)
        )
    return sorted(stats, key=lambda stat: stat.retained_bytes, reverse=True)


def render_table(phases: list[PhaseStat], structures: list[StructureStat], *, top: int = 0) -> str:
    """The operator-facing text report: phases sorted by bytes, then the retained structures."""
    lines = [
        "import_state phases (net traced allocation, traced total and RSS in bytes)",
        "",
        f"{'phase':38s} {'allocated':>14s} {'traced':>14s} {'rss':>12s} {'seconds':>9s}",
    ]
    ordered = sorted(phases, key=lambda stat: stat.allocated_bytes, reverse=True)
    for stat in ordered[:top] if top else ordered:
        lines.append(
            f"{stat.phase:38s} {_human(stat.allocated_bytes):>14s} "
            f"{_human(stat.retained_bytes):>14s} {_human(stat.rss_bytes):>12s} "
            f"{stat.seconds:>8.3f}s"
        )
    lines.extend(
        [
            "",
            "retained repository structures (largest first)",
            "",
            f"{'structure':38s} {'retained':>14s} {'items':>12s}",
        ]
    )
    for stat in structures[:top] if top else structures:
        lines.append(f"{stat.name:38s} {_human(stat.retained_bytes):>14s} {stat.items:>12d}")
    return "\n".join(lines)


def _human(size: float) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(value) < 1024 or unit == "GiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GiB"


def as_json(
    capsule_path: str | Path, phases: list[PhaseStat], structures: list[StructureStat]
) -> dict[str, Any]:
    """The machine-readable record. ``phases`` is a required key (acceptance criterion)."""
    return {
        "capsule": str(capsule_path),
        "phase_names": [stat.phase for stat in phases],
        "phases": [asdict(stat) for stat in phases],
        "structures": [asdict(stat) for stat in structures],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Profile allocation per import_state phase from a projection capsule file"
    )
    parser.add_argument("capsule", help="Path to a projection capsule file (sectioned or legacy)")
    parser.add_argument("--json", metavar="PATH", help="Write the JSON record to this path as well")
    parser.add_argument(
        "--no-table", action="store_true", help="Print JSON only, not the text table"
    )
    parser.add_argument(
        "--top", type=int, default=0, metavar="N", help="Show only the N largest rows"
    )
    args = parser.parse_args(argv)

    if args.top < 0:
        parser.error("--top cannot be negative")
    path = Path(args.capsule)
    if not path.is_file():
        print(f"profile_import_state: no such capsule file: {path}", file=sys.stderr)
        return 2

    repo = ControlPlaneRepo()
    try:
        phases = profile(path, repo=repo)
        structures = structure_stats(repo)
    except (CheckpointInvalid, OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
        print(
            f"profile_import_state: could not profile checkpoint ({type(exc).__name__})",
            file=sys.stderr,
        )
        return 2
    record = as_json(path, phases, structures)
    text = json.dumps(record, indent=2, sort_keys=True)
    if args.json:
        try:
            with os.fdopen(
                os.open(args.json, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
            ) as out:
                out.write(text + "\n")
        except OSError as exc:
            print(
                f"profile_import_state: cannot create report ({type(exc).__name__})",
                file=sys.stderr,
            )
            return 2
    print(text if args.no_table else render_table(phases, structures, top=args.top))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
