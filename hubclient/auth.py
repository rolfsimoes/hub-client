"""Jupyter Server token authentication and XSRF cookie handling."""

import asyncio
import json
import re
from urllib.parse import urljoin, urlsplit

from . import server
from .http import HttpStatusError
from .settings import settings

# Jupyter Server answers a missing or invalid token with one of these.
REJECTED_STATUSES = (401, 403)


class TokenRejected(RuntimeError):
    """Raised when the server rejects the token itself."""


class TokenValidationError(RuntimeError):
    """Raised when the server response cannot prove token validity."""


class ServerStopped(RuntimeError):
    """Raised when the user's server on the hub is not running."""


class ServerStarting(RuntimeError):
    """Raised when the user's server on the hub is still starting."""


_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
_USER_PATH = re.compile(r"^(.*)/user/([^/]+)/*$")
_MESSAGE_LIMIT = 300


def _hide(text, token):
    """Return the text with the token replaced by `***`."""
    return str(text).replace(token, "***") if token else str(text)


async def _request(http, method, url, token, failure, extra=None):
    """Send a request with the token and return the response.

    With no response, raise a `TokenValidationError`: `failure`, then the cause. It is raised
    outside the handler, so the error of the connection, which can hold the token, is not in its
    chain.
    """
    headers = {"Authorization": f"token {token}", "Accept": "application/json", **(extra or {})}
    limit = settings.get("requests.answer_timeout")
    try:
        async with asyncio.timeout(limit) as clock:
            return await http.request(method, url, headers)
    except Exception as error:
        cause = f"no answer in {limit:g} seconds" if clock.expired() else str(error) or "no answer"
    raise TokenValidationError(f"{failure}: {_hide(cause, token)}")


async def _token_valid(http, base_url, token):
    """Ask the hub once about the token: True (valid), False (refused) or None (no proof)."""
    try:
        return await server.token_valid(http, base_url, token, tries=1)
    except Exception:
        return None


def _hub_user_url(base_url):
    """Return the hub API URL of the user named in a `.../user/<name>` base URL."""
    try:
        return server.user_url(base_url)
    except ValueError as error:
        raise TokenValidationError(str(error)) from error


def _hub_server_url(base_url):
    try:
        return server.server_url(base_url)
    except ValueError as error:
        raise TokenValidationError(str(error)) from error


async def _server_state(http, base_url, token):
    """Ask the hub API about the default server: "starting", "stopped" or, when the hub refuses
    the token, "refused"."""
    try:
        url = _hub_user_url(base_url)
        response = await _request(http, "GET", url, token, "the hub did not answer")
        if response.status in REJECTED_STATUSES:
            refused = await _token_valid(http, base_url, token) is False
            return "refused" if refused else "stopped"
        if response.status != 200:
            return "stopped"
        data = json.loads(response.body)
    except Exception:
        return "stopped"
    if not isinstance(data, dict):
        return "stopped"
    servers = data.get("servers")
    default = servers.get("") if isinstance(servers, dict) else None
    pending = data.get("pending")
    if isinstance(default, dict):
        pending = pending or default.get("pending")
        return "stopped" if pending == "stop" else "starting"
    return "starting" if pending == "spawn" else "stopped"


def _hub_prefix(base_url):
    match = _USER_PATH.match(urlsplit(base_url).path)
    return match.group(1) if match else ""


async def _read_redirect(http, base_url, token, response):
    location = response.headers.get("location", "")
    try:
        parts = urlsplit(location)
        trusted = (not parts.scheme and not parts.netloc) or _same_host(base_url, location)
    except ValueError:  # the location is not a URL
        parts, trusted = urlsplit(""), False
    path = parts.path
    prefix = _hub_prefix(base_url)
    plain = path.rstrip("/")
    if trusted and plain in (prefix + "/hub/login", prefix + "/login"):
        raise TokenRejected("GET /api/me redirected to the hub login")
    if trusted and (
        plain == prefix + "/hub/spawn"
        or path.startswith(
            (prefix + "/hub/spawn/", prefix + "/hub/spawn-pending/", prefix + "/hub/user/")
        )
    ):
        state = await _server_state(http, base_url, token)
        if state == "refused":
            raise TokenRejected("the hub refused the token")
        if state == "starting":
            raise ServerStarting("the user's server on the hub is starting")
        raise ServerStopped("the user's server on the hub is not running")
    target = _hide(path, token) or "(none)"
    raise TokenValidationError(f"GET /api/me returned a redirect to {target}")


def _json_object(response):
    content_type = response.headers.get("content-type", "")
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise TokenValidationError("GET /api/me did not return application/json")
    try:
        data = json.loads(response.body)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise TokenValidationError("GET /api/me returned invalid JSON") from error
    if not isinstance(data, dict):
        raise TokenValidationError("GET /api/me JSON response is not an object")
    return data


