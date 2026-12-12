"""Jupyter Server token authentication and XSRF cookie handling."""

import json
import re
from urllib.parse import urljoin, urlsplit

from . import server
from .http import HttpStatusError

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
    """Ask the hub API whether the default server is starting or stopped."""
    headers = {"Authorization": f"token {token}", "Accept": "application/json"}
    try:
        response = await http.request("GET", _hub_user_url(base_url), headers)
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
    parts = urlsplit(location)
    path = parts.path
    trusted = (not parts.scheme and not parts.netloc) or _same_host(base_url, location)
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
        if await _server_state(http, base_url, token) == "starting":
            raise ServerStarting("the user's server on the hub is starting")
        raise ServerStopped("the user's server on the hub is not running")
    raise TokenValidationError(f"GET /api/me returned a redirect to {path or '(none)'}")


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

    Success proves validity, ``TokenRejected`` proves invalidity, and every
    other outcome is deliberately inconclusive so callers retain the token.
    """
    url = base_url.rstrip("/") + "/api/me"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/json",
    }
    try:
        response = await http.request("GET", url, headers)
    except Exception as error:
        raise TokenValidationError(f"GET /api/me failed: {error}") from error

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
    headers = {"Authorization": f"token {token}", "Accept": "application/json"}
    try:
        url = _hub_server_url(base_url)
        response = await http.request("POST", url, {**headers, "Content-Length": "0"})
    except TokenValidationError:
        raise
    except Exception as error:
        raise TokenValidationError(f"could not start the server: {error}") from error
    if response.status in (201, 202):
        return "starting"
    if response.status in REJECTED_STATUSES:
        raise TokenRejected(f"the hub returned HTTP {response.status}")
    if response.status == 400 and b"already running" in response.body.lower():
        return "running"
    raise TokenValidationError(f"could not start the server: HTTP {response.status}")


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
