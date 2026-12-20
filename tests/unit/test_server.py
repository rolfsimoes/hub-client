"""hubclient.server against in-process fakes of the HTTP client."""

import asyncio
import inspect
import json
import time

import pytest

from hubclient import server

pytestmark = pytest.mark.unit

BASE = "https://host.test/user/alice/"
USER_URL = "https://host.test/hub/api/users/alice"
TOKEN = "secret-token"


class Response:
    def __init__(self, status=200, body=b"", headers=None):
        self.status = status
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.headers = headers or {}


class Http:
    """Answers `request` from a list; an exception in the list is raised."""

    def __init__(self, answers=(), streams=()):
        self.answers = list(answers)
        self.streams = list(streams)
        self.calls = []

    async def request(self, method, url, headers=None, body=b""):
        self.calls.append((method, url, dict(headers or {}), body))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def open_response(self, method, url, headers=None):
        self.calls.append((method, url, dict(headers or {}), b""))
        stream = self.streams.pop(0)
        if isinstance(stream, Exception):
            raise stream
        return stream


class Stream:
    """A body stream with its status; each `read(size)` returns one piece, at most `size` bytes."""

    def __init__(self, pieces, status=200):
        self.status = status
        self.headers = {"content-type": "text/event-stream"}
        self._pieces = list(pieces)
        self.closed = False

    async def read(self, size):
        if not self._pieces:
            return b""
        piece = self._pieces.pop(0)
        if len(piece) > size:
            self._pieces.insert(0, piece[size:])
            piece = piece[:size]
        return piece

    async def close(self):
        self.closed = True


def sse(*events):
    return [b"data: " + json.dumps(event).encode() + b"\n\n" for event in events]


# --- user_url and user_name ---


@pytest.mark.parametrize(
    ("base", "url"),
    [
        ("https://host.test/user/alice", USER_URL),
        ("https://host.test/user/alice/", USER_URL),
        ("https://host.test:8443/user/alice/", "https://host.test:8443/hub/api/users/alice"),
        ("https://host.test/pre/user/alice/", "https://host.test/pre/hub/api/users/alice"),
        ("https://host.test/a/b/user/alice", "https://host.test/a/b/hub/api/users/alice"),
        ("https://host.test/user/al%40x.test/", "https://host.test/hub/api/users/al%40x.test"),
    ],
)
def test_user_url(base, url):
    assert server.user_url(base) == url


@pytest.mark.parametrize(
    ("base", "name"),
    [
        ("https://host.test/user/alice", "alice"),
        ("https://host.test/user/alice/", "alice"),
        ("https://host.test/pre/user/alice/", "alice"),
        ("https://host.test/user/al%40x.test/", "al@x.test"),
    ],
)
def test_user_name(base, name):
    assert server.user_name(base) == name


@pytest.mark.parametrize(
    "base",
    ["https://host.test", "https://host.test/", "https://host.test/user/", "https://host.test/x/y"],
)
def test_a_url_that_is_not_a_user_url_is_a_value_error(base):
    with pytest.raises(ValueError):
        server.user_url(base)
    with pytest.raises(ValueError):
        server.user_name(base)


# --- HubError ---


def test_hub_error_carries_status_and_message():
    error = server.HubError(500, "spawn failed")

    assert isinstance(error, RuntimeError)
    assert error.status == 500
    assert error.message == "spawn failed"
    assert "spawn failed" in str(error)


# --- server_model ---


async def test_server_model_returns_the_default_server():
    model = {"profile": "p"}
    http = Http([Response(200, {"name": "alice", "servers": {"": model}})])

    assert await server.server_model(http, BASE, TOKEN) == model
    method, url, headers, _ = http.calls[0]
    assert (method, url) == ("GET", USER_URL)
    assert headers["Authorization"] == f"token {TOKEN}"


async def test_server_model_is_none_when_stopped():
    http = Http([Response(200, {"name": "alice", "servers": {}})])

    assert await server.server_model(http, BASE, TOKEN) is None


async def test_server_model_ignores_named_servers():
    http = Http([Response(200, {"servers": {"other": {"ready": True}}})])

    assert await server.server_model(http, BASE, TOKEN) is None


@pytest.mark.parametrize("status", [401, 403, 404, 500])
async def test_server_model_error_is_a_hub_error(status):
    http = Http([Response(status, {"message": "nope"})] * 4)

    with pytest.raises(server.HubError) as caught:
        await server.server_model(http, BASE, TOKEN, pause=0)

    assert caught.value.status == status
    assert caught.value.message == "nope"
    assert len(http.calls) == 1  # an answer is never tried again