async def verify_token(http, base_url, token):
    """Verify a token through Jupyter Server's authentication-only API.

    When the server's answer proves nothing, the hub judges the token. Success
    proves validity, ``TokenRejected`` proves invalidity, and every other
    outcome does not refuse the token, so callers retain it.
    """
    try:
        await _ask_server(http, base_url, token)
    except TokenValidationError as error:
        valid = await _token_valid(http, base_url, token)
        if valid is None:
            raise
        if not valid:
            raise TokenRejected("the hub refused the token") from error
        raise TokenValidationError(
            f"the token is valid, but the server did not answer: {error}"
        ) from error


async def _ask_server(http, base_url, token):
    """Verify the token with `GET /api/me` of the user's server."""
    url = base_url.rstrip("/") + "/api/me"
    response = await _request(http, "GET", url, token, "GET /api/me failed")

    if response.status in _REDIRECT_STATUSES:
        await _read_redirect(http, base_url, token, response)
    if response.status in (404, 405):
        raise TokenValidationError("Jupyter Server 2.0 or newer with GET /api/me is required")
    if response.status in REJECTED_STATUSES:
        data = _json_object(response)
        if not isinstance(data.get("message"), str) or not data["message"]:
            raise TokenValidationError(
                f"GET /api/me returned unrecognized HTTP {response.status} JSON"
            )
        raise TokenRejected(f"GET /api/me returned HTTP {response.status}")
    if response.status != 200:
        raise TokenValidationError(f"GET /api/me returned HTTP {response.status}")

    data = _json_object(response)
    identity = data.get("identity")
    permissions = data.get("permissions")
    if (
        not isinstance(identity, dict)
        or not isinstance(identity.get("username"), str)
        or not identity["username"]
        or not isinstance(permissions, dict)
        or not all(
            isinstance(resource, str)
            and isinstance(actions, list)
            and all(isinstance(action, str) for action in actions)
            for resource, actions in permissions.items()
        )
    ):
        raise TokenValidationError(
            "GET /api/me did not return valid identity and permissions models"
        )


async def start_server(http, base_url, token):
    """Ask the hub to start the user's server; return "starting" or "running"."""
    failure = "could not start the server"
    url = _hub_server_url(base_url)
    response = await _request(http, "POST", url, token, failure, {"Content-Length": "0"})
    if response.status in (201, 202):
        return "starting"
    if response.status == 400 and b"already running" in response.body.lower():
        return "running"
    if response.status in REJECTED_STATUSES:
        valid = await _token_valid(http, base_url, token)
        if valid is False:
            raise TokenRejected(f"the hub returned HTTP {response.status}")
        if valid:
            failure = "the token is valid, but the hub refused the start"
    cause = f"HTTP {response.status}"
    message = _hide(server.hub_message(response.body), token)[:_MESSAGE_LIMIT]
    if message:
        cause += f": {message}"
    raise TokenValidationError(f"{failure}: {cause}")


def _default_port(scheme):
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    return None


def _same_host(origin, target):
    base = urlsplit(origin)
    nxt = urlsplit(target)
    if not nxt.scheme or nxt.hostname is None or base.hostname is None:
        return False
    if nxt.scheme != base.scheme or nxt.hostname != base.hostname:
        return False
    return (nxt.port or _default_port(nxt.scheme)) == (base.port or _default_port(base.scheme))


async def xsrf_cookie(http, base_url, token):
    url = base_url.rstrip("/") + "/"
    redirect_statuses = (301, 302, 303, 307, 308)
    for attempt in range(4):
        response = await http.request("GET", url, {"Authorization": f"token {token}"})
        if response.status >= 400:
            raise HttpStatusError(
                response.status,
                f"Jupyter Server returned HTTP {response.status}",
            )
        for cookie in response.headers.get("set-cookie", []):
            first = cookie.split(";", 1)[0]
            if first.startswith("_xsrf="):
                value = first.split("=", 1)[1]
                if not value:
                    raise RuntimeError("Jupyter Server returned an empty _xsrf cookie")
                return value
        if response.status in redirect_statuses:
            if "location" not in response.headers:
                raise RuntimeError("redirect without Location")
            if attempt == 3:
                raise RuntimeError("redirect limit exceeded without an _xsrf cookie")
            url = urljoin(url, response.headers["location"])
            if not _same_host(base_url, url):
                raise RuntimeError("refusing to follow a redirect to another host")
            continue
        break
    raise RuntimeError("Jupyter Server did not return an _xsrf cookie")


def headers(token, xsrf):
    return {"Authorization": f"token {token}", "Cookie": f"_xsrf={xsrf}"}
