"""`Transfer-Encoding: chunked` in hubclient.http."""

import asyncio

import pytest

from hubclient.http import HttpClient, read_response

from .helpers import FakeWriter

pytestmark = pytest.mark.unit

HEAD = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"


def stream_reader(*pieces, eof=True):
    """A real asyncio reader, fed with the given pieces at once."""
    reader = asyncio.StreamReader()
    for piece in pieces:
        reader.feed_data(piece)
    if eof:
        reader.feed_eof()
    return reader


async def feed_slowly(reader, data, size):
    """Feed `data` in pieces of `size` bytes, giving the reader a turn after each."""
    for start in range(0, len(data), size):
        reader.feed_data(data[start : start + size])
        await asyncio.sleep(0)
    reader.feed_eof()


def client_for(reader):
    writer = FakeWriter()

    class Transport:
        async def open_tls(self, url):
            return reader, writer

    return HttpClient(transport=Transport()), writer


async def read_all(stream):
    parts = []
    while piece := await stream.read(4):
        assert len(piece) <= 4
        parts.append(piece)
    return b"".join(parts)


# --- request: the whole body ---


async def test_request_decodes_a_chunked_body():
    reader = stream_reader(HEAD + b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n")
    client, _ = client_for(reader)

    response = await client.request("GET", "https://example.test/x")

    assert response.status == 200
    assert response.body == b"hello world"


async def test_read_response_decodes_a_chunked_body():
    response = await read_response(stream_reader(HEAD + b"3\r\nabc\r\n0\r\n\r\n"))

    assert response.body == b"abc"


async def test_chunk_sizes_are_hexadecimal_in_any_case():
    body = b"x" * 26
    wire = HEAD + b"A\r\n" + body[:10] + b"\r\n1a\r\n" + body + b"\r\n0\r\n\r\n"
    response = await read_response(stream_reader(wire))

    assert response.body == body[:10] + body


async def test_empty_chunked_body():
    response = await read_response(stream_reader(HEAD + b"0\r\n\r\n"))

    assert response.body == b""


async def test_chunk_extension_is_ignored():
    response = await read_response(stream_reader(HEAD + b"5;x=y\r\nhello\r\n0;done\r\n\r\n"))

    assert response.body == b"hello"


async def test_trailers_are_consumed_and_nothing_more():
    reader = stream_reader(HEAD + b"2\r\nok\r\n0\r\nX-Sum: 1\r\nX-Other: 2\r\n\r\nEXTRA")

    response = await read_response(reader)

    assert response.body == b"ok"
    assert await reader.read(100) == b"EXTRA"


async def test_chunk_data_may_hold_crlf():
    response = await read_response(stream_reader(HEAD + b"4\r\n\r\n\r\n\r\n0\r\n\r\n"))

    assert response.body == b"\r\n\r\n"


@pytest.mark.parametrize("size", [1, 2, 3, 7])
async def test_body_split_across_many_small_reads(size):
    wire = HEAD + b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"
    reader = stream_reader(eof=False)
    feeder = asyncio.create_task(feed_slowly(reader, wire, size))

    response = await read_response(reader)
    await feeder

    assert response.body == b"hello world"


async def test_request_through_a_split_head_and_body():
    reader = stream_reader(eof=False)
    client, _ = client_for(reader)
    wire = HEAD + b"4\r\nabcd\r\n0\r\n\r\n"
    feeder = asyncio.create_task(feed_slowly(reader, wire, 5))

    response = await client.request("GET", "https://example.test/x")
    await feeder

    assert response.body == b"abcd"


@pytest.mark.parametrize("size_line", [b"zz", b"-1", b"", b"5 5", b"0x5"])
async def test_bad_chunk_size_raises(size_line):
    with pytest.raises(RuntimeError, match="(?i)chunk"):
        await read_response(stream_reader(HEAD + size_line + b"\r\nhello\r\n0\r\n\r\n"))


async def test_missing_crlf_after_chunk_data_raises():
    with pytest.raises(RuntimeError, match="(?i)chunk"):
        await read_response(stream_reader(HEAD + b"5\r\nhelloXX0\r\n\r\n"))


async def test_eof_inside_a_chunk_is_a_closed_connection():
    with pytest.raises(ConnectionError, match="connection closed"):
        await read_response(stream_reader(HEAD + b"9\r\nhello"))


async def test_eof_before_the_last_chunk_is_a_closed_connection():
    with pytest.raises(ConnectionError, match="connection closed"):
        await read_response(stream_reader(HEAD + b"5\r\nhello\r\n"))


async def test_request_closes_the_writer_after_a_bad_chunk():
    client, writer = client_for(stream_reader(HEAD + b"zz\r\n"))

    with pytest.raises(RuntimeError):
        await client.request("GET", "https://example.test/x")

    assert writer.closed


# --- other codings stay refused ---


@pytest.mark.parametrize("coding", ["gzip", "chunked, gzip", "gzip, chunked", "deflate"])
async def test_other_transfer_codings_are_refused(coding):
    head = f"HTTP/1.1 200 OK\r\nTransfer-Encoding: {coding}\r\n\r\n".encode()

    with pytest.raises(RuntimeError, match="unsupported Transfer-Encoding"):
        await read_response(stream_reader(head + b"3\r\nabc\r\n0\r\n\r\n"))


async def test_chunked_is_accepted_in_any_case():
    head = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: Chunked\r\n\r\n"

    response = await read_response(stream_reader(head + b"3\r\nabc\r\n0\r\n\r\n"))

    assert response.body == b"abc"


# --- open_response and BodyStream.read ---


async def test_open_response_reads_chunked_pieces():
    reader = stream_reader(HEAD + b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n")
    client, writer = client_for(reader)

    stream = await client.open_response("GET", "https://example.test/x")

    assert stream.status == 200
    assert await read_all(stream) == b"hello world"
    assert await stream.read(4) == b""
    await stream.close()
    assert writer.closed


async def test_stream_read_crosses_chunk_borders():
    reader = stream_reader(HEAD + b"2\r\nab\r\n2\r\ncd\r\n3\r\nefg\r\n0\r\n\r\n")
    client, _ = client_for(reader)
    stream = await client.open_response("GET", "https://example.test/x")

    pieces = []
    while piece := await stream.read(3):
        assert 0 < len(piece) <= 3
        pieces.append(piece)

    assert b"".join(pieces) == b"abcdefg"


async def test_stream_read_waits_for_data_that_arrives_later():
    reader = stream_reader(HEAD, eof=False)
    client, _ = client_for(reader)
    stream = await client.open_response("GET", "https://example.test/x")

    task = asyncio.create_task(stream.read(100))
    await asyncio.sleep(0.01)
    assert not task.done()
    reader.feed_data(b"3\r\nabc\r\n")
    first = await asyncio.wait_for(task, 2)
    assert first.startswith(b"a")
    reader.feed_data(b"0\r\n\r\n")
    reader.feed_eof()
    rest = b""
    while piece := await stream.read(100):
        rest += piece

    assert first + rest == b"abc"


@pytest.mark.parametrize("size", [1, 2, 5])
async def test_stream_with_slow_feed_and_extensions(size):
    wire = HEAD + b"4;a=b\r\nabcd\r\n3\r\nefg\r\n0\r\nT: 1\r\n\r\n"
    reader = stream_reader(eof=False)
    client, _ = client_for(reader)
    feeder = asyncio.create_task(feed_slowly(reader, wire, size))
    stream = await client.open_response("GET", "https://example.test/x")

    assert await read_all(stream) == b"abcdefg"
    await feeder


async def test_stream_with_a_bad_chunk_size_raises():
    client, _ = client_for(stream_reader(HEAD + b"qq\r\nabc\r\n"))
    stream = await client.open_response("GET", "https://example.test/x")

    with pytest.raises(RuntimeError, match="(?i)chunk"):
        await stream.read(10)


async def test_stream_stops_after_the_last_chunk_without_waiting():
    reader = stream_reader(HEAD + b"1\r\na\r\n0\r\n\r\n", eof=False)
    client, _ = client_for(reader)
    stream = await client.open_response("GET", "https://example.test/x")

    assert await asyncio.wait_for(read_all(stream), 2) == b"a"


async def test_open_response_refuses_other_codings():
    head = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip\r\n\r\n"
    client, writer = client_for(stream_reader(head))

    with pytest.raises(RuntimeError, match="unsupported Transfer-Encoding"):
        await client.open_response("GET", "https://example.test/x")

    assert writer.closed


# --- Content-Length is unchanged ---


async def test_content_length_body_is_unchanged():
    head = b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n"

    response = await read_response(stream_reader(head + b"body"))

    assert response.body == b"body"


async def test_content_length_stream_is_unchanged():
    head = b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\n"
    client, _ = client_for(stream_reader(head + b"abcdef"))
    stream = await client.open_response("GET", "https://example.test/x")

    assert await stream.read(2) == b"ab"
    assert await stream.read(10) == b"cdef"
    assert await stream.read(1) == b""