async def test_server_model_error_without_json_has_a_message():
    http = Http([Response(502, b"<html>bad gateway</html>")])

    with pytest.raises(server.HubError) as caught:
        await server.server_model(http, BASE, TOKEN, pause=0)

    assert caught.value.status == 502
    assert isinstance(caught.value.message, str)


# --- start ---


async def test_start_sends_the_options_as_json():
    http = Http([Response(202)])

    status, body = await server.start(http, BASE, TOKEN, {"profile": "gpu", "image": "lab:1"})

    assert (status, body) == (202, b"")
    method, url, headers, sent = http.calls[0]
    assert (method, url) == ("POST", USER_URL + "/server")
    assert json.loads(sent) == {"profile": "gpu", "image": "lab:1"}
    assert headers["Content-Type"] == "application/json"
    assert headers["Authorization"] == f"token {TOKEN}"


async def test_start_without_options_is_an_empty_post():
    http = Http([Response(201)])

    status, _ = await server.start(http, BASE, TOKEN, None)

    assert status == 201
    _, _, headers, sent = http.calls[0]
    assert sent == b""
    assert headers["Content-Length"] == "0"


async def test_start_returns_a_400_with_its_body():
    answer = {"message": "Server alice is already running"}
    http = Http([Response(400, answer)])

    status, body = await server.start(http, BASE, TOKEN, None)

    assert status == 400
    assert json.loads(body) == answer


@pytest.mark.parametrize("status", [401, 403, 404])
async def test_start_returns_other_client_errors_without_retry(status):
    http = Http([Response(status, {"message": "no"})])

    assert (await server.start(http, BASE, TOKEN, None))[0] == status
    assert len(http.calls) == 1


async def test_start_retries_a_500_until_it_works():
    http = Http([Response(500, {"message": "x"}), Response(500, {"message": "x"}), Response(202)])

    status, _ = await server.start(http, BASE, TOKEN, None, interval=0.01, limit=5, pause=0)

    assert status == 202
    assert len(http.calls) == 3


async def test_start_past_the_limit_raises_a_hub_error_with_500():
    http = Http([Response(500, {"message": "spawn failed"})] * 100)
    began = time.monotonic()

    with pytest.raises(server.HubError) as caught:
        await server.start(http, BASE, TOKEN, None, interval=0.02, limit=0.1, pause=0)

    assert caught.value.status == 500
    assert caught.value.message == "spawn failed"
    assert 2 <= len(http.calls) <= 20
    assert time.monotonic() - began < 3


# --- no answer ---


async def test_a_request_without_answer_is_tried_up_to_three_times():
    http = Http([ConnectionError("closed"), TimeoutError(), Response(202)])

    status, _ = await server.start(http, BASE, TOKEN, None, interval=0.01, limit=1, pause=0)

    assert status == 202
    assert len(http.calls) == 3


async def test_the_fourth_failure_is_raised():
    http = Http([ConnectionError("one")] * 3 + [ConnectionError("four")] + [Response(202)])

    with pytest.raises(OSError, match="four"):
        await server.start(http, BASE, TOKEN, None, interval=0.01, limit=1, pause=0)

    assert len(http.calls) == 4


async def test_server_model_retries_no_answer():
    http = Http([OSError("x"), Response(200, {"servers": {}})])

    assert await server.server_model(http, BASE, TOKEN, pause=0) is None
    assert len(http.calls) == 2


async def test_stop_retries_no_answer():
    http = Http([OSError("x"), Response(204)])

    assert await server.stop(http, BASE, TOKEN, pause=0) == 204
    assert len(http.calls) == 2


async def test_the_pause_between_tries_is_used():
    http = Http([OSError("x"), Response(204)])
    began = time.monotonic()

    await server.stop(http, BASE, TOKEN, pause=0.2)

    assert time.monotonic() - began >= 0.18


# --- stop ---


@pytest.mark.parametrize("status", [204, 202])
async def test_stop_returns_the_status(status):
    http = Http([Response(status)])

    assert await server.stop(http, BASE, TOKEN) == status
    method, url, headers, _ = http.calls[0]
    assert (method, url) == ("DELETE", USER_URL + "/server")
    assert headers["Authorization"] == f"token {TOKEN}"


