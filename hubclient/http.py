"""Minimal async HTTP client over TLS, optionally through SOCKS5."""

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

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
        while piece := await chunked.read(65536):
            body.extend(piece)
        return HttpResponse(status, headers, bytes(body))
    body = bytearray(pending)
    if len(body) < length:
        body.extend(await read_exactly(reader, length - len(body)))
    return HttpResponse(status, headers, bytes(body))


def format_request_head(method, url, headers):
    parsed = urlsplit(url)
    target = parsed.path or "/"
    if parsed.query:
        target += f"?{parsed.query}"
    head = f"{method} {target} HTTP/1.1\r\n"
    head += "".join(f"{key}: {value}\r\n" for key, value in headers.items())
    return (head + "\r\n").encode()


class HttpClient:
    def __init__(self, proxy_host=None, proxy_port=None, transport=None):
        self.proxy_host = proxy_host
        self.proxy_port = proxy_port
        self.transport = ensure_transport(transport, proxy_host, proxy_port)

    async def request(self, method, url, headers=None, body=b""):
        parsed = urlsplit(url)
        reader, writer = await self.transport.open_tls(url)
        request_headers = {"Host": parsed.netloc, "Connection": "close", **(headers or {})}
        if body:
            request_headers.setdefault("Content-Length", str(len(body)))
        head = format_request_head(method, url, request_headers)
        try:
            writer.write(head + body)
            await writer.drain()
            return await read_response(reader)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def open_response(self, method, url, headers=None):
        """Return a body stream. The caller closes it, which closes the socket."""
        parsed = urlsplit(url)
        reader, writer = await self.transport.open_tls(url)
        request_headers = {"Host": parsed.netloc, "Connection": "close", **(headers or {})}
        head = format_request_head(method, url, request_headers)
        try:
            writer.write(head)
            await writer.drain()
            status, headers_out, pending, length = await _read_head(reader)
        except BaseException:
            writer.close()
            raise
        return BodyStream(reader, writer, status, headers_out, pending, length)


class BodyStream:
    """HTTP body read in pieces. Bytes already returned are not kept."""

    def __init__(self, reader, writer, status, headers, pending, length):
        self.status = status
        self.headers = headers
        self._reader = reader
        self._writer = writer
        self._pending = bytearray(pending)
        self._left = length
        self._chunked = _ChunkedBody(reader) if length is None else None

    async def read(self, size):
        """Return at most `size` bytes; a chunked body returns as soon as a chunk arrived."""
        if self._chunked is not None:
            return await self._chunked.read(size)
        if size <= 0 or self._left <= 0:
            return b""
        want = min(size, self._left)
        while len(self._pending) < want:
            self._pending.extend(await read_exactly(self._reader, want - len(self._pending)))
        data = bytes(self._pending[:want])
        del self._pending[:want]
        self._left -= want
        return data

    async def close(self):
        self._writer.close()
        try:
            await self._writer.wait_closed()
        except OSError:
            pass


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
