import asyncio
import json
import re
import time

import pytest

from hubclient import auth

pytestmark = pytest.mark.unit


class Response:
    def __init__(self, status=200, headers=None, body=b""):
        self.status = status
        self.headers = headers or {}
        self.body = body


HANG = object()


class Http:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def request(self, *args):
        self.calls.append(args)
        answer = self.responses.pop(0)
        if answer is HANG:
            await asyncio.sleep(30)  # a server that takes the request and never answers
        if isinstance(answer, Exception):
            raise answer
        return answer


def cookie_response(value="test-xsrf", attributes=""):
    return Response(200, {"set-cookie": [f"_xsrf={value}{attributes}"]})


def api_response(status, payload, content_type="application/json"):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return Response(status, {"content-type": content_type}, body)


async def test_verify_token_accepts_authenticated_identity_and_permissions():
    http = Http(
        [
            api_response(200, {"identity": {"username": "alice"}, "permissions": {}}),
        ]
    )

    await auth.verify_token(http, "https://host.test/user/alice", "secret-token")

    assert http.calls == [
        (
            "GET",
            "https://host.test/user/alice/api/me",
            {"Authorization": "token secret-token", "Accept": "application/json"},
        )
    ]


@pytest.mark.parametrize("status", [401, 403])
async def test_verify_token_confirms_jupyter_json_rejection(status):
    http = Http([api_response(status, {"message": "Forbidden", "reason": None})])

    with pytest.raises(auth.TokenRejected, match=f"HTTP {status}"):
        await auth.verify_token(http, "https://host.test", "bad-token")


@pytest.mark.parametrize("status", [401, 403])
async def test_verify_token_does_not_trust_non_json_rejection(status):
    http = Http([Response(status, {"content-type": "text/html"}, b"denied")])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.verify_token(http, "https://host.test", "token")
    assert not isinstance(caught.value, auth.TokenRejected)


@pytest.mark.parametrize("payload", [b"{", {}, {"reason": None}])
async def test_verify_token_does_not_trust_malformed_json_rejection(payload):
    http = Http([api_response(403, payload)])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.verify_token(http, "https://host.test", "token")
    assert not isinstance(caught.value, auth.TokenRejected)


@pytest.mark.parametrize("status", [404, 405])
async def test_verify_token_requires_jupyter_server_2(status):
    http = Http([Response(status)])

    with pytest.raises(auth.TokenValidationError, match=r"Jupyter Server 2\.0"):
        await auth.verify_token(http, "https://host.test", "token")


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (Response(302, {"location": "/elsewhere"}), "redirect"),
        (Response(503), "HTTP 503"),
        (api_response(200, b"{"), "invalid JSON"),
        (api_response(200, {}), "identity and permissions"),
        (api_response(200, {"identity": {}, "permissions": {}}), "identity and permissions"),
        (api_response(200, {"identity": {}, "permissions": []}), "identity and permissions"),
        (Response(200, {"content-type": "text/html"}, b"login"), "application/json"),
    ],
)
async def test_verify_token_preserves_token_for_inconclusive_response(response, message):
    with pytest.raises(auth.TokenValidationError, match=message):
        await auth.verify_token(Http([response]), "https://host.test", "token")


def test_auth_headers_puts_token_in_authorization_header():
    result = auth.headers("secret-token", "test-xsrf")
    assert result["Authorization"] == "token secret-token"


def test_auth_headers_puts_xsrf_in_cookie_header():
    result = auth.headers("secret-token", "test-xsrf")
    assert result["Cookie"] == "_xsrf=test-xsrf"


async def test_xsrf_extracts_cookie_value():
    http = Http([cookie_response("abc=def")])
    assert await auth.xsrf_cookie(http, "https://host.test/base", "token") == "abc=def"


async def test_xsrf_removes_cookie_attributes():
    http = Http([cookie_response("abc", "; Path=/; Secure; HttpOnly")])
    assert await auth.xsrf_cookie(http, "https://host.test/base", "token") == "abc"


async def test_xsrf_rejects_response_with_only_unrelated_cookies():
    http = Http([Response(200, {"set-cookie": ["session=one", "theme=dark"]})])
    with pytest.raises(RuntimeError, match="did not return an _xsrf cookie"):
        await auth.xsrf_cookie(http, "https://host.test/base", "token")


async def test_xsrf_skips_unrelated_cookie_before_valid_cookie():
    response = Response(
        200,
        {"set-cookie": ["session=one; Path=/", "_xsrf=valid; Path=/"]},
    )
    assert await auth.xsrf_cookie(Http([response]), "https://host.test", "token") == "valid"


async def assert_redirect_status_is_followed(status):
    http = Http(
        [
            Response(status, {"location": "next"}),
            cookie_response(),
        ]
    )
    result = await auth.xsrf_cookie(http, "https://host.test/base", "token")
    assert result == "test-xsrf"
    assert [call[1] for call in http.calls] == [
        "https://host.test/base/",
        "https://host.test/base/next",
    ]


async def test_xsrf_rejects_redirect_to_another_host():
    http = Http(
        [
            Response(302, {"location": "https://evil.test/steal"}),
            cookie_response(),
        ]
    )
    with pytest.raises(RuntimeError, match="another host"):
        await auth.xsrf_cookie(http, "https://host.test/base", "token")
    assert [call[1] for call in http.calls] == ["https://host.test/base/"]


async def test_xsrf_follows_301_redirect():
    await assert_redirect_status_is_followed(301)


