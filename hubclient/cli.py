"""The `hub` command line: `hub [--mask] [--remote NAME] server|remote|settings VERB`."""

import argparse
import asyncio
import getpass
import json
import os
import re
import sys
import time
from datetime import UTC, datetime

from . import registry, server
from .http import HttpClient
from .mask import Mask
from .settings import SettingsError, settings
from .transport import ConnectionTransport, build_ssl_context

REFUSED = "hub: the hub refused the token"
# Each wait of a command: the variable that sets it, and the option when the variable is not set.
WAITS = {
    "pause": ("HUB_CLI_RETRY_INTERVAL", "requests.pause"),
    "interval": ("HUB_CLI_RETRY_INTERVAL", "server.start_interval"),
    "start_limit": ("HUB_CLI_RETRY_LIMIT", "server.start_limit"),
    "poll": ("HUB_CLI_RETRY_INTERVAL", "server.poll"),
    "stop_limit": ("HUB_CLI_RETRY_LIMIT", "server.stop_limit"),
    "timeout": ("HUB_CLI_REQUEST_TIMEOUT", "requests.answer_timeout"),
}


class _Fail(Exception):
    """A command failure: the exit status and the line for stderr."""

    def __init__(self, status, line):
        super().__init__(line)
        self.status = status
        self.line = line


class _Refused(_Fail):
    """The hub refused the token."""


class _Tracked:
    """An HTTP client that notes when a start (POST) or a stop (DELETE) went through."""

    def __init__(self, http):
        self._http = http
        self.changed = False

    async def request(self, method, url, headers=None, body=b""):
        response = await self._http.request(method, url, headers, body)
        if method in ("POST", "DELETE") and response.status not in (401, 403):
            self.changed = True
        return response

    async def open_response(self, method, url, headers=None):
        return await self._http.open_response(method, url, headers)


class _MaskAll:
    """Several masks, one per hub URL, used as one."""

    def __init__(self, urls):
        self._masks = [Mask(url) for url in urls]

    def apply(self, line):
        for mask in self._masks:
            line = mask.apply(line)
        return line


class _Printer:
    """Every line the command prints goes through here, so `--mask` and the token rule hold."""

    def __init__(self, mask=None):
        self.mask = mask
        self._tokens = []

    def hide(self, token):
        """Mask this token in every line from now on."""
        if token and token not in self._tokens:
            self._tokens.append(token)

    def _clean(self, line):
        return self._hidden(" ".join(str(line).split()))

    def _hidden(self, line):
        for token in self._tokens:
            line = line.replace(token, "***")
        return self.mask.apply(line) if self.mask else line

    def out(self, line):
        print(self._clean(line), file=sys.stdout, flush=True)

    def out_as_is(self, line):
        """Print a line with its spaces as they are, for a path that a person copies."""
        print(self._hidden(line), file=sys.stdout, flush=True)

    def err(self, line):
        print(self._clean(line), file=sys.stderr, flush=True)


class _Session:
    """What the commands need: the hub URL, the token and the waits."""

    def __init__(
        self, base_url, token, http, pause, interval, start_limit, poll, stop_limit, timeout
    ):
        self.base_url = base_url
        self.token = token
        self.http = http
        self.pause = pause
        self.interval = interval
        self.start_limit = start_limit
        self.poll = poll
        self.stop_limit = stop_limit
        self.timeout = timeout

    @property
    def calls(self):
        """The keywords every `server` call takes."""
        return {"pause": self.pause, "timeout": self.timeout}


