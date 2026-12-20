"""How the modules use the options of `hubclient.settings`.

Each check writes a TOML file, gives it to `settings.configure()` and looks at what the module
does: a time, a number of tries, a pause. The class itself is in `test_settings.py`; the command
is in `test_cli_settings.py`.

The last part is a guard: it reads the code of `hubclient/` and fails when a time, a number of
tries, a wait or a limit is fixed in it again.
"""

import ast
import asyncio
import inspect
import logging
import operator
import pathlib
import socket
import time
from collections import namedtuple

import pytest

import hubclient
from hubclient import auth, http, server, transport
from hubclient.contents import JupyterContents
from hubclient.settings import SettingsError, settings

from .helpers import FakeReader, FakeWriter

pytestmark = [pytest.mark.unit, pytest.mark.timeout(2)]

BASE = "https://host.test/user/alice/"
URL = "https://host.test/path"
TOKEN = "secret-token"
ANSWER = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
MODEL = b'{"servers": {"": {"name": ""}}}'


@pytest.fixture
def use(tmp_path):
    """Write a TOML file and give it to `settings.configure()`."""
    count = []

    def apply(text):
        count.append(1)
        path = tmp_path / f"options-{len(count)}.toml"
        path.write_text(text, encoding="utf-8")
        settings.configure(str(path))
        return str(path)

    return apply


class Response:
    def __init__(self, status=200, body=b"", headers=None):
        self.status = status
        self.body = body
        self.headers = headers or {}


class Hung:
    """A client of the hub that never answers."""

    def __init__(self):
        self.calls = 0

    async def request(self, method, url, headers=None, body=b""):
        self.calls += 1
        await asyncio.sleep(30)

    async def open_response(self, method, url, headers=None):
        self.calls += 1
        await asyncio.sleep(30)


class Down:
    """A client of the hub whose connection fails at once."""

    def __init__(self):
        self.calls = 0

    async def request(self, method, url, headers=None, body=b""):
        self.calls += 1
        raise OSError("down")

    open_response = request


class Fixed:
    """A client of the hub that answers one status and body every time."""

    def __init__(self, status, body=b"{}"):
        self.answer = Response(status, body)
        self.calls = 0

    async def request(self, method, url, headers=None, body=b""):
        self.calls += 1
        return self.answer


@pytest.fixture
def sleeps(monkeypatch):
    """The waits of `server`, noted and not waited."""
    seen = []
    real = asyncio.sleep

    async def note(seconds, *args):
        seen.append(seconds)
        await real(0)

    monkeypatch.setattr(server.asyncio, "sleep", note)
    return seen


@pytest.fixture
def real_sleeps(monkeypatch):
    """The waits of `server`, noted and waited."""
    seen = []
    real = asyncio.sleep

    async def note(seconds, *args):
        seen.append(seconds)
        await real(seconds)

    monkeypatch.setattr(server.asyncio, "sleep", note)
    return seen


# --- requests.tries, requests.answer_timeout and requests.pause in server ---

QUICK = "[requests]\nanswer_timeout = 0.02\ntries = {tries}\npause = 0\n"
CALLS = {
    "server_model": lambda client: server.server_model(client, BASE, TOKEN),
    "start": lambda client: server.start(client, BASE, TOKEN, None),
    "stop": lambda client: server.stop(client, BASE, TOKEN),
    "wait_stopped": lambda client: server.wait_stopped(client, BASE, TOKEN, 0.01, 5),
    "progress": lambda client: server.progress(client, BASE, TOKEN).__anext__(),
    "token_valid": lambda client: server.token_valid(client, BASE, TOKEN),
}


@pytest.mark.parametrize("name", list(CALLS))
async def test_a_silent_hub_is_tried_the_times_of_the_option_and_ends_in_a_timeout(use, name):
    for tries in (2, 3):
        use(QUICK.format(tries=tries))
        client = Hung()
        began = time.monotonic()
        with pytest.raises(TimeoutError):
            await CALLS[name](client)
        assert client.calls == tries
        assert time.monotonic() - began < 3


async def test_the_default_is_four_tries_and_the_default_timeout_is_not_waited(use):
    use("[requests]\nanswer_timeout = 0.02\npause = 0\n")
    client = Hung()
    with pytest.raises(TimeoutError):
        await server.server_model(client, BASE, TOKEN)
    assert client.calls == 4


async def test_the_tries_of_the_call_win_over_the_option(use):
    use(QUICK.format(tries=4))
    client = Hung()
    with pytest.raises(TimeoutError):
        await server.token_valid(client, BASE, TOKEN, tries=1)
    assert client.calls == 1


async def test_none_in_the_arguments_is_the_option_now(use):
    use(QUICK.format(tries=2))
    client = Hung()
    with pytest.raises(TimeoutError):
        await server.token_valid(client, BASE, TOKEN, tries=None, timeout=None, pause=None)
    assert client.calls == 2


async def test_the_timeout_of_the_call_wins_over_the_option(use):
    use("[requests]\nanswer_timeout = 100\ntries = 2\npause = 0\n")
    client = Hung()
    began = time.monotonic()
    with pytest.raises(TimeoutError):
        await server.server_model(client, BASE, TOKEN, timeout=0.02)
    assert client.calls == 2
    assert time.monotonic() - began < 3


async def test_the_pause_between_the_tries_is_the_option(use, sleeps):
    use("[requests]\ntries = 3\npause = 0.25\n")
    with pytest.raises(OSError):
        await server.server_model(Down(), BASE, TOKEN)
    assert sleeps == [0.25, 0.25]


async def test_a_pause_of_0_is_a_pause_of_0(use, sleeps):
    use("[requests]\ntries = 3\npause = 0\n")
    with pytest.raises(OSError):
        await server.server_model(Down(), BASE, TOKEN)
    assert sleeps == [0, 0]


