"""`herdr-eng access go-live [--apply]`: grandfather everyone with access today into the access registry.

Talks to the collab OPERATOR listener like `collab agents`. Prints user ids and the action taken, never emails."""
from __future__ import annotations

import argparse
import os
import sys

from .collab_agents_client import DEFAULT_OPERATOR_URL, AgentsError, _call

ACTIONS = {"approve": "approve (pending)", "register": "register and approve"}


def _cmd_go_live(args) -> int:
    out = _call(args.operator_url, "POST", "/admin/users/go-live", body={"apply": bool(args.apply)})
    done = bool(out.get("applied"))
    rows = [(u, ACTIONS[k]) for k in ("approve", "register") for u in out.get(k) or []]
    rows += [(u, f"unchanged ({k.replace('_', ' ')})") for k, users in sorted((out.get("unchanged") or {}).items())
             for u in users]
    print("user id  action")
    for uid, action in rows:
        print(f"{uid}  {action}")
    print("applied" if done else "dry run: nothing changed; pass --apply to commit")
    return 0


def run_command(args) -> int:
    try:
        return args.access_func(args)
    except AgentsError as exc:
        print(f"access: {exc}", file=sys.stderr)
        return 1


def add_access_subparser(sub):
    access = sub.add_parser("access", help="access registry helpers (operator listener)")
    asub = access.add_subparsers(dest="access_command", required=True)
    p = asub.add_parser("go-live", help="grandfather current users and group members (dry run unless --apply)")
    p.add_argument("--operator-url", default=os.environ.get("HERDR_COLLAB_OPERATOR_URL", DEFAULT_OPERATOR_URL),
                   help=f"collab operator listener (env HERDR_COLLAB_OPERATOR_URL, default {DEFAULT_OPERATOR_URL})")
    p.add_argument("--apply", action="store_true", help="commit the changes (default is a dry-run report)")
    p.set_defaults(func=run_command, access_func=_cmd_go_live)
    return access


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="herdr-eng")
    add_access_subparser(parser.add_subparsers(dest="command", required=True))
    try:
        args = parser.parse_args(["access", *(argv or [])])
    except SystemExit as exit_:
        return int(exit_.code or 0)
    return args.func(args)
