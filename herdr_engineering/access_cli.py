"""`herdr-eng access go-live [--apply]`: grandfather everyone with access today into the access registry.

Talks to the collab OPERATOR listener like `collab agents`. Prints user ids and the action taken, never emails."""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys

from .collab_agents_client import DEFAULT_OPERATOR_URL, AgentsError, _call

DIGEST_RE = re.compile(r"[0-9a-f]{64}")
ACTIONS = {"approve": "approve (pending)", "register": "register and approve"}


def clean(text) -> str:
    """Printable ASCII only: control characters (terminal escapes) and anything odd never reach the terminal."""
    return "".join(c if " " <= c < "\x7f" else "?" for c in str(text))


def shown(uid) -> str:
    """The id as printed. A Cognito username may be an email address, and this table never prints emails."""
    if "@" in str(uid):
        return "<id-hidden " + hashlib.sha256(str(uid).encode()).hexdigest()[:8] + ">"
    return clean(uid)


def _print(out) -> None:
    no_email = set(out.get("approve_without_email") or [])
    rows = [(u, ACTIONS[k] + (" [no verified email yet]" if u in no_email else ""))
            for k in ("approve", "register") for u in out.get(k) or []]
    for k, users in sorted((out.get("unchanged") or {}).items()):
        label = f"unchanged ({clean(k).replace('_', ' ')})"
        if isinstance(users, int):                    # a count, never the raw ids
            rows += [("-", f"{label}: {users} skipped")] if users else []
        else:
            rows += [(u, label) for u in users]
    print("user id  action")
    for uid, action in rows:
        print(f"{shown(uid)}  {action}")


def _cmd_go_live(args) -> int:
    url, path = args.operator_url, "/admin/users/go-live"
    if args.apply:
        # No new dry run here: the digest is the list the operator reviewed, and the server applies only that list.
        if not isinstance(args.digest, str) or not DIGEST_RE.fullmatch(args.digest):
            print("access: --apply needs --digest <64 lowercase hex> from a dry run, so it commits exactly what you reviewed",
                  file=sys.stderr)
            return 2
        out = _call(url, "POST", path, body={"apply": True, "digest": args.digest})
        _print(out)
        if out.get("applied") is not True:
            return 1
        print("applied")
        return 0
    review = _call(url, "POST", path, body={"apply": False})
    _print(review)
    print("dry run: nothing changed")
    digest = review.get("digest")
    if isinstance(digest, str) and DIGEST_RE.fullmatch(digest):
        print(f"to apply exactly this list: herdr-eng access go-live --apply --digest {digest}")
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
    p.add_argument("--apply", action="store_true", help="commit the list a dry run showed (needs --digest)")
    p.add_argument("--digest", help="the digest line a dry run printed; apply commits only if the list still matches")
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