async def test_the_pause_of_the_call_wins_over_the_option(use, sleeps):
    use("[requests]\ntries = 2\npause = 0.25\n")
    with pytest.raises(OSError):
        await server.server_model(Down(), BASE, TOKEN, pause=0.5)
    assert sleeps == [0.5]


async def test_the_pause_of_progress_is_the_option(use, sleeps):
    use("[requests]\ntries = 3\npause = 0.25\n")
    with pytest.raises(OSError):
        await server.progress(Down(), BASE, TOKEN).__anext__()
    assert sleeps == [0.25, 0.25]


async def test_a_change_by_configure_holds_for_the_next_call(use, sleeps):
    use("[requests]\ntries = 2\npause = 0.25\n")
    with pytest.raises(OSError):
        await server.server_model(Down(), BASE, TOKEN)
    use("[requests]\ntries = 3\npause = 0.5\n")
    with pytest.raises(OSError):
        await server.server_model(Down(), BASE, TOKEN)
    assert sleeps == [0.25, 0.5, 0.5]


# --- server.start_interval, server.start_limit and server.poll ---


async def test_a_500_at_a_start_is_tried_every_interval_until_the_limit(use, real_sleeps):
    use("[server]\nstart_interval = 0.02\nstart_limit = 0.1\n")
    client = Fixed(500, b'{"message": "spawn failed"}')
    with pytest.raises(server.HubError) as caught:
        await server.start(client, BASE, TOKEN, None)
    assert caught.value.status == 500
    assert set(real_sleeps) == {0.02}
    assert 3 <= client.calls <= 8


async def test_the_interval_and_the_limit_of_the_call_win_over_the_options(use, real_sleeps):
    use("[server]\nstart_interval = 100\nstart_limit = 1000\n")
    client = Fixed(500)
    with pytest.raises(server.HubError):
        await server.start(client, BASE, TOKEN, None, interval=0.01, limit=0.05)
    assert set(real_sleeps) == {0.01}


async def test_a_change_by_configure_holds_for_the_next_start(use, real_sleeps):
    use("[server]\nstart_interval = 0.02\nstart_limit = 0.06\n")
    with pytest.raises(server.HubError):
        await server.start(Fixed(500), BASE, TOKEN, None)
    use("[server]\nstart_interval = 0.01\nstart_limit = 0.06\n")
    real_sleeps.clear()
    with pytest.raises(server.HubError):
        await server.start(Fixed(500), BASE, TOKEN, None)
    assert set(real_sleeps) == {0.01}


async def test_the_poll_of_a_stop_is_the_option_when_the_interval_is_none(use, real_sleeps):
    use("[server]\npoll = 0.02\n")
    client = Fixed(200, MODEL)
    assert await server.wait_stopped(client, BASE, TOKEN, None, 0.1) is False
    assert set(real_sleeps) == {0.02}
    assert client.calls >= 3


async def test_the_interval_of_the_call_wins_over_the_poll(use, real_sleeps):
    use("[server]\npoll = 100\n")
    assert await server.wait_stopped(Fixed(200, MODEL), BASE, TOKEN, 0.01, 0.05) is False
    assert set(real_sleeps) == {0.01}


# --- the keywords of server are None by default ---


def test_the_keywords_of_the_calls_are_none_because_none_is_the_option_now():
    for function in (server.server_model, server.start, server.stop, server.progress):
        parameters = inspect.signature(function).parameters
        assert parameters["timeout"].default is None, function.__name__
        assert parameters["pause"].default is None, function.__name__
    for name in ("interval", "limit"):
        assert inspect.signature(server.start).parameters[name].default is None
    parameters = inspect.signature(server.token_valid).parameters
    assert [parameters[n].default for n in ("pause", "timeout", "tries")] == [None] * 3
    parameters = inspect.signature(server.wait_stopped).parameters
    assert parameters["timeout"].default is None
    assert parameters["pause"].default is None


# --- requests.answer_timeout in auth ---


async def test_auth_waits_the_answer_timeout_for_each_request(use):
    for seconds in ("0.05", "0.1"):
        use(f"[requests]\nanswer_timeout = {seconds}\n")
        began = time.monotonic()
        with pytest.raises(auth.TokenValidationError) as caught:
            await auth.verify_token(Hung(), BASE, TOKEN)
        assert f"no answer in {seconds} seconds" in str(caught.value)
        assert time.monotonic() - began < 3


async def test_the_check_of_the_token_after_a_failure_asks_once(use):
    use("[requests]\nanswer_timeout = 0.02\ntries = 4\npause = 0\n")
    client = Hung()
    with pytest.raises(auth.TokenValidationError):
        await auth.verify_token(client, BASE, TOKEN)
    assert client.calls == 2


# --- requests.answer_timeout, close_timeout and slowest_upload in http ---


class Writer(FakeWriter):
    """A writer whose close may never finish."""

    def __init__(self, hangs=False):
        super().__init__()
        self.hangs = hangs
        self.aborted = False
        self.transport = self

    def abort(self):
        self.aborted = True

    async def wait_closed(self):
        if self.hangs:
            await asyncio.Event().wait()


def client_for(*streams, **options):
    """An `HttpClient` whose connections are the given `(reader, writer)` pairs, in turn."""
    pairs = list(streams)

    class Transport:
        async def open_tls(self, url):
            return pairs.pop(0)

    return http.HttpClient(transport=Transport(), **options)


def silent():
    return asyncio.StreamReader(), Writer()


async def test_a_request_ends_after_the_answer_timeout_of_the_option(use):
    for seconds in ("0.2", "0.1"):
        use(f"[requests]\nanswer_timeout = {seconds}\n")
        began = time.monotonic()
        client = client_for(silent())
        with pytest.raises(TimeoutError, match=rf"^no answer in {seconds} seconds$"):
            await asyncio.wait_for(client.request("GET", URL), 5)
        assert time.monotonic() - began < 3


