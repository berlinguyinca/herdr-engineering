"""``herdr-eng device play|say``: sound and speech on the device in the person's hand, not on this computer (ADR-0009).

The command puts an item into an outbox in the home folder and waits for its result. A terminal gateway with a device
connected runs ``watch`` here (over SSH if the agents run elsewhere), takes the item and sends it to that device. An item
nobody took in time is withdrawn, and an old one is thrown away unread, so nothing is ever played late.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import re
import secrets
import select
import stat
import sys
import time
from pathlib import Path
from typing import Any

MAX_SOUND_BYTES = 10 * 1024 * 1024
MAX_SAY_CHARS = 4000
ITEM_AGE = 10  # seconds; older items are thrown away unread
RESULT_AGE = 60
WAIT_SECONDS = 5
EXIT_PLAYED, EXIT_BAD, EXIT_NOBODY = 0, 2, 3
_OUTBOX = ".local/share/herdr-engineering/device-outbox"  # in the home folder
_ITEM = re.compile(r"([0-9a-f]{32})\.(item|taken|result|new)")
_PANE = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_-]{0,63}")
_M4A_BRANDS = (b"M4A ", b"M4B ", b"mp41", b"mp42", b"isom", b"iso2", b"dash")


class BadItem(ValueError):
    pass


def sound_format(data: bytes) -> str:
    """What kind of sound ``data`` is, by its content."""
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if data[:3] == b"ID3":
        return "mp3"
    if len(data) > 4 and data[0] == 0xFF:
        if data[1] & 0xF6 == 0xF0:
            return "aac"
        if (
            data[1] & 0xE6 == 0xE2 and data[1] & 0x18 != 0x08 and data[2] & 0xF0 != 0xF0
        ):  # MPEG audio, layer III
            return "mp3"
    if data[4:8] == b"ftyp" and data[8:12] in _M4A_BRANDS:
        return "m4a"
    if data[:4] == b"FORM" and data[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    if data[:4] == b"caff":
        return "caf"
    if data[:4] == b"fLaC":
        return "flac"
    if data[:4] == b"OggS":
        raise BadItem(
            "ogg and opus cannot be played; convert it first, for example: ffmpeg -i IN out.m4a"
        )
    raise BadItem("this is not a sound the device can play (wav, mp3, m4a, aac, aiff, caf, flac)")


# -- the folder ----------------------------------------------------------------------------------------------------------
def _folder(home: Path) -> Path:
    """The outbox, made if needed. It must be this account's own folder, not a link to somewhere."""
    folder = home / _OUTBOX
    folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(FileExistsError):
        folder.mkdir(mode=0o700)
    found = folder.lstat()
    if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid():
        raise OSError(f"{folder} is not a folder of this account")
    if stat.S_IMODE(found.st_mode) != 0o700:
        folder.chmod(0o700)
    return folder


def _place(folder: Path, ident: str, kind: str, data: bytes) -> None:
    """Written under another name, then renamed: nobody sees half a file."""
    new = folder / f"{ident}.new"
    with os.fdopen(
        os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb"
    ) as fh:
        fh.write(data)
    os.replace(new, folder / f"{ident}.{kind}")


