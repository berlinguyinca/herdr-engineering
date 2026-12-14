#!/usr/bin/env python3
"""Observe-only memory limit report for the control plane.

Reads a JSON-lines file of container RSS samples and prints proposed limits
(peak + 30%) without changing anything. This is the observe-only week step
from docs/specs/2026-12-05-control-plane-memory-design.md, section 3 Budget.

Usage:
    mem-limit-report.py samples.jsonl [--max-total-gib 8]

The report always exits 0 (observe-only, no enforcement).
"""

import argparse
import json
import math
import sys
from typing import Any


def load_samples(path: str) -> list[dict[str, Any]]:
    """Read JSON-lines samples and return list of dicts.

    Each line must be valid JSON with keys: container, rss_bytes, ts.
    """
    samples = []
    with open(path) as f:
        for line_num, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                sample = json.loads(line)
                # Validate shape: must be a JSON object with the required keys,
                # and rss_bytes must be numeric; anything else raises ValueError
                # so main() reports it and still exits 0.
                if not isinstance(sample, dict):
                    raise ValueError(f"Line {line_num}: not a JSON object")
                if not all(k in sample for k in ["container", "rss_bytes", "ts"]):
                    raise ValueError(f"Line {line_num}: missing required key")
                if not isinstance(sample["rss_bytes"], (int, float)) or isinstance(
                    sample["rss_bytes"], bool
                ):
                    raise ValueError(f"Line {line_num}: rss_bytes is not a number")
                if not math.isfinite(sample["rss_bytes"]) or sample["rss_bytes"] < 0:
                    raise ValueError(f"Line {line_num}: rss_bytes must be finite and >= 0")
                if not isinstance(sample["container"], str) or not sample["container"]:
                    raise ValueError(f"Line {line_num}: container must be a non-empty string")
                samples.append(sample)
            except json.JSONDecodeError as e:
                raise ValueError(f"Line {line_num}: invalid JSON: {e}")
    return samples


def propose(samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute peak, proposed limit (ceil(peak * 1.3)) per container, sorted by name.

    Returns a list of dicts, one per container, with keys: container, peak, proposed.
    Sorted by container name (deterministic output).
    """
    peaks: dict[str, int] = {}

    for sample in samples:
        container = sample["container"]
        rss = sample["rss_bytes"]
        if container not in peaks or rss > peaks[container]:
            peaks[container] = rss

    result: list[dict[str, Any]] = []
    for container in sorted(peaks.keys()):
        peak = peaks[container]
        proposed = math.ceil(peak * 1.3)
        result.append({"container": container, "peak": peak, "proposed": proposed})

    return result


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Always returns 0 (observe-only)."""
    parser = argparse.ArgumentParser(description="Observe-only memory limit report (peak + 30%)")
    parser.add_argument(
        "samples_file", help="JSON-lines file of {container, rss_bytes, ts} samples"
    )
    parser.add_argument(
        "--max-total-gib",
        type=float,
        help="Print WARNING if the sum of proposed limits exceeds this many GiB",
    )
    args = parser.parse_args(argv)

    try:
        samples = load_samples(args.samples_file)
    except FileNotFoundError:
        print(f"ERROR: file not found: {args.samples_file}", file=sys.stderr)
        return 0  # Still exit 0, observe-only
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 0

    if not samples:
        print("No samples found in file.")
        return 0

    proposals = propose(samples)

    # Print per-container results
    total = 0
    for item in proposals:
        container = item["container"]
        peak = item["peak"]
        proposed = item["proposed"]
        total += proposed
        peak_gib = peak / (1024**3)
        proposed_gib = proposed / (1024**3)
        print(f"{container}: peak={peak_gib:.2f} GiB, proposed={proposed_gib:.2f} GiB")

    # Print sum
    total_gib = total / (1024**3)
    print(f"TOTAL: proposed={total_gib:.2f} GiB")

    # Check --max-total-gib warning
    if args.max_total_gib is not None and total_gib > args.max_total_gib:
        print(
            f"WARNING: proposed sum ({total_gib:.2f} GiB) exceeds --max-total-gib ({args.max_total_gib} GiB)"
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
