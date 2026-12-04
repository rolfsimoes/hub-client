import pytest

from hubclient import http as http_module
from hubclient.http import HttpClient, read_response

from .helpers import FakeReader, FakeWriter

pytestmark = pytest.mark.unit


def response_reader(head, body=b"", chunks=None):
    payload = head + b"\r\n\r\n" + body
    return FakeReader(chunks if chunks is not None else [payload])


def recording_client(reader, writer=None):
    writer = writer or FakeWriter()
    calls = []

    class Transport:
        async def open_tls(self, url):
            calls.append(url)
            return reader, writer

    return HttpClient(transport=Transport()), calls, writer


async def test_http_parses_numeric_status_from_status_line():
    response = await read_response(response_reader(b"HTTP/1.1 204 No Content"))
    assert response.status == 204


async def test_http_rejects_status_line_without_status_code():
    with pytest.raises(RuntimeError, match="invalid HTTP status"):
        await read_response(response_reader(b"HTTP/1.1"))


async def test_http_rejects_nonnumeric_status_code():
    with pytest.raises(RuntimeError, match="invalid HTTP status"):
        await read_response(response_reader(b"HTTP/1.1 OK Fine"))


async def test_http_normalizes_header_names_to_lowercase():
    response = await read_response(response_reader(b"HTTP/1.1 200 OK\r\nX-MiXeD-CaSe: value"))
    assert response.headers == {"x-mixed-case": "value"}


async def test_http_preserves_duplicate_set_cookie_headers_in_order():
    response = await read_response(
        response_reader(b"HTTP/1.1 200 OK\r\nSet-Cookie: a=1\r\nset-cookie: b=2")
    )
    assert response.headers["set-cookie"] == ["a=1", "b=2"]


async def test_http_uses_last_value_for_duplicate_regular_header():
    response = await read_response(
        response_reader(b"HTTP/1.1 200 OK\r\nX-Test: first\r\nX-Test: last")
    )
    assert response.headers["x-test"] == "last"


async def test_http_open_response_reads_and_drops_each_chunk():
    client, _calls, writer = recording_client(
        response_reader(b"HTTP/1.1 200 OK\r\nContent-Length: 6", b"abcdef")
    )
    stream = await client.open_response("GET", "https://jupyter.example/files/a")
    assert await stream.read(2) == b"ab"
    assert stream._pending == bytearray()
    assert await stream.read(4) == b"cdef"
    assert await stream.read(1) == b""
    await stream.close()
    assert writer.closed


async def test_http_reads_exact_content_length_body():
    response = await read_response(
        response_reader(b"HTTP/1.1 200 OK\r\nContent-Length: 4", b"body")
    )
    assert response.body == b"body"


async def test_http_rejects_eof_before_declared_body_length():
    reader = response_reader(b"HTTP/1.1 200 OK\r\nContent-Length: 4", b"ab")
    with pytest.raises(ConnectionError, match="connection closed"):
        await read_response(reader)


async def test_http_accepts_header_at_size_limit():
    fixed = b"HTTP/1.1 200 OK\r\nX: \r\n\r\n"
    padding = b"a" * (65536 - len(fixed))
    payload = b"HTTP/1.1 200 OK\r\nX: " + padding + b"\r\n\r\n"
    response = await read_response(FakeReader([payload]))
    assert response.status == 200


async def test_http_rejects_header_larger_than_size_limit():
    with pytest.raises(RuntimeError, match="HTTP header is too large"):
        await read_response(FakeReader([b"x" * 65537]))


async def test_http_rejects_malformed_header_without_colon():
    with pytest.raises(RuntimeError, match="invalid HTTP header"):
        await read_response(response_reader(b"HTTP/1.1 200 OK\r\nBroken"))


async def test_http_accepts_zero_content_length():
    response = await read_response(response_reader(b"HTTP/1.1 200 OK\r\nContent-Length: 0"))
    assert response.body == b""


async def test_http_rejects_nonnumeric_content_length():
    with pytest.raises(RuntimeError, match="invalid Content-Length"):
        await read_response(response_reader(b"HTTP/1.1 200 OK\r\nContent-Length: nope"))


async def test_http_rejects_negative_content_length():
    with pytest.raises(RuntimeError, match="invalid Content-Length"):
        await read_response(response_reader(b"HTTP/1.1 200 OK\r\nContent-Length: -1"))


