"""Contents upload planning: chunk shape and sequential streaming."""

import asyncio
import inspect
import json
import logging
import re
import stat
from types import SimpleNamespace

import pytest

from hubclient.contents import (
    CHUNK_SIZE,
    ContentsError,
    FileAttrs,
    JupyterContents,
    StreamingUpload,
    chunk_plan,
    file_attrs,
)

pytestmark = pytest.mark.unit


def test_chunk_plan_matches_jupyterlab_rules():
    size = CHUNK_SIZE
    assert chunk_plan(0) == [(0, 0, None)]
    assert chunk_plan(size) == [(0, size, None)]
    assert chunk_plan(size + 1) == [
        (0, size, 1),
        (size, 1, -1),
    ]
    assert chunk_plan(2 * size) == [
        (0, size, 1),
        (size, size, -1),
    ]
    assert chunk_plan(2 * size + 3) == [
        (0, size, 1),
        (size, size, 2),
        (2 * size, 3, -1),
    ]
    assert chunk_plan(10 * size) == [
        *[(i * size, size, i + 1) for i in range(9)],
        (9 * size, size, -1),
    ]


def test_file_attrs_sets_posix_type_bits_and_contents_times():
    meta = file_attrs(
        {
            "type": "file",
            "size": 4,
            "last_modified": "2020-01-02T00:00:00Z",
            "created": "2020-01-01T00:00:00Z",
        }
    )
    assert isinstance(meta, FileAttrs)
    assert meta.kind == "file"
    assert meta.size == 4
    assert meta.permissions & stat.S_IFREG
    directory = file_attrs({"type": "directory", "last_modified": "2020-01-02T00:00:00Z"})
    assert directory.kind == "directory"
    assert directory.permissions & stat.S_IFDIR
    assert directory.mtime == meta.mtime


class _RecordingContents:
    def __init__(self):
        self.puts: list[tuple[str, int, int | None]] = []

    async def stat(self, path):
        return None

    async def put_chunk(self, path, piece, chunk):
        self.puts.append((path, len(piece), chunk))


async def test_streaming_upload_flushes_full_mib_chunks_before_finish():
    api = _RecordingContents()
    upload = StreamingUpload(api, "big.bin")
    size = CHUNK_SIZE
    await upload.write(0, b"a" * size)
    assert api.puts == []
    await upload.write(size, b"b" * size)
    assert api.puts == [("big.bin", size, 1)]
    await upload.write(2 * size, b"c" * 3)
    assert api.puts == [("big.bin", size, 1), ("big.bin", size, 2)]
    await upload.finish()
    assert api.puts == [
        ("big.bin", size, 1),
        ("big.bin", size, 2),
        ("big.bin", 3, -1),
    ]


async def test_streaming_upload_small_file_is_single_unchunked_put():
    api = _RecordingContents()
    upload = StreamingUpload(api, "small.bin")
    await upload.write(0, b"hello")
    assert api.puts == []
    await upload.finish()
    assert api.puts == [("small.bin", 5, None)]


async def test_streaming_upload_deletes_a_partial_file_when_a_later_chunk_fails():
    module_size = CHUNK_SIZE

    class Api:
        def __init__(self):
            self.puts = 0
            self.deleted = False

        async def stat(self, path):
            return None

        async def put_chunk(self, path, piece, chunk):
            self.puts += 1
            if self.puts == 2:
                raise ContentsError(500, "boom")

        async def delete(self, path):
            self.deleted = True

    api = Api()
    upload = StreamingUpload(api, "big.bin")
    await upload.write(0, b"a" * module_size)
    await upload.write(module_size, b"b" * module_size)
    with pytest.raises(ContentsError, match="boom"):
        await upload.write(2 * module_size, b"c")
    assert api.deleted


async def test_streaming_upload_rejects_non_sequential_writes():
    upload = StreamingUpload(_RecordingContents(), "x.bin")
    await upload.write(0, b"ab")
    with pytest.raises(ContentsError, match="sequential"):
        await upload.write(1, b"c")


class _Api:
    """In-memory contents API: `ops` lists ("put", path, chunk) and ("delete", path)."""

    def __init__(self, fail_chunk=None, fail_delete=False):
        self.files = {}
        self.ops = []
        self.fail_chunk = fail_chunk
        self.fail_delete = fail_delete

    async def stat(self, path):
        return {"type": "file", "size": len(self.files[path])} if path in self.files else None

    async def put_chunk(self, path, piece, chunk):
        self.ops.append(("put", path, chunk))
        if chunk is not None and chunk == self.fail_chunk:
            raise ContentsError(500, "PUT /api/contents returned HTTP 500")
        self.files[path] = bytes(piece)

    async def delete(self, path):
        self.ops.append(("delete", path))
        if self.fail_delete:
            raise ContentsError(500, "DELETE /api/contents returned HTTP 500")
        self.files.pop(path, None)


async def test_abort_reports_a_failed_delete_by_raising_contents_error():
    """Contract: `StreamingUpload.abort()` raises `ContentsError` when the DELETE fails."""
    api = _Api(fail_delete=True)
    upload = StreamingUpload(api, "part.bin")
    # A chunk is PUT first: with nothing PUT there is nothing to delete.
    await upload.write(0, b"x" * (CHUNK_SIZE + 1))
    with pytest.raises(ContentsError):
        await upload.abort()
    assert api.ops == [("put", "part.bin", 1), ("delete", "part.bin")], api.ops


async def test_abort_sends_at_most_one_delete_after_a_failed_put_and_delete():
    api = _Api(fail_chunk=1, fail_delete=True)
    upload = StreamingUpload(api, "part.bin")
    with pytest.raises(ContentsError):
        await upload.write(0, b"x" * (CHUNK_SIZE + 1))
    try:
        await upload.abort()
    except ContentsError:
        pass
    assert api.ops.count(("delete", "part.bin")) == 1, api.ops


async def test_aborting_an_upload_with_nothing_put_sends_no_delete():
    """Control: aborting an upload with nothing PUT sends nothing and does not raise."""
    api = _Api(fail_delete=True)
    upload = StreamingUpload(api, "keep.bin")
    await upload.write(0, b"x" * 10)
    await upload.abort()
    assert api.ops == [], api.ops


class _FailingApi:
    """Contents API whose `fail_put`-th PUT (1-based) fails with `status`."""

    def __init__(self, fail_put=1, status=403, existing=True):
        self.files = {"f.bin": b"existing"} if existing else {}
        self.ops = []
        self.puts = 0
        self.fail_put = fail_put
        self.status = status

    async def stat(self, path):
        return {"type": "file", "size": len(self.files[path])} if path in self.files else None

    async def put_chunk(self, path, piece, chunk):
        self.ops.append(("put", path, chunk))
        self.puts += 1
        if self.puts == self.fail_put:
            raise ContentsError(self.status, f"PUT returned HTTP {self.status}")
        self.files[path] = bytes(piece)

    async def delete(self, path):
        self.ops.append(("delete", path))
        self.files.pop(path, None)


