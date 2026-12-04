import ssl

import pytest

from hubclient import auth
from hubclient.contents import JupyterContents
from hubclient.http import HttpClient
from hubclient.transport import ConnectionTransport
from tests.support.fake_jupyter import TOKEN

pytestmark = pytest.mark.integration


def direct_transport(service):
    return ConnectionTransport(ssl_context=service.client_ssl_context, timeout=2)


async def read_all(stream):
    chunks = []
    while chunk := await stream.read(65536):
        chunks.append(chunk)
    await stream.close()
    return b"".join(chunks)


async def test_direct_transport_gets_over_real_tls(fake_jupyter):
    client = HttpClient(transport=direct_transport(fake_jupyter))

    assert (await client.request("GET", fake_jupyter.base_url + "/")).status == 200


async def test_direct_transport_verifies_the_token(fake_jupyter):
    client = HttpClient(transport=direct_transport(fake_jupyter))

    await auth.verify_token(client, fake_jupyter.base_url, TOKEN)


async def test_direct_transport_gets_an_xsrf_cookie(fake_jupyter):
    client = HttpClient(transport=direct_transport(fake_jupyter))

    assert await auth.xsrf_cookie(client, fake_jupyter.base_url, TOKEN)


async def test_direct_transport_rejects_a_wrong_token(fake_jupyter):
    client = HttpClient(transport=direct_transport(fake_jupyter))

    with pytest.raises(auth.TokenRejected):
        await auth.verify_token(client, fake_jupyter.base_url, "wrong-token")


async def test_direct_transport_contents_round_trip(fake_jupyter):
    client = HttpClient(transport=direct_transport(fake_jupyter))
    xsrf = await auth.xsrf_cookie(client, fake_jupyter.base_url, TOKEN)
    contents = JupyterContents(client, fake_jupyter.base_url, TOKEN, xsrf)

    await contents.mkdir("docs")
    await contents.put_chunk("docs/note.txt", b"hello", None)
    stream = await contents.open_download("docs/note.txt")

    assert (await contents.stat("docs/note.txt"))["type"] == "file"
    assert await read_all(stream) == b"hello"
    assert fake_jupyter.file_bytes("docs/note.txt") == b"hello"

    await contents.delete("docs/note.txt")
    assert await contents.stat("docs/note.txt") is None


async def test_direct_transport_uses_the_explicit_service_port(fake_jupyter):
    reader, writer = await direct_transport(fake_jupyter).open_tls(fake_jupyter.base_url + "/")
    try:
        assert writer.get_extra_info("peername")[1] == fake_jupyter.port
    finally:
        writer.close()


async def test_direct_transport_has_no_socks_proxy(fake_jupyter, fake_socks):
    transport = direct_transport(fake_jupyter)
    response = await HttpClient(transport=transport).request("GET", fake_jupyter.base_url + "/")

    assert (transport.socks_host, transport.socks_port) == (None, None)
    assert response.status == 200
    assert fake_socks.transcript == []


async def test_direct_transport_rejects_untrusted_certificate(fake_jupyter):
    with pytest.raises(ssl.SSLCertVerificationError):
        await ConnectionTransport(timeout=2).open_tls(fake_jupyter.base_url + "/")