async def test_xsrf_follows_302_redirect():
    await assert_redirect_status_is_followed(302)


async def test_xsrf_follows_303_redirect():
    await assert_redirect_status_is_followed(303)


async def test_xsrf_follows_307_redirect():
    await assert_redirect_status_is_followed(307)


async def test_xsrf_follows_308_redirect():
    await assert_redirect_status_is_followed(308)


async def test_xsrf_rejects_four_redirects_at_limit():
    http = Http([Response(302, {"location": f"step-{index}"}) for index in range(4)])
    with pytest.raises(RuntimeError, match="redirect limit exceeded"):
        await auth.xsrf_cookie(http, "https://host.test/base", "token")
    assert len(http.calls) == 4


async def test_xsrf_rejects_redirect_without_location():
    http = Http([Response(302)])
    with pytest.raises(RuntimeError, match="redirect without Location"):
        await auth.xsrf_cookie(http, "https://host.test/base", "token")
    assert len(http.calls) == 1


async def test_xsrf_rejects_success_response_without_xsrf_cookie():
    http = Http([Response(200)])
    with pytest.raises(RuntimeError, match="did not return an _xsrf cookie"):
        await auth.xsrf_cookie(http, "https://host.test/base", "token")


async def test_xsrf_rejects_empty_cookie_value():
    http = Http([cookie_response("")])
    with pytest.raises(RuntimeError, match="empty _xsrf cookie"):
        await auth.xsrf_cookie(http, "https://host.test/base", "token")


async def test_xsrf_reports_http_403():
    http = Http([Response(403)])
    with pytest.raises(auth.HttpStatusError, match="HTTP 403") as caught:
        await auth.xsrf_cookie(http, "https://host.test/base", "token")
    assert caught.value.status == 403


@pytest.mark.parametrize("status", [401, 403])
async def test_xsrf_does_not_decide_token_rejection_from_status(status):
    http = Http([Response(status)])
    with pytest.raises(auth.HttpStatusError) as caught:
        await auth.xsrf_cookie(http, "https://host.test/base", "token")
    assert caught.value.status == status
    assert not isinstance(caught.value, auth.TokenRejected)


async def test_xsrf_server_error_is_not_token_rejected():
    http = Http([Response(500)])
    with pytest.raises(RuntimeError) as caught:
        await auth.xsrf_cookie(http, "https://host.test/base", "token")
    assert not isinstance(caught.value, auth.TokenRejected)


async def test_xsrf_reports_http_500():
    http = Http([Response(500)])
    with pytest.raises(RuntimeError, match="HTTP 500"):
        await auth.xsrf_cookie(http, "https://host.test/base", "token")


async def test_xsrf_preserves_configured_base_path():
    http = Http([cookie_response()])
    await auth.xsrf_cookie(http, "https://host.test/user/alice", "token")
    assert http.calls[0][1] == "https://host.test/user/alice/"


async def test_xsrf_does_not_duplicate_trailing_slash():
    http = Http([cookie_response()])
    await auth.xsrf_cookie(http, "https://host.test/user/alice/", "token")
    assert http.calls[0][1] == "https://host.test/user/alice/"


async def test_xsrf_sends_token_only_in_header_never_in_url():
    token = "top-secret-token"
    http = Http(
        [
            Response(302, {"location": "next?state=public"}),
            cookie_response(),
        ]
    )
    await auth.xsrf_cookie(http, "https://host.test/base", token)
    assert all(token not in call[1] for call in http.calls)
    assert all(call[2] == {"Authorization": f"token {token}"} for call in http.calls)


# --- start_server: ask the hub to start the user's server ---

HUB_BASE = "https://host.test/user/alice"
START_URL = "https://host.test/hub/api/users/alice/server"


@pytest.mark.parametrize("status", [201, 202])
async def test_start_server_reports_starting(status):
    http = Http([Response(status)])

    assert await auth.start_server(http, HUB_BASE, "secret-token") == "starting"
    assert http.calls == [
        (
            "POST",
            START_URL,
            {
                "Authorization": "token secret-token",
                "Accept": "application/json",
                "Content-Length": "0",
            },
        )
    ]


async def test_start_server_reports_running_when_already_running():
    http = Http([Response(400, body=b'{"message": "Server is already running"}')])

    assert await auth.start_server(http, HUB_BASE, "secret-token") == "running"


async def test_start_server_other_400_is_a_validation_error():
    http = Http([Response(400, body=b'{"message": "bad request"}')])

    with pytest.raises(auth.TokenValidationError, match="HTTP 400"):
        await auth.start_server(http, HUB_BASE, "secret-token")


@pytest.mark.parametrize("status", [401, 403])
async def test_start_server_rejected_token(status):
    http = Http([Response(status), REFUSED])

    with pytest.raises(auth.TokenRejected, match=f"HTTP {status}"):
        await auth.start_server(http, HUB_BASE, "bad-token")


@pytest.mark.parametrize("status", [404, 500, 503])
async def test_start_server_other_status_is_a_validation_error(status):
    http = Http([Response(status)])

    with pytest.raises(auth.TokenValidationError, match=f"HTTP {status}"):
        await auth.start_server(http, HUB_BASE, "secret-token")


async def test_start_server_wraps_a_transport_failure():
    class Failing:
        async def request(self, *args):
            raise OSError("connection refused")

    with pytest.raises(auth.TokenValidationError, match="could not start the server"):
        await auth.start_server(Failing(), HUB_BASE, "secret-token")


