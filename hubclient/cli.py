"""The `hub` command line: `hub [--mask] [--remote NAME] server|remote ls|get|new|set|rm`."""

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
from .transport import ConnectionTransport, build_ssl_context

REFUSED = "hub: the hub refused the token"
PROGRESS_LIMIT = 600.0
TIMEOUT = 15.0
# Defaults of the waits, in seconds. HUB_CLI_RETRY_INTERVAL and HUB_CLI_RETRY_LIMIT replace them.
PAUSE, INTERVAL, START_LIMIT, POLL, STOP_LIMIT = 2.0, 15.0, 150.0, 2.0, 300.0
REQUEST_TIMEOUT = 60.0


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
        line = " ".join(str(line).split())
        for token in self._tokens:
            line = line.replace(token, "***")
        return self.mask.apply(line) if self.mask else line

    def out(self, line):
        print(self._clean(line), file=sys.stdout, flush=True)

    def err(self, line):
        print(self._clean(line), file=sys.stderr, flush=True)


class _Settings:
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
        "the registry), HUB_CLI_REQUEST_TIMEOUT (the deadline of each hub request in seconds, "
        "default 60). A variable wins over the value of the remote.",
    )
    parser.add_argument(
        "--mask", action="store_true", help="hide user, host, path and address values in output"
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


def _folder():
    """The folder of the registry file."""
    folder = os.environ.get("HUB_CLI_CONFIG_DIR")
    if folder:
        return folder
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "hub-client")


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


def _http(host, port, insecure_tls):
    context = build_ssl_context(insecure_tls)
    return HttpClient(transport=ConnectionTransport(host, port, context, TIMEOUT))


def _waits():
    interval, limit = _number("HUB_CLI_RETRY_INTERVAL"), _number("HUB_CLI_RETRY_LIMIT")
    timeout = _number("HUB_CLI_REQUEST_TIMEOUT")
    return {
        "pause": PAUSE if interval is None else interval,
        "interval": INTERVAL if interval is None else interval,
        "start_limit": START_LIMIT if limit is None else limit,
        "poll": POLL if interval is None else interval,
        "stop_limit": STOP_LIMIT if limit is None else limit,
        "timeout": REQUEST_TIMEOUT if timeout is None else timeout,
    }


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


def _message(body):
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body)
    try:
        data = json.loads(text)
        found = data.get("message") if isinstance(data, dict) else None
    except ValueError:
        found = None
    found = found if isinstance(found, str) else text
    return " ".join(found.split())[:200] or "no message from the hub"


def _http_failure(status, message):
    if status in (401, 403):
        return _Refused(3, REFUSED)
    return _Fail(1, f"hub: http {status}: {message}")


async def _ls(settings, printer):
    model = await server.server_model(
        settings.http, settings.base_url, settings.token, **settings.calls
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


async def _get(settings, printer):
    model = await server.server_model(
        settings.http, settings.base_url, settings.token, **settings.calls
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


async def _follow(settings, printer):
    """Print the hub's progress lines; return 0 when the server is ready."""
    began = time.monotonic()
    percent = 0
    loop = asyncio.get_running_loop()
    deadline = loop.time() + PROGRESS_LIMIT
    events = server.progress(
        settings.http, settings.base_url, settings.token, **settings.calls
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


async def _new(settings, printer, profile, image):
    status, body = await server.start(
        settings.http,
        settings.base_url,
        settings.token,
        {"profile": profile, "image": image},
        interval=settings.interval,
        limit=settings.start_limit,
        **settings.calls,
    )
    if status == 201:
        printer.out("server: ready")
        return 0
    if status != 202:
        message = _message(body)
        if status == 400 and "already running" in message.lower():
            raise _Fail(1, "hub: the server is already running; use `hub server set` to change it")
        raise _http_failure(status, message if status >= 400 else "unexpected answer")
    return await _follow(settings, printer)


async def _rm(settings, printer):
    model = await server.server_model(
        settings.http, settings.base_url, settings.token, **settings.calls
    )
    if model is None:
        printer.out("server: stopped")
        return 0
    return await _stop(settings, printer)


async def _stop(settings, printer):
    status = await server.stop(settings.http, settings.base_url, settings.token, **settings.calls)
    if status == 202:
        stopped = await server.wait_stopped(
            settings.http,
            settings.base_url,
            settings.token,
            settings.poll,
            settings.stop_limit,
            **settings.calls,
        )
        if not stopped:
            raise _Fail(1, "hub: the server did not stop in time")
    printer.out("server: stopped")
    return 0


async def _set(settings, printer, profile, image):
    model = await server.server_model(
        settings.http, settings.base_url, settings.token, **settings.calls
    )
    if model is not None:
        await _stop(settings, printer)
    return await _new(settings, printer, profile, image)


async def _run(args, settings, printer, image):
    if args.verb == "ls":
        return await _ls(settings, printer)
    if args.verb == "get":
        return await _get(settings, printer)
    if args.verb == "rm":
        return await _rm(settings, printer)
    if args.verb == "new":
        return await _new(settings, printer, args.profile, image)
    return await _set(settings, printer, args.profile, image)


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
    http = _http(*route)
    call = server.server_model(http, url, token, pause=waits["pause"], timeout=waits["timeout"])
    try:
        asyncio.run(call)
    except server.HubError as error:
        raise _http_failure(error.status, error.message) from None


def _go(args, settings, printer, image):
    try:
        return asyncio.run(_run(args, settings, printer, image))
    except server.HubError as error:
        raise _http_failure(error.status, error.message) from None


def _renew(name, remote, reg, folder, settings, printer, waits):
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
    settings.token = token


def _server(args, printer):
    name = remote = reg = folder = None
    url = os.environ.get("HUB_CLI_URL")
    if url:
        if args.remote:
            raise _Fail(2, "hub: --remote cannot be used with HUB_CLI_URL")
        _check_url(url, "HUB_CLI_URL")
    else:
        folder = _folder()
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
    http = _Tracked(_http(host, port, insecure))
    image = _image(args, remote, name) if args.verb in ("new", "set") else None
    token, stored = os.environ.get("HUB_CLI_TOKEN"), False
    if token:
        printer.hide(token)
    elif remote:
        token, stored = remote.token, True
        printer.hide(token)
    else:
        token = _ask_token(printer, "set HUB_CLI_TOKEN or enter one")
    settings = _Settings(url, token, http, **waits)
    try:
        return _go(args, settings, printer, image)
    except _Refused:
        if not stored:
            raise
        if http.changed:
            raise _Fail(
                3,
                f"hub: the hub refused the token of remote {name} after a change was sent; "
                f"run `hub remote set {name} --token`",
            ) from None
        _renew(name, remote, reg, folder, settings, printer, waits)
        return _go(args, settings, printer, image)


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
    waits = _waits()
    if args.token:
        new.token = _ask_token(printer)
    if args.token or args.url:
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
    folder = _folder()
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


def _execute(args, printer):
    if args.group == "remote":
        return _remote(args, printer)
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
    try:
        return _execute(args, printer)
    except _Fail as failure:
        printer.err(failure.line)
        return failure.status
    except TimeoutError:
        printer.err("hub: the hub did not answer")
        return 1
    except KeyboardInterrupt:
        printer.err("hub: interrupted")
        return 130
    except Exception as error:
        printer.err(f"hub: {error or type(error).__name__}")
        return 1
