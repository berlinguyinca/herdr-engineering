"""``herdr-eng secret ...``. There is deliberately no command that prints a value."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import sys

from . import secrets as store


def register(sub) -> None:
    p = sub.add_parser("secret", help="local secret store (~/.config/herdr-engineering/secrets/<NAME>); "
                                      "never prints values")
    ss = p.add_subparsers(dest="secret_command", required=True)
    ss.add_parser("dir", help="print the store directory (created 0700)").set_defaults(func=_dir)
    q = ss.add_parser("path", help="print the file path of NAME")
    q.add_argument("name")
    q.set_defaults(func=_path)
    q = ss.add_parser("set", help="store NAME from stdin (or a no-echo prompt on a TTY)")
    q.add_argument("name")
    q.set_defaults(func=_set)
    q = ss.add_parser("list", help="names, modes, sizes, ages; never values")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_list)
    ss.add_parser("fix-perms", help="chmod dir 0700, files 0600").set_defaults(func=_fix)
    q = ss.add_parser("run", help="run a command with env vars set from the store: "
                                  "secret run --env VAR=NAME [--env NAME] -- cmd args")
    q.add_argument("--env", action="append", default=[], metavar="VAR=NAME")
    q.add_argument("command", nargs=argparse.REMAINDER)
    q.set_defaults(func=_run)
    q = ss.add_parser("check", help="exit 0 when all NAMEs exist with sane perms")
    q.add_argument("names", nargs="+")
    q.set_defaults(func=_check)
    q = ss.add_parser("import", help="copy a value from FILE into the store (nothing printed)")
    q.add_argument("name")
    q.add_argument("file")
    q.set_defaults(func=_import)


def _err(msg: str) -> int:
    print(f"herdr-eng secret: {msg}", file=sys.stderr)
    return 1


def _dir(args) -> int:
    try:
        print(store.ensure_secrets_dir())
    except store.SecretError as exc:
        return _err(str(exc))
    return 0


def _path(args) -> int:
    try:
        p = store.secret_path(args.name)
    except store.SecretError as exc:
        return _err(str(exc))
    legacy = store.legacy_path(args.name)
    chosen = p if os.path.lexists(p) or not legacy else legacy
    if not os.path.lexists(chosen):
        return _err(f"not set: run `herdr-eng secret set {args.name}`")
    problem = store.dir_problem() or store.file_problem(chosen)   # same order as read_secret(strict=True)
    if problem:
        return _err(problem)
    print(chosen)
    return 0


def _read_bounded(fh) -> bytes:
    """Read to EOF but never more than the limit (+ a trailing CRLF) + 1; the caller rejects oversize."""
    limit = store.MAX_SECRET_BYTES + 3
    chunks: list[bytes] = []
    total = 0
    while total < limit:
        chunk = fh.read(limit - total)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _set(args) -> int:
    try:
        store.validate_name(args.name)
        if sys.stdin.isatty():
            value = getpass.getpass(f"value for {args.name} (hidden): ")
        else:
            value = _read_bounded(sys.stdin.buffer).decode("utf-8")
        store.write_secret(args.name, value)
    except (store.SecretError, UnicodeDecodeError) as exc:
        return _err(str(exc) if isinstance(exc, store.SecretError) else "value is not valid UTF-8")
    print(f"stored {args.name} ({store.secret_path(args.name).stat().st_size} bytes)")
    return 0


def _fmt_age(sec: int | None) -> str:
    if sec is None:
        return "-"
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if sec >= n:
            return f"{sec // n}{unit}"
    return f"{sec}s"


def _list(args) -> int:
    try:
        entries = store.list_entries()
    except store.SecretError as exc:
        return _err(str(exc))
    problem = store.dir_problem()
    if args.json:
        print(json.dumps({"dir": str(store.secrets_dir()), "dir_problem": problem,
                          "host": store.short_hostname(),
                          "secrets": [e.to_dict() for e in entries]}, indent=2))
        return 0
    print(f"{store.secrets_dir()}  (host {store.short_hostname()})")
    if problem:
        print(f"WARNING: {problem}")
    for e in entries:
        line = f"{e.name:<34} {e.status:<16} {e.mode or '-':<5} {e.size if e.size is not None else '-':>6}B {_fmt_age(e.age_seconds):>5}"
        if e.fix:
            line += f"  fix: {e.fix}"
        print(line)
    return 0


def _fix(args) -> int:
    try:
        changed, failed = store.fix_perms_report()
    except store.SecretError as exc:
        return _err(str(exc))
    print("fixed: " + ", ".join(changed) if changed else ("nothing to fix" if not failed else "nothing fixed"))
    if failed:
        return _err("could not repair (still unusable): " + ", ".join(failed) + " (immutable flag or foreign ACL? fix by hand)")
    return 0


def _run(args) -> int:
    cmd = list(args.command)
    if cmd[:1] == ["--"]:
        cmd = cmd[1:]
    if not cmd:
        return _err("no command given (use: secret run --env VAR=NAME -- cmd args)")
    env = dict(os.environ)
    for spec in args.env:
        var, _, name = spec.partition("=") if "=" in spec else (spec, "", spec)
        name = name or var
        if not store.ENV_VAR_RE.fullmatch(var):
            return _err(f"invalid env var name in --env {var!r}")
        try:
            value = store.read_secret(name, {})      # the store only: the parent's env is not a source here
        except store.SecretError as exc:
            return _err(str(exc))
        if value is None:
            return _err(f"missing secret {name}: run `herdr-eng secret set {name}`")
        env[var] = value
    exe = shutil.which(cmd[0], path=env.get("PATH"))
    if exe is None:
        _err(f"command not found: {cmd[0]}")
        return 127
    sys.stdout.flush()
    sys.stderr.flush()
    os.execve(exe, cmd, env)
    return 1  # unreachable


def _check(args) -> int:
    bad: list[str] = []
    dir_problem = store.dir_problem()
    for name in args.names:
        try:
            store.validate_name(name)
        except store.SecretError:
            bad.append(f"{name}: invalid name")
            continue
        p = store.secret_path(name)
        legacy = store.legacy_path(name)
        chosen = p if os.path.lexists(p) or not legacy else legacy
        if not os.path.lexists(chosen):
            bad.append(f"{name}: missing (fix: herdr-eng secret set {name})")
            continue
        problem = store.file_problem(chosen)
        if problem:
            bad.append(f"{name}: {problem}")
    if dir_problem:
        bad.append(dir_problem)
    for line in bad:
        print(line)
    return 1 if bad else 0


def _import(args) -> int:
    try:
        with open(os.path.expanduser(args.file), "rb") as fh:
            raw = _read_bounded(fh)
        store.write_secret(args.name, raw.decode("utf-8"))
    except OSError as exc:
        return _err(f"cannot read {args.file}: {exc.strerror}")
    except (store.SecretError, UnicodeDecodeError) as exc:
        return _err(str(exc) if isinstance(exc, store.SecretError) else "file is not valid UTF-8")
    print(f"imported {args.name} ({store.secret_path(args.name).stat().st_size} bytes)")
    return 0