async def test_start_server_requires_a_user_base_url():
    http = Http([])

    with pytest.raises(auth.TokenValidationError):
        await auth.start_server(http, "https://host.test", "secret-token")
    assert http.calls == []


async def test_start_server_keeps_the_hub_prefix():
    http = Http([Response(202)])

    await auth.start_server(http, "https://host.test/jupyter/user/alice/", "secret-token")

    assert http.calls[0][1] == "https://host.test/jupyter/hub/api/users/alice/server"


# --- verify_token: where /api/me redirects, and what the hub says about the server ---

BASE = "https://hub.example.org/user/alice"


def redirect(location, status=302):
    return Response(status, {"location": location})


def hub_user(payload, status=200):
    return Response(status, {"content-type": "application/json"}, json.dumps(payload).encode())


WHOAMI = "https://hub.example.org/hub/api/user"
VALID = hub_user({"name": "alice", "kind": "user"})
# JupyterHub 6.3.0: a token that is not valid gets a 403 with a null message. Older versions put
# a text in it.
REFUSED = hub_user({"status": 403, "message": None}, 403)
REFUSED_OLD = hub_user({"status": 403, "message": "Forbidden"}, 403)
# A gateway answer: a JSON object with a message, but not the hub's error body.
GATEWAY = hub_user({"message": "Forbidden"}, 403)
NO_PROOF = Response(500, {"content-type": "text/html"}, b"error")


@pytest.mark.parametrize(
    "location",
    [
        "/hub/login?next=%2Fhub%2Fuser%2Falice%2Fapi%2Fme",
        "/login?next=%2F",
        "https://hub.example.org/hub/login?next=%2F",
    ],
)
async def test_redirect_to_login_means_token_refused(location):
    http = Http([redirect(location)])

    with pytest.raises(auth.TokenRejected):
        await auth.verify_token(http, BASE, "secret-token")
    assert len(http.calls) == 1


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_any_redirect_status_is_read_the_same_way(status):
    http = Http([redirect("/hub/login", status)])

    with pytest.raises(auth.TokenRejected):
        await auth.verify_token(http, BASE, "secret-token")


@pytest.mark.parametrize(
    "location",
    ["/hub/spawn/alice", "/hub/user/alice/api/me", "/hub/spawn-pending/alice"],
)
async def test_redirect_to_spawn_asks_the_hub_and_reports_stopped(location):
    http = Http([redirect(location), hub_user({"name": "alice", "servers": {}})])

    with pytest.raises(auth.ServerStopped):
        await auth.verify_token(http, BASE, "secret-token")
    assert len(http.calls) == 2


@pytest.mark.parametrize(
    "location",
    [
        "https://elsewhere.example.org/somewhere/else",
        "/somewhere/else",
    ],
)
async def test_redirect_elsewhere_is_inconclusive_and_names_only_the_path(location):
    http = Http([redirect(location), NO_PROOF])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.verify_token(http, BASE, "secret-token")
    error = caught.value
    assert not isinstance(error, auth.TokenRejected)
    assert type(error).__name__ not in ("ServerStopped", "ServerStarting")
    message = str(error)
    assert "redirect" in message
    assert "/somewhere/else" in message
    assert "example.org" not in message
    assert len(http.calls) == 2


@pytest.mark.parametrize(
    "location",
    [
        "https://sso.other.org/login",
        "https://sso.other.org/oauth2/login?rd=/",
        "https://sso.other.org/hub/login",
        "http://hub.example.org/hub/login",
        "https://hub.example.org:8443/hub/login",
        "/user/alice/login",
        "/hub/loginx",
        "/hub/login/extra",
    ],
)
async def test_login_path_elsewhere_is_inconclusive(location):
    http = Http([redirect(location), NO_PROOF])

    with pytest.raises(auth.TokenValidationError, match="redirect") as caught:
        await auth.verify_token(http, BASE, "secret-token")
    assert not isinstance(caught.value, auth.TokenRejected)
    assert len(http.calls) == 2


@pytest.mark.parametrize(
    "location",
    [
        "/hub/login/",
        "/hub/login/?next=%2F",
        "https://hub.example.org/login",
        "https://hub.example.org:443/hub/login?next=%2F",
    ],
)
async def test_login_path_on_the_same_host_means_token_refused(location):
    http = Http([redirect(location)])

    with pytest.raises(auth.TokenRejected):
        await auth.verify_token(http, BASE, "secret-token")


async def test_login_path_keeps_the_hub_prefix():
    base = "https://hub.example.org/jhub/user/alice"
    with pytest.raises(auth.TokenRejected):
        await auth.verify_token(Http([redirect("/jhub/hub/login")]), base, "t")
    with pytest.raises(auth.TokenValidationError, match="redirect") as caught:
        await auth.verify_token(Http([redirect("/hub/login"), NO_PROOF]), base, "t")
    assert not isinstance(caught.value, auth.TokenRejected)


@pytest.mark.parametrize(
    "location",
    [
        "/hub/spawner-x",
        "/hub/spawn-other/alice",
        "/hub/users/alice",
        "https://evil.example.org/hub/user/alice/",
        "https://evil.example.org/hub/spawn/alice",
        "http://hub.example.org/hub/spawn/alice",
    ],
)
async def test_spawn_path_elsewhere_is_inconclusive(location):
    http = Http([redirect(location), NO_PROOF])

    with pytest.raises(auth.TokenValidationError, match="redirect") as caught:
        await auth.verify_token(http, BASE, "secret-token")
    assert not isinstance(caught.value, auth.TokenRejected)
    assert type(caught.value).__name__ not in ("ServerStopped", "ServerStarting")
    assert len(http.calls) == 2