@pytest.mark.parametrize("status", [400, 401, 403, 404])
async def test_stop_error_is_a_hub_error(status):
    http = Http([Response(status, {"message": "no server"})])

    with pytest.raises(server.HubError) as caught:
        await server.stop(http, BASE, TOKEN)

    assert caught.value.status == status
    assert caught.value.message == "no server"
    assert len(http.calls) == 1


async def test_stop_does_not_retry_a_500():
    http = Http([Response(500, {"message": "boom"})] * 4)

    with pytest.raises(server.HubError) as caught:
        await server.stop(http, BASE, TOKEN, pause=0)

    assert caught.value.status == 500
    assert len(http.calls) == 1


# --- wait_stopped ---


def models(*states):
    return [Response(200, {"servers": {"": {"pending": "stop"}} if s else {}}) for s in states]


async def test_wait_stopped_returns_true_when_the_server_is_gone():
    http = Http(models(True, True, False))

    assert await server.wait_stopped(http, BASE, TOKEN, 0.01, 5) is True
    assert len(http.calls) == 3


async def test_wait_stopped_returns_true_at_once_when_stopped():
    http = Http(models(False))

    assert await server.wait_stopped(http, BASE, TOKEN, 0.01, 5) is True
    assert len(http.calls) == 1


async def test_wait_stopped_returns_false_at_the_limit():
    http = Http(models(*[True] * 200))
    began = time.monotonic()

    assert await server.wait_stopped(http, BASE, TOKEN, 0.02, 0.1) is False
    assert time.monotonic() - began < 3
    assert 2 <= len(http.calls) <= 20


async def test_wait_stopped_passes_a_hub_error_on():
    http = Http([Response(403, {"message": "no"})])

    with pytest.raises(server.HubError) as caught:
        await server.wait_stopped(http, BASE, TOKEN, 0.01, 1)

    assert caught.value.status == 403


# --- progress ---

EVENTS = [
    {"progress": 10, "message": "Spawning"},
    {"progress": 50, "message": "Pulling image"},
    {"progress": 100, "ready": True, "message": "Server ready"},
]


READY = EVENTS[2]


async def collect(http):
    return [event async for event in server.progress(http, BASE, TOKEN)]


async def test_progress_yields_the_events_in_order_and_ends_after_ready():
    stream = Stream(sse(*EVENTS) + sse({"progress": 100, "message": "after"}))
    http = Http(streams=[stream])

    assert await collect(http) == EVENTS
    method, url, headers, _ = http.calls[0]
    assert (method, url) == ("GET", USER_URL + "/server/progress")
    assert headers["Authorization"] == f"token {TOKEN}"
    assert stream.closed


async def test_progress_joins_events_across_chunk_borders():
    wire = b"".join(sse(*EVENTS))
    pieces = [wire[i : i + 7] for i in range(0, len(wire), 7)]
    stream = Stream(pieces)

    assert len(pieces) > len(EVENTS) * 3  # one event is spread over several reads
    assert await collect(Http(streams=[stream])) == EVENTS


async def test_progress_ignores_comment_lines_and_blank_lines():
    wire = [b": keepalive\n\n", *sse(EVENTS[0]), b"\n\n", *sse(EVENTS[2])]

    assert await collect(Http(streams=[Stream(wire)])) == [EVENTS[0], EVENTS[2]]


async def test_a_cut_stream_ends_without_ready():
    stream = Stream(sse(*EVENTS[:2]) + [b'data: {"progress": 6'])

    events = await collect(Http(streams=[stream]))

    assert events == EVENTS[:2]
    assert not any(event.get("ready") for event in events)
    assert stream.closed


async def test_progress_yields_a_failed_event():
    failed = {"failed": True, "message": "Spawn failed"}
    stream = Stream(sse(EVENTS[0], failed))

    assert await collect(Http(streams=[stream])) == [EVENTS[0], failed]


async def test_progress_error_status_is_a_hub_error():
    body = json.dumps({"message": "nope"}).encode()
    stream = Stream([body], status=403)
    stream.headers = {"content-type": "application/json", "content-length": str(len(body))}

    with pytest.raises(server.HubError) as caught:
        await collect(Http(streams=[stream]))

    assert caught.value.status == 403
    assert stream.closed


async def test_a_consumer_that_stops_early_closes_the_stream():
    stream = Stream(sse(*EVENTS[:2]) + sse(EVENTS[2]))
    events = server.progress(Http(streams=[stream]), BASE, TOKEN)

    assert await events.__anext__() == EVENTS[0]
    assert not stream.closed
    await events.aclose()

    assert stream.closed


# --- server_url: the one place of the server path ---


