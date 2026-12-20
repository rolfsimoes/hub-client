"""The limit on silence in hubclient.http: a server that gives no sign ends the request."""

import asyncio
import inspect
import time

import pytest

from hubclient import server
from hubclient.http import HttpClient

from .helpers import FakeWriter

pytestmark = pytest.mark.unit

LIMIT = 0.2
LENGTH_HEAD = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n"
CHUNKED_HEAD = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
LENGTH_ANSWER = LENGTH_HEAD + b"0123456789"
CHUNKED_ANSWER = CHUNKED_HEAD + b"5\r\nhello\r\n0\r\n\r\n"
SILENT_AFTER = {
    "nothing": b"",
    "part of the head": b"HTTP/1.1 200 OK\r\nContent-",
    "part of a body with a length": LENGTH_HEAD + b"abc",
    "part of a chunk": CHUNKED_HEAD + b"a\r\nabc",
    "a chunk": CHUNKED_HEAD + b"3\r\nabc\r\n",
}
EARLY = ("nothing", "part of the head")


class FakeTransport:
    def __init__(self):
        self.aborted = False

    def abort(self):
        self.aborted = True


class Writer(FakeWriter):
    def __init__(self):
        super().__init__()
        self.transport = FakeTransport()


class StallingWriter(Writer):
    """Takes `room` bytes, then `drain` never returns, as a server that stopped reading."""

    def __init__(self, room):
        super().__init__()
        self._room = room
        self._total = 0

    def write(self, data):
        super().write(data)
        self._total += len(data)

    async def drain(self):
        if self._total > self._room:
            await asyncio.Event().wait()


class SlowWriter(Writer):
    """Takes 64 KiB in 50 ms: it never stops, but a long body takes long."""

    def __init__(self):
        super().__init__()
        self._fresh = 0

    def write(self, data):
        super().write(data)
        self._fresh += len(data)

    async def drain(self):
        wait, self._fresh = 0.05 * self._fresh / 65536, 0
        await asyncio.sleep(wait)


def client_for(reader, writer, idle_limit=LIMIT):
    class Transport:
        async def open_tls(self, url):
            return reader, writer

    return HttpClient(transport=Transport(), idle_limit=idle_limit)


async def feed_later(reader, steps):
    """Feed `(delay, data)` steps in order."""
    for delay, data in steps:
        await asyncio.sleep(delay)
        reader.feed_data(data)


async def feed_slowly(reader, data, gap=0.02):
    """One byte at a time: never silent for long, but slower in all than the limit."""
    for index in range(len(data)):
        await asyncio.sleep(gap)
        reader.feed_data(data[index : index + 1])


def bounded(call, seconds=5):
    """A bound that is not the limit of the client: its error has no text."""
    return asyncio.wait_for(call, seconds)


async def read_all(stream):
    body = b""
    while piece := await stream.read(4):
        body += piece
    return body