@pytest.mark.parametrize("location", ["/hub/spawn", "/hub/spawn?next=%2F"])
async def test_exact_spawn_path_means_not_running(location):
    http = Http([redirect(location), hub_user({"servers": {}})])

    with pytest.raises(auth.ServerStopped):
        await auth.verify_token(http, BASE, "secret-token")


async def test_same_host_absolute_spawn_location_asks_the_hub():
    http = Http([redirect("https://hub.example.org/hub/spawn/alice"), hub_user({"servers": {}})])

    with pytest.raises(auth.ServerStopped):
        await auth.verify_token(http, BASE, "secret-token")
    assert http.calls[1][1] == "https://hub.example.org/hub/api/users/alice"


# --- level 2: the hub API says what the server is doing ---


async def test_hub_state_request_uses_the_same_token_and_the_hub_path():
    http = Http([redirect("/hub/spawn/alice"), hub_user({"servers": {}})])

    with pytest.raises(auth.ServerStopped):
        await auth.verify_token(http, BASE, "secret-token")

    method, url, headers = http.calls[1][:3]
    assert method == "GET"
    assert url == "https://hub.example.org/hub/api/users/alice"
    assert headers["Authorization"] == "token secret-token"


@pytest.mark.parametrize("base", [BASE + "/", BASE + "///"])
async def test_hub_state_request_ignores_a_trailing_slash(base):
    http = Http([redirect("/hub/spawn/alice"), hub_user({"servers": {}})])

    with pytest.raises(auth.ServerStopped):
        await auth.verify_token(http, base, "secret-token")
    assert http.calls[1][1] == "https://hub.example.org/hub/api/users/alice"


async def test_hub_state_request_keeps_the_hub_prefix():
    http = Http([redirect("/jhub/hub/spawn/alice"), hub_user({"servers": {}})])

    with pytest.raises(auth.ServerStopped):
        await auth.verify_token(http, "https://hub.example.org/jhub/user/alice/", "t")
    assert http.calls[1][1] == "https://hub.example.org/jhub/hub/api/users/alice"


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "alice", "servers": {}},
        {"name": "alice"},
        {"name": "alice", "pending": None, "servers": {}},
        {"name": "alice", "servers": {"other": {"ready": False, "pending": "spawn"}}},
    ],
)
async def test_no_default_server_means_stopped(payload):
    http = Http([redirect("/hub/spawn/alice"), hub_user(payload)])

    with pytest.raises(auth.ServerStopped):
        await auth.verify_token(http, BASE, "secret-token")


@pytest.mark.parametrize(
    "payload",
    [
        {"servers": {"": {"ready": False, "pending": "spawn"}}},
        {"pending": "spawn", "servers": {}},
        {"pending": "spawn"},
        {"servers": {"": {"ready": False, "pending": "spawn"}}, "pending": None},
    ],
)
async def test_pending_spawn_means_starting(payload):
    http = Http([redirect("/hub/spawn-pending/alice"), hub_user(payload)])

    with pytest.raises(auth.ServerStarting):
        await auth.verify_token(http, BASE, "secret-token")


@pytest.mark.parametrize(
    "payload",
    [
        {"pending": "stop", "servers": {}},
        {"pending": "stop"},
        {"servers": {"": {"ready": False, "pending": "stop"}}},
        {"pending": "stop", "servers": {"": {"ready": True, "pending": None}}},
        {"pending": None, "servers": {"": {"ready": True, "pending": "stop"}}},
    ],
)
async def test_pending_stop_means_stopped(payload):
    http = Http([redirect("/hub/spawn/alice"), hub_user(payload)])

    with pytest.raises(auth.ServerStopped):
        await auth.verify_token(http, BASE, "secret-token")


async def test_ready_default_server_after_a_redirect_means_starting():
    payload = {"servers": {"": {"ready": True, "pending": None}}, "pending": None}
    http = Http([redirect("/hub/spawn/alice"), hub_user(payload)])

    with pytest.raises(auth.ServerStarting):
        await auth.verify_token(http, BASE, "secret-token")


@pytest.mark.parametrize(
    "answer",
    [
        Response(500, {"content-type": "text/html"}, b"error"),
        Response(200, {"content-type": "application/json"}, b"{"),
        Response(200, {"content-type": "application/json"}, b"[]"),
        Response(200, {"content-type": "text/html"}, b"<html>"),
        OSError("network is unreachable"),
    ],
)
async def test_when_the_hub_api_fails_the_server_is_reported_stopped(answer):
    http = Http([redirect("/hub/spawn/alice"), answer])

    with pytest.raises(auth.ServerStopped):
        await auth.verify_token(http, BASE, "secret-token")


async def test_stopped_message_never_holds_the_token():
    http = Http([redirect("/hub/spawn/alice"), hub_user({"servers": {}})])

    with pytest.raises(auth.ServerStopped) as caught:
        await auth.verify_token(http, BASE, "secret-token")
    assert "secret-token" not in str(caught.value)


@pytest.mark.parametrize("status", [400, 404, 500, 503])
async def test_start_server_error_message_never_holds_the_token(status):
    http = Http([Response(status, {"content-type": "application/json"}, b'{"message": "x"}')])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.start_server(http, BASE, "secret-token")
    assert "secret-token" not in str(caught.value)


