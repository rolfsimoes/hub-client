"""hubclient.server against the fake hub, direct and through the SOCKS5 double."""

import json
import time

import pytest

from hubclient import server
from hubclient.http import HttpClient
from hubclient.transport import ConnectionTransport
from tests.support.fake_hub import ALREADY_RUNNING, TOKEN, FakeHub

pytestmark = pytest.mark.integration

OPTIONS = {"profile": "gpu", "image": "lab:1"}


@pytest.fixture(scope="module")
def hub_service():
    service = FakeHub(prefix="/prefix")
    service.start()
    try:
        yield service
    finally:
        service.stop()


@pytest.fixture
def fake_hub(hub_service):
    hub_service.reset()
    return hub_service


@pytest.fixture(params=["direct", "socks"])
def http(request, fake_hub, fake_socks):
    if request.param == "direct":
        transport = ConnectionTransport(ssl_context=fake_hub.client_ssl_context, timeout=2)
        return HttpClient(transport=transport)
    transport = ConnectionTransport(
        fake_socks.host, fake_socks.port, fake_hub.client_ssl_context, timeout=2
    )
    return HttpClient(fake_socks.host, fake_socks.port, transport)


async def events(http, fake_hub, token=TOKEN):
    return [event async for event in server.progress(http, fake_hub.server_url, token)]


def test_the_base_url_has_the_prefix(fake_hub):
    assert fake_hub.server_url.endswith("/prefix/user/tester/")
    assert server.user_name(fake_hub.server_url) == "tester"
    assert server.user_url(fake_hub.server_url).endswith("/prefix/hub/api/users/tester")


async def test_model_of_a_stopped_server(http, fake_hub):
    assert await server.server_model(http, fake_hub.server_url, TOKEN) is None


async def test_model_of_a_running_server(http, fake_hub):
    fake_hub.set_server(profile="gpu", image="lab:1")

    model = await server.server_model(http, fake_hub.server_url, TOKEN)

    assert model["ready"] is True
    assert model["user_options"] == OPTIONS
    assert model["started"]


async def test_the_token_goes_in_the_authorization_header(http, fake_hub):
    await server.server_model(http, fake_hub.server_url, TOKEN)

    request = fake_hub.seen("GET")[0]
    assert request.headers["Authorization"] == f"token {TOKEN}"
    assert TOKEN not in request.path


async def test_a_wrong_token_is_a_hub_error_with_the_hub_message(http, fake_hub):
    with pytest.raises(server.HubError) as caught:
        await server.server_model(http, fake_hub.server_url, "wrong")

    assert caught.value.status == 403
    assert caught.value.message == "Forbidden"


async def test_start_sends_profile_and_image(http, fake_hub):
    status, _ = await server.start(http, fake_hub.server_url, TOKEN, OPTIONS)

    assert status == 202
    request = fake_hub.seen("POST")[0]
    assert request.path.endswith("/prefix/hub/api/users/tester/server")
    assert json.loads(request.body) == OPTIONS
    assert request.headers["Content-Type"] == "application/json"
    model = await server.server_model(http, fake_hub.server_url, TOKEN)
    assert model["user_options"] == OPTIONS


async def test_start_without_options_is_an_empty_post(http, fake_hub):
    fake_hub.script("start", 201)

    status, _ = await server.start(http, fake_hub.server_url, TOKEN, None)

    assert status == 201
    request = fake_hub.seen("POST")[0]
    assert request.body == b""
    assert request.headers.get("Content-Length") == "0"


async def test_start_reports_already_running(http, fake_hub):
    fake_hub.script("start", ALREADY_RUNNING)

    status, body = await server.start(http, fake_hub.server_url, TOKEN, OPTIONS)

    assert status == 400
    assert b"already running" in body


async def test_start_with_a_rejected_token_returns_401(http, fake_hub):
    fake_hub.script("start", 401)

    status, _ = await server.start(http, fake_hub.server_url, TOKEN, OPTIONS)

    assert status == 401


async def test_start_retries_500_then_works(http, fake_hub):
    fake_hub.script("start", (500, {"message": "spawn failed"}), 202)
    began = time.monotonic()

    status, _ = await server.start(
        http, fake_hub.server_url, TOKEN, OPTIONS, interval=0.05, limit=5, pause=0
    )

    assert status == 202
    assert len(fake_hub.seen("POST")) == 2
    assert time.monotonic() - began < 5


async def test_start_500_past_the_limit(http, fake_hub):
    fake_hub.script("start", *[(500, {"message": "spawn failed"})] * 200)

    with pytest.raises(server.HubError) as caught:
        await server.start(
            http, fake_hub.server_url, TOKEN, OPTIONS, interval=0.02, limit=0.15, pause=0
        )

    assert caught.value.status == 500
    assert caught.value.message == "spawn failed"


async def test_a_dropped_connection_is_tried_again(http, fake_hub):
    fake_hub.drop(2)

    assert await server.server_model(http, fake_hub.server_url, TOKEN, pause=0) is None

    assert [r.dropped for r in fake_hub.requests] == [True, True, False]


