"""Async SOCKS5 and TLS transport for HTTP and WebSocket."""

import asyncio
import functools
import logging
import socket
import ssl
import struct
from dataclasses import dataclass
from urllib.parse import urlsplit

from .settings import settings

logger = logging.getLogger(__name__)

# The names of the system for the options of the keepalive.
_KEEPALIVE = {
    "TCP_KEEPIDLE": "connection.keepalive_idle",
    "TCP_KEEPINTVL": "connection.keepalive_interval",
    "TCP_KEEPCNT": "connection.keepalive_count",
}


async def read_exactly(reader, size):
    try:
        return await reader.readexactly(size)
    except asyncio.IncompleteReadError as error:
        raise ConnectionError("connection closed") from error


def _connect_timeout(given):
    """Return the given timeout, or the option when it is None."""
    # Read in both cases: a wrong settings file is an error before the connection, not after it.
    option = settings.get("requests.connect_timeout")
    return option if given is None else given


async def socks5_connect(proxy_host, proxy_port, destination_host, destination_port, timeout=None):
    """Connect through the proxy. Each step gets `timeout` seconds, or with None the option
    `requests.connect_timeout`."""
    timeout = _connect_timeout(timeout)
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(proxy_host, proxy_port), timeout=timeout
    )
    try:
        writer.write(b"\x05\x01\x00")
        await writer.drain()
        version, method = await asyncio.wait_for(read_exactly(reader, 2), timeout=timeout)
        if version != 5:
            raise RuntimeError("invalid SOCKS5 response version")
        if method != 0:
            raise RuntimeError("SOCKS5 proxy did not accept 'none' authentication")

        host = destination_host.encode("idna")
        if len(host) > 255:
            raise ValueError("hostname is too long")
        request = (
            b"\x05\x01\x00\x03" + bytes([len(host)]) + host + struct.pack("!H", destination_port)
        )
        writer.write(request)
        await writer.drain()
        version, reply, reserved, address_type = await asyncio.wait_for(
            read_exactly(reader, 4), timeout=timeout
        )
        if version != 5:
            raise RuntimeError("invalid SOCKS5 CONNECT response version")
        if reserved != 0:
            raise RuntimeError("invalid reserved field in SOCKS5 response")
        if reply != 0:
            raise RuntimeError(f"SOCKS5 CONNECT rejected (code {reply})")
        if address_type == 1:
            await asyncio.wait_for(read_exactly(reader, 4), timeout=timeout)
        elif address_type == 3:
            length = (await asyncio.wait_for(read_exactly(reader, 1), timeout=timeout))[0]
            await asyncio.wait_for(read_exactly(reader, length), timeout=timeout)
        elif address_type == 4:
            await asyncio.wait_for(read_exactly(reader, 16), timeout=timeout)
        else:
            raise RuntimeError("invalid address type in SOCKS5 response")
        await asyncio.wait_for(read_exactly(reader, 2), timeout=timeout)
        return reader, writer
    except BaseException:
        writer.close()
        raise


@functools.cache
def _warn_refused(option, value, cause):
    """Warn once for each value: a command that polls makes many connections."""
    logger.warning("the system refuses %s = %s: %s", option, value, cause)


def _enable_tcp_keepalive(writer) -> None:
    """Without this, an idle websocket (e.g. a terminal session with
    nothing typed for a while) can be silently dropped by a NAT gateway
    or firewall between here and the Jupyter Server, since no traffic
    ever crosses it to keep its connection-tracking entry alive. It also
    means a genuinely dead connection surfaces as an error within a few
    probes instead of hanging forever. Best-effort: not every platform
    exposes every option, and failures here shouldn't break the caller:
    a number that the system refuses is a warning, and the others act."""
    sock = writer.get_extra_info("socket") if hasattr(writer, "get_extra_info") else None
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        return
    for name, option in _KEEPALIVE.items():
        if not hasattr(socket, name):
            continue
        value = settings.get(option)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
        except OSError as error:
            _warn_refused(option, value, error.strerror or str(error))
        except (OverflowError, TypeError):  # what Python raises depends on the size
            _warn_refused(option, value, "the number is too large")


class _TlsStreamProtocol(asyncio.Protocol):
    """Gives the stream protocol of a plain connection the behavior it has over TLS.

    `loop.start_tls` never calls `connection_made` on the protocol it is given, so a
    `StreamReaderProtocol` made for a plain connection keeps answering EOF as a plain stream does
    (it returns True). The TLS layer then logs a warning, since it cannot keep a half-closed
    connection. This wrapper hands every event to the stream protocol and answers EOF with False.
    """

    def __init__(self, stream_protocol):
        self._stream_protocol = stream_protocol

    def data_received(self, data):
        self._stream_protocol.data_received(data)

    def eof_received(self):
        self._stream_protocol.eof_received()
        return False

    def connection_lost(self, exc):
        self._stream_protocol.connection_lost(exc)

    def pause_writing(self):
        self._stream_protocol.pause_writing()

    def resume_writing(self):
        self._stream_protocol.resume_writing()


@dataclass
class ConnectionTransport:
    """With `timeout=None`, each connection takes the option `requests.connect_timeout`."""

    socks_host: str | None = None
    socks_port: int | None = None
    ssl_context: ssl.SSLContext | None = None
    timeout: float | None = None

    async def open_tls(self, url: str):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("URL must use https://")
        if (self.socks_host is None) != (self.socks_port is None):
            raise ValueError("SOCKS5 proxy host or port is missing")
        timeout = _connect_timeout(self.timeout)
        destination_host = parsed.hostname.encode("idna").decode("ascii")
        destination_port = parsed.port or 443
        context = self.ssl_context or ssl.create_default_context()
        if self.socks_host is None:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    destination_host,
                    destination_port,
                    ssl=context,
                    server_hostname=destination_host,
                    # Without it, asyncio ends the handshake after a time of its own.
                    ssl_handshake_timeout=timeout,
                ),
                timeout=timeout,
            )
            _enable_tcp_keepalive(writer)
            return reader, writer
        reader, writer = await socks5_connect(
            self.socks_host,
            self.socks_port,
            destination_host,
            destination_port,
            timeout,
        )
        try:
            loop = asyncio.get_running_loop()
            transport = writer.transport
            protocol = transport.get_protocol()
            new_transport = await loop.start_tls(
                transport,
                _TlsStreamProtocol(protocol),
                context,
                server_hostname=destination_host,
                ssl_handshake_timeout=timeout,
            )
            new_writer = asyncio.StreamWriter(new_transport, protocol, reader, loop)
            # asyncio.StreamWriter.__del__ closes its transport. Once this
            # coroutine returns, `writer` (the pre-TLS wrapper around the
            # SOCKS-tunneled socket) would otherwise become unreferenced and
            # get garbage-collected, closing the underlying socket out from
            # under the new TLS transport that still needs it. Keep it alive
            # for as long as the TLS writer is.
            new_writer._raw_writer = writer
            _enable_tcp_keepalive(new_writer)
            return reader, new_writer
        except BaseException:
            writer.close()
            raise


def build_ssl_context(insecure: bool):
    if not insecure:
        return None
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def ensure_transport(transport, socks_host, socks_port):
    """Return the given transport, or a default ConnectionTransport."""
    if transport is not None:
        return transport
    return ConnectionTransport(socks_host, socks_port)