async def test_a_stream_ends_after_the_answer_timeout_of_the_option(use):
    use("[requests]\nanswer_timeout = 0.1\n")
    with pytest.raises(TimeoutError, match=r"^no answer in 0\.1 seconds$"):
        await asyncio.wait_for(client_for(silent()).open_response("GET", URL), 5)


async def test_one_client_takes_the_option_of_each_request_and_not_of_its_making(use):
    use("[requests]\nanswer_timeout = 0.2\n")
    client = client_for(silent(), silent())
    with pytest.raises(TimeoutError, match=r"0\.2 seconds"):
        await asyncio.wait_for(client.request("GET", URL), 5)
    use("[requests]\nanswer_timeout = 0.1\n")
    with pytest.raises(TimeoutError, match=r"0\.1 seconds"):
        await asyncio.wait_for(client.request("GET", URL), 5)


async def test_the_idle_limit_of_the_client_wins_over_the_option(use):
    use("[requests]\nanswer_timeout = 100\n")
    client = client_for(silent(), idle_limit=0.05)
    with pytest.raises(TimeoutError, match=r"0\.05 seconds"):
        await asyncio.wait_for(client.request("GET", URL), 5)


def answered():
    reader = asyncio.StreamReader()
    reader.feed_data(ANSWER)
    return reader


async def test_a_connection_that_does_not_close_gets_the_close_timeout_of_the_option(use):
    use("[requests]\nclose_timeout = 0.1\n")
    writer = Writer(hangs=True)
    began = time.monotonic()
    response = await client_for((answered(), writer)).request("GET", URL)
    took = time.monotonic() - began
    assert response.status == 200
    assert 0.09 <= took < 1.0
    assert writer.aborted


async def test_a_change_of_the_close_timeout_holds_for_the_next_request(use):
    use("[requests]\nclose_timeout = 0.4\n")
    began = time.monotonic()
    await client_for((answered(), Writer(hangs=True))).request("GET", URL)
    assert 0.39 <= time.monotonic() - began < 0.9


async def answer_after(reader, delay):
    await asyncio.sleep(delay)
    reader.feed_data(ANSWER)


async def put_with_answer_after(delay):
    reader = asyncio.StreamReader()
    feed = asyncio.create_task(answer_after(reader, delay))
    try:
        return await asyncio.wait_for(
            client_for((reader, Writer())).request("PUT", URL, body=b"x" * 200), 5
        )
    finally:
        feed.cancel()


async def test_a_body_gets_an_extra_wait_of_its_size_over_the_slowest_upload(use):
    use("[requests]\nanswer_timeout = 0.3\nslowest_upload = 1000\n")
    assert (await put_with_answer_after(0.4)).status == 200
    use("[requests]\nanswer_timeout = 0.3\nslowest_upload = 1000000\n")
    with pytest.raises(TimeoutError):
        await put_with_answer_after(0.4)


# --- requests.connect_timeout and the keepalive in transport ---


async def hang(*args, **kwargs):
    await asyncio.sleep(30)


async def test_a_connection_that_does_not_open_ends_after_the_connect_timeout(use, monkeypatch):
    monkeypatch.setattr(transport.asyncio, "open_connection", hang)
    use("[requests]\nconnect_timeout = 0.1\n")
    began = time.monotonic()
    with pytest.raises(TimeoutError):
        await transport.ConnectionTransport().open_tls("https://example.test/")
    assert 0.09 <= time.monotonic() - began < 2
    use("[requests]\nconnect_timeout = 0.3\n")
    began = time.monotonic()
    with pytest.raises(TimeoutError):
        await transport.ConnectionTransport().open_tls("https://example.test/")
    assert 0.29 <= time.monotonic() - began < 3


async def test_the_timeout_of_the_transport_wins_over_the_option(use, monkeypatch):
    monkeypatch.setattr(transport.asyncio, "open_connection", hang)
    use("[requests]\nconnect_timeout = 100\n")
    began = time.monotonic()
    with pytest.raises(TimeoutError):
        await transport.ConnectionTransport(timeout=0.05).open_tls("https://example.test/")
    assert time.monotonic() - began < 2


def install_mute_proxy(monkeypatch):
    async def open_connection(host, port):
        return asyncio.StreamReader(), FakeWriter()

    monkeypatch.setattr(transport.asyncio, "open_connection", open_connection)


async def test_each_step_of_a_socks_connection_gets_the_connect_timeout(use, monkeypatch):
    install_mute_proxy(monkeypatch)
    use("[requests]\nconnect_timeout = 0.1\n")
    began = time.monotonic()
    with pytest.raises(TimeoutError):
        await transport.socks5_connect("proxy.test", 1080, "target.test", 443)
    assert 0.09 <= time.monotonic() - began < 2
    began = time.monotonic()
    with pytest.raises(TimeoutError):
        await transport.ConnectionTransport("proxy.test", 1080).open_tls("https://example.test/")
    assert 0.09 <= time.monotonic() - began < 2


async def test_the_timeout_given_to_socks_wins_over_the_option(use, monkeypatch):
    install_mute_proxy(monkeypatch)
    use("[requests]\nconnect_timeout = 100\n")
    with pytest.raises(TimeoutError):
        await transport.socks5_connect("proxy.test", 1080, "target.test", 443, timeout=0.05)


class Socket:
    def __init__(self):
        self.options = []

    def setsockopt(self, level, name, value):
        self.options.append((level, name, value))


class KeepWriter(FakeWriter):
    def __init__(self):
        super().__init__()
        self.socket = Socket()

    def get_extra_info(self, name):
        return self.socket if name == "socket" else None


