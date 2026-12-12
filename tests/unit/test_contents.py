"""Contents upload planning: chunk shape and sequential streaming."""

import stat

import pytest

from hubclient.contents import (
    CHUNK_SIZE,
    ContentsError,
    FileAttrs,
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

    def __init__(self, fail_put=1, status=403):
        self.files = {"f.bin": b"existing"}
        self.ops = []
        self.puts = 0
        self.fail_put = fail_put
        self.status = status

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
    api = _FailingApi(fail_put=1, status=413)
    upload = StreamingUpload(api, "f.bin")
    with pytest.raises(ContentsError):
        await upload.write(0, b"x" * (CHUNK_SIZE + 1))
    assert api.ops == [("put", "f.bin", 1)], api.ops
    assert api.files == {"f.bin": b"existing"}
    assert upload.aborted


async def test_refused_second_chunk_after_a_success_sends_one_delete():
    api = _FailingApi(fail_put=2, status=403)
    upload = StreamingUpload(api, "f.bin")
    await upload.write(0, b"x" * (CHUNK_SIZE + 1))
    with pytest.raises(ContentsError):
        await upload.write(CHUNK_SIZE + 1, b"y" * CHUNK_SIZE)
    assert api.ops.count(("delete", "f.bin")) == 1, api.ops
    assert upload.aborted


@pytest.mark.parametrize("status", [500, 0])
async def test_first_put_failing_with_5xx_or_network_error_sends_one_delete(status):
    api = _FailingApi(fail_put=1, status=status)
    upload = StreamingUpload(api, "f.bin")
    await upload.write(0, b"hello")
    with pytest.raises(ContentsError):
        await upload.finish()
    assert api.ops == [("put", "f.bin", None), ("delete", "f.bin")], api.ops


async def test_after_a_refused_first_put_the_upload_stays_aborted_and_quiet():
    api = _FailingApi(fail_put=1, status=403)
    upload = StreamingUpload(api, "f.bin")
    with pytest.raises(ContentsError):
        await upload.write(0, b"x" * (CHUNK_SIZE + 1))
    await upload.abort()
    with pytest.raises(ContentsError):
        await upload.write(CHUNK_SIZE + 1, b"z")
    with pytest.raises(ContentsError):
        await upload.finish()
    assert api.ops == [("put", "f.bin", 1)], api.ops
