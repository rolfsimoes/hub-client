"""Jupyter contents and files HTTP client.

Owns the Contents API used by the SCP bridge: chunk planning, sequential
upload streaming, and path checks. No SSH types live here; `sftp_bridge`
maps these results onto asyncssh.
"""

import asyncio
import base64
import json
import stat
import time
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote

from .auth import headers as auth_headers
from .auth import xsrf_cookie
from .http import HttpClient
from .transport import ConnectionTransport, build_ssl_context

# Same size JupyterLab's file browser uses for Contents chunk uploads.
CHUNK_SIZE = 1024 * 1024


class ContentsError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class FileAttrs:
    """POSIX-shaped metadata derived from a Contents model (no SSH types)."""

    kind: str
    size: int
    permissions: int
    atime: int
    mtime: int


def chunk_plan(size: int, chunk_size: int = CHUNK_SIZE) -> list[tuple[int, int, int | None]]:
    """Plan Contents API uploads for `size` bytes.

    Returns `(offset, length, chunk)` rows. `chunk` is `None` for a single
    unchunked PUT (size <= chunk_size), matching JupyterLab. Larger files use
    `1 .. n-1` then `-1` for the last piece, each at most `chunk_size` bytes.
    """
    if size < 0:
        raise ValueError("size must be non-negative")
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    if size <= chunk_size:
        return [(0, size, None)]
    plan = []
    offset = 0
    index = 1
    while offset < size:
        length = min(chunk_size, size - offset)
        last = offset + length >= size
        plan.append((offset, length, -1 if last else index))
        offset += length
        index += 1
    return plan


def api_path(path: str | bytes) -> str:
    """Contents path with `.` and empty segments dropped; `..` is rejected."""
    text = path.decode("utf-8") if isinstance(path, bytes) else path
    parts = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ContentsError(404, "path leaves the Jupyter root")
        parts.append(part)
    return "/".join(parts)


def _unix_time(value, default: int) -> int:
    if isinstance(value, str):
        try:
            return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
        except ValueError:
            pass
    return default


def file_attrs(model) -> FileAttrs:
    """Map a Contents model to POSIX type bits plus Contents timestamps.

    OpenSSH `scp` checks `S_ISREG` in the permission bits. Legacy `scp -O -p`
    also needs atime/mtime. Mode bits are advisory; Contents does not store them.
    """
    now = int(time.time())
    mtime = _unix_time(model.get("last_modified"), now)
    atime = _unix_time(model.get("created"), mtime)
    kind = model.get("type")
    if kind == "directory":
        return FileAttrs("directory", 0, stat.S_IFDIR | 0o755, atime, mtime)
    if kind in ("file", "notebook"):
        size = model.get("size")
        return FileAttrs(
            "file",
            0 if not isinstance(size, int) else size,
            stat.S_IFREG | 0o644,
            atime,
            mtime,
        )
    raise ContentsError(400, f"unsupported contents type {kind!r}")


class StreamingUpload:
    """Sequential upload that flushes 1 MiB Contents chunks as they fill.

    Keeps at most `CHUNK_SIZE` bytes pending. A non-sequential write raises
    `ContentsError` and aborts the upload (the SCP bridge only accepts the order
    `scp` uses). A failed chunk PUT aborts the upload too: later writes and
    `finish` raise and send nothing. An aborted upload deletes the partial file
    only if a PUT may have touched it. A first PUT refused with a 4xx status
    leaves the file untouched, so no DELETE is sent.

    With `truncate=False` (an open without FXF_TRUNC), a `finish` with nothing
    written leaves an existing file alone and only creates a missing one.
    """

    def __init__(self, api, path: str, *, truncate: bool = True):
        self.path = path
        self._api = api
        self._truncate = truncate
        self._put_sent = False
        self._pending = bytearray()
        self._offset = 0
        self._next_index = 1
        self._aborted = False
        self._discarded = False
        self._delete_error = None
        # Clear while a write (and its chunk PUT) runs; `abort` waits for it.
        self._idle = asyncio.Event()
        self._idle.set()

    async def write(self, offset: int, data: bytes) -> int:
        if self._aborted:
            raise ContentsError(409, "the upload was aborted")
        if offset != self._offset:
            # Appending to an existing file (`reput`, `put -a`) lands here. The
            # upload is aborted; with nothing PUT yet no DELETE is sent, so an
            # existing file stays as it was.
            self._aborted = True
            self._pending.clear()
            try:
                await self._discard()
            except ContentsError:
                pass
            raise ContentsError(
                400,
                f"non-sequential write at offset {offset} (expected {self._offset})",
            )
        self._pending.extend(data)
        self._offset += len(data)
        self._idle.clear()
        try:
            while len(self._pending) > CHUNK_SIZE and not self._aborted:
                piece = bytes(self._pending[:CHUNK_SIZE])
                del self._pending[:CHUNK_SIZE]
                await self._put(piece, self._next_index)
                self._next_index += 1
        finally:
            self._idle.set()
        return len(data)

    @property
    def aborted(self) -> bool:
        """Whether the upload was given up: aborted, or a chunk PUT failed."""
        return self._aborted

    async def _put(self, piece, chunk):
        first = not self._put_sent
        self._put_sent = True
        try:
            await self._api.put_chunk(self.path, piece, chunk)
        except ContentsError as error:
            if first and 400 <= error.status < 500:
                # The server refused the first PUT: the file was not touched.
                self._put_sent = False
            # A failed chunk ends the upload: no PUT for this file after it.
            # A failed delete is kept; `abort` raises it.
            self._aborted = True
            self._pending.clear()
            try:
                await self._discard()
            except ContentsError:
                pass
            raise

    async def _discard(self):
        """Delete the partial file once; a failed delete raises now and on every later call.

        With no PUT that may have touched the file, no DELETE is sent.
        """
        if self._discarded:
            if self._delete_error is not None:
                raise self._delete_error
            return
        self._discarded = True
        if not self._put_sent:
            return
        try:
            await self._api.delete(self.path)
        except ContentsError as error:
            if error.status == 404:
                return
            self._delete_error = error
            raise

    async def abort(self) -> None:
        """Give up: delete what was sent; no chunk is sent after this.

        A chunk PUT already in flight is awaited first, so it cannot
        re-create the file after the delete. Raises `ContentsError` if the
        delete failed (now or after a failed chunk PUT); at most one DELETE
        is ever sent, and none when no PUT may have touched the file.
        """
        self._aborted = True
        self._pending.clear()
        await self._idle.wait()
        await self._discard()

    async def finish(self) -> None:
        if self._aborted:
            raise ContentsError(409, "the upload was aborted")
        piece = bytes(self._pending)
        self._pending.clear()
        if self._offset == 0 and not self._truncate:
            # Opened without FXF_TRUNC and nothing written: keep an existing file.
            if await self._api.stat(self.path) is not None:
                return
        if self._next_index == 1:
            await self._put(piece, None)
        else:
            await self._put(piece, -1)