@pytest.mark.skipif(
    not hasattr(socket, "TCP_KEEPIDLE") or not hasattr(socket, "TCP_KEEPINTVL"),
    reason="the system has no such options",
)
async def test_the_three_keepalive_numbers_are_the_options(use, monkeypatch):
    writers = []

    async def open_connection(host, port, ssl, server_hostname, ssl_handshake_timeout=None):
        writers.append(KeepWriter())
        return FakeReader(), writers[-1]

    monkeypatch.setattr(transport.asyncio, "open_connection", open_connection)
    for idle, interval, count in ((60, 15, 4), (7, 3, 2)):
        if idle != 60:
            use(
                f"[connection]\nkeepalive_idle = {idle}\nkeepalive_interval = {interval}\n"
                f"keepalive_count = {count}\n"
            )
        await transport.ConnectionTransport().open_tls("https://example.test/")
        options = writers[-1].socket.options
        assert (socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, idle) in options
        assert (socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, interval) in options
        assert (socket.IPPROTO_TCP, socket.TCP_KEEPCNT, count) in options


async def test_the_tls_handshake_of_a_direct_connection_has_the_connect_timeout_as_its_limit(
    use, monkeypatch
):
    seen = []

    async def open_connection(host, port, ssl, server_hostname, ssl_handshake_timeout=None):
        seen.append(ssl_handshake_timeout)
        return FakeReader(), FakeWriter()

    monkeypatch.setattr(transport.asyncio, "open_connection", open_connection)
    use("[requests]\nconnect_timeout = 75\n")
    await transport.ConnectionTransport().open_tls("https://example.test/")
    use("[requests]\nconnect_timeout = 7\n")
    await transport.ConnectionTransport().open_tls("https://example.test/")
    await transport.ConnectionTransport(timeout=3).open_tls("https://example.test/")
    assert seen == [75, 7, 3]


@pytest.mark.skipif(
    not hasattr(socket, "TCP_KEEPIDLE") or not hasattr(socket, "TCP_KEEPCNT"),
    reason="the system has no such options",
)
async def test_a_keepalive_number_that_the_system_refuses_does_not_stop_the_other_two(
    use, monkeypatch, caplog
):
    class Refusing(Socket):
        def setsockopt(self, level, name, value):
            if name == socket.TCP_KEEPIDLE:
                raise OSError(22, "invalid argument")
            super().setsockopt(level, name, value)

    class RefusingWriter(KeepWriter):
        def __init__(self):
            super().__init__()
            self.socket = Refusing()

    writers = []

    async def open_connection(host, port, ssl, server_hostname, ssl_handshake_timeout=None):
        writers.append(RefusingWriter())
        return FakeReader(), writers[-1]

    monkeypatch.setattr(transport.asyncio, "open_connection", open_connection)
    use("[connection]\nkeepalive_idle = 7777\nkeepalive_interval = 3\nkeepalive_count = 2\n")
    caplog.set_level(logging.WARNING)
    reader, writer = await transport.ConnectionTransport().open_tls("https://example.test/")
    assert writer is writers[-1]
    options = writer.socket.options
    assert (socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 2) in options
    if hasattr(socket, "TCP_KEEPINTVL"):
        assert (socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 3) in options
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1, warnings
    assert "connection.keepalive_idle" in warnings[0]
    assert "7777" in warnings[0]


@pytest.mark.skipif(not hasattr(socket, "TCP_KEEPCNT"), reason="the system has no such option")
@pytest.mark.parametrize(("error", "number"), [(OverflowError, 99999), (TypeError, 99999999999)])
async def test_a_keepalive_number_that_is_too_large_is_one_warning_and_not_an_error(
    use, monkeypatch, caplog, error, number
):
    class Large(Socket):
        def setsockopt(self, level, name, value):
            if name == getattr(socket, "TCP_KEEPCNT", None):
                raise error("too large")
            super().setsockopt(level, name, value)

    class LargeWriter(KeepWriter):
        def __init__(self):
            super().__init__()
            self.socket = Large()

    async def open_connection(host, port, ssl, server_hostname, ssl_handshake_timeout=None):
        return FakeReader(), LargeWriter()

    monkeypatch.setattr(transport.asyncio, "open_connection", open_connection)
    use(f"[connection]\nkeepalive_count = {number}\n")
    caplog.set_level(logging.WARNING)
    for _ in range(3):  # a command that polls connects many times
        await transport.ConnectionTransport().open_tls("https://example.test/")
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1, warnings
    assert "connection.keepalive_count" in warnings[0]
    assert str(number) in warnings[0]


# --- the steps of SOCKS5 and the timeout that open_tls hands on ---


def proxy_that_stops_after(sent):
    """A proxy that sends `sent` and then nothing more."""

    async def open_connection(host, port):
        reader = asyncio.StreamReader()
        reader.feed_data(sent)
        return reader, FakeWriter()

    return open_connection


@pytest.mark.parametrize(
    "sent",
    [
        b"",
        b"\x05\x00",
        b"\x05\x00" + b"\x05\x00\x00\x01",
        b"\x05\x00" + b"\x05\x00\x00\x01" + b"\x7f\x00\x00\x01",
    ],
    ids=["greeting", "reply", "address", "port"],
)
async def test_every_step_of_socks5_stops_after_the_connect_timeout(use, monkeypatch, sent):
    monkeypatch.setattr(transport.asyncio, "open_connection", proxy_that_stops_after(sent))
    use("[requests]\nconnect_timeout = 0.2\n")
    began = time.monotonic()
    with pytest.raises(TimeoutError):
        await transport.socks5_connect("proxy.test", 1080, "target.test", 443)
    assert 0.18 <= time.monotonic() - began < 1.5


async def test_the_timeout_that_open_tls_got_reaches_the_socks5_connection(use, monkeypatch):
    seen = []

    async def socks5_connect(proxy_host, proxy_port, host, port, timeout=None):
        seen.append(timeout)
        raise RuntimeError("stop here")

    monkeypatch.setattr(transport, "socks5_connect", socks5_connect)
    use("[requests]\nconnect_timeout = 7\n")
    for given in (None, 0.7):
        with pytest.raises(RuntimeError, match="stop here"):
            await transport.ConnectionTransport("proxy.test", 1080, timeout=given).open_tls(
                "https://example.test/"
            )
    assert seen == [7, 0.7]


# --- a wrong file is always a SettingsError, and before a request is sent ---