def _parser():
    parser = argparse.ArgumentParser(
        prog="hub",
        description="Command line client for JupyterHub and Jupyter Server.",
        epilog="Environment: HUB_CLI_URL (a server URL .../user/NAME/; the registry is not read), "
        "HUB_CLI_TOKEN, HUB_CLI_SOCKS_HOST, HUB_CLI_SOCKS_PORT, HUB_CLI_INSECURE_TLS=1, "
        "HUB_CLI_IMAGE, HUB_CLI_REMOTE (the remote to use), HUB_CLI_CONFIG_DIR (the folder of "
        "the registry and of the settings file), HUB_CLI_REQUEST_TIMEOUT (the deadline of each hub "
        "request in seconds). A variable wins over the value of the remote and over the settings "
        "file.",
    )
    parser.add_argument(
        "--mask",
        action="store_true",
        help="hide user, host, path, address and home folder values",
    )
    parser.add_argument(
        "--remote",
        metavar="NAME",
        help="the remote to use (default: HUB_CLI_REMOTE, then the default)",
    )
    groups = parser.add_subparsers(dest="group", metavar="GROUP", required=True)
    group = groups.add_parser("server", help="the user's default server")
    verbs = group.add_subparsers(dest="verb", metavar="VERB", required=True)
    verbs.add_parser("ls", help="one line: state, profile, image, age")
    verbs.add_parser("get", help="the server model in detail")
    new = verbs.add_parser("new", help="start the server and follow the progress")
    new.add_argument("profile")
    new.add_argument("image", nargs="?", help="default: HUB_CLI_IMAGE, then the remote's image")
    change = verbs.add_parser("set", help="stop the server if it runs, then start it")
    change.add_argument("profile")
    change.add_argument("image", nargs="?", help="default: HUB_CLI_IMAGE, then the remote's image")
    verbs.add_parser("rm", help="stop the server and wait until it stops")
    _remote_parser(groups)
    _settings_parser(groups)
    return parser


def _remote_parser(groups):
    group = groups.add_parser("remote", help="the registry of hubs: URL and token of each")
    verbs = group.add_subparsers(dest="verb", metavar="VERB", required=True)
    verbs.add_parser("ls", help="one line per remote")
    get = verbs.add_parser("get", help="one remote in detail (never the token)")
    get.add_argument("name")
    new = verbs.add_parser("new", help="add a remote; the token is asked, checked and stored")
    new.add_argument("name")
    new.add_argument("url", help="the server URL .../user/NAME/")
    new.add_argument("--socks", metavar="HOST:PORT", help="reach the hub through this SOCKS5 proxy")
    new.add_argument("--image", help="the image of `server new` and `server set`")
    new.add_argument("--insecure-tls", action="store_true", help="do not verify the certificate")
    change = verbs.add_parser("set", help="change a remote")
    change.add_argument("name")
    change.add_argument("--url", help="the server URL .../user/NAME/")
    change.add_argument("--socks", metavar="HOST:PORT", help="reach the hub through this proxy")
    change.add_argument("--no-socks", action="store_true", help="no proxy")
    change.add_argument("--image", help="the image of `server new` and `server set`")
    change.add_argument("--insecure-tls", action="store_true", help="do not verify the certificate")
    change.add_argument("--secure-tls", action="store_true", help="verify the certificate")
    change.add_argument("--token", action="store_true", help="ask for a new token")
    change.add_argument("--default", action="store_true", help="make this the default remote")
    rm = verbs.add_parser("rm", help="remove a remote")
    rm.add_argument("name")


def _settings_parser(groups):
    group = groups.add_parser("settings", help="the options: times, tries and limits")
    verbs = group.add_subparsers(dest="verb", metavar="VERB", required=True)
    verbs.add_parser("ls", help="one line per option: its value and where it comes from")
    verbs.add_parser("new", help="make the settings file, with every option as a comment")


def _number(name):
    value = os.environ.get(name)
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        raise _Fail(2, f"hub: {name} is not a number") from None


def _ask_token(printer, hint="enter one"):
    """The token from the hidden prompt on a terminal, else one line of stdin."""
    token = None
    if sys.stdin is not None and sys.stdin.isatty():
        token = getpass.getpass("Hub token: ")
    elif sys.stdin is not None:
        token = sys.stdin.readline().rstrip("\r\n")
    if not token:
        raise _Fail(2, f"hub: a token is required ({hint})")
    printer.hide(token)
    return token


def _load(folder):
    try:
        return registry.load(folder)
    except registry.RegistryError as error:
        raise _Fail(2, f"hub: {error}") from None


def _save(folder, reg):
    try:
        registry.save(folder, reg)
    except registry.RegistryError as error:
        raise _Fail(2, f"hub: {error}") from None


def _check_url(url, label):
    try:
        server.user_url(url)
    except ValueError:
        raise _Fail(2, f"hub: {label} is not a user URL (.../user/NAME/)") from None