class JupyterContents:
    """The contents and files endpoints for one Jupyter Server."""

    def __init__(self, http, base_url, token, xsrf):
        self._http = http
        self._base = base_url.rstrip("/")
        self._token = token
        self._xsrf = xsrf

    def _headers(self, *, json_body=False):
        fields = auth_headers(self._token, self._xsrf)
        fields["X-XSRFToken"] = self._xsrf
        fields["Accept"] = "application/json"
        if json_body:
            fields["Content-Type"] = "application/json"
        return fields

    def _url(self, prefix, path, query=""):
        suffix = "" if path == "" else "/" + quote(path, safe="/")
        return f"{self._base}{prefix}{suffix}{query}"

    async def _request(self, method, url, body=b"", *, json_body=False):
        try:
            return await self._http.request(
                method,
                url,
                self._headers(json_body=json_body),
                body,
            )
        except Exception as error:
            raise ContentsError(0, str(error)) from error

    async def stat(self, path):
        response = await self._request("GET", self._url("/api/contents", path, "?content=0"))
        if response.status == 404:
            return None
        self._expect(response, 200, "GET /api/contents")
        return json.loads(response.body)

    async def listdir(self, path):
        response = await self._request("GET", self._url("/api/contents", path, "?content=1"))
        if response.status == 404:
            raise ContentsError(404, "no such directory")
        self._expect(response, 200, "GET /api/contents")
        content = json.loads(response.body).get("content")
        if not isinstance(content, list):
            raise ContentsError(response.status, "directory listing is not a list")
        return content

    async def open_download(self, path):
        """Stream `GET /files`. The caller reads and closes the body."""
        try:
            stream = await self._http.open_response(
                "GET",
                self._url("/files", path, "?download=1"),
                self._headers(),
            )
        except Exception as error:
            raise ContentsError(0, str(error)) from error
        if stream.status == 404:
            await stream.close()
            raise ContentsError(404, "no such file")
        if stream.status != 200:
            await stream.close()
            raise ContentsError(stream.status, f"GET /files returned HTTP {stream.status}")
        return stream

    async def put_chunk(self, path, piece: bytes, chunk: int | None):
        model = {
            "type": "file",
            "format": "base64",
            "content": base64.b64encode(piece).decode("ascii"),
        }
        if chunk is not None:
            model["chunk"] = chunk
        response = await self._request(
            "PUT",
            self._url("/api/contents", path),
            json.dumps(model).encode(),
            json_body=True,
        )
        self._expect(response, (200, 201), "PUT /api/contents")

    async def mkdir(self, path):
        body = json.dumps({"type": "directory"}).encode()
        response = await self._request(
            "PUT",
            self._url("/api/contents", path),
            body,
            json_body=True,
        )
        self._expect(response, (200, 201), "PUT /api/contents")

    async def delete(self, path):
        response = await self._request("DELETE", self._url("/api/contents", path))
        if response.status == 404:
            raise ContentsError(404, "no such file")
        self._expect(response, 204, "DELETE /api/contents")

    @staticmethod
    def _expect(response, statuses, what):
        if isinstance(statuses, int):
            statuses = (statuses,)
        if response.status not in statuses:
            raise ContentsError(response.status, f"{what} returned HTTP {response.status}")


async def connect(args, token):
    """Open a contents client for `args.base_url` using the caller's token."""
    context = build_ssl_context(args.insecure_tls)
    http = HttpClient(
        transport=ConnectionTransport(
            args.socks_host,
            args.socks_port,
            context,
            args.timeout,
        )
    )
    xsrf = await xsrf_cookie(http, args.base_url, token)
    return JupyterContents(http, args.base_url, token, xsrf)
