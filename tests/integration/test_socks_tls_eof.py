"""TLS over SOCKS5 must not make asyncio log the eof_received warning.

The warning comes from a stream protocol that was made for a plain connection and then got TLS
on top of it. The fix belongs in transport; no log filter is installed anywhere.
"""

import asyncio
import logging
import ssl

import pytest
import trustme

from hubclient.http import HttpClient
from hubclient.transport import ConnectionTransport

pytestmark = pytest.mark.integration

BODY = b"x" * 3000
HEAD = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"


class ClosingTlsServer:
    """A loopback TLS server that answers one request and then closes the connection."""

    def __init__(self, declared=None):
        self.declared = declared  # Content-Length to declare; None means the real length
        self.server = None
        self.port = None
        self.client_context = None

    async def __aenter__(self):
        ca = trustme.CA()
        certificate = ca.issue_cert("127.0.0.1")
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        certificate.configure_cert(server_context)
        self.client_context = ssl.create_default_context()
        ca.configure_trust(self.client_context)
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=server_context)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        self.server.close()
        await self.server.wait_closed()

    @property
    def url(self):
        return f"https://127.0.0.1:{self.port}/"

    async def _handle(self, reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            length = len(BODY) if self.declared is None else self.declared
            writer.write(HEAD % length + BODY)
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()


@pytest.fixture
def asyncio_log(caplog):
    """The asyncio logger at DEBUG, captured; yields a function that lists eof_received records."""
    logger = logging.getLogger("asyncio")
    assert logger.filters == []
    before = list(logger.filters)
    caplog.set_level(logging.DEBUG, logger="asyncio")

    def eof_records():
        return [r.getMessage() for r in caplog.records if "eof_received" in r.getMessage()]

    yield eof_records
    assert logger.filters == before


async def settle():
    for _ in range(5):
        await asyncio.sleep(0.02)


def socks_transport(server, socks):
    return ConnectionTransport(socks.host, socks.port, server.client_context, timeout=2)


async def test_socks_tls_stream_read_to_end_logs_no_eof_warning(fake_socks, asyncio_log):
    async with ClosingTlsServer() as server:
        reader, writer = await socks_transport(server, fake_socks).open_tls(server.url)
        writer.write(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        await writer.drain()
        data = await reader.read()
        writer.close()
        await writer.wait_closed()
        await settle()

    assert data.endswith(BODY)
    assert asyncio_log() == []


async def test_socks_http_request_logs_no_eof_warning(fake_socks, asyncio_log):
    async with ClosingTlsServer() as server:
        client = HttpClient(fake_socks.host, fake_socks.port, socks_transport(server, fake_socks))
        response = await client.request("GET", server.url)
        await settle()

    assert response.status == 200
    assert response.body == BODY
    assert asyncio_log() == []


async def test_direct_tls_stream_reads_the_data_fully(asyncio_log):
    async with ClosingTlsServer() as server:
        transport = ConnectionTransport(ssl_context=server.client_context, timeout=2)
        reader, writer = await transport.open_tls(server.url)
        writer.write(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        await writer.drain()
        data = await reader.read()
        writer.close()
        await writer.wait_closed()
        await settle()

    assert data.endswith(BODY)
    assert asyncio_log() == []


async def test_socks_http_request_reads_the_body_fully(fake_socks):
    async with ClosingTlsServer() as server:
        client = HttpClient(fake_socks.host, fake_socks.port, socks_transport(server, fake_socks))
        response = await client.request("GET", server.url)

    assert len(response.body) == len(BODY)


async def test_socks_close_in_the_middle_of_the_body_still_raises(fake_socks):
    async with ClosingTlsServer(declared=len(BODY) + 500) as server:
        client = HttpClient(fake_socks.host, fake_socks.port, socks_transport(server, fake_socks))
        with pytest.raises(OSError):
            await client.request("GET", server.url)