def test_auth_reexports_the_http_status_error():
    from hubclient import http

    assert auth.HttpStatusError is http.HttpStatusError


async def test_start_server_gets_the_user_url_from_server_user_url(monkeypatch):
    from hubclient import server  # imported here: the old tests run before the module exists

    seen = []

    def fake_user_url(base_url):
        seen.append(base_url)
        return "https://other.test/hub/api/users/zed"

    monkeypatch.setattr(server, "user_url", fake_user_url)
    http = Http([Response(202)])

    await auth.start_server(http, HUB_BASE, "secret-token")

    assert seen == [HUB_BASE]
    assert http.calls[0][1] == "https://other.test/hub/api/users/zed/server"


async def test_start_server_gets_the_server_url_from_server_server_url(monkeypatch):
    from hubclient import server

    seen = []

    def fake_server_url(base_url):
        seen.append(base_url)
        return "https://other.test/hub/api/users/zed/server"

    monkeypatch.setattr(server, "server_url", fake_server_url)
    http = Http([Response(202)])

    await auth.start_server(http, HUB_BASE, "secret-token")

    assert seen == [HUB_BASE]
    assert http.calls[0][1] == "https://other.test/hub/api/users/zed/server"


async def test_start_server_does_not_retry(monkeypatch):
    http = Http([Response(500), Response(202)])

    with pytest.raises(auth.TokenValidationError, match="HTTP 500"):
        await auth.start_server(http, HUB_BASE, "secret-token")

    assert len(http.calls) == 1


# --- the token is judged with or without a running server ---

SPAWN = "/hub/spawn/alice"
NO_PROOFS = [
    Response(500, {"content-type": "text/html"}, b"error"),
    Response(503),
    Response(403, {"content-type": "text/html"}, b"denied"),
    Response(200, {"content-type": "application/json"}, b"{}"),
    OSError("network is unreachable"),
]
DEAD = [
    (Response(500, {"content-type": "text/html"}, b"error"), "HTTP 500"),
    (Response(502), "HTTP 502"),
    (Response(503), "HTTP 503"),
    (Response(504), "HTTP 504"),
    (Response(404), "Jupyter Server 2.0"),
    (Response(405), "Jupyter Server 2.0"),
    (Response(200, {"content-type": "text/html"}, b"<html>"), "application/json"),
    (Response(403, {"content-type": "text/html"}, b"denied"), "unrecognized|application/json"),
    (OSError("connection refused"), "connection refused"),
    (TimeoutError("timed out"), "timed out"),
    (redirect("/somewhere/else"), "/somewhere/else"),
]


def refused_model(status=403, body=None):
    payload = {"status": status, "message": "Forbidden"} if body is None else body
    return hub_user(payload, status)


# a stopped server


@pytest.mark.parametrize("status", [401, 403])
async def test_stopped_server_and_a_refused_token_is_token_rejected(status):
    http = Http([redirect(SPAWN), refused_model(status), REFUSED])

    with pytest.raises(auth.TokenRejected):
        await auth.verify_token(http, BASE, "secret-token")

    assert len(http.calls) == 3
    method, url, headers = http.calls[2][:3]
    assert (method, url) == ("GET", WHOAMI)
    assert headers["Authorization"] == "token secret-token"


@pytest.mark.parametrize("status", [401, 403])
async def test_stopped_server_and_a_refused_token_with_a_proxy_body_is_token_rejected(status):
    model = Response(status, {"content-type": "text/html"}, b"denied")
    http = Http([redirect(SPAWN), model, REFUSED])

    with pytest.raises(auth.TokenRejected):
        await auth.verify_token(http, BASE, "secret-token")


async def test_the_token_check_after_a_stopped_server_keeps_the_hub_prefix():
    base = "https://hub.example.org/jhub/user/alice/"
    http = Http([redirect("/jhub/hub/spawn/alice"), refused_model(), REFUSED])

    with pytest.raises(auth.TokenRejected):
        await auth.verify_token(http, base, "t")

    assert http.calls[2][1] == "https://hub.example.org/jhub/hub/api/user"


@pytest.mark.parametrize("proof", [VALID, *NO_PROOFS[:-1]])
async def test_stopped_server_and_a_token_without_a_refusal_is_server_stopped(proof):
    http = Http([redirect(SPAWN), refused_model(), proof])

    with pytest.raises(auth.ServerStopped):
        await auth.verify_token(http, BASE, "secret-token")

    assert len(http.calls) == 3


async def test_stopped_server_and_the_hub_model_answers_does_not_ask_the_token_check():
    http = Http([redirect(SPAWN), hub_user({"name": "alice", "servers": {}})])

    with pytest.raises(auth.ServerStopped):
        await auth.verify_token(http, BASE, "secret-token")

    assert [call[1] for call in http.calls][1:] == ["https://hub.example.org/hub/api/users/alice"]


@pytest.mark.parametrize("answer", [Response(500), Response(404), OSError("no route")])
async def test_stopped_server_and_another_hub_failure_does_not_ask_the_token_check(answer):
    http = Http([redirect(SPAWN), answer])

    with pytest.raises(auth.ServerStopped):
        await auth.verify_token(http, BASE, "secret-token")

    assert len(http.calls) == 2


# a dead server (a proxy answer, no answer, or an answer that is not Jupyter's)


