"""Jupyter contents and files HTTP client.

Owns the Contents API used by the SCP bridge: chunk planning, sequential
upload streaming, and path checks. A replace keeps the old file until the new one is
complete. No SSH types live here; `sftp_bridge` maps these results onto asyncssh.
"""

import asyncio
import base64
import contextlib
import enum
import json
import logging
import os
import stat
import time
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote

from .auth import headers as auth_headers
from .auth import xsrf_cookie
from .http import HttpClient
from .settings import SettingsError
from .transport import ConnectionTransport, build_ssl_context

logger = logging.getLogger(__name__)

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


class _Swap:
    """Put the finished `part` in place of `path`, and keep the old file until the end.

    Steps: rename `path` to `old`, rename `part` to `path`, delete `old`. An error answer does
    not tell whether the server did the rename, so a failed step looks at the server before it
    deletes. `run` returns when `path` holds the new data. It raises when `path` holds the old
    file again (`part` is deleted), or when `old` and `part` are both kept (the error names them).
    """

    def __init__(self, api, path: str, part: str, old: str):
        self._api = api
        self._path = path
        self._part = part
        self._old = old

    async def run(self) -> None:
        moved = await self._move_old_away()
        try:
            await self._ask(self._api.rename(self._part, self._path))
        except ContentsError as error:
            await self._second_rename_failed(error, moved)
        if moved:
            await self._delete(self._old)

    async def _move_old_away(self) -> bool:
        """First rename. False when the target no longer exists: there is no old file to keep."""
        try:
            await self._ask(self._api.rename(self._path, self._old))
        except ContentsError as error:
            if error.status == 404:
                return False
            if await self._move_old_back() or await self._missing(self._old):
                await self._delete(self._part)
                raise
            raise self._both_kept(error) from error
        return True

    async def _second_rename_failed(self, error: ContentsError, moved: bool) -> None:
        """Return when the rename was done in spite of the error, else raise."""
        if moved and await self._move_old_back():
            await self._delete(self._part)
            raise error
        if await self._missing(self._part) and await self._present(self._path):
            return
        # A rename back that was done in spite of its error leaves no `old`, and `path` is there.
        if moved and not (await self._missing(self._old) and await self._present(self._path)):
            raise self._both_kept(error) from error
        await self._delete(self._part)
        raise error

    async def _move_old_back(self) -> bool:
        try:
            await self._ask(self._api.rename(self._old, self._path))
        except ContentsError:
            return False
        return True

    async def _missing(self, path: str) -> bool:
        """Whether the server says that `path` does not exist. A failed stat says nothing."""
        try:
            return await self._ask(self._api.stat(path)) is None
        except ContentsError:
            return False

    async def _present(self, path: str) -> bool:
        """Whether the server says that `path` exists. A failed stat says nothing."""
        try:
            return await self._ask(self._api.stat(path)) is not None
        except ContentsError:
            return False

    async def _delete(self, path: str) -> None:
        """Delete a file that is no longer needed; a failure is only a warning."""
        try:
            await self._ask(self._api.delete(path))
        except ContentsError as error:
            if error.status != 404:
                logger.warning("could not delete %s: %s", path, error)

    @staticmethod
    async def _ask(call):
        """Await one request. A cancel counts as a lost answer.

        `_run_to_end` keeps the cancel of a caller away from the swap. Only the end of the event
        loop cancels the swap itself, and the old file must be put back then too.
        """
        try:
            return await call
        except asyncio.CancelledError as error:
            raise ContentsError(0, "the request was cancelled") from error

    def _both_kept(self, error: ContentsError) -> ContentsError:
        return ContentsError(
            error.status,
            f"{error}; the old file is kept as {self._old} and the new data as {self._part}",
        )


async def _run_to_end(coro) -> None:
    """Run `coro` to its end, also when the caller is cancelled; then raise that cancel."""
    task = asyncio.ensure_future(coro)
    cancel = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as error:
            cancel = error
    if cancel is None:
        task.result()
        return
    if not task.cancelled() and task.exception() is not None:
        # The caller sees the cancel, so the error is told here.
        logger.warning("the cancelled upload failed: %s", task.exception())
    raise cancel


