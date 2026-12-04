import pytest

from hubclient import auth
from hubclient.contents import JupyterContents
from hubclient.http import HttpClient
from hubclient.transport import ConnectionTransport
from tests.support.fake_jupyter import TOKEN

pytestmark = pytest.mark.integration


def socks_transport(jupyter, socks, port=None):
    return ConnectionTransport(
        socks.host, port or socks.port, jupyter.client_ssl_context, timeout=2
    )


def socks_http(jupyter, socks, port=None):
    return HttpClient(socks.host, port or socks.port, socks_transport(jupyter, socks, port))


async def test_socks_relays_https_get(fake_jupyter, fake_socks):
    response = await socks_http(fake_jupyter, fake_socks).request(
        "GET", fake_jupyter.base_url + "/"
    )
    fake_socks.wait_idle()

    assert response.status == 200
    assert len(fake_socks.transcript) == 1
    assert fake_socks.transcript[0].result == 0


async def test_socks_relays_token_check_and_xsrf(fake_jupyter, fake_socks):
    client = socks_http(fake_jupyter, fake_socks)

    await auth.verify_token(client, fake_jupyter.base_url, TOKEN)
    assert await auth.xsrf_cookie(client, fake_jupyter.base_url, TOKEN)
    fake_socks.wait_idle()

    assert len(fake_socks.transcript) == 2  # /api/me + xsrf GET
    assert all(record.result == 0 for record in fake_socks.transcript)


async def test_socks_relays_contents_calls(fake_jupyter, fake_socks):
    client = socks_http(fake_jupyter, fake_socks)
    xsrf = await auth.xsrf_cookie(client, fake_jupyter.base_url, TOKEN)
    contents = JupyterContents(client, fake_jupyter.base_url, TOKEN, xsrf)

    await contents.put_chunk("through-socks.txt", b"data", None)
    fake_socks.wait_idle()

    assert fake_jupyter.file_bytes("through-socks.txt") == b"data"
    assert all(record.result == 0 for record in fake_socks.transcript)


async def test_socks_records_loopback_target_host(fake_jupyter, fake_socks):
    await socks_http(fake_jupyter, fake_socks).request("GET", fake_jupyter.base_url + "/")
    fake_socks.wait_idle()

    assert fake_socks.transcript[-1].hostname == fake_jupyter.host


async def test_socks_records_target_port(fake_jupyter, fake_socks):
    await socks_http(fake_jupyter, fake_socks).request("GET", fake_jupyter.base_url + "/")
    fake_socks.wait_idle()

    assert fake_socks.transcript[-1].port == fake_jupyter.port


async def test_socks_reports_negotiation_refusal(fake_jupyter, fake_socks):
    fake_socks.reset({"refuse_negotiation": True})

    with pytest.raises(RuntimeError, match="did not accept 'none' authentication"):
        await socks_http(fake_jupyter, fake_socks).request("GET", fake_jupyter.base_url + "/")


async def test_socks_reports_connect_refusal(fake_jupyter, fake_socks):
    fake_socks.reset({"connect_refusal": 5})

    with pytest.raises(RuntimeError, match="code 5"):
        await socks_http(fake_jupyter, fake_socks).request("GET", fake_jupyter.base_url + "/")


async def test_socks_reports_http_disconnect(fake_jupyter, fake_socks):
    fake_socks.reset({"disconnect_after_connect": True})

    with pytest.raises(OSError):
        await socks_http(fake_jupyter, fake_socks).request("GET", fake_jupyter.base_url + "/")
    fake_socks.wait_idle()
    assert len(fake_socks.transcript) == 1
    assert fake_socks.transcript[0].result == 0


async def test_socks_token_check_fails_when_proxy_unavailable(fake_jupyter, fake_socks):
    client = socks_http(fake_jupyter, fake_socks, port=1)

    with pytest.raises(auth.TokenValidationError):
        await auth.verify_token(client, fake_jupyter.base_url, TOKEN)