@pytest.mark.parametrize(("answer", "cause"), DEAD)
async def test_dead_server_and_a_refused_token_is_token_rejected(answer, cause):
    http = Http([answer, REFUSED])

    with pytest.raises(auth.TokenRejected):
        await auth.verify_token(http, BASE, "secret-token")

    assert len(http.calls) == 2
    method, url, headers = http.calls[1][:3]
    assert (method, url) == ("GET", WHOAMI)
    assert headers["Authorization"] == "token secret-token"


@pytest.mark.parametrize(("answer", "cause"), DEAD)
async def test_dead_server_and_a_valid_token_says_so_with_the_first_cause(answer, cause):
    http = Http([answer, VALID])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.verify_token(http, BASE, "secret-token")

    error = caught.value
    message = str(error).lower()
    assert not isinstance(error, auth.TokenRejected)
    assert type(error).__name__ not in ("ServerStopped", "ServerStarting")
    assert "token is valid" in message
    assert "did not answer" in message
    assert re.search(cause.lower(), message)
    assert len(http.calls) == 2


@pytest.mark.parametrize(("answer", "cause"), DEAD)
@pytest.mark.parametrize("proof", NO_PROOFS)
async def test_dead_server_and_no_proof_keeps_the_error_of_today(answer, cause, proof):
    http = Http([answer, proof])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.verify_token(http, BASE, "secret-token")

    error = caught.value
    assert not isinstance(error, auth.TokenRejected)
    assert type(error).__name__ not in ("ServerStopped", "ServerStarting")
    assert "token is valid" not in str(error).lower()
    assert re.search(cause, str(error))


async def test_dead_server_error_of_today_for_a_503_is_unchanged():
    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.verify_token(Http([Response(503), NO_PROOF]), BASE, "secret-token")

    assert str(caught.value) == "GET /api/me returned HTTP 503"


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("body", [b"denied", b"{", {}, {"reason": None}])
async def test_a_refusal_that_proves_nothing_asks_the_token_check(status, body):
    content_type = "text/html" if body == b"denied" else "application/json"
    answer = api_response(status, body, content_type)

    with pytest.raises(auth.TokenRejected):
        await auth.verify_token(Http([answer, REFUSED]), BASE, "secret-token")
    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.verify_token(Http([answer, VALID]), BASE, "secret-token")
    assert not isinstance(caught.value, auth.TokenRejected)
    assert "token is valid" in str(caught.value).lower()


async def test_the_token_check_of_a_dead_server_is_one_try():
    answer = Response(503)
    http = Http([answer] + [OSError("no answer")] * 6)

    with pytest.raises(auth.TokenValidationError):
        await auth.verify_token(http, BASE, "secret-token")

    assert len(http.calls) == 2


async def test_the_token_check_of_a_dead_server_keeps_the_hub_prefix():
    base = "https://hub.example.org/jhub/user/alice/"

    with pytest.raises(auth.TokenRejected):
        await auth.verify_token(Http([Response(503), REFUSED]), base, "t")


async def test_a_dead_server_that_gives_no_answer_still_gets_the_token_check():
    http = Http([OSError("closed"), REFUSED])

    with pytest.raises(auth.TokenRejected):
        await auth.verify_token(http, BASE, "secret-token")


# the answers that are already proof


@pytest.mark.parametrize("status", [401, 403])
async def test_a_json_refusal_on_a_user_url_needs_no_other_request(status):
    http = Http([api_response(status, {"message": "Forbidden"})])

    with pytest.raises(auth.TokenRejected, match=f"HTTP {status}"):
        await auth.verify_token(http, BASE, "secret-token")

    assert len(http.calls) == 1


async def test_a_valid_token_on_a_user_url_needs_no_other_request():
    http = Http([api_response(200, {"identity": {"username": "alice"}, "permissions": {}})])

    await auth.verify_token(http, BASE, "secret-token")

    assert len(http.calls) == 1


async def test_a_login_redirect_needs_no_other_request():
    http = Http([redirect("/hub/login")])

    with pytest.raises(auth.TokenRejected):
        await auth.verify_token(http, BASE, "secret-token")

    assert len(http.calls) == 1


# a base URL that is not a hub user URL


@pytest.mark.parametrize(
    "base", ["https://host.test", "https://host.test/base/", "https://h.test/x/y"]
)
@pytest.mark.parametrize(
    "answer",
    [Response(503), Response(404), Response(302, {"location": "/elsewhere"}), OSError("x")],
)
async def test_a_base_url_that_is_not_a_user_url_asks_no_hub(base, answer):
    http = Http([answer, REFUSED, VALID])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.verify_token(http, base, "secret-token")

    assert not isinstance(caught.value, auth.TokenRejected)
    assert "token is valid" not in str(caught.value).lower()
    assert len(http.calls) == 1


# the token is never in the text of an error


@pytest.mark.parametrize(
    "sequence",
    [
        [Response(503), VALID],
        [Response(503), REFUSED],
        [Response(503), NO_PROOF],
        [OSError("connection to secret-token failed"), VALID],
        [redirect("/hub/spawn/alice"), refused_model(), VALID],
        [redirect("/hub/spawn/alice"), refused_model(), REFUSED],
    ],
)
async def test_no_error_of_verify_token_holds_the_token(sequence):
    http = Http(sequence)

    with pytest.raises(Exception) as caught:
        await auth.verify_token(http, BASE, "secret-token")

    assert "secret-token" not in str(caught.value)
    assert "secret-token" not in repr(caught.value)


# --- start_server: the hub's message and the token check ---


