import struct

import pytest

from hubclient import transport

from .helpers import FakeReader, FakeWriter

pytestmark = pytest.mark.unit


class EncodedHost:
    def __init__(self, size):
        self.payload = b"h" * size

    def encode(self, encoding):
        assert encoding == "idna"
        return self.payload


def successful_socks_chunks(address_type=1, address=None, port=b"\x00\x00"):
    if address is None:
        address = {
            1: b"\x7f\x00\x00\x01",
            3: b"bound.test",
            4: bytes(range(16)),
        }[address_type]
    encoded_address = bytes([len(address)]) + address if address_type == 3 else address
    return [b"\x05\x00", bytes([5, 0, 0, address_type]), encoded_address, port]


def install_proxy(monkeypatch, chunks):
    reader = FakeReader(chunks)
    writer = FakeWriter()
    calls = []

    async def open_connection(host, port):
        calls.append((host, port))
        return reader, writer

    monkeypatch.setattr(transport.asyncio, "open_connection", open_connection)
    return reader, writer, calls


async def assert_reply_error(monkeypatch, code):
    reader, writer, _ = install_proxy(monkeypatch, [b"\x05\x00", bytes([5, code, 0, 1])])
    with pytest.raises(RuntimeError, match=rf"code {code}"):
        await transport.socks5_connect("proxy.test", 1080, "target.test", 443)
    return writer


async def test_socks_sends_no_auth_negotiation(monkeypatch):
    reader, writer, calls = install_proxy(monkeypatch, successful_socks_chunks())
    result_reader, result_writer = await transport.socks5_connect(
        "proxy.test", 1080, "target.test", 443, timeout=2.5
    )
    assert (result_reader, result_writer) == (reader, writer)
    assert calls == [("proxy.test", 1080)]
    assert writer.sent[0] == b"\x05\x01\x00"


async def test_socks_rejects_negotiation_reply_with_wrong_version(monkeypatch):
    install_proxy(monkeypatch, [b"\x04\x00"])
    with pytest.raises(RuntimeError, match="response version"):
        await transport.socks5_connect("proxy.test", 1080, "target.test", 443)


async def test_socks_rejects_unsupported_authentication_method(monkeypatch):
    install_proxy(monkeypatch, [b"\x05\xff"])
    with pytest.raises(RuntimeError, match="authentication"):
        await transport.socks5_connect("proxy.test", 1080, "target.test", 443)


async def test_socks_encodes_ascii_destination_as_domain_request(monkeypatch):
    _, writer, _ = install_proxy(monkeypatch, successful_socks_chunks())
    await transport.socks5_connect("proxy.test", 1080, "target.test", 443)
    request = writer.sent[1]
    assert request[:4] == b"\x05\x01\x00\x03"
    assert request[4] == len(b"target.test")
    assert request[5 : 5 + request[4]] == b"target.test"


async def test_socks_encodes_unicode_destination_with_idna(monkeypatch):
    _, writer, _ = install_proxy(monkeypatch, successful_socks_chunks())
    await transport.socks5_connect("proxy.test", 1080, "tést.example", 443)
    encoded = b"xn--tst-bma.example"
    assert writer.sent[1][4] == len(encoded)
    assert writer.sent[1][5 : 5 + len(encoded)] == encoded


async def test_socks_accepts_255_byte_encoded_hostname(monkeypatch):
    _, writer, _ = install_proxy(monkeypatch, successful_socks_chunks())
    await transport.socks5_connect("proxy.test", 1080, EncodedHost(255), 443)
    assert writer.sent[1][4] == 255


async def test_socks_rejects_256_byte_encoded_hostname(monkeypatch):
    install_proxy(monkeypatch, [b"\x05\x00"])
    with pytest.raises(ValueError, match="hostname is too long"):
        await transport.socks5_connect("proxy.test", 1080, EncodedHost(256), 443)


async def test_socks_encodes_destination_port_in_network_byte_order(monkeypatch):
    _, writer, _ = install_proxy(monkeypatch, successful_socks_chunks())
    await transport.socks5_connect("proxy.test", 1080, "target.test", 0x1234)
    assert writer.sent[1][-2:] == b"\x12\x34"
    assert struct.unpack("!H", writer.sent[1][-2:]) == (0x1234,)


async def test_socks_rejects_general_server_failure(monkeypatch):
    await assert_reply_error(monkeypatch, 1)


async def test_socks_rejects_connection_refused_reply(monkeypatch):
    await assert_reply_error(monkeypatch, 5)


async def test_socks_consumes_domain_bound_address_and_port(monkeypatch):
    reader, writer, _ = install_proxy(
        monkeypatch, successful_socks_chunks(3, b"relay.test", b"\x1f\x90")
    )
    result = await transport.socks5_connect("proxy.test", 1080, "target.test", 443)
    assert result == (reader, writer)