def test_server_url_is_the_user_url_and_server():
    assert server.server_url(BASE) == USER_URL + "/server"
    assert server.server_url("https://host.test/pre/user/alice") == (
        "https://host.test/pre/hub/api/users/alice/server"
    )


def test_server_url_needs_a_user_url():
    with pytest.raises(ValueError):
        server.server_url("https://host.test")


async def test_start_and_stop_use_server_url(monkeypatch):
    monkeypatch.setattr(server, "server_url", lambda base: "https://other.test/x/server")
    http = Http([Response(202), Response(204)])

    await server.start(http, BASE, TOKEN, None)
    await server.stop(http, BASE, TOKEN)

    assert [call[1] for call in http.calls] == ["https://other.test/x/server"] * 2


# --- a deadline on each request ---


class Silent:
    """A hub that accepts the call and never answers."""

    def __init__(self):
        self.calls = []

    async def request(self, method, url, headers=None, body=b""):
        self.calls.append((method, url))
        await asyncio.sleep(30)

    async def open_response(self, method, url, headers=None):
        self.calls.append((method, url))
        await asyncio.sleep(30)


def test_every_call_takes_none_for_its_timeout_and_pause_and_the_options_say_60_and_2():
    from hubclient.settings import settings

    for function in (server.server_model, server.start, server.stop, server.wait_stopped):
        assert inspect.signature(function).parameters["timeout"].default is None
    parameters = inspect.signature(server.progress).parameters
    assert parameters["timeout"].default is None
    assert parameters["pause"].default is None
    assert inspect.signature(server.wait_stopped).parameters["pause"].default is None
    assert settings.get("requests.answer_timeout") == 60.0
    assert settings.get("requests.pause") == 2.0


CALLS = {
    "server_model": lambda http: server.server_model(http, BASE, TOKEN, timeout=0.05, pause=0),
    "start": lambda http: server.start(
        http, BASE, TOKEN, None, interval=0.01, limit=1, timeout=0.05, pause=0
    ),
    "stop": lambda http: server.stop(http, BASE, TOKEN, timeout=0.05, pause=0),
    "wait_stopped": lambda http: server.wait_stopped(
        http, BASE, TOKEN, 0.01, 5, timeout=0.05, pause=0
    ),
    "progress": lambda http: server.progress(http, BASE, TOKEN, timeout=0.05, pause=0).__anext__(),
}


@pytest.mark.parametrize("name", list(CALLS))
async def test_a_silent_hub_ends_in_a_timeout_after_four_tries(name):
    http = Silent()
    began = time.monotonic()

    with pytest.raises(TimeoutError):
        await CALLS[name](http)

    assert len(http.calls) == 4
    assert time.monotonic() - began < 5


async def test_the_pause_separates_the_tries_of_a_silent_hub():
    http = Silent()
    began = time.monotonic()

    with pytest.raises(TimeoutError):
        await server.server_model(http, BASE, TOKEN, timeout=0.02, pause=0.1)

    assert time.monotonic() - began >= 0.29
    assert len(http.calls) == 4


async def test_a_timeout_then_an_answer_works():
    class Slow(Http):
        async def request(self, method, url, headers=None, body=b""):
            if not self.calls:
                self.calls.append((method, url, {}, b""))
                await asyncio.sleep(30)
            return await super().request(method, url, headers, body)

    http = Slow([Response(200, {"servers": {}})])

    assert await server.server_model(http, BASE, TOKEN, timeout=0.05, pause=0) is None


async def test_the_pause_of_progress_is_used():
    stream = Stream(sse(READY))
    http = Http(streams=[OSError("x"), OSError("y"), stream])
    began = time.monotonic()

    got = [e async for e in server.progress(http, BASE, TOKEN, pause=0.1)]

    assert got == [READY]
    assert len(http.calls) == 3
    assert time.monotonic() - began >= 0.19


# --- token_valid: the token check that needs no server ---

WHOAMI_URL = "https://host.test/hub/api/user"


async def test_token_valid_is_true_for_a_name():
    http = Http([Response(200, {"name": "alice", "kind": "user"})])

    assert await server.token_valid(http, BASE, TOKEN) is True
    method, url, headers, _ = http.calls[0]
    assert (method, url) == ("GET", WHOAMI_URL)
    assert headers["Authorization"] == f"token {TOKEN}"
    assert len(http.calls) == 1