@pytest.mark.parametrize("status", [403, 413])
async def test_refused_single_put_sends_no_delete(status):
    api = _FailingApi(fail_put=1, status=status)
    upload = StreamingUpload(api, "f.bin")
    await upload.write(0, b"hello")
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    assert info.value.status == status
    assert api.ops == [("put", "f.bin", None)], api.ops
    assert api.files == {"f.bin": b"existing"}
    assert upload.aborted


async def test_refused_first_chunk_sends_no_delete():
    api = _FailingApi(fail_put=1, status=413, existing=False)
    upload = StreamingUpload(api, "f.bin")
    with pytest.raises(ContentsError):
        await upload.write(0, b"x" * (CHUNK_SIZE + 1))
    assert api.ops == [("put", "f.bin", 1)], api.ops
    assert api.files == {}
    assert upload.aborted


async def test_refused_second_chunk_after_a_success_sends_one_delete():
    api = _FailingApi(fail_put=2, status=403, existing=False)
    upload = StreamingUpload(api, "f.bin")
    await upload.write(0, b"x" * (CHUNK_SIZE + 1))
    with pytest.raises(ContentsError):
        await upload.write(CHUNK_SIZE + 1, b"y" * CHUNK_SIZE)
    assert api.ops.count(("delete", "f.bin")) == 1, api.ops
    assert upload.aborted


@pytest.mark.parametrize("status", [500, 0])
async def test_first_put_failing_with_5xx_or_network_error_sends_one_delete(status):
    api = _FailingApi(fail_put=1, status=status, existing=False)
    upload = StreamingUpload(api, "f.bin")
    await upload.write(0, b"hello")
    with pytest.raises(ContentsError):
        await upload.finish()
    assert api.ops == [("put", "f.bin", None), ("delete", "f.bin")], api.ops


async def test_after_a_refused_first_put_the_upload_stays_aborted_and_quiet():
    api = _FailingApi(fail_put=1, status=403, existing=False)
    upload = StreamingUpload(api, "f.bin")
    with pytest.raises(ContentsError):
        await upload.write(0, b"x" * (CHUNK_SIZE + 1))
    await upload.abort()
    with pytest.raises(ContentsError):
        await upload.write(CHUNK_SIZE + 1, b"z")
    with pytest.raises(ContentsError):
        await upload.finish()
    assert api.ops == [("put", "f.bin", 1)], api.ops


# --- Safe replace of an existing file ---------------------------------------------------------

HEX = "[0-9a-f]{8}"
BIG = 2 * CHUNK_SIZE + 3


