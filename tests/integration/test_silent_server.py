"""A server that freezes: it reads and sends nothing more, also not the TLS close.

The client never waits long: a given-up request ends at once, and a whole answer is returned after
a short time for the close. The server is a plain socket in a thread, since an asyncio server
answers the TLS close by itself.
"""

import asyncio
import os
import socket
import ssl
import threading
import time

import pytest
import trustme

from hubclient import auth, server
from hubclient.contents import ContentsError, JupyterContents
from hubclient.http import HttpClient
from hubclient.settings import settings
from hubclient.transport import ConnectionTransport

pytestmark = pytest.mark.integration

ANSWER = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"


class FrozenServer:
    """One connection: reads the request, sends `answer`, then freezes."""

    def __init__(self, answer=b"", idle_limit=None):
        authority = trustme.CA()
        self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        authority.issue_cert("127.0.0.1").configure_cert(self._tls)
        client_tls = ssl.create_default_context()
        authority.configure_trust(client_tls)
        limits = {} if idle_limit is None else {"idle_limit": idle_limit}
        self.http = HttpClient(transport=ConnectionTransport(None, None, client_tls, 5), **limits)
        self.asked = threading.Event()
        self.dropped = threading.Event()
        self._answer = answer
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"https://127.0.0.1:{self._listener.getsockname()[1]}/"
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._listener.close()

    def _talk(self, tls):
        tls.recv(65536)
        tls.sendall(self._answer)
        self.asked.set()

    def _serve(self):
        connection, _ = self._listener.accept()
        with self._tls.wrap_socket(connection, server_side=True) as tls:
            self._talk(tls)
            # Below TLS: a TLS close is only bytes here, and the end of the connection is seen.
            with socket.socket(fileno=os.dup(tls.fileno())) as raw:
                raw.settimeout(8)
                try:
                    while raw.recv(65536):
                        pass
                except ConnectionError:
                    pass
                except TimeoutError:
                    return
                self.dropped.set()


async def assert_dropped(server, start, wait=2):
    assert time.monotonic() - start < 2
    assert await asyncio.to_thread(server.dropped.wait, wait), "the connection stays open"


@pytest.mark.parametrize("method", ["request", "open_response"])
async def test_a_cancelled_request_drops_the_connection(method):
    with FrozenServer() as server:
        request = asyncio.ensure_future(getattr(server.http, method)("GET", server.url))
        assert await asyncio.to_thread(server.asked.wait, 5)
        start = time.monotonic()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        await assert_dropped(server, start)


async def test_a_time_limit_around_a_request_is_kept():
    with FrozenServer() as server:
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(server.http.request("GET", server.url), 0.5)
        await assert_dropped(server, start)


async def test_a_whole_answer_does_not_wait_for_the_close():
    with FrozenServer(ANSWER) as server:
        start = time.monotonic()
        response = await server.http.request("GET", server.url)
        assert (response.status, response.body) == (200, b"ok")
        await assert_dropped(server, start)


async def test_closing_a_stream_does_not_wait_long():
    with FrozenServer(ANSWER) as server:
        stream = await server.http.open_response("GET", server.url)
        assert await stream.read(2) == b"ok"
        start = time.monotonic()
        await stream.close()
        await assert_dropped(server, start)


async def test_a_stream_can_be_closed_twice():
    with FrozenServer(ANSWER) as server:
        stream = await server.http.open_response("GET", server.url)
        await stream.close()
        await stream.close()


async def test_a_cancel_during_the_close_drops_the_connection():
    with FrozenServer(ANSWER) as server:
        request = asyncio.ensure_future(server.http.request("GET", server.url))
        assert await asyncio.to_thread(server.asked.wait, 5)
        # The whole answer was sent: the request soon waits only for the close.
        await asyncio.sleep(0.3)
        assert not request.done()
        start = time.monotonic()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        await assert_dropped(server, start)


# --- the limit on silence: a server that takes a request and freezes ---

LIMIT = 0.3
LIMIT_TEXT = r"^no answer in 0\.3 seconds$"
MIB = 1024 * 1024
HALF_LENGTH = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\nConnection: close\r\n\r\nabc"
HALF_CHUNK = (
    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n3\r\nabc\r\n"
)


class UploadServer(FrozenServer):
    """Takes the head of a request, then reads the body: not at all, or slowly."""

    def __init__(self, size, slow, idle_limit=LIMIT):
        super().__init__(ANSWER, idle_limit)
        self._size = size
        self._slow = slow

    def _talk(self, tls):
        data = tls.recv(65536)
        self.asked.set()
        if not self._slow:
            time.sleep(1.5)
            return
        got, seen = len(data), 0
        needed = data.find(b"\r\n\r\n") + 4 + self._size
        while got < needed:
            got += len(tls.recv(MIB))
            if got // MIB > seen:
                seen = got // MIB
                time.sleep(0.05)
        tls.sendall(self._answer)


class DribbleServer(FrozenServer):
    """Sends a body of 16 bytes in pieces of 2, one piece each 0.1 s: 0.8 s in all."""

    def _talk(self, tls):
        tls.recv(65536)
        self.asked.set()
        tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 16\r\nConnection: close\r\n\r\n")
        for _ in range(8):
            time.sleep(0.1)
            tls.sendall(b"ab")


async def read_all(stream):
    body = b""
    while piece := await stream.read(4):
        body += piece
    return body


