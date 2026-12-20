"""Minimal async HTTP client over TLS, optionally through SOCKS5."""

import asyncio
import contextlib
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from .settings import settings
from .transport import ensure_transport, read_exactly


class HttpStatusError(RuntimeError):
    """HTTP failure whose numeric status must survive exception wrapping."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


@dataclass
class HttpResponse:
    status: int
    headers: dict
    body: bytes


_CHUNK_SIZE = re.compile(r"[0-9a-fA-F]+")
_LINE_LIMIT = 4096
_PIECE = 65536


class _LimitedStream:
    """The two ends of a connection, with a limit on silence.

    What runs in `watch` ends with a `TimeoutError` after `limit` seconds without a byte read or a
    piece sent. The object is also a reader, for the functions that take one.
    """

    def __init__(self, reader, writer, limit):
        self._reader = reader
        self._writer = writer
        self._limit = limit
        self._clock = None
        # Bytes that arrived and were not asked for yet. A cancelled read loses none of them.
        self._buffer = bytearray()

    @contextlib.asynccontextmanager
    async def watch(self):
        clock = self._clock = asyncio.timeout(self._limit)
        try:
            async with clock:
                yield
        except TimeoutError as error:
            # The system has a `TimeoutError` of its own, for a dead connection.
            if not clock.expired():
                raise
            raise TimeoutError(f"no answer in {self._limit:g} seconds") from error

    def _restart(self, extra=0.0):
        self._clock.reschedule(asyncio.get_running_loop().time() + self._limit + extra)

    async def send(self, head, body=b""):
        """Send a request. The first byte of its answer then gets more time for a large body."""
        self._writer.write(head + body[:_PIECE])
        await self._writer.drain()
        for start in range(_PIECE, len(body), _PIECE):
            self._restart()
            self._writer.write(body[start : start + _PIECE])
            await self._writer.drain()
        # The bytes that were sent can still be in buffers.
        self._restart(len(body) / settings.get("requests.slowest_upload"))

    async def _fill(self, missing):
        """Wait for bytes and keep them. Return False at the end of the connection."""
        if hasattr(self._reader, "read"):
            data = await self._reader.read(_PIECE)
        else:
            # The reader of a given transport may have `readexactly` only.
            data = await self._reader.readexactly(missing)
        if data:
            self._restart()
            self._buffer.extend(data)
        return bool(data)

    def _take(self, size):
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data

    async def read(self, size):
        if not self._buffer:
            await self._fill(size)
        return self._take(size)

    async def readexactly(self, size):
        while len(self._buffer) < size:
            if not await self._fill(size - len(self._buffer)):
                raise asyncio.IncompleteReadError(bytes(self._buffer), size)
        return self._take(size)


async def _read_line(reader):
    """Read one line up to CRLF and return it without the CRLF."""
    data = bytearray()
    while not data.endswith(b"\r\n"):
        data.extend(await read_exactly(reader, 1))
        if len(data) > _LINE_LIMIT:
            raise RuntimeError("chunk line is too long")
    return bytes(data[:-2])


class _ChunkedBody:
    """Decoder of a chunked body. `read` returns what one chunk holds, or b"" at the end."""

    def __init__(self, reader):
        self._reader = reader
        self._left = 0
        self._crlf = False
        self._done = False

    async def read(self, size):
        if size <= 0 or self._done:
            return b""
        if self._left == 0:
            await self._next_chunk()
            if self._done:
                return b""
        data = await self._reader.read(min(size, self._left))
        if not data:
            raise ConnectionError("connection closed")
        self._left -= len(data)
        if self._left == 0:
            self._crlf = True
        return data

    async def _next_chunk(self):
        if self._crlf:
            if await read_exactly(self._reader, 2) != b"\r\n":
                raise RuntimeError("invalid chunk: missing CRLF after the data")
            self._crlf = False
        line = (await _read_line(self._reader)).decode("iso-8859-1")
        text = line.split(";", 1)[0].strip()
        if not _CHUNK_SIZE.fullmatch(text):
            raise RuntimeError("invalid chunk size")
        self._left = int(text, 16)
        if self._left == 0:
            while await _read_line(self._reader):
                pass
            self._done = True


async def read_response(reader):
    status, headers, pending, length = await _read_head(reader)
    if length is None:
        chunked = _ChunkedBody(reader)
        body = bytearray()
        while piece := await chunked.read(_PIECE):
            body.extend(piece)
        return HttpResponse(status, headers, bytes(body))
    body = bytearray(pending)
    while len(body) < length:
        body.extend(await read_exactly(reader, min(_PIECE, length - len(body))))
    return HttpResponse(status, headers, bytes(body))


def format_request_head(method, url, headers):
    parsed = urlsplit(url)
    target = parsed.path or "/"
    if parsed.query:
        target += f"?{parsed.query}"
    head = f"{method} {target} HTTP/1.1\r\n"
    head += "".join(f"{key}: {value}\r\n" for key, value in headers.items())
    return (head + "\r\n").encode()


def _abort(writer):
    transport = getattr(writer, "transport", None)
    if transport is not None:
        transport.abort()


def _drop(writer):
    """End a connection at once, when its answer is given up."""
    writer.close()
    _abort(writer)


async def _close(writer):
    """Close a connection after its answer. A frozen server gets a short time for the TLS close."""
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), settings.get("requests.close_timeout"))
    except BaseException as error:
        # Not a second `close`: after it, the abort of a TLS transport does nothing.
        _abort(writer)
        if not isinstance(error, (OSError, TimeoutError)):
            raise


class HttpClient:
    """HTTP client with one connection for each request.

    A request ends with a `TimeoutError` when the server gives no sign for `idle_limit` seconds:
    no byte of the answer arrives and no piece of the body leaves. A slow transfer that moves is
    not cut. The answer to a request with a body gets one more second for each
    `requests.slowest_upload` bytes of it. With `idle_limit=None`, each request takes the option
    `requests.answer_timeout` of that moment.
    """

    def __init__(self, proxy_host=None, proxy_port=None, transport=None, *, idle_limit=None):
        self.proxy_host = proxy_host
        self.proxy_port = proxy_port
        self.transport = ensure_transport(transport, proxy_host, proxy_port)
        self.idle_limit = idle_limit

    def _limit(self):
        # Read in both cases: a wrong settings file is an error before the connection, not after it.
        option = settings.get("requests.answer_timeout")
        return option if self.idle_limit is None else self.idle_limit

    async def request(self, method, url, headers=None, body=b""):
        limit = self._limit()
        parsed = urlsplit(url)
        reader, writer = await self.transport.open_tls(url)
        request_headers = {"Host": parsed.netloc, "Connection": "close", **(headers or {})}
        if body:
            request_headers.setdefault("Content-Length", str(len(body)))
        head = format_request_head(method, url, request_headers)
        stream = _LimitedStream(reader, writer, limit)
        try:
            async with stream.watch():
                await stream.send(head, body)
                response = await read_response(stream)
        except BaseException:
            _drop(writer)
            raise
        await _close(writer)
        return response

    async def open_response(self, method, url, headers=None):
        """Return a body stream. The caller closes it, which closes the socket."""
        limit = self._limit()
        parsed = urlsplit(url)
        reader, writer = await self.transport.open_tls(url)
        request_headers = {"Host": parsed.netloc, "Connection": "close", **(headers or {})}
        head = format_request_head(method, url, request_headers)
        stream = _LimitedStream(reader, writer, limit)
        try:
            async with stream.watch():
                await stream.send(head)
                status, headers_out, pending, length = await _read_head(stream)
        except BaseException:
            _drop(writer)
            raise
        return BodyStream(stream, writer, status, headers_out, pending, length)


class BodyStream:
    """HTTP body read in pieces. Bytes already returned are not kept.

    `stream` is the `_LimitedStream` of the connection. Its limit counts only during a `read`.
    """

    def __init__(self, stream, writer, status, headers, pending, length):
        self.status = status
        self.headers = headers
        self._stream = stream
        self._writer = writer
        self._pending = bytearray(pending)
        self._left = length
        self._chunked = _ChunkedBody(stream) if length is None else None
        self._closed = False

    async def read(self, size):
        """Return at most `size` bytes; a chunked body returns as soon as a chunk arrived.

        A server that goes silent gives a `TimeoutError`. A failed or cancelled read ends the
        connection.
        """
        try:
            async with self._stream.watch():
                return await self._read(size)
        except BaseException:
            self._closed = True
            _drop(self._writer)
            raise

    async def _read(self, size):
        if self._chunked is not None:
            return await self._chunked.read(size)
        if size <= 0 or self._left <= 0:
            return b""
        want = min(size, self._left)
        while len(self._pending) < want:
            self._pending.extend(await read_exactly(self._stream, want - len(self._pending)))
        data = bytes(self._pending[:want])
        del self._pending[:want]
        self._left -= want
        return data

    async def close(self):
        if not self._closed:
            self._closed = True
            await _close(self._writer)


async def _read_head(reader):
    data = bytearray()
    while b"\r\n\r\n" not in data:
        data.extend(await read_exactly(reader, 1))
        if len(data) > 65536:
            raise RuntimeError("HTTP header is too large")
    headers_raw, pending = bytes(data).split(b"\r\n\r\n", 1)
    lines = headers_raw.decode("iso-8859-1").split("\r\n")
    status_parts = lines[0].split()
    try:
        status = int(status_parts[1])
    except (IndexError, ValueError) as error:
        raise RuntimeError("invalid HTTP status") from error
    headers = {}
    for line in lines[1:]:
        if ":" not in line:
            raise RuntimeError("invalid HTTP header")
        key, value = line.split(":", 1)
        key, value = key.lower(), value.strip()
        if key == "set-cookie":
            headers.setdefault(key, []).append(value)
        else:
            headers[key] = value
    if "transfer-encoding" in headers:
        if headers["transfer-encoding"].lower() != "chunked":
            raise RuntimeError("unsupported Transfer-Encoding")
        return status, headers, b"", None
    try:
        length = int(headers.get("content-length", "0"))
    except ValueError as error:
        raise RuntimeError("invalid Content-Length") from error
    if length < 0:
        raise RuntimeError("invalid Content-Length")
    if len(pending) > length:
        pending = pending[:length]
    return status, headers, pending, length