def _data(size, seed=b"abcdefghij"):
    return (seed * (size // len(seed) + 1))[:size]


class _Fail:
    """A scripted failure: the call of `op` on a path that matches `pattern` answers `status`.

    For "rename" the path is the source. With `applied` the call is done on the server and then
    the answer is lost. `before` runs first with the api. `chunk` limits a "put" to one chunk.
    `when(api)` limits the failure to the moments where it is true.
    """

    def __init__(self, op, pattern, status, *, applied=False, before=None, chunk=..., when=None):
        self.when = when
        self.op = op
        self.pattern = pattern
        self.status = status
        self.applied = applied
        self.before = before
        self.chunk = chunk


class _Hold:
    """Holds the first call of `op` on a path that matches `pattern` (and `chunk`, for a put)
    until `release`. `started` is set when the call arrives. The call has not been applied."""

    def __init__(self, op, pattern, chunk=...):
        self.op = op
        self.pattern = pattern
        self.chunk = chunk
        self.used = False
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    def matches(self, op, path, chunk):
        if self.used or op != self.op or not re.fullmatch(self.pattern, path):
            return False
        return self.chunk is ... or self.chunk == chunk

    def release(self):
        self.gate.set()


class _SafeApi:
    """In-memory contents API. `ops` lists ("stat", p), ("put", p, chunk), ("rename", p, q) and
    ("delete", p). A rename whose source is missing answers 500 when the new name exists (as a
    real Jupyter Server does), else 404. `unknown_sizes` lists files whose stat has no size."""

    def __init__(self, files=None, directories=(), fails=(), unknown_sizes=()):
        self.files = dict(files or {})
        self.directories = set(directories)
        self.fails = list(fails)
        self.unknown_sizes = set(unknown_sizes)
        self.ops = []
        self.holds = []
        self.hold_first_rename = False
        self.rename_started = asyncio.Event()
        self.rename_gate = asyncio.Event()
        self.deleted = asyncio.Event()

    def hold(self, op, pattern, chunk=...):
        hold = _Hold(op, pattern, chunk)
        self.holds.append(hold)
        return hold

    async def _hold_point(self, op, path, chunk=...):
        for hold in self.holds:
            if hold.matches(op, path, chunk):
                hold.used = True
                hold.started.set()
                await hold.gate.wait()
                return

    def _match(self, op, path, chunk=...):
        for fail in self.fails:
            if fail.op != op or not re.fullmatch(fail.pattern, path):
                continue
            if fail.chunk is not ... and fail.chunk != chunk:
                continue
            if fail.when is not None and not fail.when(self):
                continue
            if fail.before is not None:
                fail.before(self)
            return fail
        return None

    @staticmethod
    def _error(fail, what):
        return ContentsError(fail.status, f"{what} returned HTTP {fail.status}")

    async def stat(self, path):
        self.ops.append(("stat", path))
        await self._hold_point("stat", path)
        fail = self._match("stat", path)
        if fail:
            raise self._error(fail, "GET")
        if path in self.directories:
            return {"type": "directory", "size": None}
        if path in self.unknown_sizes and path in self.files:
            return {"type": "file", "size": None}
        if path in self.files:
            return {"type": "file", "size": len(self.files[path])}
        return None

    async def put_chunk(self, path, piece, chunk):
        self.ops.append(("put", path, chunk))
        await self._hold_point("put", path, chunk)
        fail = self._match("put", path, chunk)
        if fail:
            raise self._error(fail, "PUT")
        if chunk is None or chunk == 1:
            self.files[path] = bytes(piece)
        else:
            self.files[path] = self.files.get(path, b"") + bytes(piece)

    async def rename(self, path, new_path):
        self.ops.append(("rename", path, new_path))
        if self.hold_first_rename:
            self.hold_first_rename = False
            self.rename_started.set()
            await self.rename_gate.wait()
        await self._hold_point("rename", path)
        fail = self._match("rename", path)
        if fail and not fail.applied:
            raise self._error(fail, "PATCH")
        if path not in self.files:
            status = 500 if new_path in self.files else 404
            raise ContentsError(status, f"PATCH returned HTTP {status}")
        if new_path in self.files:
            raise ContentsError(409, "PATCH returned HTTP 409")
        self.files[new_path] = self.files.pop(path)
        if fail:
            raise self._error(fail, "PATCH")

    async def delete(self, path):
        self.ops.append(("delete", path))
        await self._hold_point("delete", path)
        fail = self._match("delete", path)
        if fail:
            raise self._error(fail, "DELETE")
        if path not in self.files:
            raise ContentsError(404, "no such file")
        del self.files[path]
        self.deleted.set()


def _part_pattern(path):
    return re.escape(path) + rf"\.{HEX}\.part"


def _old_pattern(path):
    return re.escape(path) + rf"\.{HEX}\.old"


def _names(api, path):
    """The `.part` and `.old` names the upload used, read from the operations."""
    parts = [op[1] for op in api.ops if op[0] == "put" and re.fullmatch(_part_pattern(path), op[1])]
    olds = [op[2] for op in api.ops if op[0] == "rename" and op[1] == path]
    assert parts, api.ops
    assert olds, api.ops
    assert re.fullmatch(_old_pattern(path), olds[0]), olds
    assert parts[0].rsplit(".", 2)[1] == olds[0].rsplit(".", 2)[1], (parts, olds)
    return parts[0], olds[0]


def _kinds(api, *kinds):
    return [op for op in api.ops if op[0] in kinds]


async def _set_size(upload, size):
    result = upload.set_size(size)
    if inspect.isawaitable(result):
        await result


async def _upload_big(api, path="big.bin", data=None, **options):
    data = _data(BIG) if data is None else data
    upload = StreamingUpload(api, path, **options)
    await upload.write(0, data)
    return upload, data


# Target missing.


async def test_missing_target_gets_one_stat_then_puts_to_the_name_itself():
    api = _SafeApi()
    upload, data = await _upload_big(api)
    await upload.finish()
    assert api.ops == [
        ("stat", "big.bin"),
        ("put", "big.bin", 1),
        ("put", "big.bin", 2),
        ("put", "big.bin", -1),
    ], api.ops
    assert api.files == {"big.bin": data}


async def test_missing_target_small_file_stats_in_finish_before_its_put():
    api = _SafeApi()
    upload = StreamingUpload(api, "small.bin")
    await upload.write(0, b"hello")
    assert api.ops == []
    await upload.finish()
    assert api.ops == [("stat", "small.bin"), ("put", "small.bin", None)], api.ops


async def test_missing_target_failed_later_chunk_deletes_the_partial_file():
    api = _SafeApi(fails=[_Fail("put", "big.bin", 500, chunk=2)])
    upload = StreamingUpload(api, "big.bin")
    with pytest.raises(ContentsError):
        await upload.write(0, _data(BIG))
    assert _kinds(api, "delete") == [("delete", "big.bin")], api.ops


async def test_missing_target_first_put_refused_with_4xx_sends_no_delete():
    api = _SafeApi(fails=[_Fail("put", "big.bin", 403)])
    upload = StreamingUpload(api, "big.bin")
    with pytest.raises(ContentsError):
        await upload.write(0, _data(BIG))
    assert _kinds(api, "delete", "rename") == [], api.ops


# Target exists, up to 1 MiB.


async def test_existing_small_target_is_replaced_by_one_put_to_the_same_name():
    api = _SafeApi(files={"f.bin": b"old"})
    upload = StreamingUpload(api, "f.bin")
    await upload.write(0, b"new data")
    await upload.finish()
    assert api.ops == [("stat", "f.bin"), ("put", "f.bin", None)], api.ops
    assert api.files == {"f.bin": b"new data"}


async def test_existing_target_of_exactly_one_mib_is_one_put_to_the_same_name():
    api = _SafeApi(files={"f.bin": b"old"})
    upload = StreamingUpload(api, "f.bin")
    await upload.write(0, _data(CHUNK_SIZE))
    await upload.finish()
    assert api.ops == [("stat", "f.bin"), ("put", "f.bin", None)], api.ops


@pytest.mark.parametrize("status", [403, 413, 500, 0])
async def test_existing_small_target_failed_put_raises_and_sends_no_delete(status):
    api = _SafeApi(files={"f.bin": b"old"}, fails=[_Fail("put", "f.bin", status)])
    upload = StreamingUpload(api, "f.bin")
    await upload.write(0, b"new data")
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    assert info.value.status == status
    assert api.ops == [("stat", "f.bin"), ("put", "f.bin", None)], api.ops
    assert api.files == {"f.bin": b"old"}
    assert upload.aborted


# Target exists, more than 1 MiB.


async def test_existing_big_target_is_replaced_through_part_and_old_names():
    api = _SafeApi(files={"big.bin": b"old"})
    upload, data = await _upload_big(api)
    await upload.finish()
    part, old = _names(api, "big.bin")
    assert api.ops == [
        ("stat", "big.bin"),
        ("put", part, 1),
        ("put", part, 2),
        ("put", part, -1),
        ("rename", "big.bin", old),
        ("rename", part, "big.bin"),
        ("delete", old),
    ], api.ops
    assert api.files == {"big.bin": data}
    assert not upload.aborted


async def test_existing_big_target_is_never_written_before_the_renames():
    api = _SafeApi(files={"big.bin": b"old"})
    upload, _ = await _upload_big(api)
    assert api.files["big.bin"] == b"old"
    assert [op for op in api.ops if op[0] == "put" and op[1] == "big.bin"] == []
    await upload.finish()


@pytest.mark.parametrize("chunk", [1, 2, -1])
@pytest.mark.parametrize("status", [403, 500, 0])
async def test_existing_big_target_failed_chunk_deletes_only_the_part(chunk, status):
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[_Fail("put", _part_pattern("big.bin"), status, chunk=chunk)],
    )
    upload = StreamingUpload(api, "big.bin")
    with pytest.raises(ContentsError) as info:
        await upload.write(0, _data(BIG))
        await upload.finish()
    assert info.value.status == status
    deletes = _kinds(api, "delete")
    assert len(deletes) <= 1, api.ops
    assert all(re.fullmatch(_part_pattern("big.bin"), op[1]) for op in deletes), api.ops
    assert _kinds(api, "rename") == [], api.ops
    assert api.files == {"big.bin": b"old"}
    assert upload.aborted


async def test_existing_big_target_non_sequential_write_deletes_only_the_part():
    api = _SafeApi(files={"big.bin": b"old"})
    upload = StreamingUpload(api, "big.bin")
    await upload.write(0, _data(CHUNK_SIZE + 1))
    with pytest.raises(ContentsError, match="sequential"):
        await upload.write(5, b"x")
    deletes = _kinds(api, "delete")
    assert len(deletes) == 1 and re.fullmatch(_part_pattern("big.bin"), deletes[0][1]), api.ops
    assert _kinds(api, "rename") == [], api.ops
    assert api.files == {"big.bin": b"old"}
    assert upload.aborted


async def test_existing_big_target_abort_deletes_only_the_part_once():
    api = _SafeApi(files={"big.bin": b"old"})
    upload = StreamingUpload(api, "big.bin")
    await upload.write(0, _data(CHUNK_SIZE + 1))
    await upload.abort()
    await upload.abort()
    deletes = _kinds(api, "delete")
    assert len(deletes) == 1 and re.fullmatch(_part_pattern("big.bin"), deletes[0][1]), api.ops
    assert api.files == {"big.bin": b"old"}


async def test_existing_big_target_first_rename_404_goes_on_with_the_second():
    gone = _Fail("rename", "big.bin", 404, before=lambda api: api.files.pop("big.bin"))
    api = _SafeApi(files={"big.bin": b"old"}, fails=[gone])
    upload, data = await _upload_big(api)
    await upload.finish()
    part = _names_part(api, "big.bin")
    renames = _kinds(api, "rename")
    assert renames[1] == ("rename", part, "big.bin"), api.ops
    assert api.files["big.bin"] == data
    assert part not in api.files


def _names_part(api, path):
    return next(
        op[1] for op in api.ops if op[0] == "put" and re.fullmatch(_part_pattern(path), op[1])
    )


@pytest.mark.parametrize("applied", [False, True])
async def test_existing_big_target_first_rename_failing_renames_back_and_deletes_the_part(applied):
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[_Fail("rename", "big.bin", 500, applied=applied)],
    )
    upload, _ = await _upload_big(api)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    assert info.value.status == 500
    part, old = _names(api, "big.bin")
    assert ("rename", old, "big.bin") in api.ops, api.ops
    assert ("delete", part) in api.ops, api.ops
    assert ("rename", part, "big.bin") not in api.ops, api.ops
    assert api.files == {"big.bin": b"old"}