async def test_a_request_to_a_frozen_server_ends_with_the_limit():
    with FrozenServer(idle_limit=LIMIT) as server_:
        start = time.monotonic()
        with pytest.raises(TimeoutError, match=LIMIT_TEXT):
            await server_.http.request("GET", server_.url)
        assert time.monotonic() - start < 3
        await assert_dropped(server_, time.monotonic())


async def test_an_open_response_to_a_frozen_server_ends_with_the_limit():
    with FrozenServer(idle_limit=LIMIT) as server_:
        start = time.monotonic()
        with pytest.raises(TimeoutError, match=LIMIT_TEXT):
            await server_.http.open_response("GET", server_.url)
        assert time.monotonic() - start < 3
        await assert_dropped(server_, time.monotonic())


@pytest.mark.parametrize("answer", [HALF_LENGTH, HALF_CHUNK], ids=["length", "chunked"])
async def test_a_request_to_a_server_that_freezes_in_the_body_ends_with_the_limit(answer):
    with FrozenServer(answer, LIMIT) as server_:
        start = time.monotonic()
        with pytest.raises(TimeoutError, match=LIMIT_TEXT):
            await server_.http.request("GET", server_.url)
        assert time.monotonic() - start < 3
        await assert_dropped(server_, time.monotonic())


@pytest.mark.parametrize("answer", [HALF_LENGTH, HALF_CHUNK], ids=["length", "chunked"])
async def test_a_stream_from_a_server_that_freezes_in_the_body_ends_with_the_limit(answer):
    with FrozenServer(answer, LIMIT) as server_:
        stream = await server_.http.open_response("GET", server_.url)
        start = time.monotonic()
        with pytest.raises(TimeoutError, match=LIMIT_TEXT):
            await read_all(stream)
        assert time.monotonic() - start < 3
        await stream.close()
        await assert_dropped(server_, time.monotonic())


async def test_a_server_that_stops_reading_a_large_upload_ends_the_request():
    with UploadServer(32 * MIB, slow=False) as server_:
        start = time.monotonic()
        with pytest.raises(TimeoutError, match=LIMIT_TEXT):
            await server_.http.request("PUT", server_.url, body=b"x" * (32 * MIB))
        assert time.monotonic() - start < 3
        await assert_dropped(server_, time.monotonic(), wait=5)


async def test_a_slow_upload_that_moves_is_not_cut():
    with UploadServer(12 * MIB, slow=True) as server_:
        start = time.monotonic()
        response = await server_.http.request("PUT", server_.url, body=b"x" * (12 * MIB))
        assert (response.status, response.body) == (200, b"ok")
        assert time.monotonic() - start > LIMIT


async def test_a_slow_download_that_moves_is_not_cut():
    with DribbleServer(idle_limit=LIMIT) as server_:
        start = time.monotonic()
        response = await server_.http.request("GET", server_.url)
        assert response.body == b"ab" * 8
        assert time.monotonic() - start > LIMIT


async def test_a_slow_streamed_download_that_moves_is_not_cut():
    with DribbleServer(idle_limit=LIMIT) as server_:
        start = time.monotonic()
        stream = await server_.http.open_response("GET", server_.url)
        assert await read_all(stream) == b"ab" * 8
        assert time.monotonic() - start > LIMIT
        await stream.close()


# --- the callers take the timeout as "no answer" ---


def contents_for(server_):
    return JupyterContents(server_.http, server_.url.rstrip("/"), "token", "xsrf")


@pytest.mark.parametrize("call", ["stat", "put", "download"])
async def test_contents_gives_status_0_and_the_text_when_the_server_freezes(call):
    with FrozenServer(idle_limit=LIMIT) as server_:
        contents = contents_for(server_)
        start = time.monotonic()
        with pytest.raises(ContentsError, match=LIMIT_TEXT) as caught:
            if call == "stat":
                await contents.stat("a.txt")
            elif call == "put":
                await contents.put_chunk("a.txt", b"data", None)
            else:
                await contents.open_download("a.txt")
        assert caught.value.status == 0
        assert time.monotonic() - start < 3


async def test_the_xsrf_request_ends_when_the_server_freezes():
    with FrozenServer(idle_limit=LIMIT) as server_:
        start = time.monotonic()
        with pytest.raises(TimeoutError, match=LIMIT_TEXT):
            await auth.xsrf_cookie(server_.http, server_.url, "token")
        assert time.monotonic() - start < 3


async def test_a_hub_call_gives_the_timeout_when_the_server_freezes():
    with FrozenServer(idle_limit=LIMIT) as server_:
        base = server_.url + "user/alice/"
        start = time.monotonic()
        with pytest.raises(TimeoutError, match=LIMIT_TEXT):
            await server.token_valid(server_.http, base, "token", pause=0.01, tries=1)
        assert time.monotonic() - start < 3


async def test_a_server_that_stays_silent_in_the_tls_handshake_ends_after_the_connect_timeout(
    tmp_path,
):
    held = []

    async def stay_silent(reader, writer):
        held.append(writer)
        await asyncio.sleep(5)

    listener = await asyncio.start_server(stay_silent, "127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    path = tmp_path / "connect.toml"
    path.write_text("[requests]\nconnect_timeout = 0.3\n", encoding="utf-8")
    settings.configure(str(path))
    try:
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            await ConnectionTransport(None, None, ssl.create_default_context()).open_tls(
                f"https://127.0.0.1:{port}/"
            )
        assert 0.25 <= time.monotonic() - start < 3
    finally:
        listener.close()
        for writer in held:
            writer.close()
