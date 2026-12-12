"""The hub API of the user's default server: model, start, stop and progress."""

import asyncio
import json
import re
import time
from urllib.parse import unquote, urlsplit

from .http import HttpClient

_USER_PATH = re.compile(r"^(.*)/user/([^/]+)/*$")
_TRIES = 4
_ERROR_BODY_LIMIT = 65536


class HubError(RuntimeError):
    """The hub answered with an error status; `message` is the hub's own text."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _match(base_url):
    match = _USER_PATH.match(urlsplit(base_url).path)
    if not match:
        raise ValueError("base URL does not look like .../user/<name>")
    return match.groups()


def user_url(base_url):
    """Return the hub API URL of the user named in a `.../user/<name>` base URL."""
    parts = urlsplit(base_url)
    prefix, name = _match(base_url)
    return f"{parts.scheme}://{parts.netloc}{prefix}/hub/api/users/{name}"


def user_name(base_url):
    """Return the decoded user name of a `.../user/<name>` base URL."""
    return unquote(_match(base_url)[1])


def server_url(base_url):
    """Return the hub API URL of the user's default server."""
    return user_url(base_url) + "/server"


def _headers(token, extra=None):
    return {"Authorization": f"token {token}", "Accept": "application/json", **(extra or {})}


def _message(status, body):
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if isinstance(data, dict) and isinstance(data.get("message"), str) and data["message"]:
        return data["message"]
    return f"HTTP {status}"


def _error(status, body):
    return HubError(status, _message(status, body))


async def _retry(call, pause, timeout):
    """Run `call()` within `timeout` seconds; when the hub gives no answer (no reply, a broken
    connection or a timeout), try again, up to 4 tries in all."""
    for attempt in range(_TRIES):
        try:
            return await asyncio.wait_for(call(), timeout)
        except (OSError, TimeoutError):
            if attempt == _TRIES - 1:
                raise
            await asyncio.sleep(pause)


async def _send(http: HttpClient, method, url, headers, body, pause, timeout):
    return await _retry(lambda: http.request(method, url, headers, body), pause, timeout)


async def server_model(http: HttpClient, base_url, token, *, pause=2.0, timeout=60.0):
    """Return the default server model, or None when no server exists."""
    response = await _send(http, "GET", user_url(base_url), _headers(token), b"", pause, timeout)
    if response.status != 200:
        raise _error(response.status, response.body)
    try:
        data = json.loads(response.body)
    except ValueError as error:
        raise HubError(response.status, "the hub did not return JSON") from error
    servers = data.get("servers") if isinstance(data, dict) else None
    default = servers.get("") if isinstance(servers, dict) else None
    return default if isinstance(default, dict) else None


async def start(
    http: HttpClient,
    base_url,
    token,
    options,
    *,
    interval=15.0,
    limit=150.0,
    pause=2.0,
    timeout=60.0,
):
    """Ask the hub to start the server; return (status, body) of any answer except a 500.

    A 500 is tried again every `interval` seconds, up to `limit` seconds.
    """
    url = server_url(base_url)
    if options is None:
        headers, body = _headers(token, {"Content-Length": "0"}), b""
    else:
        headers = _headers(token, {"Content-Type": "application/json"})
        body = json.dumps(options).encode()
    began = time.monotonic()
    while True:
        response = await _send(http, "POST", url, headers, body, pause, timeout)
        if response.status != 500:
            return response.status, response.body
        if time.monotonic() - began + interval > limit:
            raise _error(500, response.body)
        await asyncio.sleep(interval)


async def stop(http: HttpClient, base_url, token, *, pause=2.0, timeout=60.0):
    """Ask the hub to stop the server; return 204 (stopped) or 202 (stopping)."""
    url = server_url(base_url)
    response = await _send(http, "DELETE", url, _headers(token), b"", pause, timeout)
    if response.status not in (204, 202):
        raise _error(response.status, response.body)
    return response.status


async def wait_stopped(
    http: HttpClient, base_url, token, interval, limit, *, pause=2.0, timeout=60.0
):
    """Poll until the server is gone: True when it stopped, False at the limit."""
    began = time.monotonic()
    while True:
        if await server_model(http, base_url, token, pause=pause, timeout=timeout) is None:
            return True
        if time.monotonic() - began + interval > limit:
            return False
        await asyncio.sleep(interval)


async def _read_error(stream):
    body = bytearray()
    try:
        while len(body) < _ERROR_BODY_LIMIT and (piece := await stream.read(4096)):
            body.extend(piece)
    except (OSError, RuntimeError):
        pass
    return bytes(body)


def _event(lines):
    """Return the event dict held by the data lines of one event, or None."""
    try:
        event = json.loads("\n".join(lines))
    except ValueError:
        return None
    return event if isinstance(event, dict) else None


def _take(line, lines):
    """Add the line to the data lines of the event when it is a data line."""
    if line.startswith("data:"):
        value = line[5:]
        lines.append(value[1:] if value.startswith(" ") else value)


async def progress(http: HttpClient, base_url, token, *, pause=2.0, timeout=60.0):
    """Yield the events of the server start, from the hub's event stream.

    The stream ends after a `ready` event, after a `failed` event or when the connection ends.
    """
    url = server_url(base_url) + "/progress"
    headers = _headers(token, {"Accept": "text/event-stream"})
    stream = await _retry(lambda: http.open_response("GET", url, headers), pause, timeout)
    try:
        if stream.status != 200:
            raise _error(stream.status, await _read_error(stream))
        buffer = bytearray()
        lines = []
        while True:
            try:
                piece = await stream.read(4096)
            except OSError:
                return
            buffer.extend(piece)
            ended = not piece
            while (cut := buffer.find(b"\n")) >= 0 or (ended and buffer):
                if cut < 0:
                    cut = len(buffer)
                line = bytes(buffer[:cut]).decode("utf-8", "replace").rstrip("\r")
                del buffer[: cut + 1]
                if line:
                    _take(line, lines)
                    continue
                event, lines = _event(lines), []
                if event is None:
                    continue
                yield event
                if event.get("ready") or event.get("failed"):
                    return
            if ended:
                event = _event(lines)
                if event is not None:
                    yield event
                return
    finally:
        await stream.close()
