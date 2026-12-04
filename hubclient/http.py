"""Minimal async HTTP client over TLS, optionally through SOCKS5."""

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


async def read_response(reader):
    status, headers, pending, length = await _read_head(reader)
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

    async def read(self, size):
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
        raise RuntimeError("unsupported Transfer-Encoding")
    try:
        length = int(headers.get("content-length", "0"))
    except ValueError as error:
        raise RuntimeError("invalid Content-Length") from error
    if length < 0:
        raise RuntimeError("invalid Content-Length")
    if len(pending) > length:
        pending = pending[:length]
    return status, headers, pending, length