@pytest.mark.parametrize("status", [400, 404, 500, 503])
async def test_start_server_error_carries_the_hub_message(status):
    body = json.dumps({"status": status, "message": "spawn failed: no room"}).encode()
    http = Http([Response(status, {"content-type": "application/json"}, body)])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.start_server(http, HUB_BASE, "secret-token")

    assert str(caught.value) == f"could not start the server: HTTP {status}: spawn failed: no room"


async def test_start_server_error_is_one_line():
    body = b'{"message": "first line\\n\\tsecond   line\\r\\nthird"}'
    http = Http([Response(500, {}, body)])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.start_server(http, HUB_BASE, "secret-token")

    text = str(caught.value)
    assert "\n" not in text and "\r" not in text and "\t" not in text
    assert "first line" in text and "third" in text


async def test_start_server_error_is_cut_at_about_300_characters():
    body = json.dumps({"message": "x" * 2000}).encode()
    http = Http([Response(500, {}, body)])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.start_server(http, HUB_BASE, "secret-token")

    text = str(caught.value)
    assert text.startswith("could not start the server: HTTP 500: xxxx")
    assert len(text) <= 360


@pytest.mark.parametrize(
    "body",
    [b"", b"<html>bad gateway</html>", b"{}", b'{"message": ""}', b'{"message": 7}', b"[]"],
)
async def test_start_server_error_without_a_message_is_as_before(body):
    http = Http([Response(502, {}, body)])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.start_server(http, HUB_BASE, "secret-token")

    assert str(caught.value) == "could not start the server: HTTP 502"


async def test_start_server_error_never_holds_the_token_when_the_hub_echoes_it():
    http = Http([Response(500, {}, b'{"message": "bad token secret-token for alice"}')])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.start_server(http, HUB_BASE, "secret-token")

    assert "secret-token" not in str(caught.value)
    assert "HTTP 500" in str(caught.value)


@pytest.mark.parametrize("status", [401, 403])
async def test_start_server_asks_the_token_check_on_a_refusal(status):
    http = Http([Response(status), REFUSED])

    with pytest.raises(auth.TokenRejected):
        await auth.start_server(http, HUB_BASE, "secret-token")

    assert len(http.calls) == 2
    method, url, headers = http.calls[1][:3]
    assert (method, url) == ("GET", "https://host.test/hub/api/user")
    assert headers["Authorization"] == "token secret-token"


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("check", [REFUSED, REFUSED_OLD])
async def test_start_server_with_a_refused_token_of_either_hub_version(status, check):
    http = Http([Response(status), check])

    with pytest.raises(auth.TokenRejected):
        await auth.start_server(http, HUB_BASE, "secret-token")


EXPIRED = "auth has expired for alice, login again"


def refusal(status, message=EXPIRED):
    body = {"status": status, **({} if message is None else {"message": message})}
    return Response(status, {"content-type": "application/json"}, json.dumps(body).encode())


@pytest.mark.parametrize("status", [401, 403])
async def test_start_server_with_a_valid_token_the_hub_refused_the_start(status):
    http = Http([refusal(status), VALID])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.start_server(http, HUB_BASE, "secret-token")

    error = caught.value
    assert not isinstance(error, auth.TokenRejected)
    assert str(error) == (
        f"the token is valid, but the hub refused the start: HTTP {status}: {EXPIRED}"
    )


@pytest.mark.parametrize("status", [401, 403])
async def test_start_server_with_a_valid_token_and_no_message_ends_at_the_status(status):
    http = Http([refusal(status, None), VALID])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.start_server(http, HUB_BASE, "secret-token")

    assert str(caught.value) == f"the token is valid, but the hub refused the start: HTTP {status}"


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("proof", [GATEWAY, *NO_PROOFS[:-1]])
async def test_start_server_with_no_proof_says_nothing_of_the_token(status, proof):
    http = Http([refusal(status), proof])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.start_server(http, HUB_BASE, "secret-token")

    error = caught.value
    assert not isinstance(error, auth.TokenRejected)
    assert str(error) == f"could not start the server: HTTP {status}: {EXPIRED}"
    assert "token" not in str(error).lower()
    assert "permission" not in str(error).lower()


@pytest.mark.parametrize("status", [401, 403])
async def test_start_server_with_no_proof_and_no_message_ends_at_the_status(status):
    http = Http([refusal(status, None), GATEWAY])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.start_server(http, HUB_BASE, "secret-token")

    assert str(caught.value) == f"could not start the server: HTTP {status}"


@pytest.mark.parametrize("proof", [VALID, GATEWAY])
async def test_start_server_refusal_text_is_one_line_cut_at_300_without_the_token(proof):
    message = "x" * 295 + "secret-token" + " tail\nmore"
    http = Http([refusal(403, message), proof])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.start_server(http, HUB_BASE, "secret-token")

    text = str(caught.value)
    assert "\n" not in text
    assert "xxxx" in text and len(text) <= 400
    # The token is hidden before the cut, so no part of it shows at the cut.
    assert "sec" not in text


async def test_start_server_error_cut_at_300_shows_no_part_of_the_token():
    message = "x" * 295 + "secret-token"
    body = json.dumps({"message": message}).encode()
    http = Http([Response(500, {}, body)])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.start_server(http, HUB_BASE, "secret-token")

    assert "sec" not in str(caught.value)
    assert "xxxx" in str(caught.value)


async def test_start_server_hides_the_token_of_a_failed_request():
    http = Http([OSError("connection to secret-token failed")])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.start_server(http, HUB_BASE, "secret-token")

    assert "secret-token" not in str(caught.value)
    assert "connection to" in str(caught.value)


