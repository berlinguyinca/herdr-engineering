"""A quiet HTTP response must not look like a completed SSE stream."""

import socket
import threading

import pytest

from herdr_engineering.devfabric import rewriting_pipe


@pytest.mark.parametrize("finish", [True, False])
def test_rewrite_response_body_has_its_own_budget_and_aborts_on_expiry(finish):
    with (
        socket.create_server(("127.0.0.1", 0)) as listener,
        socket.create_connection(listener.getsockname()) as reader,
    ):
        proxy, _ = listener.accept()
        target, origin = socket.socketpair()
        with proxy, target, origin:
            reader.settimeout(4)
            reader.sendall(b"GET / HTTP/1.1\r\nHost: example.test\r\n\r\n")
            thread = threading.Thread(
                target=rewriting_pipe,
                args=(proxy, target, 80, "example.test"),
                kwargs={"inactivity_timeout": 0.1, "response_timeout": 0.7, "body_timeout": 0.5},
                daemon=True,
            )
            thread.start()
            origin.settimeout(2)
            assert origin.recv(4096).startswith(b"GET")
            origin.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
            head = b""
            while not head.endswith(b"\r\n\r\n"):
                chunk = reader.recv(4096)
                assert chunk
                head += chunk
            if finish:
                reader.settimeout(0.22)
                with pytest.raises(TimeoutError):
                    reader.recv(1)
                reader.settimeout(4)
                origin.sendall(b"data: ok\n\n")
                origin.shutdown(socket.SHUT_WR)
                assert reader.makefile("rb").read() == b"data: ok\n\n"
            else:
                with pytest.raises(ConnectionResetError):
                    reader.recv(1)
            thread.join(3)
            assert not thread.is_alive()