async def test_existing_big_target_second_rename_failing_renames_old_back_and_deletes_the_part():
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[_Fail("rename", _part_pattern("big.bin"), 500)],
    )
    upload, _ = await _upload_big(api)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    assert info.value.status == 500
    part, old = _names(api, "big.bin")
    assert api.ops[-4:] == [
        ("rename", "big.bin", old),
        ("rename", part, "big.bin"),
        ("rename", old, "big.bin"),
        ("delete", part),
    ], api.ops
    assert api.files == {"big.bin": b"old"}


async def test_existing_big_target_failed_rename_back_keeps_old_and_part_and_names_the_old():
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[
            _Fail("rename", _part_pattern("big.bin"), 500),
            _Fail("rename", _old_pattern("big.bin"), 500),
        ],
    )
    upload, data = await _upload_big(api)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    part, old = _names(api, "big.bin")
    assert old in str(info.value)
    assert _kinds(api, "delete") == [], api.ops
    assert api.files == {old: b"old", part: data}


async def test_existing_big_target_second_rename_done_but_unanswered_finishes_the_upload():
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[_Fail("rename", _part_pattern("big.bin"), 0, applied=True)],
    )
    upload, data = await _upload_big(api)
    await upload.finish()
    part, old = _names(api, "big.bin")
    assert api.ops[-4:] == [
        ("rename", old, "big.bin"),
        ("stat", part),
        ("stat", "big.bin"),
        ("delete", old),
    ], api.ops
    assert api.files == {"big.bin": data}


async def test_existing_big_target_failed_last_delete_succeeds_with_one_warning(caplog):
    api = _SafeApi(files={"big.bin": b"old"}, fails=[_Fail("delete", _old_pattern("big.bin"), 500)])
    upload, data = await _upload_big(api)
    with caplog.at_level(logging.WARNING):
        await upload.finish()
    _, old = _names(api, "big.bin")
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings) == 1, [record.getMessage() for record in warnings]
    assert old in warnings[0].getMessage()
    assert api.files["big.bin"] == data


async def test_cancelling_finish_during_the_renames_does_not_stop_them():
    api = _SafeApi(files={"big.bin": b"old"})
    upload, data = await _upload_big(api)
    api.hold_first_rename = True
    task = asyncio.ensure_future(upload.finish())
    await asyncio.wait_for(api.rename_started.wait(), 2)
    task.cancel()
    api.rename_gate.set()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await asyncio.wait_for(api.deleted.wait(), 2)
    part, old = _names(api, "big.bin")
    assert api.ops[-3:] == [
        ("rename", "big.bin", old),
        ("rename", part, "big.bin"),
        ("delete", old),
    ], api.ops
    assert api.files == {"big.bin": data}


# truncate=False.


async def test_no_truncate_existing_target_without_set_size_is_refused_and_kept():
    api = _SafeApi(files={"f.bin": b"old"})
    upload = StreamingUpload(api, "f.bin", truncate=False)
    await upload.write(0, b"new data")
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    assert info.value.status == 400
    assert "in-place" in str(info.value)
    assert _kinds(api, "put", "rename", "delete") == [], api.ops
    assert api.files == {"f.bin": b"old"}


async def test_no_truncate_big_existing_target_without_set_size_deletes_the_part_and_keeps_it():
    api = _SafeApi(files={"big.bin": b"old"})
    upload, _ = await _upload_big(api, truncate=False)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    assert info.value.status == 400
    assert "in-place" in str(info.value)
    deletes = _kinds(api, "delete")
    assert len(deletes) == 1 and re.fullmatch(_part_pattern("big.bin"), deletes[0][1]), api.ops
    assert _kinds(api, "rename") == [], api.ops
    assert api.files == {"big.bin": b"old"}


async def test_no_truncate_existing_target_with_the_declared_size_is_replaced():
    api = _SafeApi(files={"f.bin": b"old"})
    upload = StreamingUpload(api, "f.bin", truncate=False)
    await upload.write(0, b"new data")
    await _set_size(upload, 8)
    await upload.finish()
    assert api.ops == [("stat", "f.bin"), ("put", "f.bin", None)], api.ops
    assert api.files == {"f.bin": b"new data"}


async def test_no_truncate_big_existing_target_with_the_declared_size_is_replaced():
    api = _SafeApi(files={"big.bin": b"old"})
    upload, data = await _upload_big(api, truncate=False)
    await _set_size(upload, BIG)
    await upload.finish()
    _names(api, "big.bin")
    assert api.files == {"big.bin": data}


async def test_no_truncate_the_last_declared_size_counts():
    api = _SafeApi(files={"f.bin": b"old"})
    upload = StreamingUpload(api, "f.bin", truncate=False)
    await upload.write(0, b"abc")
    await _set_size(upload, 99)
    await _set_size(upload, 3)
    await upload.finish()
    assert api.files == {"f.bin": b"abc"}


@pytest.mark.parametrize("declared", [2, 99])
async def test_no_truncate_declared_size_different_from_the_bytes_written_is_refused(declared):
    api = _SafeApi(files={"f.bin": b"old"})
    upload = StreamingUpload(api, "f.bin", truncate=False)
    await upload.write(0, b"abc")
    await _set_size(upload, declared)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    assert info.value.status == 400
    assert _kinds(api, "put", "rename", "delete") == [], api.ops
    assert api.files == {"f.bin": b"old"}


async def test_no_truncate_set_size_zero_with_nothing_written_saves_an_empty_file():
    api = _SafeApi(files={"f.bin": b"old"})
    upload = StreamingUpload(api, "f.bin", truncate=False)
    await _set_size(upload, 0)
    await upload.finish()
    assert api.files == {"f.bin": b""}


async def test_no_truncate_nothing_written_and_no_set_size_sends_no_put():
    api = _SafeApi(files={"f.bin": b"old"})
    upload = StreamingUpload(api, "f.bin", truncate=False)
    await upload.finish()
    assert _kinds(api, "put", "rename", "delete") == [], api.ops
    assert api.files == {"f.bin": b"old"}


async def test_no_truncate_non_sequential_write_is_refused_at_once():
    api = _SafeApi(files={"f.bin": b"old"})
    upload = StreamingUpload(api, "f.bin", truncate=False)
    await upload.write(0, b"ab")
    with pytest.raises(ContentsError, match="sequential"):
        await upload.write(7, b"c")
    assert _kinds(api, "put", "rename", "delete") == [], api.ops
    assert api.files == {"f.bin": b"old"}