async def test_the_fourth_dropped_connection_raises(http, fake_hub):
    fake_hub.drop(4)

    with pytest.raises(OSError):
        await server.server_model(http, fake_hub.server_url, TOKEN, pause=0)

    assert len(fake_hub.requests) == 4


async def test_stop_204_stops_at_once(http, fake_hub):
    fake_hub.set_server()

    assert await server.stop(http, fake_hub.server_url, TOKEN) == 204
    assert await server.server_model(http, fake_hub.server_url, TOKEN) is None


async def test_stop_202_then_wait_stopped(http, fake_hub):
    fake_hub.set_server()
    fake_hub.script("stop", 202)
    fake_hub.stop_pending_reads(3)

    assert await server.stop(http, fake_hub.server_url, TOKEN) == 202
    model = await server.server_model(http, fake_hub.server_url, TOKEN)
    assert model["pending"] == "stop"
    assert await server.wait_stopped(http, fake_hub.server_url, TOKEN, 0.02, 5) is True
    assert await server.server_model(http, fake_hub.server_url, TOKEN) is None


async def test_wait_stopped_gives_up_at_the_limit(http, fake_hub):
    fake_hub.set_server()
    fake_hub.script("stop", 202)
    fake_hub.stop_pending_reads(10**6)
    await server.stop(http, fake_hub.server_url, TOKEN)

    assert await server.wait_stopped(http, fake_hub.server_url, TOKEN, 0.02, 0.2) is False


async def test_stop_of_a_stopped_server_is_a_hub_error(http, fake_hub):
    fake_hub.script("stop", (404, {"message": "no server"}))

    with pytest.raises(server.HubError) as caught:
        await server.stop(http, fake_hub.server_url, TOKEN)

    assert caught.value.status == 404
    assert caught.value.message == "no server"


READY = {"progress": 100, "ready": True, "message": "Server ready"}
STEPS = [
    {"progress": 10, "message": "Server requested"},
    {"progress": 40, "message": "Pulling image"},
]


async def test_progress_over_a_chunked_stream(http, fake_hub):
    fake_hub.progress(*STEPS, READY)

    assert await events(http, fake_hub) == [*STEPS, READY]


async def test_progress_with_chunk_borders_inside_the_lines(http, fake_hub):
    fake_hub.progress(*STEPS, READY, split=5)

    assert await events(http, fake_hub) == [*STEPS, READY]


async def test_progress_skips_comment_lines(http, fake_hub):
    fake_hub.progress(": keepalive", STEPS[0], ": again", READY)

    assert await events(http, fake_hub) == [STEPS[0], READY]


async def test_progress_ends_at_ready_even_if_the_stream_stays_open(http, fake_hub):
    fake_hub.progress(*STEPS, READY, end="hold")
    began = time.monotonic()

    assert await events(http, fake_hub) == [*STEPS, READY]
    assert time.monotonic() - began < 3


async def test_progress_failed_event_then_the_end(http, fake_hub):
    failed = {"failed": True, "message": "Spawn failed"}
    fake_hub.progress(STEPS[0], failed)

    assert await events(http, fake_hub) == [STEPS[0], failed]


async def test_a_cut_stream_ends_without_ready(http, fake_hub):
    fake_hub.progress(*STEPS, end="cut")

    got = await events(http, fake_hub)  # the broken connection is not raised

    assert got == STEPS


async def test_progress_with_a_wrong_token(http, fake_hub):
    with pytest.raises(server.HubError) as caught:
        await events(http, fake_hub, token="wrong")

    assert caught.value.status == 403


async def test_progress_error_status_from_the_hub(http, fake_hub):
    fake_hub.progress(status=404)

    with pytest.raises(server.HubError) as caught:
        await events(http, fake_hub)

    assert caught.value.status == 404


async def test_socks_sees_one_connection_per_call(fake_hub, fake_socks):
    fake_socks.reset()
    transport = ConnectionTransport(
        fake_socks.host, fake_socks.port, fake_hub.client_ssl_context, timeout=2
    )
    client = HttpClient(fake_socks.host, fake_socks.port, transport)

    await server.server_model(client, fake_hub.server_url, TOKEN)
    fake_socks.wait_idle()

    assert len(fake_socks.transcript) == 1
    assert fake_socks.transcript[0].hostname == fake_hub.host
    assert fake_socks.transcript[0].port == fake_hub.port


# --- a hub that reads the request and never answers ---


@pytest.mark.parametrize(
    ("endpoint", "call"),
    [
        ("model", lambda h, u: server.server_model(h, u, TOKEN, timeout=0.1, pause=0)),
        ("start", lambda h, u: server.start(h, u, TOKEN, None, timeout=0.1, pause=0)),
        ("stop", lambda h, u: server.stop(h, u, TOKEN, timeout=0.1, pause=0)),
        ("progress", lambda h, u: server.progress(h, u, TOKEN, timeout=0.1, pause=0).__anext__()),
    ],
)
async def test_a_silent_hub_is_four_tries_then_a_timeout(http, fake_hub, endpoint, call):
    fake_hub.hold(endpoint)

    with pytest.raises(TimeoutError):
        await call(http, fake_hub.server_url)

    assert len(fake_hub.seen()) == 4
