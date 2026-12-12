import json

import pytest

from hubclient import auth

pytestmark = pytest.mark.unit


class Response:
    def __init__(self, status=200, headers=None, body=b""):
        self.status = status
        self.headers = headers or {}
        self.body = body


class Http:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def request(self, *args):
        self.calls.append(args)
        answer = self.responses.pop(0)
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
    http = Http([Response(status)])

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
    http = Http([redirect(location)])

    with pytest.raises(auth.TokenValidationError) as caught:
        await auth.verify_token(http, BASE, "secret-token")
    error = caught.value
    assert not isinstance(error, auth.TokenRejected)
    assert type(error).__name__ not in ("ServerStopped", "ServerStarting")
    message = str(error)
    assert "redirect" in message
    assert "/somewhere/else" in message
    assert "example.org" not in message
    assert len(http.calls) == 1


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
    http = Http([redirect(location)])

    with pytest.raises(auth.TokenValidationError, match="redirect") as caught:
        await auth.verify_token(http, BASE, "secret-token")
    assert not isinstance(caught.value, auth.TokenRejected)
    assert len(http.calls) == 1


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
        await auth.verify_token(Http([redirect("/hub/login")]), base, "t")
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
    http = Http([redirect(location)])

    with pytest.raises(auth.TokenValidationError, match="redirect") as caught:
        await auth.verify_token(http, BASE, "secret-token")
    assert not isinstance(caught.value, auth.TokenRejected)
    assert type(caught.value).__name__ not in ("ServerStopped", "ServerStarting")
    assert len(http.calls) == 1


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
        Response(403, {"content-type": "application/json"}, b'{"message": "no"}'),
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