@pytest.fixture
def broken(tmp_path, monkeypatch):
    """The file of the person is wrong and nothing has read it yet (the state of a new process).

    The state of the settings is put back by `monkeypatch` after the test.
    """
    folder = tmp_path / "broken-config"
    folder.mkdir()
    path = folder / "config.toml"
    path.write_text("[requests]\ntries = 0\n", encoding="utf-8")
    monkeypatch.setenv("HUB_CLI_CONFIG_DIR", str(folder))
    monkeypatch.setattr(settings, "_state", None)
    return str(path)


class Spy:
    """A transport of the caller's own that notes each connection."""

    def __init__(self):
        self.calls = []

    async def open_tls(self, url):
        self.calls.append(url)
        return answered(), Writer()


@pytest.mark.parametrize("options", [{}, {"idle_limit": 5}], ids=["none", "idle_limit"])
@pytest.mark.parametrize("method", ["request", "open_response"])
async def test_http_reads_its_options_before_it_connects(broken, method, options):
    spy = Spy()
    client = http.HttpClient(transport=spy, **options)
    with pytest.raises(SettingsError, match="tries"):
        await getattr(client, method)("GET", URL)
    assert spy.calls == []


async def test_http_reads_its_options_before_it_connects_also_with_a_body(broken):
    spy = Spy()
    client = http.HttpClient(transport=spy, idle_limit=5)
    with pytest.raises(SettingsError):
        await client.request("PUT", URL, body=b"x" * 10)
    assert spy.calls == []


CONTENTS_CALLS = {
    "stat": lambda contents: contents.stat("a"),
    "listdir": lambda contents: contents.listdir("a"),
    "open_download": lambda contents: contents.open_download("a"),
    "put_chunk": lambda contents: contents.put_chunk("a", b"x", None),
    "mkdir": lambda contents: contents.mkdir("a"),
    "rename": lambda contents: contents.rename("a", "b"),
    "delete": lambda contents: contents.delete("a"),
}


@pytest.mark.parametrize("options", [{}, {"idle_limit": 5}], ids=["none", "idle_limit"])
@pytest.mark.parametrize("name", list(CONTENTS_CALLS))
async def test_contents_without_connect_raises_the_settings_error_and_sends_nothing(
    broken, name, options
):
    spy = Spy()
    contents = JupyterContents(http.HttpClient(transport=spy, **options), BASE, TOKEN, "x")
    with pytest.raises(SettingsError):
        await CONTENTS_CALLS[name](contents)
    assert spy.calls == []


@pytest.mark.parametrize("options", [{}, {"idle_limit": 5}], ids=["none", "idle_limit"])
async def test_the_calls_of_auth_raise_the_settings_error_and_send_nothing(broken, options):
    spy = Spy()
    client = http.HttpClient(transport=spy, **options)
    for call in (auth.verify_token, auth.start_server, auth.xsrf_cookie):
        with pytest.raises(SettingsError):
            await call(client, BASE, TOKEN)
    assert spy.calls == []


async def test_the_calls_of_server_raise_the_settings_error_also_with_every_wait_given(broken):
    spy = Spy()
    client = http.HttpClient(transport=spy, idle_limit=5)
    with pytest.raises(SettingsError):
        await server.token_valid(client, BASE, TOKEN, pause=0, timeout=1, tries=1)
    with pytest.raises(SettingsError):
        await server.server_model(client, BASE, TOKEN, pause=0, timeout=1)
    assert spy.calls == []


async def test_the_transport_raises_the_settings_error_also_with_a_timeout_given(
    broken, monkeypatch
):
    async def open_connection(*args, **kwargs):
        pytest.fail("no connection before the file is right")

    monkeypatch.setattr(transport.asyncio, "open_connection", open_connection)
    with pytest.raises(SettingsError):
        await transport.ConnectionTransport(timeout=5).open_tls("https://example.test/")
    with pytest.raises(SettingsError):
        await transport.ConnectionTransport("proxy.test", 1080, timeout=5).open_tls(
            "https://example.test/"
        )
    with pytest.raises(SettingsError):
        await transport.socks5_connect("proxy.test", 1080, "target.test", 443)


# --- parts that were right and that no check held ---


async def test_auth_reads_the_option_outside_the_try_so_a_wrong_file_is_no_token_error(broken):
    for call in (auth.verify_token, auth.start_server):
        with pytest.raises(SettingsError):
            await call(Hung(), BASE, TOKEN)


@pytest.mark.parametrize("client", [Hung, lambda: client_for(silent())], ids=["hung", "silent"])
async def test_the_total_time_of_an_auth_request_is_the_option_and_not_a_multiple(use, client):
    use("[requests]\nanswer_timeout = 0.5\ntries = 4\npause = 0\n")
    began = time.monotonic()
    with pytest.raises(auth.TokenValidationError, match="no answer in 0.5 seconds"):
        await auth.start_server(client(), BASE, TOKEN)
    assert 0.48 <= time.monotonic() - began < 0.85


async def test_wait_stopped_without_a_limit_takes_the_stop_limit_of_the_options(use, real_sleeps):
    use("[server]\npoll = 0.01\nstop_limit = 0.15\nstart_limit = 100\nprogress_limit = 100\n")
    client = Fixed(200, MODEL)
    began = time.monotonic()
    assert await server.wait_stopped(client, BASE, TOKEN) is False
    assert 0.1 <= time.monotonic() - began < 1.5
    assert set(real_sleeps) == {0.01}
    assert 5 <= client.calls <= 20


# --- the guard: nothing of the options fixed in the code ---

Finding = namedtuple("Finding", "file line kind name")