@pytest.mark.parametrize("proof", [VALID, REFUSED, NO_PROOF])
async def test_a_redirect_elsewhere_hides_the_token_in_its_path(proof):
    http = Http([redirect("/somewhere/secret-token/else"), proof])

    with pytest.raises(Exception) as caught:
        await auth.verify_token(http, BASE, "secret-token")

    assert "secret-token" not in str(caught.value)
    if not isinstance(caught.value, auth.TokenRejected):
        assert "/somewhere/" in str(caught.value)


# --- the token is in no part of the cause chain ---


async def test_a_redirect_to_a_text_that_is_no_url_proves_nothing():
    http = Http([redirect("https://[broken/hub/login"), REFUSED])

    with pytest.raises(auth.TokenRejected):
        await auth.verify_token(http, BASE, "secret-token")
    assert len(http.calls) == 2


def trace(error):
    """The text of the error and of each error in its chain, with no source line of the test."""
    texts = []
    while error is not None:
        texts += [str(error), repr(error)]
        error = error.__cause__ or error.__context__
    return "\n".join(texts)


@pytest.mark.parametrize(
    "sequence",
    [
        [OSError("connect to secret-token failed"), VALID],
        [OSError("connect to secret-token failed"), REFUSED],
        [OSError("connect to secret-token failed"), NO_PROOF],
        [OSError("connect to secret-token failed"), OSError("again secret-token")],
        [redirect("/somewhere/secret-token/else"), VALID],
        [redirect("/somewhere/secret-token/else"), REFUSED],
        [Response(503), VALID],
        [Response(503), REFUSED],
        [redirect("/hub/spawn/alice"), OSError("spawn secret-token"), VALID],
        [redirect("/hub/spawn/alice"), refused_model(), REFUSED],
    ],
)
async def test_no_cause_of_a_verify_token_error_holds_the_token(sequence):
    http = Http(sequence)

    with pytest.raises(Exception) as caught:
        await auth.verify_token(http, BASE, "secret-token")

    assert "secret-token" not in trace(caught.value)


@pytest.mark.parametrize(
    "sequence",
    [
        [OSError("connect to secret-token failed")],
        [Response(403), VALID],
        [Response(403), REFUSED],
        [Response(403), OSError("check secret-token")],
        [Response(500, {}, b'{"message": "bad secret-token"}')],
    ],
)
async def test_no_cause_of_a_start_server_error_holds_the_token(sequence):
    http = Http(sequence)

    with pytest.raises(Exception) as caught:
        await auth.start_server(http, HUB_BASE, "secret-token")

    assert "secret-token" not in trace(caught.value)


# --- a time limit on each request ---


@pytest.fixture
def short_limit(tmp_path):
    """Shorten the option that limits each request of `auth`: requests.answer_timeout."""
    from hubclient.settings import settings

    path = tmp_path / "short.toml"
    path.write_text("[requests]\nanswer_timeout = 0.25\n", encoding="utf-8")
    settings.configure(str(path))
    return 0.25


async def _within(call, seconds=3):
    began = time.monotonic()
    try:
        await call
    finally:
        assert time.monotonic() - began < seconds


async def test_a_server_that_never_answers_with_a_refused_token_is_token_rejected(short_limit):
    http = Http([HANG, REFUSED])

    with pytest.raises(auth.TokenRejected):
        await _within(auth.verify_token(http, BASE, "secret-token"))

    assert len(http.calls) == 2


async def test_a_server_that_never_answers_with_a_valid_token_says_so(short_limit):
    http = Http([HANG, VALID])

    with pytest.raises(auth.TokenValidationError) as caught:
        await _within(auth.verify_token(http, BASE, "secret-token"))

    error = caught.value
    message = str(error).lower()
    assert not isinstance(error, auth.TokenRejected)
    assert "token is valid" in message
    assert "did not answer" in message
    assert "no answer" in message
    assert "0.25" in message


async def test_a_server_that_never_answers_and_no_proof_names_the_wait(short_limit):
    http = Http([HANG, NO_PROOF])

    with pytest.raises(auth.TokenValidationError) as caught:
        await _within(auth.verify_token(http, BASE, "secret-token"))

    message = str(caught.value).lower()
    assert "no answer" in message
    assert "0.25" in message
    assert "token is valid" not in message


@pytest.mark.parametrize("proof", [VALID, REFUSED, NO_PROOF])
async def test_an_empty_timeout_error_never_gives_an_empty_cause(proof):
    http = Http([TimeoutError(), proof])

    with pytest.raises(Exception) as caught:
        await auth.verify_token(http, BASE, "secret-token")

    if not isinstance(caught.value, auth.TokenRejected):
        message = str(caught.value)
        assert "no answer" in message.lower()
        assert not message.rstrip().endswith(":")


async def test_a_server_that_never_answers_the_model_is_reported_stopped(short_limit):
    http = Http([redirect("/hub/spawn/alice"), HANG])

    with pytest.raises(auth.ServerStopped):
        await _within(auth.verify_token(http, BASE, "secret-token"))


async def test_a_start_that_never_answers_ends_with_the_wait_in_the_error(short_limit):
    http = Http([HANG])

    with pytest.raises(auth.TokenValidationError) as caught:
        await _within(auth.start_server(http, HUB_BASE, "secret-token"))

    message = str(caught.value).lower()
    assert "could not start the server" in message
    assert "no answer" in message
    assert "0.25" in message