def _route(socks_host, socks_port, insecure_tls):
    """The connection settings: a variable wins over the value of the remote."""
    host = os.environ.get("HUB_CLI_SOCKS_HOST") or None
    port = os.environ.get("HUB_CLI_SOCKS_PORT") or None
    if host is not None or port is not None:
        if (host is None) != (port is None):
            raise _Fail(2, "hub: HUB_CLI_SOCKS_HOST and HUB_CLI_SOCKS_PORT go together")
        try:
            port = int(port)
        except ValueError:
            raise _Fail(2, "hub: HUB_CLI_SOCKS_PORT is not a number") from None
    else:
        host, port = socks_host, socks_port
    tls = os.environ.get("HUB_CLI_INSECURE_TLS")
    return host, port, (tls == "1") if tls else insecure_tls


def _http(host, port, insecure_tls, waits):
    context = build_ssl_context(insecure_tls)
    return HttpClient(
        transport=ConnectionTransport(host, port, context),
        # A longer deadline of a request must not end earlier by silence.
        idle_limit=max(settings.get("requests.answer_timeout"), waits["timeout"]),
    )


def _waits():
    """The waits in seconds. A wrong settings file is always found here, before any request."""
    waits = {}
    for wait, (variable, name) in WAITS.items():
        option, given = settings.get(name), _number(variable)
        waits[wait] = option if given is None else given
    return waits


def _image(args, remote, name=None):
    image = args.image or os.environ.get("HUB_CLI_IMAGE") or (remote.image if remote else None)
    if not image:
        if name:
            raise _Fail(
                2,
                "hub: no image: give IMAGE, set HUB_CLI_IMAGE or run "
                f"`hub remote set {name} --image`",
            )
        raise _Fail(2, "hub: no image: give IMAGE or set HUB_CLI_IMAGE")
    return image


def _state(model):
    if model is None:
        return "stopped"
    pending = model.get("pending")
    if pending == "stop":
        return "stopping"
    if pending:
        return "starting"
    return "running" if model.get("ready") else "stopped"


def _age(stamp):
    try:
        moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return "?"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    seconds = max(0, int((datetime.now(UTC) - moment).total_seconds()))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    if days:
        return f"{days}d{hours}h"
    if hours:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m" if minutes else f"{seconds}s"


def _options(model):
    options = model.get("user_options") if model else None
    return options if isinstance(options, dict) else {}


def _message(body, token):
    """The text of an answer in one line, at most 200 characters, with the token hidden first."""
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body)
    try:
        data = json.loads(text)
        found = data.get("message") if isinstance(data, dict) else None
    except ValueError:
        found = None
    found = found if isinstance(found, str) else text
    return " ".join(found.split()).replace(token, "***")[:200] or "no message from the hub"


async def _checked(call, http, url, token, **waits):
    """Await `call`; an error answer of the hub becomes a command failure.

    On a 401 or 403 the hub tells if it refuses the token or only this request.
    """
    try:
        return await call
    except server.HubError as error:
        status, text, message = error.status, error.text, error.message
    if status not in (401, 403):
        raise _Fail(1, f"hub: http {status}: {message}")
    try:
        valid = await server.token_valid(http, url, token, **waits)
    except Exception:
        valid = False  # no proof: the 401 or 403 stands
    if valid:
        line = f"hub: the token is valid, but the hub refused the request: http {status}"
        raise _Fail(1, f"{line}: {text}" if text else line)
    raise _Refused(3, REFUSED)


async def _ls(session, printer):
    model = await server.server_model(
        session.http, session.base_url, session.token, **session.calls
    )
    state = _state(model)
    if state == "stopped":
        printer.out("server stopped")
        return 0
    options = _options(model)
    profile, image = options.get("profile") or "-", options.get("image") or "-"
    up, idle = _age(model.get("started")), _age(model.get("last_activity"))
    printer.out(f"server {state} {profile} {image} up {up} idle {idle}")
    return 0


