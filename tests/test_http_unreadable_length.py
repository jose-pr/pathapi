"""A `Content-Length` that `http.client` cannot turn into a size.

The server controls the text, and some `http.client` releases raise
`ValueError` on a digit string past the interpreter's limit for an int.
"""

from __future__ import annotations

import contextlib
import http.client
import socketserver
import threading

import pytest

from pathapi.http import HTTPTransport, server_size

HUGE = "9" * 5000


@pytest.fixture(params=["as the interpreter reads it", "raising ValueError"])
def reader(request, monkeypatch):
    """`http.client` as it is, and as a release that converts the length
    unguarded leaves a response when it raises."""
    if request.param != "raising ValueError":
        return
    begin = http.client.HTTPResponse.begin

    def strict(response):
        begin(response)
        stated = response.headers.get("content-length") or ""
        if len(stated) > 4300 and not response.chunked:
            response.length = None
            raise ValueError("Exceeds the limit (4300 digits)")

    monkeypatch.setattr(http.client.HTTPResponse, "begin", strict)


@contextlib.contextmanager
def _serving(head: bytes, body: bytes = b""):
    """Answers every request of every connection with `head` and `body`; yields
    the URL and the list of the connections made."""
    connections = []

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            connections.append(self.client_address)
            while True:
                line = self.rfile.readline()
                if not line:
                    return
                while self.rfile.readline() not in (b"\r\n", b""):
                    pass
                self.wfile.write(head + b"\r\n" + body)
                if body:
                    return

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/f", connections
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _head(status: str, length: str) -> bytes:
    return f"HTTP/1.1 {status}\r\nContent-Length: {length}\r\n".encode()


@pytest.mark.parametrize("length", [HUGE, HUGE + " "], ids=["huge", "spaced"])
def test_a_reply_without_a_body_is_returned_with_no_size(reader, length):
    with _serving(_head("200 OK", length)) as (url, connections):
        with HTTPTransport(proxies={}) as transport:
            for _ in range(2):
                reply = transport.send("HEAD", url, headers={}, timeout=5)
                assert reply.status == 200
                assert server_size(reply.headers.get("Content-Length")) is None
                assert reply.read() == b""
    # The reply was complete, so the connection served the second request.
    assert len(connections) == 1


@pytest.mark.parametrize("status", ["204 No Content", "304 Not Modified"])
def test_a_status_without_a_body_ignores_the_length(reader, status):
    with _serving(_head(status, HUGE)) as (url, _):
        with HTTPTransport(proxies={}) as transport:
            assert transport.send("GET", url, headers={}, timeout=5).read() == b""


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "stream"])
def test_a_body_under_an_unreadable_length_is_an_os_error(reader, stream):
    with _serving(_head("200 OK", HUGE), b"abc") as (url, connections):
        with HTTPTransport(proxies={}) as transport:
            for _ in range(2):
                # An interpreter with no limit for an int takes the length,
                # and the body then ends before it.
                with pytest.raises(OSError, match="not valid HTTP|response ended"):
                    transport.send(
                        "GET", url, headers={}, timeout=5, stream=stream
                    ).read()
    assert len(connections) == 2


@pytest.mark.parametrize(
    "status, error", [("200 OK", None), ("403 Forbidden", ConnectionRefusedError)]
)
def test_a_proxy_answer_to_connect_is_read_by_its_status(reader, status, error):
    with _serving(_head(status, HUGE)) as (url, _):
        proxy = url.rsplit("/", 1)[0]
        with HTTPTransport(proxies={"https": proxy}, verify=False) as transport:
            # After an accepted CONNECT the fake proxy speaks no TLS.
            with pytest.raises(error or OSError) as caught:
                transport.send("GET", "https://example.invalid/", headers={}, timeout=5)
    assert not isinstance(caught.value, ValueError)


@pytest.mark.parametrize(
    "method, headers",
    [("GE T", {}), ("GET", {"X": "a\r\nb"}), ("GET", {"a b": "c"})],
    ids=["method", "value", "name"],
)
def test_the_callers_own_bad_argument_is_still_a_value_error(method, headers):
    with HTTPTransport(proxies={}) as transport:
        with pytest.raises(ValueError):
            transport.send(method, "http://127.0.0.1:9/", headers=headers, timeout=5)
