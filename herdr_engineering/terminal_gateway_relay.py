"""The far end of a terminal gateway tunnel over SSH: one TCP connection to this host's loopback (ADR-0009).

Standard output is ``ok`` or ``refused`` on a line of its own, then frames; standard input is frames too. A frame is a
four byte length and that many bytes; length 0 says this side has finished sending. It has to be said in words: ssh does
not pass the end of a command's output on before the command ends. The gateway keeps the input open for as long as the
tunnel lives, so its end means the gateway or the connection is gone, and everything here ends with it.
"""

from __future__ import annotations

import os
import select
import socket
import struct
import sys
import threading

CHUNK = 64 * 1024
CONNECT_SECONDS = 5


def connect(port: int) -> socket.socket:
    """To 127.0.0.1, then ::1."""
    try:
        sock = socket.create_connection(("127.0.0.1", port), CONNECT_SECONDS)
    except OSError:
        sock = socket.create_connection(("::1", port), CONNECT_SECONDS)
    sock.setblocking(False)  # macOS lets a send on a blocking socket wait whatever its flags say
    return sock


def _write(data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(1, view) :]


def _read(size: int) -> bytes | None:
    data = bytearray()
    while len(data) < size:
        if not (chunk := os.read(0, size - len(data))):
            return None
        data += chunk
    return bytes(data)


def _down(sock: socket.socket) -> None:
    try:
        while select.select([sock], [], []) and (data := sock.recv(CHUNK)):
            _write(struct.pack(">I", len(data)) + data)
        _write(bytes(4))
    except OSError:  # reset, or nobody reads any more
        os._exit(1)


def _up(sock: socket.socket) -> None:
    gone = select.poll()
    gone.register(0, select.POLLHUP)
    while header := _read(4):
        size = struct.unpack(">I", header)[0]
        if not size:
            sock.shutdown(socket.SHUT_WR)
            continue
        if (data := _read(size)) is None:
            return
        view = memoryview(data)
        while (
            view
        ):  # a server that does not read must not keep this alive after the gateway is gone
            if select.select([], [sock], [], 1)[1]:
                view = view[sock.send(view) :]
            if view and gone.poll(0):
                return


def relay(arguments: list[str]) -> int:
    try:
        sock = connect(int(arguments[0]))
    except OSError:
        _write(b"refused\n")
        return 1
    _write(b"ok\n")
    threading.Thread(target=_down, args=(sock,), daemon=True).start()
    try:
        _up(sock)
    except OSError:
        return 1
    finally:
        sock.close()
    return 0


if __name__ == "__main__":
    sys.exit(relay(sys.argv[1:]))