async def test_no_truncate_missing_target_needs_no_set_size():
    api = _SafeApi()
    upload = StreamingUpload(api, "new.bin", truncate=False)
    await upload.write(0, b"data")
    await upload.finish()
    assert api.ops == [("stat", "new.bin"), ("put", "new.bin", None)], api.ops


async def test_no_truncate_empty_target_needs_no_set_size():
    api = _SafeApi(files={"empty.bin": b""})
    upload = StreamingUpload(api, "empty.bin", truncate=False)
    await upload.write(0, b"data")
    await upload.finish()
    assert api.ops == [("stat", "empty.bin"), ("put", "empty.bin", None)], api.ops
    assert api.files == {"empty.bin": b"data"}


async def test_truncate_set_size_changes_nothing():
    api = _SafeApi(files={"f.bin": b"old"})
    upload = StreamingUpload(api, "f.bin")
    await upload.write(0, b"new data")
    await _set_size(upload, 1)
    await upload.finish()
    assert api.ops == [("stat", "f.bin"), ("put", "f.bin", None)], api.ops
    assert api.files == {"f.bin": b"new data"}


# Directory target and failing stat.


async def test_directory_target_is_refused_with_400_and_nothing_is_sent():
    api = _SafeApi(directories={"dir"})
    upload = StreamingUpload(api, "dir")
    await upload.write(0, b"data")
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    assert info.value.status == 400
    assert api.ops == [("stat", "dir")], api.ops


async def test_directory_target_with_a_big_write_is_refused_with_400_and_nothing_is_sent():
    api = _SafeApi(directories={"dir"})
    upload = StreamingUpload(api, "dir")
    with pytest.raises(ContentsError) as info:
        await upload.write(0, _data(BIG))
    assert info.value.status == 400
    assert api.ops == [("stat", "dir")], api.ops


@pytest.mark.parametrize("status", [500, 0])
async def test_failing_stat_aborts_a_small_upload_and_sends_nothing(status):
    api = _SafeApi(fails=[_Fail("stat", "f.bin", status)])
    upload = StreamingUpload(api, "f.bin")
    await upload.write(0, b"data")
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    assert info.value.status == status
    assert api.ops == [("stat", "f.bin")], api.ops
    assert upload.aborted


@pytest.mark.parametrize("status", [500, 0])
async def test_failing_stat_aborts_a_big_upload_and_sends_nothing(status):
    api = _SafeApi(fails=[_Fail("stat", "f.bin", status)])
    upload = StreamingUpload(api, "f.bin")
    with pytest.raises(ContentsError) as info:
        await upload.write(0, _data(BIG))
    assert info.value.status == status
    assert api.ops == [("stat", "f.bin")], api.ops
    assert upload.aborted


async def test_stat_is_called_once_for_a_whole_upload():
    api = _SafeApi(files={"big.bin": b"old"})
    upload, _ = await _upload_big(api)
    await upload.finish()
    assert api.ops.count(("stat", "big.bin")) == 1, api.ops


# JupyterContents.rename.


class _Http:
    def __init__(self, status=200, error=None, body=b"{}"):
        self.status = status
        self.error = error
        self.body = body
        self.calls = []

    async def request(self, method, url, headers, body=b""):
        self.calls.append((method, url, headers, body))
        if self.error:
            raise self.error
        return SimpleNamespace(status=self.status, body=self.body)


def _contents(http):
    return JupyterContents(http, "https://127.0.0.1:8888/user/test/", "tok", "xs")


async def test_rename_sends_a_patch_with_the_new_path_as_json():
    http = _Http()
    await _contents(http).rename("dir/my file.bin", "dir/other.bin")
    ((method, url, headers, body),) = http.calls
    assert method == "PATCH"
    assert url == "https://127.0.0.1:8888/user/test/api/contents/dir/my%20file.bin"
    assert json.loads(body) == {"path": "dir/other.bin"}
    assert headers["Content-Type"] == "application/json"
    assert headers["X-XSRFToken"] == "xs"


@pytest.mark.parametrize("status", [201, 204, 400, 404, 409, 500])
async def test_rename_answering_other_than_200_raises_contents_error_with_the_status(status):
    with pytest.raises(ContentsError) as info:
        await _contents(_Http(status=status)).rename("a.bin", "b.bin")
    assert info.value.status == status


async def test_rename_without_an_answer_raises_contents_error_with_status_0():
    with pytest.raises(ContentsError) as info:
        await _contents(_Http(error=OSError("lost"))).rename("a.bin", "b.bin")
    assert info.value.status == 0


# --- Round 2: abort, cancel, done uploads and failed swaps ------------------------------------


class _Scope:
    """Runs upload calls as tasks; on exit it releases every hold and ends the tasks."""

    def __init__(self, api):
        self.api = api
        self.tasks = []

    def start(self, coro):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        for hold in self.api.holds:
            hold.release()
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=2)
        for task in self.tasks:
            if task.done() and not task.cancelled():
                task.exception()
            elif not task.done():
                task.cancel()


async def _ticks(count=20):
    for _ in range(count):
        await asyncio.sleep(0)


async def _started(hold):
    await asyncio.wait_for(hold.started.wait(), 2)


async def _error_of(task):
    try:
        await task
    except ContentsError as error:
        return error
    return None


async def _cancel(task):
    task.cancel()
    await asyncio.wait([task], timeout=2)


def _swap_names(api, path):
    part = _names_part(api, path)
    olds = [op[2] for op in api.ops if op[0] == "rename" and op[1] == path]
    assert olds, api.ops
    return part, olds[0]


def _big_names(path):
    """Predicted names are unknown (random): match them by pattern."""
    return _part_pattern(path), _old_pattern(path)


# A. abort while a call runs.


async def test_abort_waits_for_the_stat_of_finish_and_finish_sends_nothing():
    api = _SafeApi(files={"f.bin": b"old"})
    hold = api.hold("stat", "f.bin")
    upload = StreamingUpload(api, "f.bin")
    await upload.write(0, b"new data")
    async with _Scope(api) as scope:
        finishing = scope.start(upload.finish())
        await _started(hold)
        aborting = scope.start(upload.abort())
        await _ticks()
        assert not aborting.done()
        hold.release()
        error = await _error_of(finishing)
        await aborting
    assert error is not None and error.status == 409
    assert api.ops == [("stat", "f.bin")], api.ops
    assert api.files == {"f.bin": b"old"}


@pytest.mark.parametrize("existing", [True, False])
async def test_abort_waits_for_the_last_chunk_of_finish_and_nothing_is_swapped_in(existing):
    api = _SafeApi(files={"big.bin": b"old"} if existing else {})
    hold = api.hold("put", re.escape("big.bin") + r"(\.[0-9a-f]{8}\.part)?", chunk=-1)
    upload, _ = await _upload_big(api)
    async with _Scope(api) as scope:
        finishing = scope.start(upload.finish())
        await _started(hold)
        aborting = scope.start(upload.abort())
        await _ticks()
        assert not aborting.done()
        hold.release()
        error = await _error_of(finishing)
        await aborting
    assert error is not None and error.status == 409
    assert _kinds(api, "rename") == [], api.ops
    target = _names_part(api, "big.bin") if existing else "big.bin"
    assert _kinds(api, "delete") == [("delete", target)], api.ops
    assert api.files == ({"big.bin": b"old"} if existing else {})