async def _get(session, printer):
    model = await server.server_model(
        session.http, session.base_url, session.token, **session.calls
    )
    state = _state(model)
    if state == "stopped":
        printer.out("state: stopped")
        return 0
    options = _options(model)
    printer.out(f"state: {state}")
    printer.out(f"profile: {options.get('profile') or '-'}")
    printer.out(f"image: {options.get('image') or '-'}")
    printer.out(f"started: {model.get('started') or '-'}")
    printer.out(f"last activity: {model.get('last_activity') or '-'}")
    printer.out(f"url: {model.get('url') or '-'}")
    return 0


async def _follow(session, printer):
    """Print the hub's progress lines; return 0 when the server is ready."""
    began = time.monotonic()
    percent = 0
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.get("server.progress_limit")
    events = server.progress(
        session.http, session.base_url, session.token, **session.calls
    ).__aiter__()
    try:
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise _Fail(1, "hub: the server did not start in time")
            try:
                event = await asyncio.wait_for(events.__anext__(), remaining)
            except StopAsyncIteration:
                raise _Fail(1, "hub: the progress stream ended early") from None
            except TimeoutError:
                if loop.time() < deadline:
                    raise
                raise _Fail(1, "hub: the server did not start in time") from None
            if isinstance(event.get("progress"), int | float):
                percent = int(event["progress"])
            message = event.get("message")
            if message:
                minutes, seconds = divmod(int(time.monotonic() - began), 60)
                printer.out(f"{minutes}:{seconds:02d} {percent}% {message}")
            if event.get("failed"):
                printer.out("server: start failed")
                return 1
            if event.get("ready"):
                printer.out("server: ready")
                return 0
    finally:
        await events.aclose()


async def _new(session, printer, profile, image):
    status, body = await server.start(
        session.http,
        session.base_url,
        session.token,
        {"profile": profile, "image": image},
        interval=session.interval,
        limit=session.start_limit,
        **session.calls,
    )
    if status == 201:
        printer.out("server: ready")
        return 0
    if status != 202:
        message = _message(body, session.token)
        if status == 400 and "already running" in message.lower():
            raise _Fail(1, "hub: the server is already running; use `hub server set` to change it")
        if status in (401, 403):
            message = server.hub_message(body)
        raise server.HubError(status, message if status >= 400 else "unexpected answer")
    return await _follow(session, printer)


async def _rm(session, printer):
    model = await server.server_model(
        session.http, session.base_url, session.token, **session.calls
    )
    if model is None:
        printer.out("server: stopped")
        return 0
    return await _stop(session, printer)


async def _stop(session, printer):
    status = await server.stop(session.http, session.base_url, session.token, **session.calls)
    if status == 202:
        stopped = await server.wait_stopped(
            session.http,
            session.base_url,
            session.token,
            session.poll,
            session.stop_limit,
            **session.calls,
        )
        if not stopped:
            raise _Fail(1, "hub: the server did not stop in time")
    printer.out("server: stopped")
    return 0


async def _set(session, printer, profile, image):
    model = await server.server_model(
        session.http, session.base_url, session.token, **session.calls
    )
    if model is not None:
        await _stop(session, printer)
    return await _new(session, printer, profile, image)


async def _run(args, session, printer, image):
    if args.verb == "ls":
        return await _ls(session, printer)
    if args.verb == "get":
        return await _get(session, printer)
    if args.verb == "rm":
        return await _rm(session, printer)
    if args.verb == "new":
        return await _new(session, printer, args.profile, image)
    return await _set(session, printer, args.profile, image)


def _choose(args, reg):
    """The name of the remote a `server` command uses."""
    name = args.remote or os.environ.get("HUB_CLI_REMOTE")
    if name:
        if name not in reg.remotes:
            raise _Fail(2, f"hub: no remote named {name}")
        return name
    if reg.default:
        return reg.default
    if len(reg.remotes) == 1:
        return next(iter(reg.remotes))
    if not reg.remotes:
        raise _Fail(2, "hub: no remote is set: add one with `hub remote new NAME URL`")
    raise _Fail(
        2, "hub: several remotes and none is chosen: use --remote, HUB_CLI_REMOTE or a default"
    )


def _verify(url, token, route, waits):
    """Check a token with the hub before it is stored."""
    http = _http(*route, waits)
    calls = {"pause": waits["pause"], "timeout": waits["timeout"]}
    call = server.server_model(http, url, token, **calls)
    asyncio.run(_checked(call, http, url, token, **calls))