class _State(enum.Enum):
    """Where an upload is. `OPEN` leads to `ENDED`, `DONE` or `SWAPPING`."""

    OPEN = "open"
    # The renames run. Neither a cancel nor an abort stops them; they lead to DONE or ENDED.
    SWAPPING = "swapping"
    # Finished: the target holds what it must.
    DONE = "done"
    # Failed, cancelled or aborted: nothing more is written.
    ENDED = "ended"


class StreamingUpload:
    """Sequential upload that sends 1 MiB Contents chunks as they fill.

    At most `CHUNK_SIZE` bytes stay pending between calls. The calls run one at a time, in call
    order. An error or a cancel in `write` or `finish` ends the upload; so does `abort`. After
    the end, and after a done `finish`, `write` and `finish` raise 409 and send nothing.

    The target is looked up once, before the first PUT. A directory is refused with 400.

    - A missing target is written in place. A failure deletes the partial file, unless the
      server refused the first PUT with a 4xx status.
    - An existing target, up to 1 MiB of new data: one PUT, which the server applies whole or
      not at all. The target is never deleted.
    - An existing target, more new data: the chunks go to `<path>.<hex>.part`, and `finish` puts
      that file in place (see `_Swap`). A failure before that deletes only the `.part`.

    With `truncate=False` (an open without FXF_TRUNC) an existing file that is not empty is
    replaced only when the last `set_size` equals the number of bytes written; else `finish`
    raises 400. With nothing written and no size, `finish` keeps the file.
    """

    def __init__(self, api, path: str, *, truncate: bool = True):
        self.path = path
        self._api = api
        self._truncate = truncate
        self._state = _State.OPEN
        # Held by the call that talks to the server; waiting calls get it in call order.
        self._turns = asyncio.Lock()
        self._pending = bytearray()
        self._offset = 0
        self._declared = None
        self._chunks = 0
        # Set by `_look_up`.
        self._looked_up = False
        self._exists = False
        self._has_content = False
        # Where the PUTs go, and where the old file waits during the swap.
        self._target = path
        self._old = None
        # The file that `_discard` must delete. It is never an existing target.
        self._partial = None
        self._delete_error = None

    @property
    def aborted(self) -> bool:
        """Whether the upload ended without success: a failure, a cancel or an abort."""
        return self._state is _State.ENDED

    def set_size(self, size: int) -> None:
        """Record the final size the client declared (SFTP fsetstat). Nothing is sent."""
        self._declared = size

    async def write(self, offset: int, data: bytes) -> int:
        async with self._turn():
            if offset != self._offset:
                # Appending to an existing file (`reput`, `put -a`) lands here.
                raise ContentsError(
                    400,
                    f"non-sequential write at offset {offset} (expected {self._offset})",
                )
            self._pending.extend(data)
            self._offset += len(data)
            while len(self._pending) > CHUNK_SIZE:
                await self._look_up()
                if self._exists and self._chunks == 0:
                    name = os.urandom(4).hex()
                    self._target = f"{self.path}.{name}.part"
                    self._old = f"{self.path}.{name}.old"
                piece = bytes(self._pending[:CHUNK_SIZE])
                del self._pending[:CHUNK_SIZE]
                self._chunks += 1
                await self._put(piece, self._chunks)
            return len(data)

    async def finish(self) -> None:
        """Send the last piece and put the file in place. Returns only when the file is whole.

        A cancel during the renames does not stop them: it is raised when they are over.
        """
        async with self._turn():
            await self._look_up()
            if self._exists and not self._truncate:
                if self._offset == 0 and self._declared is None:
                    self._done()
                    return
                if self._has_content and self._declared != self._offset:
                    raise ContentsError(
                        400,
                        "an in-place write is not supported: the file is replaced only "
                        "when its final size is declared",
                    )
            piece = bytes(self._pending)
            self._pending.clear()
            await self._put(piece, -1 if self._chunks else None)
            if self._target == self.path:
                self._done()
                return
            self._state = _State.SWAPPING
            # From here the swap deletes or keeps the `.part`.
            self._partial = None
            await _run_to_end(self._swap())

    async def abort(self) -> None:
        """End the upload and delete the partial file. A done upload stays as it is.

        A `write` or `finish` that runs sends no new PUT and starts no rename; this call waits
        for its end. Renames that already run are completed. Raises `ContentsError` only when
        the delete failed, now or in an earlier call.
        """
        self._end()
        async with self._turns:
            await self._discard()

    @contextlib.asynccontextmanager
    async def _turn(self):
        """Wait for the calls made before, then run the body of `write` or `finish`.

        Any exception ends the upload. After a `ContentsError` the partial file is deleted at
        once; after a cancel nothing is sent, and `abort` deletes it.
        """
        try:
            async with self._turns:
                self._require_open()
                try:
                    yield
                except ContentsError:
                    self._end()
                    # `abort` raises a failed delete; this call raises the first error.
                    with contextlib.suppress(ContentsError):
                        await self._discard()
                    raise
        except BaseException:
            self._end()
            raise

    def _require_open(self) -> None:
        """Raise 409 unless the upload is open. Called after each answer of the server."""
        if self._state is _State.ENDED:
            raise ContentsError(409, "the upload was aborted")
        if self._state is not _State.OPEN:
            raise ContentsError(409, "the upload is already finished")

    def _end(self) -> None:
        if self._state is _State.OPEN:
            self._state = _State.ENDED
            self._pending.clear()

    def _done(self) -> None:
        self._state = _State.DONE
        self._partial = None

    async def _look_up(self) -> None:
        """Ask the server, once, what the target is."""
        if self._looked_up:
            return
        model = await self._api.stat(self.path)
        self._require_open()
        if model is not None:
            if file_attrs(model).kind == "directory":
                raise ContentsError(400, "the target is a directory")
            self._exists = True
            # A model without a size counts as a file with content.
            self._has_content = model.get("size") != 0
        self._looked_up = True

    async def _put(self, piece: bytes, chunk: int | None) -> None:
        first = self._partial is None
        if self._target != self.path or not self._exists:
            self._partial = self._target
        try:
            await self._api.put_chunk(self._target, piece, chunk)
        except ContentsError as error:
            if first and 400 <= error.status < 500:
                # The server refused the first PUT: it made no file.
                self._partial = None
            raise
        self._require_open()

    async def _discard(self) -> None:
        """Delete the partial file, if there is one. A failed delete is raised on each call."""
        if self._delete_error is not None:
            raise self._delete_error
        if self._partial is None:
            return
        try:
            await self._api.delete(self._partial)
        except ContentsError as error:
            if error.status != 404:
                self._delete_error = error
                raise
        self._partial = None

    async def _swap(self) -> None:
        try:
            await _Swap(self._api, self.path, self._target, self._old).run()
        except BaseException:
            self._state = _State.ENDED
            raise
        self._done()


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
        except SettingsError:
            raise
        except Exception as error:
            raise ContentsError(0, str(error)) from error

    async def stat(self, path):
        response = await self._request("GET", self._url("/api/contents", path, "?content=0"))
        if response.status == 404:
            return None
        self._expect(response, 200, "GET /api/contents")
        return self._model(response)

    async def listdir(self, path):
        response = await self._request("GET", self._url("/api/contents", path, "?content=1"))
        if response.status == 404:
            raise ContentsError(404, "no such directory")
        self._expect(response, 200, "GET /api/contents")
        content = self._model(response).get("content")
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
        except SettingsError:
            raise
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

    async def rename(self, path, new_path):
        response = await self._request(
            "PATCH",
            self._url("/api/contents", path),
            json.dumps({"path": new_path}).encode(),
            json_body=True,
        )
        self._expect(response, 200, "PATCH /api/contents")

    async def delete(self, path):
        response = await self._request("DELETE", self._url("/api/contents", path))
        if response.status == 404:
            raise ContentsError(404, "no such file")
        self._expect(response, 204, "DELETE /api/contents")

    @staticmethod
    def _model(response) -> dict:
        """The Contents model in a 200 answer; a login page, for example, is not one."""
        try:
            model = json.loads(response.body)
        except ValueError as error:
            raise ContentsError(response.status, "GET /api/contents did not return JSON") from error
        if not isinstance(model, dict):
            raise ContentsError(response.status, "GET /api/contents did not return a model")
        return model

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