async def test_abort_waits_for_the_single_put_of_finish_and_deletes_the_new_file():
    api = _SafeApi()
    hold = api.hold("put", "f.bin")
    upload = StreamingUpload(api, "f.bin")
    await upload.write(0, b"new data")
    async with _Scope(api) as scope:
        finishing = scope.start(upload.finish())
        await _started(hold)
        aborting = scope.start(upload.abort())
        await _ticks()
        assert not aborting.done()
        hold.release()
        error = await _error_of(finishing)
        await aborting
    assert error is not None and error.status == 409
    assert _kinds(api, "delete") == [("delete", "f.bin")], api.ops
    assert api.files == {}


async def test_abort_waits_for_the_stat_of_a_big_write_and_no_put_follows():
    api = _SafeApi(files={"big.bin": b"old"})
    hold = api.hold("stat", "big.bin")
    upload = StreamingUpload(api, "big.bin")
    async with _Scope(api) as scope:
        writing = scope.start(upload.write(0, _data(BIG)))
        await _started(hold)
        aborting = scope.start(upload.abort())
        await _ticks()
        assert not aborting.done()
        hold.release()
        await _error_of(writing)
        await aborting
    assert api.ops == [("stat", "big.bin")], api.ops
    assert api.files == {"big.bin": b"old"}


async def test_abort_during_the_renames_waits_for_them_and_deletes_nothing_itself():
    api = _SafeApi(files={"big.bin": b"old"})
    hold = api.hold("rename", "big.bin")
    upload, data = await _upload_big(api)
    async with _Scope(api) as scope:
        finishing = scope.start(upload.finish())
        await _started(hold)
        aborting = scope.start(upload.abort())
        await _ticks()
        assert not aborting.done()
        hold.release()
        await finishing
        await aborting
    part, old = _swap_names(api, "big.bin")
    assert api.ops[-3:] == [
        ("rename", "big.bin", old),
        ("rename", part, "big.bin"),
        ("delete", old),
    ], api.ops
    assert api.files == {"big.bin": data}


# B. a cancel ends the upload.


async def _assert_ended(api, upload, offset):
    """Later calls raise 409 and send nothing; then `abort` runs. Returns what abort sent."""
    count = len(api.ops)
    with pytest.raises(ContentsError) as info:
        await upload.write(offset, b"x")
    assert info.value.status == 409
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    assert info.value.status == 409
    assert api.ops[count:] == [], api.ops
    await upload.abort()
    return api.ops[count:]


@pytest.mark.parametrize("big", [False, True])
async def test_cancel_in_the_stat_ends_the_upload_and_abort_sends_nothing(big):
    api = _SafeApi(files={"f.bin": b"old"})
    hold = api.hold("stat", "f.bin")
    upload = StreamingUpload(api, "f.bin")
    async with _Scope(api) as scope:
        if big:
            task = scope.start(upload.write(0, _data(BIG)))
        else:
            await upload.write(0, b"data")
            task = scope.start(upload.finish())
        await _started(hold)
        await _cancel(task)
        sent = await _assert_ended(api, upload, BIG if big else 4)
    assert sent == [], sent
    assert api.ops == [("stat", "f.bin")], api.ops
    assert api.files == {"f.bin": b"old"}


@pytest.mark.parametrize("existing", [True, False])
async def test_cancel_in_the_single_put_ends_the_upload_and_abort_never_deletes_the_target(
    existing,
):
    api = _SafeApi(files={"f.bin": b"old"} if existing else {})
    hold = api.hold("put", "f.bin")
    upload = StreamingUpload(api, "f.bin")
    await upload.write(0, b"data")
    async with _Scope(api) as scope:
        task = scope.start(upload.finish())
        await _started(hold)
        await _cancel(task)
        sent = await _assert_ended(api, upload, 4)
    assert sent == ([] if existing else [("delete", "f.bin")]), sent


@pytest.mark.parametrize("existing", [True, False])
async def test_cancel_in_a_chunk_of_write_ends_the_upload_and_abort_deletes_only_the_partial(
    existing,
):
    api = _SafeApi(files={"big.bin": b"old"} if existing else {})
    hold = api.hold("put", re.escape("big.bin") + r"(\.[0-9a-f]{8}\.part)?", chunk=1)
    upload = StreamingUpload(api, "big.bin")
    async with _Scope(api) as scope:
        task = scope.start(upload.write(0, _data(BIG)))
        await _started(hold)
        await _cancel(task)
        sent = await _assert_ended(api, upload, BIG)
    target = _names_part(api, "big.bin") if existing else "big.bin"
    assert sent == [("delete", target)], sent
    assert api.files.get("big.bin") == (b"old" if existing else None)


@pytest.mark.parametrize("existing", [True, False])
async def test_cancel_in_the_last_chunk_ends_the_upload_and_abort_deletes_only_the_partial(
    existing,
):
    api = _SafeApi(files={"big.bin": b"old"} if existing else {})
    hold = api.hold("put", re.escape("big.bin") + r"(\.[0-9a-f]{8}\.part)?", chunk=-1)
    upload, _ = await _upload_big(api)
    async with _Scope(api) as scope:
        task = scope.start(upload.finish())
        await _started(hold)
        await _cancel(task)
        sent = await _assert_ended(api, upload, BIG)
    target = _names_part(api, "big.bin") if existing else "big.bin"
    assert sent == [("delete", target)], sent
    assert _kinds(api, "rename") == [], api.ops
    assert api.files.get("big.bin") == (b"old" if existing else None)


# C. a done upload.


@pytest.mark.parametrize("how", ["small", "big", "kept", "cancelled"])
async def test_after_a_done_finish_write_and_finish_raise_409_and_abort_does_nothing(how):
    if how == "small":
        api = _SafeApi(files={"f.bin": b"old"})
        upload = StreamingUpload(api, "f.bin")
        await upload.write(0, b"new data")
        await upload.finish()
        offset, expected = 8, {"f.bin": b"new data"}
    elif how == "kept":
        api = _SafeApi(files={"f.bin": b"old"})
        upload = StreamingUpload(api, "f.bin", truncate=False)
        await upload.finish()
        offset, expected = 0, {"f.bin": b"old"}
    elif how == "big":
        api = _SafeApi(files={"big.bin": b"old"})
        upload, data = await _upload_big(api)
        await upload.finish()
        offset, expected = BIG, {"big.bin": data}
    else:
        api = _SafeApi(files={"big.bin": b"old"})
        hold = api.hold("rename", "big.bin")
        upload, data = await _upload_big(api)
        async with _Scope(api) as scope:
            task = scope.start(upload.finish())
            await _started(hold)
            task.cancel()
            hold.release()
            await asyncio.wait([task], timeout=2)
            await asyncio.wait_for(api.deleted.wait(), 2)
            await _ticks()
        offset, expected = BIG, {"big.bin": data}
    count = len(api.ops)
    with pytest.raises(ContentsError) as info:
        await upload.write(offset, b"x")
    assert info.value.status == 409
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    assert info.value.status == 409
    await upload.abort()
    assert api.ops[count:] == [], api.ops
    assert api.files == expected