def _go(args, session, printer, image):
    call = _run(args, session, printer, image)
    return asyncio.run(
        _checked(call, session.http, session.base_url, session.token, **session.calls)
    )


def _renew(name, remote, reg, folder, session, printer, waits):
    """The hub refused the stored token: ask a new one, check it and store it."""
    if sys.stdin is None or not sys.stdin.isatty():
        raise _Fail(
            3,
            f"hub: the hub refused the token of remote {name}; run `hub remote set {name} --token`",
        )
    printer.err(f"hub: the hub refused the token of remote {name}")
    token = _ask_token(printer)
    _verify(
        remote.url, token, _route(remote.socks_host, remote.socks_port, remote.insecure_tls), waits
    )
    remote.token = token
    _save(folder, reg)
    session.token = token


def _server(args, printer):
    name = remote = reg = folder = None
    url = os.environ.get("HUB_CLI_URL")
    if url:
        if args.remote:
            raise _Fail(2, "hub: --remote cannot be used with HUB_CLI_URL")
        _check_url(url, "HUB_CLI_URL")
    else:
        folder = settings.folder()
        reg = _load(folder)
        name = _choose(args, reg)
        remote = reg.remotes[name]
        url = remote.url
        _check_url(url, f"the URL of remote {name}")
    if args.mask:
        printer.mask = Mask(url)
    waits = _waits()
    host, port, insecure = _route(
        remote.socks_host if remote else None,
        remote.socks_port if remote else None,
        remote.insecure_tls if remote else False,
    )
    http = _Tracked(_http(host, port, insecure, waits))
    image = _image(args, remote, name) if args.verb in ("new", "set") else None
    token, stored = os.environ.get("HUB_CLI_TOKEN"), False
    if token:
        printer.hide(token)
    elif remote:
        token, stored = remote.token, True
        printer.hide(token)
    else:
        token = _ask_token(printer, "set HUB_CLI_TOKEN or enter one")
    session = _Session(url, token, http, **waits)
    try:
        return _go(args, session, printer, image)
    except _Refused:
        if not stored:
            raise
        if http.changed:
            raise _Fail(
                3,
                f"hub: the hub refused the token of remote {name} after a change was sent; "
                f"run `hub remote set {name} --token`",
            ) from None
        _renew(name, remote, reg, folder, session, printer, waits)
        return _go(args, session, printer, image)


def _socks(value):
    """Split HOST:PORT; return (host, port)."""
    host, _, port = value.rpartition(":")
    if not host or not port.isascii() or not port.isdigit() or not 0 < int(port) < 65536:
        raise _Fail(2, "hub: --socks takes HOST:PORT")
    return host, int(port)


def _remote_ls(reg, printer):
    for name in sorted(reg.remotes):
        mark = " (default)" if name == reg.default else ""
        printer.out(f"remote {name} {reg.remotes[name].url}{mark}")
    return 0


def _remote_get(args, reg, printer):
    remote = _known(args.name, reg)
    socks = f"{remote.socks_host}:{remote.socks_port}" if remote.socks_host else "-"
    printer.out(f"name: {args.name}")
    printer.out(f"url: {remote.url}")
    printer.out(f"socks: {socks}")
    printer.out(f"image: {remote.image or '-'}")
    printer.out(f"insecure tls: {'yes' if remote.insecure_tls else 'no'}")
    printer.out(f"default: {'yes' if reg.default == args.name else 'no'}")
    printer.out("token: stored")
    return 0


def _known(name, reg):
    if name not in reg.remotes:
        raise _Fail(2, f"hub: no remote named {name}")
    return reg.remotes[name]


def _remote_new(args, reg, folder, printer):
    try:
        registry.check_name(args.name)
    except registry.RegistryError as error:
        raise _Fail(2, f"hub: {error}") from None
    if args.name in reg.remotes:
        raise _Fail(1, f"hub: remote {args.name} exists; change it with `hub remote set`")
    _check_url(args.url, "the URL")
    host, port = _socks(args.socks) if args.socks else (None, None)
    waits = _waits()
    token = _ask_token(printer)
    remote = registry.Remote(args.url, token, host, port, args.image, args.insecure_tls)
    _verify(remote.url, token, _route(host, port, args.insecure_tls), waits)
    first = not reg.remotes
    reg.remotes[args.name] = remote
    if first:
        reg.default = args.name
    _save(folder, reg)
    printer.out(f"remote {args.name}: stored")
    return 0