NAMES = {
    "timeout",
    "timeouts",
    "tries",
    "retries",
    "retry",
    "delay",
    "wait",
    "waits",
    "limit",
    "interval",
    "pause",
    "poll",
    "idle",
    "second",
    "deadline",
    "attempts",
    "close",
    "grace",
}
OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Pow: operator.pow,
    ast.FloorDiv: operator.floordiv,
    ast.Div: operator.truediv,
}
# Functions that take a time in a positional argument
TIMED = {"sleep", "wait_for", "timeout", "uniform", "randint"}
# Functions that read the clock
CLOCKS = {"time", "monotonic", "perf_counter"}
# Event-loop calls that open a connection, and the keyword that turns TLS on
OPENERS = {"open_connection": "ssl", "create_connection": "ssl", "start_tls": None}
KEEPALIVE = ("KEEPIDLE", "KEEPINTVL", "KEEPCNT")

# What is fixed on purpose: (file, kind, name) and why.
ALLOWED = {
    ("http.py", "variable", "_LINE_LIMIT"): "the size of a line in the reader, not a time",
    ("server.py", "variable", "_ERROR_BODY_LIMIT"): "the cut of the body of an error, in bytes",
    ("auth.py", "variable", "_MESSAGE_LIMIT"): "the cut of a message, in characters",
    ("auth.py", "keyword", "tries"): "the check of a token after a failure is asked once",
}


def number(node):
    """The value of a node that is only a number, or None."""
    if isinstance(node, ast.Constant):
        value = node.value
        return value if isinstance(value, int | float) and not isinstance(value, bool) else None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
        value = number(node.operand)
        return None if value is None else -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp) and type(node.op) in OPERATORS:
        left, right = number(node.left), number(node.right)
        if left is None or right is None:
            return None
        try:
            return OPERATORS[type(node.op)](left, right)
        except (ArithmeticError, ValueError):
            return None
    return None


def fixed(node):
    """Is the node a number, or a tuple or list of numbers?"""
    if isinstance(node, ast.Tuple | ast.List):
        return bool(node.elts) and all(fixed(item) for item in node.elts)
    return number(node) is not None


def says_option(name):
    """Does the name say a time, tries, a wait, a pause or a limit?"""
    return any(word in NAMES for word in name.lower().split("_"))


def assigned(body):
    """The variables of a module or of a class, as (name, value, line). Not the locals."""
    for node in body:
        if isinstance(node, ast.ClassDef):
            yield from assigned(node.body)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    yield target.id, node.value, node.lineno
                elif isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                    for one, value in zip(target.elts, node.value.elts, strict=False):
                        if isinstance(one, ast.Name):
                            yield one.id, value, node.lineno
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            if isinstance(node.target, ast.Name):
                yield node.target.id, node.value, node.lineno
        elif isinstance(node, ast.If | ast.Try | ast.With | ast.For | ast.While):
            for field in ("body", "orelse", "finalbody"):
                yield from assigned(getattr(node, field, []))
            for handler in getattr(node, "handlers", []):
                yield from assigned(handler.body)


def defaults(arguments):
    """The arguments that have a default, as (name, default)."""
    positional = arguments.posonlyargs + arguments.args
    for argument, default in zip(reversed(positional), reversed(arguments.defaults), strict=False):
        yield argument.arg, default
    for argument, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True):
        if default is not None:
            yield argument.arg, default


def unwrapped(value):
    """The default inside `field(default=...)`, else the value itself."""
    if isinstance(value, ast.Call) and called(value) == "field":
        for keyword in value.keywords:
            if keyword.arg == "default":
                return keyword.value
    return value


def called(node):
    function = node.func
    return function.id if isinstance(function, ast.Name) else getattr(function, "attr", "")


def named(node):
    return node.id if isinstance(node, ast.Name) else getattr(node, "attr", "")


def option_names(node):
    """The names and attributes in an expression that say an option."""
    return [named(item) for item in ast.walk(node) if says_option(named(item))]


def falls_back(node, target=False):
    """Is the node `x or 60`, or `60 if x is None else x`, or `min(x, 60)`, with an option name?

    `target` says that the value goes to a name that says an option.
    """
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        has_number = any(fixed(item) for item in node.values)
    elif isinstance(node, ast.IfExp):
        has_number = fixed(node.body) or fixed(node.orelse)
    elif isinstance(node, ast.Call) and called(node) in ("min", "max"):
        has_number = any(fixed(item) for item in node.args)
    else:
        return False
    return has_number and (target or bool(option_names(node)))


def from_clock(node):
    """Is the node the clock plus or minus a number, as in `loop.time() + 600.0`?"""
    if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Add | ast.Sub):
        return False
    sides = (node.left, node.right)
    clock = any(isinstance(item, ast.Call) and called(item) in CLOCKS for item in sides)
    return clock and any(fixed(item) for item in sides)


def tls_without_handshake_limit(node):
    """Is the node a call that opens TLS with no `ssl_handshake_timeout`?

    The default of asyncio (60 seconds) is a fixed value too.
    """
    function = called(node)
    if function not in OPENERS:
        return False
    keywords = {keyword.arg: keyword.value for keyword in node.keywords}
    switch = OPENERS[function]
    if switch is not None:
        value = keywords.get(switch)
        if value is None or (isinstance(value, ast.Constant) and not value.value):
            return False
    return "ssl_handshake_timeout" not in keywords