def _content(path: Path, limit: int) -> bytes | None:
    """A plain file's bytes, never through a link and never waiting for a pipe."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as fh:
        return fh.read(limit) if stat.S_ISREG(os.fstat(fd).st_mode) else None


def put(home: Path, header: dict[str, Any], data: bytes) -> str:
    ident = secrets.token_hex(16)
    _place(
        _folder(home), ident, "item", json.dumps({**header, "id": ident}).encode() + b"\n" + data
    )
    return ident


def take(home: Path) -> list[tuple[dict[str, Any], bytes]]:
    """Claim what is waiting, oldest first. A claim is a rename, so an item goes to one watcher or is withdrawn."""
    try:
        folder = _folder(home)
        found = [
            (entry, entry.stat(follow_symlinks=False))
            for entry in os.scandir(folder)
            if _ITEM.fullmatch(entry.name)
        ]
    except OSError:
        return []
    items = []
    for entry, facts in sorted(found, key=lambda f: f[1].st_mtime_ns):
        ident, kind = entry.name.split(".")
        age = time.time() - facts.st_mtime
        path = Path(entry.path)
        if kind != "item":
            if age > RESULT_AGE:  # left behind by a command or watcher that was killed
                path.unlink(missing_ok=True)
            continue
        taken = folder / f"{ident}.taken"
        try:
            os.rename(path, taken)
        except OSError:
            continue
        data = None if age > ITEM_AGE else _content(taken, MAX_SOUND_BYTES + 4096)
        taken.unlink(missing_ok=True)
        if data is None:
            continue
        head, _, body = data.partition(b"\n")
        with contextlib.suppress(ValueError):
            header = json.loads(head)
            if isinstance(header, dict) and header.get("kind") in ("say", "play"):
                items.append(({**header, "id": ident}, body))
    return items


def write_result(home: Path, result: dict[str, Any]) -> None:
    ident = result.get("id")
    if isinstance(ident, str) and re.fullmatch(r"[0-9a-f]{32}", ident):
        _place(_folder(home), ident, "result", json.dumps(result).encode())


def wait(home: Path, ident: str, seconds: float = WAIT_SECONDS) -> dict[str, Any] | None:
    """The result of an item, or None; then the item is withdrawn if nobody has it yet."""
    folder = _folder(home)
    item, result = folder / f"{ident}.item", folder / f"{ident}.result"
    deadline = time.monotonic() + seconds
    try:
        while time.monotonic() < deadline and not result.exists():
            time.sleep(0.05)
    finally:
        item.unlink(missing_ok=True)
    data = _content(result, 4096)
    result.unlink(missing_ok=True)
    try:
        found = json.loads(data) if data else None
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


# -- the watcher ---------------------------------------------------------------------------------------------------------
def watch(arguments: list[str]) -> int:
    """For the gateway: print every item as a line of JSON, and write the results that come on standard input. Ends when
    that input does, which is how it learns that no device is connected any more, or the SSH connection is gone."""
    home, pending = Path.home(), b""
    while True:
        for header, data in take(home):
            print(json.dumps({"item": header, "data": base64.b64encode(data).decode()}), flush=True)
        if not select.select([0], [], [], 0.2)[0]:
            continue
        if not (chunk := os.read(0, 65536)):
            return 0
        *lines, pending = (pending + chunk).split(b"\n")
        for line in lines:
            with contextlib.suppress(ValueError, OSError):
                if isinstance(result := json.loads(line), dict):
                    write_result(home, result)


# -- the command ---------------------------------------------------------------------------------------------------------
def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "device",
        help="play a sound or say a text on the device in the person's hand (needs a terminal gateway)",
    )
    actions = p.add_subparsers(dest="device_command", required=True)
    play = actions.add_parser(
        "play", help="wav, mp3, m4a, aac, aiff, caf or flac, up to 10 MB; - reads standard input"
    )
    play.add_argument("file")
    play.set_defaults(func=_cmd)
    say = actions.add_parser(
        "say", help="up to 4000 characters, read aloud; - reads standard input"
    )
    say.add_argument("text", nargs="+")
    say.set_defaults(func=_cmd)


def _item(args: argparse.Namespace) -> tuple[dict[str, Any], bytes]:
    if args.device_command == "say":
        words = " ".join(args.text)
        if words == "-":
            words = sys.stdin.buffer.read(4 * MAX_SAY_CHARS + 4).decode("utf-8", "replace")
        words = words.encode("utf-8", "replace").decode().strip()
        if not words:
            raise BadItem("there is nothing to say")
        if len(words) > MAX_SAY_CHARS:
            raise BadItem(f"a text to say has up to {MAX_SAY_CHARS} characters")
        return {"kind": "say"}, words.encode()
    if args.file == "-":
        data: bytes | None = sys.stdin.buffer.read(MAX_SOUND_BYTES + 1)
        name = "sound"
    else:
        try:  # the caller's own file: a link to it is fine, a pipe or a folder is not
            data = _content(Path(os.path.realpath(args.file, strict=True)), MAX_SOUND_BYTES + 1)
        except OSError:
            data = None
        name = Path(args.file).name
    if data is None:
        raise BadItem(f"cannot read {args.file}")
    if len(data) > MAX_SOUND_BYTES:
        raise BadItem(f"a sound has up to {MAX_SOUND_BYTES // 1024 // 1024} MB")
    from .terminal_gateway_sessions import file_name

    return {"kind": "play", "format": sound_format(data), "name": file_name(name)}, data


def _cmd(args: argparse.Namespace) -> int:
    home = Path.home()
    try:
        header, data = _item(args)
        pane = os.environ.get("HERDR_PANE_ID", "")
        ident = put(home, {**header, "pane": pane if _PANE.fullmatch(pane) else None}, data)
        result = wait(home, ident)
    except (BadItem, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_BAD
    if result and result.get("ok") is True:
        print(f"played on {result.get('name')}")
        return EXIT_PLAYED
    why = (
        f"{result.get('name')} could not play it: {result.get('error')}"
        if result
        else "no device is listening"
    )
    print(why, file=sys.stderr)
    return EXIT_NOBODY
