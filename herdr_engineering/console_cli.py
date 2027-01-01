"""``herdr-eng console stop|status|release``: Emergency STOP through the control plane's STOP route."""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

from .host_config import (
    HostConfigUnavailable,
    exit_unavailable,
    resolve_api_key,
    resolve_control_plane,
)

ROUTE = "/api/v1/watchers/stop"
NEEDS = {
    "status": "a viewer or operator",
    "stop": "an operator",
    "release": "the configured owner's",
}


def add_commands(parser) -> None:
    sub = parser.add_subparsers(dest="console_command", required=True)
    for name, text in (
        ("stop", "engage Emergency STOP (operator key)"),
        ("status", "show whether STOP is engaged and what it does not cover"),
        ("release", "release STOP (the configured owner's key, and the generation from status)"),
    ):
        command = sub.add_parser(name, help=text)
        command.add_argument(
            "--control-plane",
            default=None,
            help="control plane URL (default: host.json control_plane_url)",
        )
        command.add_argument(
            "--api-key-file",
            default=None,
            help="file (mode 0600) holding a viewer or operator X-API-Key; "
            "a host's agent or ingest key is not enough",
        )
        if name == "release":
            command.add_argument(
                "--generation",
                type=int,
                required=True,
                help="the generation you reviewed in `console status`",
            )
        command.set_defaults(func=run)


def _fail(message: str) -> int:
    print(f"herdr-eng console: {message}", file=sys.stderr)
    return 1


def run(args) -> int:
    try:
        base = resolve_control_plane(args.control_plane)
    except HostConfigUnavailable as exc:
        return exit_unavailable(exc)
    try:
        key = resolve_api_key(base, args.api_key_file, explicit_url=bool(args.control_plane))
    except ValueError as exc:
        print(f"herdr-eng console: {exc}", file=sys.stderr)
        return 2
    body = None
    if args.console_command == "stop":
        body = {"stopped": True}
    elif args.console_command == "release":
        body = {"stopped": False, "generation": args.generation}
    headers = {"Content-Type": "application/json", **({"X-API-Key": key} if key else {})}
    request = urllib.request.Request(
        f"{base}{ROUTE}", data=None if body is None else json.dumps(body).encode(), headers=headers
    )
    unknown = "STOP state unknown" if body is None else "not confirmed, STOP state unknown"
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            state = json.loads(response.read(64 * 1024))
        stopped, generation = state["stopped"], state["generation"]
        if type(stopped) is not bool or type(generation) is not int:
            raise ValueError("unexpected reply")
    except urllib.error.HTTPError as error:
        try:
            reason = str(json.loads(error.read(64 * 1024))["error"])
        except (OSError, ValueError, KeyError, TypeError):
            reason = "no reason given"
        if error.code in (401, 403):
            reason += f" ({args.console_command} needs {NEEDS[args.console_command]} key; see --api-key-file)"
        return _fail(f"{unknown}: {base} answered {error.code}: {reason}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return _fail(f"{unknown}: could not use {base}: {exc}")
    print(f"Emergency STOP: {'ENGAGED' if stopped else 'released'} (generation {generation})")
    if state.get("announced") is False:
        print(
            "WARNING: STOP is engaged, but its inbox item could not be made. "
            "Run `herdr-eng console stop` again to retry."
        )
    covered, missing = state.get("covered"), state.get("not_covered")
    if not covered or not missing:
        print("Coverage: unknown (this control plane does not report it)")
        return 0
    print("Covered (refused while STOP is engaged):")
    print("".join(f"  - {entry}\n" for entry in covered), end="")
    print("NOT covered (these still start during STOP):")
    print("".join(f"  - {entry}\n" for entry in missing), end="")
    print("Jobs already claimed are not recalled, and running sessions are not stopped.")
    return 0