def scan(source, file="x.py"):
    """The places where an option is fixed in the source, as findings."""
    tree = ast.parse(source)
    found = []
    for name, value, line in assigned(tree.body):
        if says_option(name) and fixed(unwrapped(value)):
            found.append(Finding(file, line, "variable", name))
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            for argument, default in defaults(node.args):
                if says_option(argument) and fixed(default):
                    found.append(Finding(file, line, "default", argument))
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg and says_option(keyword.arg) and fixed(keyword.value):
                    found.append(Finding(file, line, "keyword", keyword.arg))
            function = called(node)
            if function in TIMED and any(fixed(item) for item in node.args):
                found.append(Finding(file, line, "call", function))
            if tls_without_handshake_limit(node):
                found.append(Finding(file, line, "tls call", function))
            if function in ("min", "max") and falls_back(node):
                found.append(Finding(file, line, "fallback", function))
            if function == "setsockopt" and len(node.args) > 2 and fixed(node.args[2]):
                option = named(node.args[1])
                if any(word in option for word in KEEPALIVE):
                    found.append(Finding(file, line, "socket option", option))
        elif isinstance(node, ast.BoolOp | ast.IfExp) and falls_back(node):
            found.append(Finding(file, line, "fallback", type(node).__name__))
        elif isinstance(node, ast.BinOp) and from_clock(node):
            found.append(Finding(file, line, "deadline", "clock"))
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    if says_option(key.value) and fixed(value):
                        found.append(Finding(file, line, "key", key.value))
        elif isinstance(node, ast.Assign) and any(
            says_option(named(target)) and falls_back(node.value, True) for target in node.targets
        ):
            found.append(Finding(file, line, "fallback", named(node.targets[0])))
        elif isinstance(node, ast.Assign) and fixed(node.value):
            for target in node.targets:
                key = getattr(target, "attr", None)
                if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant):
                    key = target.slice.value
                if isinstance(key, str) and says_option(key):
                    found.append(Finding(file, line, "attribute", key))
    return sorted(set(found))


def text(finding):
    return f"{finding.file}:{finding.line}: {finding.kind} {finding.name} has a number"


def found_in_the_package():
    folder = pathlib.Path(hubclient.__file__).parent
    found = []
    for path in sorted(folder.glob("*.py")):
        found += scan(path.read_text(encoding="utf-8"), path.name)
    return found


class TestTheGuardFinds:
    """The guard finds each form of the fixed values that this package has had."""

    def kinds(self, source):
        return [(f.kind, f.name) for f in scan(source)]

    def test_a_variable_of_a_module(self):
        for line in ("_TRIES = 4", "PROGRESS_LIMIT = 600.0", "_CLOSE_LIMIT = 1.0", "TIMEOUT = 15"):
            assert len(scan(line)) == 1, line

    def test_a_name_that_says_a_rate(self):
        assert scan("_BYTES_PER_SECOND = 16384")[0].kind == "variable"

    def test_a_tuple_of_variables(self):
        source = "PAUSE, INTERVAL, START_LIMIT, POLL, STOP_LIMIT = 2.0, 15.0, 150.0, 2.0, 300.0"
        names = [f.name for f in scan(source)]
        assert names == ["INTERVAL", "PAUSE", "POLL", "START_LIMIT", "STOP_LIMIT"]

    def test_a_variable_of_a_class_or_a_dataclass_field(self):
        assert len(scan("class A:\n    timeout: float = 15.0\n")) == 1
        assert len(scan("class A:\n    retry_pause = (1, 2)\n")) == 1

    def test_a_variable_of_a_class_in_another_block(self):
        assert len(scan("if True:\n    class A:\n        tries = 4\n")) == 1

    def test_the_default_of_an_argument(self):
        for text_ in (
            "def f(*, idle_limit=60.0): pass",
            "def f(a, pause=2.0, timeout=60.0): pass",
            "async def f(interval=15.0, limit=150.0): pass",
            "def f(tries: int = 4): pass",
            "g = lambda timeout=5: timeout",
            "class A:\n    def f(self, poll=2.0): pass\n",
        ):
            assert scan(text_), text_

    def test_each_default_of_a_function_is_found(self):
        assert len(scan("def f(a, pause=2.0, interval=15.0, limit=150.0): pass")) == 3

    def test_a_keyword_with_a_number_in_a_call(self):
        assert [f.name for f in scan("f(url, timeout=60.0, tries=4)")] == ["timeout", "tries"]

    def test_a_number_of_seconds_in_a_call_that_waits(self):
        for text_ in (
            "await asyncio.sleep(2)",
            "sleep(0.5)",
            "await asyncio.wait_for(call(), 1.0)",
            "async with asyncio.timeout(60): pass",
        ):
            assert scan(text_)[0].kind == "call", text_

    def test_a_number_in_the_keepalive_of_a_socket(self):
        for option in ("TCP_KEEPIDLE", "TCP_KEEPINTVL", "TCP_KEEPCNT"):
            found = scan(f"sock.setsockopt(socket.IPPROTO_TCP, socket.{option}, 60)")
            assert [(f.kind, f.name) for f in found] == [("socket option", option)]

    def test_an_attribute_or_a_key_that_gets_a_number(self):
        assert self.kinds("def f(self):\n    self.timeout = 15.0\n") == [("attribute", "timeout")]
        assert self.kinds("def f(d):\n    d['pause'] = 2\n") == [("attribute", "pause")]

    def test_a_calculation_of_numbers(self):
        assert len(scan("_CLOSE_LIMIT = 60 * 10")) == 1
        assert len(scan("def f(limit=2 ** 10): pass")) == 1

    def test_a_number_that_takes_the_place_of_an_option(self):
        for text_ in (
            "def f(timeout):\n    return timeout or 60\n",
            "def f(timeout):\n    return 60 if timeout is None else timeout\n",
            "def f(timeout):\n    return timeout if timeout is not None else 60\n",
            "limit = other or 600\n",
            "def f(limit):\n    return min(limit, 60)\n",
            "def f(wait):\n    return max(0.5, wait)\n",
            "class A:\n    def f(self):\n        return self.retry_interval or 2.0\n",
        ):
            assert [f.kind for f in scan(text_)] == ["fallback"], text_

    def test_a_deadline_from_the_clock_and_a_number(self):
        for text_ in (
            "deadline = loop.time() + 600.0\n",
            "def f(loop):\n    return loop.time() + 600.0\n",
            "def f():\n    return time.monotonic() - 5\n",
            "def f():\n    return 30 + time.perf_counter()\n",
        ):
            assert [f.kind for f in scan(text_)] == ["deadline"], text_

    def test_a_dict_with_an_option_as_a_key(self):
        assert self.kinds("calls = {'pause': 2.0, 'name': 'a'}\n") == [("key", "pause")]
        assert self.kinds("f({'tries': 4, 'limit': 150})\n") == [("key", "limit"), ("key", "tries")]

    def test_a_dataclass_field_with_a_default_number(self):
        assert len(scan("class A:\n    timeout: float = field(default=15.0)\n")) == 1
        assert len(scan("class A:\n    tries: int = dataclasses.field(default=4)\n")) == 1

    def test_the_new_words(self):
        for name in ("deadline", "attempts", "close", "grace", "close_after", "grace_period"):
            assert len(scan(f"{name} = 5\n")) == 1, name

    def test_a_connection_with_tls_and_no_limit_for_the_handshake(self):
        for text_ in (
            "await asyncio.open_connection(host, port, ssl=context, server_hostname=host)",
            "await loop.create_connection(factory, host, port, ssl=context)",
            "await loop.start_tls(transport, protocol, context, server_hostname=host)",
            "await open_connection(host, port, ssl=True)",
        ):
            assert [f.kind for f in scan(text_)] == ["tls call"], text_

    def test_the_line_of_the_finding_is_given(self):
        found = scan("import os\n\n_TRIES = 4\n", "m.py")
        assert (found[0].file, found[0].line) == ("m.py", 3)
        assert "m.py:3" in text(found[0])