def _remote_set(args, reg, folder, printer):
    old = _known(args.name, reg)
    if args.socks and args.no_socks:
        raise _Fail(2, "hub: --socks and --no-socks cannot go together")
    if args.insecure_tls and args.secure_tls:
        raise _Fail(2, "hub: --insecure-tls and --secure-tls cannot go together")
    if args.url:
        _check_url(args.url, "the URL")
    new = registry.Remote(**vars(old))
    new.url = args.url or old.url
    if args.socks:
        new.socks_host, new.socks_port = _socks(args.socks)
    if args.no_socks:
        new.socks_host = new.socks_port = None
    if args.image:
        new.image = args.image
    if args.insecure_tls or args.secure_tls:
        new.insecure_tls = bool(args.insecure_tls)
    checked = args.token or args.url
    waits = _waits() if checked else None
    if args.token:
        new.token = _ask_token(printer)
    if checked:
        route = _route(new.socks_host, new.socks_port, new.insecure_tls)
        printer.hide(new.token)
        _verify(new.url, new.token, route, waits)
    reg.remotes[args.name] = new
    if args.default:
        reg.default = args.name
    _save(folder, reg)
    printer.out(f"remote {args.name}: stored")
    return 0


def _remote_rm(args, reg, folder, printer):
    _known(args.name, reg)
    del reg.remotes[args.name]
    if reg.default == args.name:
        reg.default = None
    _save(folder, reg)
    printer.out(f"remote {args.name}: removed")
    return 0


def _remote(args, printer):
    folder = settings.folder()
    reg = _load(folder)
    if args.mask:
        urls = [r.url for r in reg.remotes.values()] + [getattr(args, "url", None) or ""]
        printer.mask = _MaskAll(urls)
    if args.verb == "ls":
        return _remote_ls(reg, printer)
    if args.verb == "get":
        return _remote_get(args, reg, printer)
    if args.verb == "new":
        return _remote_new(args, reg, folder, printer)
    if args.verb == "set":
        return _remote_set(args, reg, folder, printer)
    return _remote_rm(args, reg, folder, printer)


def _settings_ls(printer):
    for name in settings.names():
        printer.out_as_is(f"{name} = {settings.get(name)}  ({settings.source(name)})")
    return 0


def _settings_new(printer):
    try:
        printer.out_as_is(settings.create())
    except FileExistsError as error:
        raise _Fail(1, f"hub: {error.filename} exists; it was not changed") from None
    return 0


def _settings(args, printer):
    return _settings_ls(printer) if args.verb == "ls" else _settings_new(printer)


def _execute(args, printer):
    if args.group == "remote":
        return _remote(args, printer)
    if args.group == "settings":
        return _settings(args, printer)
    return _server(args, printer)


def _lone_dash_name(argv):
    """True when the name of a `remote` verb starts with a single dash (argparse takes it as an
    option)."""
    for index, word in enumerate(argv[:-2]):
        if word == "remote" and (index == 0 or argv[index - 1] != "--remote"):
            name = argv[index + 2]
            return argv[index + 1] in ("get", "new", "set", "rm") and bool(
                re.match(r"-[^-h]", name)
            )
    return False


def main(argv=None):
    """Entry point of the `hub` command; return the exit status."""
    printer = _Printer()
    words = sys.argv[1:] if argv is None else list(argv)
    if _lone_dash_name(words):
        printer.err("hub: a remote name starts with a-z or 0-9")
        return 2
    args = _parser().parse_args(words)
    if args.mask:
        printer.mask = Mask("")  # until the URL of the hub is known
    try:
        return _execute(args, printer)
    except _Fail as failure:
        printer.err(failure.line)
        return failure.status
    except SettingsError as error:
        printer.err(f"hub: {error}")
        return 2
    except TimeoutError:
        printer.err("hub: the hub did not answer")
        return 1
    except KeyboardInterrupt:
        printer.err("hub: interrupted")
        return 130
    except Exception as error:
        printer.err(f"hub: {error or type(error).__name__}")
        return 1