async def test_socks_rejects_connect_reply_with_wrong_version(monkeypatch):
    install_proxy(monkeypatch, [b"\x05\x00", b"\x04\x00\x00\x01"])
    with pytest.raises(RuntimeError, match="response version"):
        await transport.socks5_connect("proxy.test", 1080, "target.test", 443)


async def test_socks_rejects_nonzero_reserved_reply_byte(monkeypatch):
    install_proxy(monkeypatch, [b"\x05\x00", b"\x05\x00\x01\x01"])
    with pytest.raises(RuntimeError, match="reserved field"):
        await transport.socks5_connect("proxy.test", 1080, "target.test", 443)


async def test_socks_rejects_unknown_bound_address_type(monkeypatch):
    install_proxy(monkeypatch, [b"\x05\x00", b"\x05\x00\x00\x09"])
    with pytest.raises(RuntimeError, match="address type"):
        await transport.socks5_connect("proxy.test", 1080, "target.test", 443)


async def test_socks_rejects_eof_before_negotiation_reply(monkeypatch):
    install_proxy(monkeypatch, [])
    with pytest.raises(ConnectionError, match="connection closed"):
        await transport.socks5_connect("proxy.test", 1080, "target.test", 443)


async def test_socks_closes_writer_on_pretunnel_failure(monkeypatch):
    writer = await assert_reply_error(monkeypatch, 1)
    assert writer.closed is True


async def test_tls_rejects_non_https_url_before_opening_connection(monkeypatch):
    async def fail_open_connection(*_args, **_kwargs):
        pytest.fail("connection must not be opened")

    monkeypatch.setattr(transport.asyncio, "open_connection", fail_open_connection)
    with pytest.raises(ValueError, match="https"):
        await transport.ConnectionTransport().open_tls("http://example.test/path")


async def test_tls_uses_port_443_when_url_omits_port(monkeypatch):
    reader, writer = FakeReader(), FakeWriter()
    calls = []

    async def open_connection(host, port, ssl, server_hostname, ssl_handshake_timeout=None):
        calls.append((host, port, server_hostname))
        return reader, writer

    monkeypatch.setattr(transport.asyncio, "open_connection", open_connection)
    result = await transport.ConnectionTransport().open_tls("https://example.test/path")
    assert result == (reader, writer)
    assert calls == [("example.test", 443, "example.test")]


async def test_tls_uses_explicit_url_port(monkeypatch):
    calls = []

    async def open_connection(host, port, ssl, server_hostname, ssl_handshake_timeout=None):
        calls.append((host, port))
        return FakeReader(), FakeWriter()

    monkeypatch.setattr(transport.asyncio, "open_connection", open_connection)
    await transport.ConnectionTransport().open_tls("https://example.test:8443/path")
    assert calls == [("example.test", 8443)]


async def test_tls_rejects_socks_host_without_port():
    with pytest.raises(ValueError, match="SOCKS5 proxy"):
        await transport.ConnectionTransport(socks_host="proxy.test").open_tls(
            "https://example.test"
        )


async def test_tls_rejects_socks_port_without_host():
    with pytest.raises(ValueError, match="SOCKS5 proxy"):
        await transport.ConnectionTransport(socks_port=1080).open_tls("https://example.test")


async def test_tls_normalizes_unicode_hostname_with_idna(monkeypatch):
    calls = []

    async def open_connection(host, port, ssl, server_hostname, ssl_handshake_timeout=None):
        calls.append(host)
        return FakeReader(), FakeWriter()

    monkeypatch.setattr(transport.asyncio, "open_connection", open_connection)
    await transport.ConnectionTransport().open_tls("https://tést.example/path")
    assert calls == ["xn--tst-bma.example"]


# --- transport owns the choice of the default transport ---


def test_ensure_transport_keeps_a_given_transport():
    given = object()
    assert transport.ensure_transport(given, "proxy.test", 1080) is given


def test_ensure_transport_builds_the_direct_default_when_none_is_given():
    assert transport.ensure_transport(None, None, None) == transport.ConnectionTransport()


def test_ensure_transport_builds_the_socks_default_from_the_proxy():
    built = transport.ensure_transport(None, "proxy.test", 1080)
    assert built == transport.ConnectionTransport("proxy.test", 1080)


def test_build_ssl_context_none_when_secure():
    assert transport.build_ssl_context(False) is None


def test_build_ssl_context_disables_verification_when_insecure():
    import ssl

    context = transport.build_ssl_context(True)
    assert context.check_hostname is False
    assert context.verify_mode == ssl.CERT_NONE