async def test_http_rejects_unsupported_transfer_encoding():
    with pytest.raises(RuntimeError, match="unsupported Transfer-Encoding"):
        await read_response(response_reader(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked"))


async def test_http_truncates_buffered_data_to_content_length():
    response = await read_response(
        response_reader(b"HTTP/1.1 200 OK\r\nContent-Length: 3", b"abcEXTRA")
    )
    assert response.body == b"abc"


async def test_http_request_writes_requested_method():
    reader = response_reader(b"HTTP/1.1 204 No Content")
    client, _, writer = recording_client(reader)
    await client.request("DELETE", "https://example.test/item")
    assert writer.sent[0].startswith(b"DELETE /item HTTP/1.1\r\n")


async def test_http_request_uses_root_path_when_url_has_no_path():
    reader = response_reader(b"HTTP/1.1 204 No Content")
    client, _, writer = recording_client(reader)
    await client.request("GET", "https://example.test")
    assert writer.sent[0].startswith(b"GET / HTTP/1.1\r\n")


async def test_http_request_includes_query_in_request_target():
    reader = response_reader(b"HTTP/1.1 204 No Content")
    client, _, writer = recording_client(reader)
    await client.request("GET", "https://example.test/search?q=one%20two&limit=2")
    assert writer.sent[0].startswith(b"GET /search?q=one%20two&limit=2 HTTP/1.1\r\n")


async def test_http_request_writes_host_header():
    reader = response_reader(b"HTTP/1.1 204 No Content")
    client, _, writer = recording_client(reader)
    await client.request("GET", "https://example.test/path")
    assert b"\r\nHost: example.test\r\n" in writer.sent[0]


async def test_http_request_writes_custom_headers():
    reader = response_reader(b"HTTP/1.1 204 No Content")
    client, _, writer = recording_client(reader)
    await client.request("GET", "https://example.test", {"X-Test": "yes"})
    assert b"\r\nX-Test: yes\r\n" in writer.sent[0]


async def test_http_request_writes_body_and_computed_content_length():
    reader = response_reader(b"HTTP/1.1 204 No Content")
    client, _, writer = recording_client(reader)
    await client.request("POST", "https://example.test", body=b"payload")
    assert b"\r\nContent-Length: 7\r\n" in writer.sent[0]
    assert writer.sent[0].endswith(b"\r\npayload")


async def test_http_request_preserves_explicit_content_length_header():
    reader = response_reader(b"HTTP/1.1 204 No Content")
    client, _, writer = recording_client(reader)
    await client.request(
        "POST",
        "https://example.test",
        {"Content-Length": "custom"},
        b"body",
    )
    assert writer.sent[0].count(b"Content-Length:") == 1
    assert b"Content-Length: custom" in writer.sent[0]


async def test_http_request_omits_content_length_for_empty_body():
    reader = response_reader(b"HTTP/1.1 204 No Content")
    client, _, writer = recording_client(reader)
    await client.request("POST", "https://example.test", body=b"")
    assert b"Content-Length" not in writer.sent[0]


async def test_http_request_closes_writer_after_success_and_parse_failure():
    good_reader = response_reader(b"HTTP/1.1 204 No Content")
    good_client, good_calls, good_writer = recording_client(good_reader)
    assert (await good_client.request("GET", "https://example.test")).status == 204

    bad_reader = response_reader(b"HTTP/1.1 invalid")
    bad_client, bad_calls, bad_writer = recording_client(bad_reader)
    with pytest.raises(RuntimeError):
        await bad_client.request("GET", "https://example.test/failure")

    assert good_calls == ["https://example.test"]
    assert bad_calls == ["https://example.test/failure"]
    assert good_writer.closed is True
    assert bad_writer.closed is True


# --- http owns serialising a request head; websocket calls it ---


def test_format_request_head_serialises_line_headers_and_blank_line():
    head = http_module.format_request_head(
        "POST", "https://example.test/base/api?x=1", {"Host": "example.test", "A": "b"}
    )
    assert head == b"POST /base/api?x=1 HTTP/1.1\r\nHost: example.test\r\nA: b\r\n\r\n"


def test_format_request_head_defaults_the_target_to_root():
    assert http_module.format_request_head("GET", "https://example.test", {}) == (
        b"GET / HTTP/1.1\r\n\r\n"
    )


async def test_http_request_serialises_its_head_through_format_request_head(monkeypatch):
    seen = []
    real = http_module.format_request_head

    def spy(method, url, headers):
        seen.append((method, url))
        return real(method, url, headers)

    monkeypatch.setattr(http_module, "format_request_head", spy)
    client, _, _ = recording_client(response_reader(b"HTTP/1.1 204 No Content"))
    await client.request("GET", "https://example.test/path")
    assert seen == [("GET", "https://example.test/path")]


def test_http_client_gets_its_default_transport_from_transport(monkeypatch):
    sentinel = object()
    calls = []

    def fake(given, socks_host, socks_port):
        calls.append((given, socks_host, socks_port))
        return sentinel

    monkeypatch.setattr(http_module, "ensure_transport", fake)
    client = HttpClient("proxy.test", 1080)
    assert client.transport is sentinel
    assert calls == [(None, "proxy.test", 1080)]


def test_http_status_error_carries_status_and_message():
    error = http_module.HttpStatusError(403, "forbidden")
    assert isinstance(error, RuntimeError)
    assert error.status == 403
    assert str(error) == "forbidden"