# D. the rename back fails after the first rename failed.


@pytest.mark.parametrize("back", [404, 409, 500, 502, 0])
async def test_first_rename_failing_and_old_missing_deletes_the_part_and_raises_the_first_error(
    back,
):
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[
            _Fail("rename", "big.bin", 500),
            _Fail("rename", _old_pattern("big.bin"), back),
        ],
    )
    upload, _ = await _upload_big(api)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    part, old = _names(api, "big.bin")
    assert info.value.status == 500
    assert old not in str(info.value) and "kept" not in str(info.value)
    assert api.ops.index(("stat", old)) > api.ops.index(("rename", old, "big.bin"))
    assert ("delete", part) in api.ops, api.ops
    assert api.files == {"big.bin": b"old"}


@pytest.mark.parametrize("back", [409, 500, 0])
async def test_first_rename_and_rename_back_failing_with_the_old_present_keeps_both(back):
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[
            _Fail("rename", "big.bin", 500, applied=True),
            _Fail("rename", _old_pattern("big.bin"), back),
        ],
    )
    upload, data = await _upload_big(api)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    part, old = _names(api, "big.bin")
    assert old in str(info.value)
    assert _kinds(api, "delete") == [], api.ops
    assert api.files == {old: b"old", part: data}


async def test_first_rename_failing_and_a_failing_stat_of_the_old_keeps_both():
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[
            _Fail("rename", "big.bin", 500),
            _Fail("rename", _old_pattern("big.bin"), 500),
            _Fail("stat", _old_pattern("big.bin"), 500),
        ],
    )
    upload, data = await _upload_big(api)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    part, old = _names(api, "big.bin")
    assert old in str(info.value)
    assert _kinds(api, "delete") == [], api.ops
    assert api.files == {"big.bin": b"old", part: data}


# E. the second rename fails with any status.


@pytest.mark.parametrize("back", [409, 500, 0])
@pytest.mark.parametrize("status", [0, 500, 502, 503, 504])
async def test_second_rename_failing_and_rename_back_failing_with_the_part_there_keeps_both(
    status, back
):
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[
            _Fail("rename", _part_pattern("big.bin"), status),
            _Fail("rename", _old_pattern("big.bin"), back),
        ],
    )
    upload, data = await _upload_big(api)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    part, old = _names(api, "big.bin")
    assert old in str(info.value)
    assert _kinds(api, "delete") == [], api.ops
    assert api.files == {old: b"old", part: data}


@pytest.mark.parametrize("status", [0, 500, 502, 503, 504])
async def test_second_rename_and_rename_back_failing_with_old_part_and_path_there_keeps_both(
    status,
):
    # Someone made `big.bin` again, so the rename back finds the name taken (409).
    made_again = lambda api: api.files.update({"big.bin": b"third"})  # noqa: E731
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[_Fail("rename", _part_pattern("big.bin"), status, before=made_again)],
    )
    upload, data = await _upload_big(api)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    part, old = _names(api, "big.bin")
    assert old in str(info.value)
    assert _kinds(api, "delete") == [], api.ops
    assert api.files == {old: b"old", part: data, "big.bin": b"third"}


@pytest.mark.parametrize("status", [0, 500, 502, 503, 504])
async def test_second_rename_done_but_answered_with_any_error_finishes_the_upload(status):
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[_Fail("rename", _part_pattern("big.bin"), status, applied=True)],
    )
    upload, data = await _upload_big(api)
    await upload.finish()
    part, old = _names(api, "big.bin")
    assert ("stat", part) in api.ops and ("stat", "big.bin") in api.ops, api.ops
    assert _kinds(api, "delete") == [("delete", old)], api.ops
    assert api.files == {"big.bin": data}


@pytest.mark.parametrize("status", [0, 502, 503])
async def test_second_rename_not_done_and_rename_back_working_restores_the_old_file(status):
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[_Fail("rename", _part_pattern("big.bin"), status)],
    )
    upload, _ = await _upload_big(api)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    part, old = _names(api, "big.bin")
    assert info.value.status == status
    assert api.ops[-2:] == [("rename", old, "big.bin"), ("delete", part)], api.ops
    assert api.files == {"big.bin": b"old"}


@pytest.mark.parametrize("status", [0, 500])
async def test_first_rename_404_then_second_refused_deletes_the_part_and_raises(status):
    gone = _Fail("rename", "big.bin", 404, before=lambda api: api.files.pop("big.bin"))
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[gone, _Fail("rename", _part_pattern("big.bin"), status)],
    )
    upload, _ = await _upload_big(api)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    part = _names_part(api, "big.bin")
    assert info.value.status == status
    assert ("delete", part) in api.ops, api.ops
    assert api.files == {}


@pytest.mark.parametrize("status", [0, 500])
async def test_first_rename_404_then_second_done_but_unanswered_finishes_the_upload(status):
    gone = _Fail("rename", "big.bin", 404, before=lambda api: api.files.pop("big.bin"))
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[gone, _Fail("rename", _part_pattern("big.bin"), status, applied=True)],
    )
    upload, data = await _upload_big(api)
    await upload.finish()
    part = _names_part(api, "big.bin")
    assert ("delete", part) not in api.ops, api.ops
    assert api.files == {"big.bin": data}


# After a failed swap.


@pytest.mark.parametrize("back_fails", [False, True])
async def test_after_a_failed_swap_the_upload_is_aborted_and_a_later_abort_sends_nothing(
    back_fails,
):
    fails = [_Fail("rename", _part_pattern("big.bin"), 500)]
    if back_fails:
        fails.append(_Fail("rename", _old_pattern("big.bin"), 500))
    api = _SafeApi(files={"big.bin": b"old"}, fails=fails)
    upload, _ = await _upload_big(api)
    with pytest.raises(ContentsError):
        await upload.finish()
    assert upload.aborted
    count = len(api.ops)
    await upload.abort()
    assert api.ops[count:] == [], api.ops


async def test_a_failed_delete_of_the_part_after_the_second_rename_still_raises_the_first_error():
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[
            _Fail("rename", _part_pattern("big.bin"), 500),
            _Fail("delete", _part_pattern("big.bin"), 503),
        ],
    )
    upload, _ = await _upload_big(api)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    assert info.value.status == 500
    assert api.files["big.bin"] == b"old"


async def test_a_failed_delete_of_the_part_after_the_first_rename_still_raises_the_first_error():
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[
            _Fail("rename", "big.bin", 500),
            _Fail("delete", _part_pattern("big.bin"), 503),
        ],
    )
    upload, _ = await _upload_big(api)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    assert info.value.status == 500
    assert api.files["big.bin"] == b"old"


# F. a 200 answer that is not JSON.


