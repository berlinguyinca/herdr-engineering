"""Record or replay fixed dashboard GETs from an isolated PostgreSQL restore.

Run with python -m scripts.record_api_contract. The supplied database must be
a private restored copy. No connection to a running dashboard is accepted.
The recording can contain private data and belongs outside version control.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

from herdr_engineering.control_plane.api import (
    ControlPlaneServer,
    _DaemonThreadingServer,
    _make_handler,
)
from herdr_engineering.control_plane.bridge import PostgresSource, load_into
from herdr_engineering.control_plane.repo import ControlPlaneRepo

CALLS = Path(__file__).resolve().parents[1] / "tests/control_plane/fixtures/api_contract_calls.json"


def normalize(body: object, *, parent: str = "") -> object:
    """Keep stored times, row order, values and field presence. Mask only computed ages."""
    if isinstance(body, list):
        return [normalize(row) for row in body]
    if isinstance(body, dict):
        return {
            key: "<elapsed>"
            if (key == "report_age_seconds" or (parent == "lifecycle" and key == "age_seconds"))
            and type(value) in (int, float)
            else normalize(value, parent=key)
            for key, value in body.items()
        }
    return body


def record(app: ControlPlaneServer, calls: list[str], *, viewer: str) -> dict:
    results = {}
    for path in calls:
        if not path.startswith("/api/v1/") or path in results:
            raise ValueError("Expected distinct dashboard API routes")
        client = http.client.HTTPConnection("127.0.0.1", app.port, timeout=30)
        try:
            client.request("GET", path, headers={"X-API-Key": viewer})
            response = client.getresponse()
            body = json.loads(response.read())
            if path == "/api/v1/health?probe=1":
                for key in ("commit", "version"):
                    if key in body:
                        body[key] = "<build>"
            results[path] = {"status": response.status, "body": normalize(body)}
        finally:
            client.close()
    return results


def differences(expected: dict, actual: dict) -> list[str]:
    return sorted(
        k
        for k in expected.keys() | actual.keys()
        if k not in expected
        or k not in actual
        or json.dumps(actual[k], sort_keys=True) != json.dumps(expected[k], sort_keys=True)
    )


def capture(dsn: str, as_of: float) -> dict:
    source = PostgresSource(dsn=dsn, use_checkpoints=False)
    repo = ControlPlaneRepo(now=lambda: as_of)
    try:
        load_into(repo, source)
        # Session streams can retain just the head. History routes still
        # depend on the source's connection and event loop during capture.
        return _record_restored(repo)
    finally:
        source.close()


def _record_restored(repo: ControlPlaneRepo) -> dict:
    viewer = secrets.token_hex(32)
    app = ControlPlaneServer(repo, host="127.0.0.1", port=0, api_keys={viewer: "viewer"})
    # Bind synchronously and run the actual request handler without starting
    # background sweeps, which would race these reads and expire restored usage.
    try:
        with _DaemonThreadingServer((app.host, 0), _make_handler(app)) as listener:
            app.port = listener.server_address[1]
            thread = threading.Thread(target=listener.serve_forever, daemon=True)
            thread.start()
            try:
                return record(app, json.loads(CALLS.read_text()), viewer=viewer)
            finally:
                listener.shutdown()
                thread.join(timeout=5)
    finally:
        app.shutdown()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--restored-socket", type=Path, required=True, help="private Unix socket directory"
    )
    parser.add_argument(
        "--database", required=True, help="restored database name ending in _restored"
    )
    parser.add_argument("--user", required=True)
    parser.add_argument(
        "--as-of", type=float, help="UTC epoch seconds for initial recording (default now)"
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--record", type=Path)
    action.add_argument("--replay", type=Path)
    args = parser.parse_args(argv)
    if (
        not args.restored_socket.is_absolute()
        or not args.restored_socket.is_dir()
        or not re.fullmatch(r"[a-zA-Z0-9_]+_restored", args.database)
    ):
        parser.error("Use an absolute local socket directory and an isolated *_restored database")
    query = urlencode(
        {
            "host": str(args.restored_socket),
            "user": args.user,
            "default_transaction_read_only": "on",
        }
    )
    if args.replay and args.as_of is not None:
        parser.error("Replay uses the original recording time")
    baseline = json.loads(args.replay.read_text()) if args.replay else None
    as_of = (
        baseline["as_of"]
        if args.replay
        else (args.as_of if args.as_of is not None else time.time())
    )
    if type(as_of) not in (float, int) or not 0 <= as_of < 253402300799:
        parser.error("Invalid recording time")
    actual = capture(f"postgresql:///{args.database}?{query}", as_of)
    if args.record:
        failed = [p for p, v in actual.items() if v["status"] != 200]
        if failed:
            print("Cannot baseline failed routes", *failed)
            return 1
        with os.fdopen(
            os.open(args.record, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
        ) as output:
            json.dump({"as_of": as_of, "routes": actual}, output, sort_keys=True, indent=2)
            output.write("\n")
        print("Recorded", len(actual), "dashboard routes")
        return 0
    changed = differences(baseline["routes"], actual)
    if changed:
        print("Changed routes", *changed)
        return 1
    print("Matched", len(actual), "dashboard routes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
