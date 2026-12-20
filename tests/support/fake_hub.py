"""A scripted HTTPS JupyterHub API double for package tests (loopback only).

It answers the user model, start, stop and the progress event stream of one user, and the
token check `GET /hub/api/user` ("user"). `LIMITED_TOKEN` is valid for that check only: every
other request with it is refused with a 403. A test sets
the scripts before it calls the code under test. Every request is recorded in `requests`.
"""

from __future__ import annotations

import asyncio
import json
import ssl
import tempfile
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import trustme
from aiohttp import web

TOKEN = "hub-test-token"
LIMITED_TOKEN = "limited-hub-token"
USER = "tester"
ALREADY_RUNNING = (400, {"status": 400, "message": "Server tester is already running"})
NOT_RUNNING = (404, {"status": 404, "message": "tester has no server named ''"})


@dataclass
class HubRequest:
    method: str
    path: str
    headers: dict
    body: bytes
    dropped: bool = False


@dataclass
class _State:
    server: dict | None = None
    stop_reads: int = 0
    plans: dict = field(default_factory=dict)
    drops: int = 0
    events: list = field(default_factory=list)
    split: int = 0
    end: str = "close"
    progress_status: int = 200
    delay: float = 0.0
    holds: set = field(default_factory=set)


class FakeHub:
    """One user on one hub, under an optional path prefix such as "/prefix"."""

    host = "127.0.0.1"

    def __init__(self, prefix="", user=USER, token=TOKEN):
        self.prefix = "/" + prefix.strip("/") if prefix.strip("/") else ""
        self.user = user
        self.token = token
        self.port: int | None = None
        self.client_ssl_context: ssl.SSLContext | None = None
        self.ca_path: Path | None = None
        self.requests: list[HubRequest] = []
        self._lock = threading.RLock()
        self._state = _State()
        self._thread = None
        self._loop = None
        self._runner = None
        self._tempdir = None
        self._ready = threading.Event()
        self._error = None

    # --- addresses ---

    @property
    def hub_url(self):
        return f"https://{self.host}:{self.port}{self.prefix}"

    @property
    def server_url(self):
        """The value of HUB_CLI_URL: the user's server URL."""
        return f"{self.hub_url}/user/{self.user}/"

    # --- scripting ---

    def reset(self):
        with self._lock:
            self._state = _State()
            self.requests = []

    def set_server(
        self,
        profile="gpu",
        image="lab:1",
        ready=True,
        pending=None,
        started="2026-01-02T03:04:05.000000Z",
        last_activity="2026-01-02T03:10:05.000000Z",
    ):
        """Make the default server exist (running by default)."""
        with self._lock:
            self._state.server = {
                "name": "",
                "ready": ready,
                "pending": pending,
                "url": f"{self.prefix}/user/{self.user}/",
                "started": started,
                "last_activity": last_activity,
                "user_options": {"profile": profile, "image": image},
            }

    def script(self, endpoint, *entries):
        """Queue answers for "model", "start", "stop" or "user" (the token check).

        An entry is a status, or (status, json body), or None for the normal answer.
        """
        with self._lock:
            self._state.plans.setdefault(endpoint, deque()).extend(entries)

    def stop_pending_reads(self, count):
        """After a 202 stop, the model shows pending "stop" for this many reads."""
        with self._lock:
            self._state.stop_reads = count

    def hold(self, *endpoints):
        """Read the request and never answer, for "model", "start", "stop" or "progress"."""
        with self._lock:
            self._state.holds = set(endpoints)

    def drop(self, count):
        """Close the next `count` connections without any answer."""
        with self._lock:
            self._state.drops = count

    def progress(self, *events, end="close", split=0, delay=0.0, status=200):
        """Script the event stream.

        An event is a dict (sent as `data: {json}`) or a str (sent as a raw line). `end` is
        "close" (a clean end), "cut" (the connection breaks, no last chunk) or "hold" (open
        until the client closes). `split` cuts each event into writes of that many bytes, so the
        chunk borders fall inside a line.
        """
        with self._lock:
            self._state.events = list(events)
            self._state.end = end
            self._state.split = split
            self._state.delay = delay
            self._state.progress_status = status

    def seen(self, method=None, suffix=None):
        with self._lock:
            return [
                r
                for r in self.requests
                if not r.dropped
                and (method is None or r.method == method)
                and (suffix is None or r.path.endswith(suffix))
            ]

    # --- life cycle ---

    def start(self):
        self._ready.clear()
        self._error = None
        self._tempdir = tempfile.TemporaryDirectory(prefix="fake-hub-")
        directory = Path(self._tempdir.name)
        ca = trustme.CA()
        certificate = ca.issue_cert("localhost", "127.0.0.1")
        cert_path, key_path, self.ca_path = (
            directory / "server.pem",
            directory / "server.key",
            directory / "ca.pem",
        )
        certificate.cert_chain_pems[0].write_to_path(cert_path)
        certificate.private_key_pem.write_to_path(key_path)
        ca.cert_pem.write_to_path(self.ca_path)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_path, key_path)
        self.client_ssl_context = ssl.create_default_context(cafile=str(self.ca_path))

        def run():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            try:
                self._loop.run_until_complete(self._serve(context))
                self._ready.set()
                self._loop.run_forever()
            except BaseException as error:
                self._error = error
                self._ready.set()
            finally:
                self._loop.close()

        self._thread = threading.Thread(target=run, name="fake-hub", daemon=True)
        self._thread.start()
        if not self._ready.wait(5) or self._error:
            self.stop()
            raise RuntimeError("FakeHub did not start") from self._error

    def stop(self):
        if self._thread is None:
            return
        if self._loop and not self._loop.is_closed() and self._thread.is_alive():
            asyncio.run_coroutine_threadsafe(self._runner.cleanup(), self._loop).result(5)
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(5)
        self._thread = None
        if self._tempdir:
            self._tempdir.cleanup()
            self._tempdir = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.stop()

    # --- server ---

    async def _serve(self, context):
        app = web.Application(middlewares=[self._record])
        base = f"{self.prefix}/hub/api/users/{{name}}"
        app.router.add_get(f"{self.prefix}/hub/api/user", self._whoami)
        app.router.add_get(base, self._model)
        app.router.add_post(base + "/server", self._start)
        app.router.add_delete(base + "/server", self._stop)
        app.router.add_get(base + "/server/progress", self._progress)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, 0, ssl_context=context)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]

    @web.middleware
    async def _record(self, request, handler):
        body = await request.read()
        with self._lock:
            drop = self._state.drops > 0
            if drop:
                self._state.drops -= 1
            self.requests.append(
                HubRequest(request.method, request.path, dict(request.headers), body, drop)
            )
        if drop:
            request.transport.abort()
            return web.Response(status=500)
        if self._endpoint(request) in self._state.holds:
            for _ in range(50):  # until the client gives up, at most 5 s
                if request.transport is None or request.transport.is_closing():
                    break
                await asyncio.sleep(0.1)
            return web.Response(status=500)
        return await handler(request)

    @staticmethod
    def _endpoint(request):
        path = request.path
        if path.endswith("/hub/api/user"):
            return "user"
        if path.endswith("/server/progress"):
            return "progress"
        if path.endswith("/server"):
            return {"POST": "start", "DELETE": "stop"}.get(request.method)
        return "model" if request.method == "GET" else None

    def _refuse(self, request):
        """The error answer for a bad token or user, or None."""
        if request.headers.get("Authorization") != f"token {self.token}":
            return _json(403, {"status": 403, "message": "Forbidden"})
        if request.match_info["name"] != self.user:
            return _json(404, {"status": 404, "message": "No such user"})
        return None

    def _planned(self, endpoint):
        with self._lock:
            plan = self._state.plans.get(endpoint)
            entry = plan.popleft() if plan else None
        if entry is None:
            return None
        if isinstance(entry, int):
            return entry, {"status": entry, "message": f"scripted {entry}"}
        return entry

    async def _whoami(self, request):
        """200 with a name for a valid token. For any other token the answer of JupyterHub 6.3.0:
        403 with the error body `{"status": 403, "message": null}`. Older versions put a text in
        `message`: script it with `script("user", (403, {"status": 403, "message": "Forbidden"}))`.
        """
        planned = self._planned("user")
        if planned:
            return _json(*planned)
        if request.headers.get("Authorization") not in (
            f"token {self.token}",
            f"token {LIMITED_TOKEN}",
        ):
            return _json(403, {"status": 403, "message": None})
        return _json(200, {"name": self.user, "kind": "user", "admin": False})

    async def _model(self, request):
        refused = self._refuse(request)
        if refused:
            return refused
        planned = self._planned("model")
        if planned and planned[0] != 200:
            return _json(*planned)
        with self._lock:
            server = self._state.server
            if server is not None and self._state.stop_reads > 0:
                self._state.stop_reads -= 1
                server = {**server, "pending": "stop", "ready": False}
                if self._state.stop_reads == 0:
                    self._state.server = None
            servers = {"": server} if server is not None else {}
        return _json(200, {"name": self.user, "servers": servers, "pending": None})

    async def _start(self, request):
        refused = self._refuse(request)
        if refused:
            return refused
        planned = self._planned("start") or (202, {})
        status, body = planned
        if status in (201, 202):
            options = json.loads((await request.read()) or b"{}")
            with self._lock:
                self.set_server(
                    profile=options.get("profile"),
                    image=options.get("image"),
                    ready=status == 201,
                    pending=None if status == 201 else "spawn",
                )
        return _json(status, body) if body else web.Response(status=status)

    async def _stop(self, request):
        refused = self._refuse(request)
        if refused:
            return refused
        planned = self._planned("stop") or (204, {})
        status, body = planned
        with self._lock:
            if status == 204:
                self._state.server = None
            elif status == 202 and self._state.stop_reads == 0:
                self._state.server = None
        return _json(status, body) if body else web.Response(status=status)

    async def _progress(self, request):
        refused = self._refuse(request)
        if refused:
            return refused
        with self._lock:
            state = self._state
            status, events, end = state.progress_status, list(state.events), state.end
            split, delay = state.split, state.delay
        if status != 200:
            return _json(status, {"status": status, "message": f"scripted {status}"})
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)  # no length: sent chunked
        for event in events:
            line = event if isinstance(event, str) else "data: " + json.dumps(event)
            data = (line + "\n\n").encode()
            pieces = (
                [data] if not split else [data[i : i + split] for i in range(0, len(data), split)]
            )
            for piece in pieces:
                await response.write(piece)
                if split:
                    await asyncio.sleep(0.01)
            if isinstance(event, dict) and event.get("ready"):
                with self._lock:
                    if self._state.server is not None:
                        self._state.server.update(ready=True, pending=None)
            if delay:
                await asyncio.sleep(delay)
        if end == "cut":
            request.transport.abort()
            return response
        if end == "hold":
            for _ in range(50):
                if request.transport is None or request.transport.is_closing():
                    break
                await asyncio.sleep(0.1)
            return response
        await response.write_eof()
        return response


def _json(status, body):
    return web.Response(
        status=status, body=json.dumps(body).encode(), content_type="application/json"
    )