@pytest.mark.parametrize("method", ["stat", "listdir"])
async def test_a_200_answer_that_is_not_json_is_a_contents_error(method):
    contents = _contents(_Http(body=b"<html>login</html>"))
    with pytest.raises(ContentsError):
        await getattr(contents, method)("dir")


# G. overlapping writes.


async def test_two_overlapping_writes_run_one_after_the_other_in_call_order():
    api = _SafeApi(files={"big.bin": b"old"})
    hold = api.hold("stat", "big.bin")
    upload = StreamingUpload(api, "big.bin")
    first, second = b"A" * (CHUNK_SIZE + 1), b"B" * (CHUNK_SIZE + 1)
    async with _Scope(api) as scope:
        one = scope.start(upload.write(0, first))
        await _started(hold)
        two = scope.start(upload.write(len(first), second))
        await _ticks()
        hold.release()
        await one
        await two
        await upload.finish()
    part, _ = _swap_names(api, "big.bin")
    assert api.ops.count(("stat", "big.bin")) == 1, api.ops
    puts = _kinds(api, "put")
    assert [op[2] for op in puts] == [1, 2, -1], api.ops
    assert {op[1] for op in puts} == {part}, api.ops
    assert api.files == {"big.bin": first + second}


# H. a stat without a size.


async def test_no_truncate_stat_without_a_size_counts_as_not_empty():
    api = _SafeApi(files={"f.bin": b"old"}, unknown_sizes={"f.bin"})
    upload = StreamingUpload(api, "f.bin", truncate=False)
    await upload.write(0, b"new data")
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    assert info.value.status == 400
    assert _kinds(api, "put", "rename", "delete") == [], api.ops
    assert api.files == {"f.bin": b"old"}


async def test_no_truncate_stat_without_a_size_and_a_declared_size_is_replaced():
    api = _SafeApi(files={"f.bin": b"old"}, unknown_sizes={"f.bin"})
    upload = StreamingUpload(api, "f.bin", truncate=False)
    await upload.write(0, b"new data")
    await _set_size(upload, 8)
    await upload.finish()
    assert api.files == {"f.bin": b"new data"}


# --- Round 3 ----------------------------------------------------------------------------------


def _drop_old_files(api):
    for name in list(api.files):
        if re.fullmatch(_old_pattern("big.bin"), name):
            del api.files[name]


@pytest.mark.parametrize("back", [0, 503])
@pytest.mark.parametrize("status", [0, 500])
async def test_rename_back_done_but_unanswered_deletes_the_part_and_raises_the_first_error(
    status, back
):
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[
            _Fail("rename", _part_pattern("big.bin"), status),
            _Fail("rename", _old_pattern("big.bin"), back, applied=True),
        ],
    )
    upload, _ = await _upload_big(api)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    part, old = _names(api, "big.bin")
    assert info.value.status == status
    assert old not in str(info.value) and "kept" not in str(info.value)
    assert ("delete", part) in api.ops, api.ops
    assert api.files == {"big.bin": b"old"}


async def test_old_and_path_both_missing_after_a_failed_rename_back_keeps_the_part_and_names_old():
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[
            _Fail("rename", _part_pattern("big.bin"), 500),
            _Fail("rename", _old_pattern("big.bin"), 500, before=_drop_old_files),
        ],
    )
    upload, data = await _upload_big(api)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    part, old = _names(api, "big.bin")
    assert old in str(info.value)
    assert _kinds(api, "delete") == [], api.ops
    assert api.files == {part: data}


async def test_a_failed_stat_of_the_path_after_the_second_rename_keeps_both_and_names_the_old():
    def renamed(api):
        return any(op[0] == "rename" for op in api.ops)

    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[
            _Fail("rename", _part_pattern("big.bin"), 0, applied=True),
            _Fail("stat", "big.bin", 500, when=renamed),
        ],
    )
    upload, data = await _upload_big(api)
    with pytest.raises(ContentsError) as info:
        await upload.finish()
    _, old = _names(api, "big.bin")
    assert old in str(info.value)
    assert _kinds(api, "delete") == [], api.ops
    assert api.files == {"big.bin": data, old: b"old"}


# Guards.


@pytest.mark.parametrize("size", [8, BIG])
async def test_abort_after_a_done_finish_on_a_missing_target_keeps_the_saved_file(size):
    api = _SafeApi()
    data = _data(size)
    upload = StreamingUpload(api, "new.bin")
    await upload.write(0, data)
    await upload.finish()
    count = len(api.ops)
    await upload.abort()
    assert api.ops[count:] == [], api.ops
    assert api.files == {"new.bin": data}


async def test_a_cancel_of_finish_during_the_renames_is_raised_after_they_end():
    api = _SafeApi(files={"big.bin": b"old"})
    hold = api.hold("rename", "big.bin")
    upload, data = await _upload_big(api)
    async with _Scope(api) as scope:
        task = scope.start(upload.finish())
        await _started(hold)
        task.cancel()
        await _ticks()
        assert not task.done()
        task.cancel()
        await _ticks()
        assert not task.done()
        hold.release()
        await asyncio.wait([task], timeout=2)
    assert task.cancelled()
    part, old = _swap_names(api, "big.bin")
    assert api.ops[-3:] == [
        ("rename", "big.bin", old),
        ("rename", part, "big.bin"),
        ("delete", old),
    ], api.ops
    assert api.files == {"big.bin": data}


async def test_a_cancelled_finish_whose_swap_fails_logs_one_warning(caplog):
    api = _SafeApi(
        files={"big.bin": b"old"},
        fails=[_Fail("rename", _part_pattern("big.bin"), 500)],
    )
    hold = api.hold("rename", "big.bin")
    upload, _ = await _upload_big(api)
    with caplog.at_level(logging.WARNING):
        async with _Scope(api) as scope:
            task = scope.start(upload.finish())
            await _started(hold)
            task.cancel()
            hold.release()
            await asyncio.wait([task], timeout=2)
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert task.cancelled()
    assert len(warnings) == 1, [record.getMessage() for record in warnings]
    assert "500" in warnings[0].getMessage()
    assert api.files == {"big.bin": b"old"}


@pytest.mark.parametrize("step", ["first", "second"])
async def test_ending_the_swap_task_itself_leaves_the_path_whole(step):
    api = _SafeApi(files={"big.bin": b"old"})
    hold = api.hold("rename", "big.bin" if step == "first" else _part_pattern("big.bin"))
    upload, data = await _upload_big(api)
    async with _Scope(api) as scope:
        finishing = scope.start(upload.finish())
        await _started(hold)
        swaps = [
            task
            for task in asyncio.all_tasks()
            if task.get_coro().__qualname__.endswith("StreamingUpload._swap")
        ]
        assert len(swaps) == 1
        swaps[0].cancel()
        await _error_of(finishing)
    assert api.files in ({"big.bin": b"old"}, {"big.bin": data}), api.files


@pytest.mark.parametrize("body", [b"[1]", b'"text"', b"3", b"null"])
@pytest.mark.parametrize("method", ["stat", "listdir"])
async def test_a_200_answer_that_is_json_but_not_an_object_is_a_contents_error(method, body):
    contents = _contents(_Http(body=body))
    with pytest.raises(ContentsError):
        await getattr(contents, method)("dir")