def test_token_valid_url_keeps_the_hub_prefix():
    http = Http([Response(200, {"name": "alice"})])

    asyncio.run(server.token_valid(http, "https://host.test/pre/user/alice", TOKEN))

    assert http.calls[0][1] == "https://host.test/pre/hub/api/user"


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("message", ["Forbidden", None])
async def test_token_valid_is_false_for_the_error_body_of_the_hub(status, message):
    # JupyterHub 6.3.0 gives a null message; older versions give a text.
    http = Http([Response(status, {"status": status, "message": message})])

    assert await server.token_valid(http, BASE, TOKEN) is False
    assert len(http.calls) == 1


@pytest.mark.parametrize(
    "answer",
    [
        Response(200, {}),
        Response(200, {"name": 7}),
        Response(200, {"name": ""}),
        Response(200, [{"name": "alice"}]),
        Response(200, b"{"),
        Response(200, b"<html>login</html>"),
    ],
)
async def test_token_valid_a_200_without_a_name_proves_nothing(answer):
    http = Http([answer])

    with pytest.raises(server.HubError) as caught:
        await server.token_valid(http, BASE, TOKEN)

    assert caught.value.status == 200
    assert len(http.calls) == 1


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize(
    "body",
    [
        lambda s: b"<html>denied</html>",
        lambda s: b"",
        lambda s: b"{",
        lambda s: {},
        lambda s: {"detail": "x"},
        lambda s: {"message": "Forbidden"},  # a gateway: no status
        lambda s: {"message": None},
        lambda s: {"status": 500, "message": "Forbidden"},  # another status
        lambda s: {"status": 404, "message": None},
        lambda s: {"status": str(s), "message": "Forbidden"},
        lambda s: {"status": s},  # no message key
        lambda s: {"status": s, "message": 7},  # neither a text nor null
        lambda s: {"status": s, "message": ["x"]},
        lambda s: [],
        lambda s: [{"status": s, "message": None}],
    ],
)
async def test_token_valid_a_refusal_that_is_not_the_error_body_of_the_hub_proves_nothing(
    status, body
):
    http = Http([Response(status, body(status))])

    with pytest.raises(server.HubError) as caught:
        await server.token_valid(http, BASE, TOKEN)

    assert caught.value.status == status
    assert len(http.calls) == 1  # an answer is never tried again


@pytest.mark.parametrize("status", [401, 403])
async def test_token_valid_the_status_of_the_body_must_be_the_status_of_the_answer(status):
    other = 403 if status == 401 else 401

    with pytest.raises(server.HubError):
        await server.token_valid(
            Http([Response(status, {"status": other, "message": None})]), BASE, TOKEN
        )
    assert (
        await server.token_valid(
            Http([Response(status, {"status": status, "message": None})]), BASE, TOKEN
        )
        is False
    )


@pytest.mark.parametrize("status", [302, 404, 405, 500, 502, 503])
async def test_token_valid_any_other_answer_is_a_hub_error(status):
    http = Http([Response(status, {"message": "other"})])

    with pytest.raises(server.HubError) as caught:
        await server.token_valid(http, BASE, TOKEN)

    assert caught.value.status == status


async def test_token_valid_retries_no_answer_like_the_other_calls():
    http = Http([OSError("x"), TimeoutError(), Response(200, {"name": "alice"})])

    assert await server.token_valid(http, BASE, TOKEN, pause=0) is True
    assert len(http.calls) == 3


async def test_token_valid_raises_the_fourth_failure():
    http = Http([ConnectionError("one")] * 3 + [ConnectionError("four")] + [Response(200, {})])

    with pytest.raises(OSError, match="four"):
        await server.token_valid(http, BASE, TOKEN, pause=0)

    assert len(http.calls) == 4


async def test_token_valid_a_silent_hub_ends_in_a_timeout_after_four_tries():
    http = Silent()
    began = time.monotonic()

    with pytest.raises(TimeoutError):
        await server.token_valid(http, BASE, TOKEN, timeout=0.05, pause=0)

    assert len(http.calls) == 4
    assert time.monotonic() - began < 5


def test_token_valid_takes_none_for_its_pause_timeout_and_tries():
    from hubclient.settings import settings

    parameters = inspect.signature(server.token_valid).parameters

    assert parameters["pause"].default is None
    assert parameters["timeout"].default is None
    assert parameters["tries"].default is None
    assert settings.get("requests.tries") == 4


def test_token_valid_needs_a_user_url():
    with pytest.raises(ValueError):
        asyncio.run(server.token_valid(Http([]), "https://host.test", TOKEN))