def test_idle_limit_is_a_keyword_that_is_none_and_the_option_says_60_seconds():
    from hubclient.settings import settings

    parameter = inspect.signature(HttpClient).parameters["idle_limit"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is None
    assert settings.get("requests.answer_timeout") == 60.0


@pytest.mark.parametrize("silent_after", SILENT_AFTER)
async def test_a_request_ends_when_the_server_goes_silent(silent_after):
    reader = asyncio.StreamReader()
    reader.feed_data(SILENT_AFTER[silent_after])
    writer = Writer()
    start = time.monotonic()
    with pytest.raises(TimeoutError, match=r"^no answer in 0\.2 seconds$"):
        await bounded(client_for(reader, writer).request("GET", "https://host.test/"))
    assert time.monotonic() - start < 3
    assert writer.closed
    assert writer.transport.aborted


@pytest.mark.parametrize("silent_after", SILENT_AFTER)
async def test_a_stream_ends_when_the_server_goes_silent(silent_after):
    reader = asyncio.StreamReader()
    reader.feed_data(SILENT_AFTER[silent_after])
    writer = Writer()
    client = client_for(reader, writer)
    start = time.monotonic()
    with pytest.raises(TimeoutError, match=r"^no answer in 0\.2 seconds$"):
        stream = await bounded(client.open_response("GET", "https://host.test/"))
        assert silent_after not in EARLY
        await bounded(read_all(stream))
    assert time.monotonic() - start < 3
    assert writer.closed
    assert writer.transport.aborted


async def test_a_stream_can_be_closed_after_its_error():
    reader = asyncio.StreamReader()
    reader.feed_data(LENGTH_HEAD + b"abc")
    client = client_for(reader, Writer())
    stream = await client.open_response("GET", "https://host.test/")
    with pytest.raises(TimeoutError):
        await bounded(read_all(stream))
    await stream.close()


async def test_the_error_text_shows_the_limit_in_short_form():
    reader = asyncio.StreamReader()
    with pytest.raises(TimeoutError, match=r"^no answer in 0\.25 seconds$"):
        await bounded(client_for(reader, Writer(), 0.25).request("GET", "https://host.test/"))


@pytest.mark.parametrize("answer", [LENGTH_ANSWER, CHUNKED_ANSWER], ids=["length", "chunked"])
async def test_a_request_with_progress_is_not_cut_when_it_takes_longer_than_the_limit(answer):
    reader = asyncio.StreamReader()
    feeder = asyncio.ensure_future(feed_slowly(reader, answer))
    start = time.monotonic()
    response = await bounded(client_for(reader, Writer()).request("GET", "https://host.test/"))
    assert response.status == 200
    assert response.body in (b"0123456789", b"hello")
    assert time.monotonic() - start > LIMIT
    await feeder


@pytest.mark.parametrize("answer", [LENGTH_ANSWER, CHUNKED_ANSWER], ids=["length", "chunked"])
async def test_a_stream_with_progress_is_not_cut_when_it_takes_longer_than_the_limit(answer):
    reader = asyncio.StreamReader()
    feeder = asyncio.ensure_future(feed_slowly(reader, answer))
    start = time.monotonic()
    client = client_for(reader, Writer())
    stream = await bounded(client.open_response("GET", "https://host.test/"))
    body = await bounded(read_all(stream))
    assert body in (b"0123456789", b"hello")
    assert time.monotonic() - start > LIMIT
    await feeder


async def test_an_upload_with_progress_is_not_cut_when_it_takes_longer_than_the_limit():
    reader = asyncio.StreamReader()
    reader.feed_data(b"HTTP/1.1 204 No Content\r\n\r\n")
    writer = SlowWriter()
    body = b"x" * (512 * 1024)
    start = time.monotonic()
    response = await bounded(
        client_for(reader, writer, 0.3).request("PUT", "https://host.test/", body=body)
    )
    assert response.status == 204
    assert time.monotonic() - start > 0.3
    assert b"".join(writer.sent).endswith(body)


async def test_a_server_that_stops_reading_a_large_body_ends_the_request():
    reader = asyncio.StreamReader()
    writer = StallingWriter(room=128 * 1024)
    body = b"x" * (1024 * 1024)
    start = time.monotonic()
    with pytest.raises(TimeoutError, match=r"^no answer in 0\.2 seconds$"):
        await bounded(client_for(reader, writer).request("PUT", "https://host.test/", body=body))
    # The allowance for the first byte of the answer does not apply while the body goes out.
    assert time.monotonic() - start < 3
    assert writer.closed
    assert writer.transport.aborted


async def test_the_first_byte_of_the_answer_gets_a_second_for_each_16_kib_of_the_body():
    reader = asyncio.StreamReader()
    feeder = asyncio.ensure_future(feed_later(reader, [(0.6, b"HTTP/1.1 204 No Content\r\n\r\n")]))
    body = b"x" * (64 * 1024)
    response = await bounded(
        client_for(reader, Writer()).request("PUT", "https://host.test/", body=body)
    )
    assert response.status == 204
    await feeder


async def test_a_late_answer_to_a_request_without_a_body_is_too_late():
    reader = asyncio.StreamReader()
    feeder = asyncio.ensure_future(feed_later(reader, [(0.6, b"HTTP/1.1 204 No Content\r\n\r\n")]))
    with pytest.raises(TimeoutError, match=r"^no answer in 0\.2 seconds$"):
        await bounded(client_for(reader, Writer()).request("GET", "https://host.test/"))
    feeder.cancel()


async def test_the_allowance_for_the_body_ends_with_the_first_byte_of_the_answer():
    reader = asyncio.StreamReader()
    feeder = asyncio.ensure_future(feed_later(reader, [(0.5, b"HTTP/1.1 2")]))
    body = b"x" * (32 * 1024)
    start = time.monotonic()
    with pytest.raises(TimeoutError, match=r"^no answer in 0\.2 seconds$"):
        await bounded(
            client_for(reader, Writer()).request("PUT", "https://host.test/", body=body), 8
        )
    # The allowance is 2 s. After the first byte at 0.5 s, only the limit is left.
    assert time.monotonic() - start < 2.0
    await feeder


async def test_a_hub_call_tries_again_after_a_silent_connection():
    silent = asyncio.StreamReader()
    answering = asyncio.StreamReader()
    answering.feed_data(b'HTTP/1.1 200 OK\r\nContent-Length: 17\r\n\r\n{"name": "alice"}')
    readers = [silent, answering]

    class Transport:
        async def open_tls(self, url):
            return readers.pop(0), Writer()

    http = HttpClient(transport=Transport(), idle_limit=LIMIT)
    valid = await bounded(
        server.token_valid(http, "https://host.test/user/alice/", "secret", pause=0.01, tries=2)
    )
    assert valid is True


async def test_a_hub_call_without_tries_left_gives_the_timeout():
    with pytest.raises(TimeoutError, match=r"^no answer in 0\.2 seconds$"):
        await bounded(
            server.token_valid(
                client_for(asyncio.StreamReader(), Writer()),
                "https://host.test/user/alice/",
                "secret",
                pause=0.01,
                tries=1,
            )
        )


async def test_a_pause_of_the_caller_between_two_reads_does_not_count():
    reader, writer = asyncio.StreamReader(), Writer()
    reader.feed_data(LENGTH_HEAD + b"01234")
    stream = await client_for(reader, writer).open_response("GET", "https://hub.example.org/")
    assert await stream.read(5) == b"01234"

    await asyncio.sleep(LIMIT * 2)

    reader.feed_data(b"56789")
    assert await bounded(stream.read(5)) == b"56789"
    assert not writer.transport.aborted


async def test_a_cancelled_read_drops_the_connection():
    reader, writer = asyncio.StreamReader(), Writer()
    reader.feed_data(LENGTH_HEAD)
    stream = await client_for(reader, writer, 60).open_response("GET", "https://hub.example.org/")
    reading = asyncio.ensure_future(stream.read(5))
    await asyncio.sleep(0)

    reading.cancel()

    with pytest.raises(asyncio.CancelledError):
        await reading
    assert writer.transport.aborted