class TestTheGuardLetsPass:
    """The guard does not fail for what is not an option."""

    def test_a_default_that_is_none_or_a_name(self):
        for text_ in (
            "def f(timeout=None, tries=None, pause=None, limit: int | None = None): pass",
            "def f(timeout=default): pass",
            "timeout = None",
            "limit = other",
        ):
            assert scan(text_) == [], text_

    def test_a_call_that_takes_the_option_or_a_name(self):
        for text_ in (
            "await asyncio.sleep(pause)",
            "await asyncio.wait_for(call(), timeout)",
            "async with asyncio.timeout(limit): pass",
            "f(timeout=settings.get('requests.answer_timeout'), tries=tries)",
            "sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, idle)",
        ):
            assert scan(text_) == [], text_

    def test_the_switch_of_the_keepalive_is_not_an_option(self):
        assert scan("sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)") == []

    def test_a_status_a_size_and_a_count_of_lines(self):
        for text_ in (
            "status = 500",
            "REJECTED = (401, 403)",
            "_PIECE = 65536",
            "CHUNK_SIZE = 1024 * 1024",
            "def f(size: int = 4096, status: int = 200): pass",
            "data = reader.read(4096)",
            "text = text[:200]",
        ):
            assert scan(text_) == [], text_

    def test_a_local_counter_and_a_unit_of_time(self):
        for text_ in (
            "def f():\n    attempt = 0\n    seconds = 60\n",
            "minutes, seconds = divmod(int(total), 60)",
            "seconds = 60",
        ):
            assert scan(text_) == [], text_

    def test_the_text_of_a_docstring_and_a_comment(self):
        assert scan('"""timeout = 60"""\n# tries = 4\n') == []
        assert scan('def f():\n    """sleep(5)"""\n') == []

    def test_a_fallback_that_is_not_an_option(self):
        for text_ in (
            "x = name or 'none'",
            "x = a or b",
            "x = 'a' if size else 'b'",
            "x = 0 if size is None else size",
            "x = min(size, 4096)",
            "x = max(0, int(total))",
            "x = f'{minutes}m' if minutes else f'{seconds}s'",
            "def f(timeout):\n    return timeout or other\n",
            "def f(timeout):\n    return timeout if timeout is not None else option\n",
        ):
            assert scan(text_) == [], text_

    def test_a_clock_without_a_number_and_a_number_without_a_clock(self):
        for text_ in (
            "deadline = loop.time() + limit",
            "x = loop.time() + a + b",
            "x = size + 600",
            "x = time.monotonic() - began + interval > limit",
            "x = int(time.time())",
        ):
            assert scan(text_) == [], text_

    def test_a_dict_that_is_not_an_option(self):
        for text_ in (
            "x = {'status': 500, 'size': 4096}",
            "x = {'pause': pause}",
            "x = {'progress': 100}",
            "x = {**other}",
            "x = {1: 2.0}",
        ):
            assert scan(text_) == [], text_

    def test_a_field_without_a_number_and_a_field_of_another_name(self):
        for text_ in (
            "class A:\n    timeout: float | None = field(default=None)\n",
            "class A:\n    name: str = field(default=15.0)\n",
            "class A:\n    items: list = field(default_factory=list)\n",
        ):
            assert scan(text_) == [], text_

    def test_a_connection_without_tls_or_with_a_limit_for_the_handshake(self):
        for text_ in (
            "await asyncio.open_connection(host, port)",
            "await asyncio.open_connection(host, port, ssl=None)",
            "await asyncio.open_connection(host, port, ssl=False)",
            "await loop.create_connection(factory, host, port)",
            "await asyncio.open_connection(host, port, ssl=c, ssl_handshake_timeout=timeout)",
            "await loop.create_connection(f, h, p, ssl=c, ssl_handshake_timeout=timeout)",
            "await loop.start_tls(t, p, c, ssl_handshake_timeout=timeout)",
            "writer.close()",
        ):
            assert scan(text_) == [], text_

    def test_a_sleep_of_a_name_or_a_call(self):
        assert scan("sleep(random.uniform(low, high))") == []


def test_what_is_fixed_on_purpose_has_a_reason_and_is_still_in_the_code():
    found = {(f.file, f.kind, f.name) for f in found_in_the_package()}
    assert all(reason.strip() for reason in ALLOWED.values())
    stale = [key for key in ALLOWED if key not in found]
    assert stale == [], f"not in the code any more, take it off the list: {stale}"


def test_no_time_no_tries_no_wait_no_limit_is_fixed_in_the_code():
    left = [text(f) for f in found_in_the_package() if (f.file, f.kind, f.name) not in ALLOWED]
    assert left == [], "\n" + "\n".join(left)
