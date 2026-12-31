"""``/api/film/*``: relay of the film chat live view to the user's own assistant.

Both sides are real uvicorn servers, because the interesting failures (a client
that leaves, a stream that must not be buffered) do not exist in a TestClient.
"""

import asyncio
import json
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import JSONResponse, Response, StreamingResponse

from tests.helpers.database import isolated_session_database

CHAT = "0e741111-2222-3333-4444-555566667777"
MODEL = "absoluter-agent"


class _Server:
    def __init__(self, app):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.server = uvicorn.Server(
            uvicorn.Config(app, log_level="error", lifespan="off", timeout_graceful_shutdown=1)
        )
        self.thread = threading.Thread(
            target=self.server.run, kwargs={"sockets": [self.sock]}, daemon=True
        )

    def __enter__(self):
        self.thread.start()
        _wait(lambda: self.server.started)
        return self

    def __exit__(self, *_):
        self.server.should_exit = True
        self.thread.join(10)
        self.sock.close()


def _wait(check, seconds=8):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


class _Upstream:
    """Records every request and answers with ``reply`` or a stream."""

    def __init__(self):
        self.seen = []
        self.reply = lambda request: JSONResponse({"ok": True})
        self.open_streams = 0
        self.silent = False
        self.app = FastAPI()
        self.app.add_api_route("/{path:path}", self.handle, methods=["GET", "POST", "DELETE"])

    async def handle(self, request: Request, path: str):
        self.seen.append(
            {
                "method": request.method,
                "path": "/" + path,
                "query": dict(request.query_params),
                "headers": dict(request.headers),
                "body": await request.body(),
            }
        )
        if path == "film/event" and self.reply is None:
            return StreamingResponse(self.events(), media_type="text/event-stream")
        return (self.reply or (lambda _r: JSONResponse({})))(request)

    async def events(self):
        self.open_streams += 1
        try:
            yield 'data: {"type":"server.connected"}\n\n'
            while True:
                await asyncio.sleep(0.2)
                if not self.silent:
                    yield 'data: {"type":"server.heartbeat"}\n\n'
        finally:
            self.open_streams -= 1


@pytest.fixture
def upstream():
    fake = _Upstream()
    with _Server(fake.app) as server:
        fake.url = server.url
        yield fake


@pytest.fixture
def database(tmp_path):
    with isolated_session_database(tmp_path) as (_manager, database):
        yield database


@pytest.fixture
def add_endpoint(database):
    def add(owner, url, key="key-alice", *, enabled=True, models=(MODEL,)):
        db = database.SessionLocal()
        try:
            count = db.query(database.ModelEndpoint).count()
            db.add(
                database.ModelEndpoint(
                    id=f"ep{count}", name=f"ep{count}", base_url=url, api_key=key,
                    owner=owner, is_enabled=enabled, cached_models=json.dumps(list(models)),
                )
            )
            db.commit()
        finally:
            db.close()

    return add


@pytest.fixture
def odysseus(database, monkeypatch):
    from routes import film_routes
    from services.film_proxy import FilmProxy

    monkeypatch.setattr(film_routes, "_proxy", FilmProxy())
    app = FastAPI()
    app.add_middleware(GZipMiddleware, minimum_size=1)

    class Auth(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            user = request.headers.get("x-test-user")
            token = request.headers.get("x-test-token-scope")
            request.state.current_user = "api" if token else user
            request.state.api_token = bool(token)
            request.state.api_token_owner = user if token else None
            request.state.api_token_scopes = [token] if token else []
            return await call_next(request)

    class Outer(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            return await call_next(request)

    app.add_middleware(Auth)
    app.add_middleware(Outer)
    app.state.auth_manager = type("Auth", (), {"is_configured": True})()
    app.include_router(film_routes.setup_film_routes())
    with _Server(app) as server:
        with httpx.Client(base_url=server.url, headers={"x-test-user": "alice"}, timeout=10) as client:
            yield client


CALLS = [
    ("GET", "/session/status"),
    ("GET", f"/session/{CHAT}/message"),
    ("POST", f"/session/{CHAT}/prompt_async"),
    ("POST", f"/session/{CHAT}/abort"),
    ("GET", f"/session/{CHAT}/board"),
    ("POST", f"/session/{CHAT}/board"),
]


@pytest.mark.parametrize("method, path", CALLS)
def test_call_reaches_the_upstream_with_key_and_chat(odysseus, upstream, add_endpoint, method, path):
    add_endpoint("alice", upstream.url + "/v1")
    body = b'{"rev":12}' if method == "POST" else None

    answer = odysseus.request(
        method, "/api/film" + path, content=body, headers={"cookie": "session=secret"}
    )

    assert (answer.status_code, answer.json()) == (200, {"ok": True})
    [seen] = upstream.seen
    assert (seen["method"], seen["path"], seen["body"]) == (method, "/film" + path, body or b"")
    assert seen["headers"]["authorization"] == "Bearer key-alice"
    assert "cookie" not in seen["headers"]
    assert seen["headers"].get("x-odysseus-chat") == (None if "status" in path else CHAT)


@pytest.mark.parametrize("method, path", [
    ("DELETE", f"/session/{CHAT}/message"),
    ("GET", "/session"),
    ("GET", f"/session/{CHAT}/prompt_async"),
    ("GET", "/v1/models"),
    ("GET", "/session/..%2F..%2Fv1/message"),
    ("GET", "/session/a%3Fb/board"),
])
def test_nothing_else_is_relayed(odysseus, upstream, add_endpoint, method, path):
    add_endpoint("alice", upstream.url + "/v1")

    assert odysseus.request(method, "/api/film" + path).status_code in (404, 405)
    assert upstream.seen == []


@pytest.mark.parametrize("status, expected", [
    (204, 204), (400, 400), (404, 404), (409, 409), (413, 413), (422, 422), (503, 503),
    (401, 502), (403, 502), (307, 502),
])
@pytest.mark.parametrize("path", [f"/session/{CHAT}/board", f"/event?chat={CHAT}"])
def test_status_codes(odysseus, upstream, add_endpoint, path, status, expected):
    add_endpoint("alice", upstream.url + "/v1")
    upstream.reply = lambda _r: Response(
        status_code=status, headers={"www-authenticate": "Bearer", "set-cookie": "a=b", "location": "/x"}
    )

    answer = odysseus.get("/api/film" + path)

    assert answer.status_code == expected
    assert not {"www-authenticate", "set-cookie", "location"} & set(answer.headers)


def test_unreachable_upstream_is_503(odysseus, add_endpoint):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        add_endpoint("alice", f"http://127.0.0.1:{sock.getsockname()[1]}/v1")
        assert odysseus.get("/api/film/session/status").status_code == 503


def test_signed_out_is_401_and_a_token_needs_the_chat_scope(odysseus, upstream, add_endpoint):
    add_endpoint("alice", upstream.url + "/v1")

    assert odysseus.get("/api/film/session/status", headers={"x-test-user": ""}).status_code == 401
    assert odysseus.get(
        "/api/film/session/status", headers={"x-test-token-scope": "todos:read"}
    ).status_code == 403
    assert upstream.seen == []
    assert odysseus.get(
        "/api/film/session/status", headers={"x-test-token-scope": "chat"}
    ).status_code == 200


def test_oversized_body_is_refused(odysseus, upstream, add_endpoint):
    add_endpoint("alice", upstream.url + "/v1")

    answer = odysseus.post(f"/api/film/session/{CHAT}/prompt_async", content=b"x" * (2 * 1024 * 1024 + 1))

    assert answer.status_code == 413
    assert upstream.seen == []


# The endpoint belongs to the signed-in user, whatever the client sends.

def test_each_user_gets_their_own_key(odysseus, upstream, add_endpoint):
    add_endpoint("alice", upstream.url + "/v1", "key-alice")
    add_endpoint("bob", upstream.url + "/v1", "key-bob")

    for user in ("alice", "bob"):
        answer = odysseus.get(
            "/api/film/session/status?user=alice&owner=alice&endpoint_id=ep0",
            headers={"x-test-user": user, "x-odysseus-chat": CHAT, "authorization": "Bearer key-alice"},
        )
        assert answer.status_code == 200

    assert [s["headers"]["authorization"] for s in upstream.seen] == ["Bearer key-alice", "Bearer key-bob"]
    assert all(s["query"] == {} and "x-odysseus-chat" not in s["headers"] for s in upstream.seen)


def test_foreign_shared_disabled_and_ordinary_endpoints_do_not_count(odysseus, upstream, add_endpoint):
    add_endpoint("bob", upstream.url + "/v1")
    add_endpoint(None, upstream.url + "/v1")
    add_endpoint("alice", upstream.url + "/v1", enabled=False)
    add_endpoint("alice", upstream.url + "/v1", models=("gpt-x",))

    assert odysseus.get("/api/film/session/status").status_code == 404
    assert upstream.seen == []


def test_twins_are_one_endpoint_but_a_different_key_is_refused(odysseus, upstream, add_endpoint):
    add_endpoint("alice", upstream.url + "/v1")
    add_endpoint("alice", upstream.url + "/v1/")
    assert odysseus.get("/api/film/session/status").status_code == 200

    add_endpoint("alice", upstream.url + "/v1", "key-other")
    assert odysseus.get("/api/film/session/status").status_code == 503
    assert len(upstream.seen) == 1


# The stream

def test_events_arrive_while_the_stream_is_open(odysseus, upstream, add_endpoint):
    add_endpoint("alice", upstream.url + "/v1")
    upstream.reply = None

    with odysseus.stream("GET", f"/api/film/event?chat={CHAT}") as answer:
        assert answer.headers["content-type"].startswith("text/event-stream")
        assert answer.headers["x-accel-buffering"] == "no"
        assert "content-encoding" not in answer.headers
        lines = answer.iter_lines()
        assert "server.connected" in next(line for line in lines if line)
        assert "server.heartbeat" in next(line for line in lines if line)

    assert upstream.seen[0]["query"] == {"chat": CHAT}
    assert upstream.seen[0]["headers"]["x-odysseus-chat"] == CHAT


@pytest.mark.parametrize("silent", [False, True])
def test_upstream_stream_closes_when_the_client_leaves(odysseus, upstream, add_endpoint, silent):
    add_endpoint("alice", upstream.url + "/v1")
    upstream.reply = None
    upstream.silent = silent

    with odysseus.stream("GET", f"/api/film/event?chat={CHAT}") as answer:
        next(answer.iter_lines())
        assert upstream.open_streams == 1

    assert _wait(lambda: upstream.open_streams == 0)


class _FakeUpstream:
    """Stands in for an httpx response whose close needs a moment."""

    def __init__(self, chunks=(b"x",)):
        self.chunks = chunks
        self.closed = False

    async def aiter_raw(self):
        for chunk in self.chunks:
            yield chunk
        await asyncio.sleep(60)

    async def aclose(self):
        await asyncio.sleep(0.01)
        self.closed = True


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
def test_upstream_closes_even_if_the_response_never_starts(spec_version):
    from routes.film_routes import _RelayedStream

    upstream = _FakeUpstream()

    async def send(_message):
        raise OSError("client gone")

    async def receive():
        return {"type": "http.disconnect"}

    async def run():
        scope = {"type": "http", "asgi": {"spec_version": spec_version}}
        try:
            await _RelayedStream(upstream)(scope, receive, send)
        except (Exception, asyncio.CancelledError):
            pass

    asyncio.run(run())
    assert upstream.closed


def test_upstream_closes_when_an_outer_scope_is_cancelled():
    # What the middleware stack does when the client leaves: the scope keeps
    # cancelling every await that is not shielded.
    import anyio

    from routes.film_routes import _RelayedStream

    upstream = _FakeUpstream()

    async def send(_message):
        pass

    async def run():
        with anyio.CancelScope() as outer:
            asyncio.get_running_loop().call_later(0.1, outer.cancel)
            await _RelayedStream(upstream)(
                {"type": "http", "asgi": {"spec_version": "2.3"}}, lambda: asyncio.sleep(60), send
            )

    asyncio.run(run())
    assert upstream.closed


def test_the_route_uses_the_closing_response(odysseus, upstream, add_endpoint, monkeypatch):
    from routes import film_routes

    used = []

    class Recorded(film_routes._RelayedStream):
        async def __call__(self, *args):
            used.append(self)
            await super().__call__(*args)

    monkeypatch.setattr(film_routes, "_RelayedStream", Recorded)
    add_endpoint("alice", upstream.url + "/v1")
    upstream.reply = None
    with odysseus.stream("GET", f"/api/film/event?chat={CHAT}"):
        pass

    assert len(used) == 1


def test_stream_ends_cleanly_when_the_upstream_dies(odysseus, upstream, add_endpoint, caplog):
    caplog.set_level("INFO", logger="film.routes")
    add_endpoint("alice", upstream.url + "/v1")

    async def broken():
        yield "data: 1\n\n"
        await asyncio.sleep(0.1)
        raise RuntimeError("upstream crashed")

    upstream.reply = lambda _r: StreamingResponse(broken(), media_type="text/event-stream")

    with odysseus.stream("GET", f"/api/film/event?chat={CHAT}") as answer:
        assert b"".join(answer.iter_raw()) == b"data: 1\n\n"
    assert "film stream ended by upstream" in caplog.text


def test_an_open_stream_ends_on_shutdown(odysseus, upstream, add_endpoint):
    from src import shutdown

    add_endpoint("alice", upstream.url + "/v1")
    upstream.reply = None
    upstream.silent = True
    try:
        with odysseus.stream("GET", f"/api/film/event?chat={CHAT}") as answer:
            lines = answer.iter_lines()
            next(lines)
            shutdown.request_shutdown()
            assert [line for line in lines if line] == []
    finally:
        shutdown.reset()
    assert _wait(lambda: upstream.open_streams == 0)


def test_only_the_stream_has_no_read_timeout():
    from services.film_proxy import FilmProxy, FilmUpstream

    seen = []

    async def run():
        proxy = FilmProxy()

        async def send(request, **_kwargs):
            seen.append(request.extensions["timeout"]["read"])
            return httpx.Response(200)

        proxy._http().send = send
        await proxy.open(FilmUpstream("http://127.0.0.1:1", "k"), "GET", "event", stream=True)
        await proxy.open(FilmUpstream("http://127.0.0.1:1", "k"), "GET", "session/status")
        await proxy.aclose()

    asyncio.run(run())
    assert seen[0] is None and seen[1] > 0


def test_an_upstream_that_never_answers_frees_its_connection(odysseus, add_endpoint, monkeypatch):
    import services.film_proxy as film_proxy
    from routes import film_routes

    monkeypatch.setattr(film_proxy, "_STREAM_START_TIMEOUT", 0.3)
    with socket.socket() as mute:
        mute.bind(("127.0.0.1", 0))
        mute.listen()
        add_endpoint("alice", f"http://127.0.0.1:{mute.getsockname()[1]}/v1")
        assert odysseus.get(f"/api/film/event?chat={CHAT}").status_code == 503
        assert film_routes._proxy._client._transport._pool.connections == []


# One pooled client serves everybody.

def test_cookies_do_not_travel_between_users(odysseus, upstream, add_endpoint):
    add_endpoint("alice", upstream.url + "/v1", "key-alice")
    add_endpoint("bob", upstream.url + "/v1", "key-bob")
    upstream.reply = lambda _r: JSONResponse({}, headers={"set-cookie": "sid=alice; Path=/"})

    for user in ("alice", "bob"):
        assert odysseus.get("/api/film/session/status", headers={"x-test-user": user}).status_code == 200

    assert all("cookie" not in s["headers"] for s in upstream.seen)


def test_proxy_environment_is_ignored_like_in_chat(odysseus, upstream, add_endpoint, monkeypatch):
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    add_endpoint("alice", upstream.url + "/v1")

    assert odysseus.get("/api/film/session/status").status_code == 200


def test_upstream_html_is_not_served_as_html(odysseus, upstream, add_endpoint):
    add_endpoint("alice", upstream.url + "/v1")
    upstream.reply = lambda _r: Response("<script>1</script>", status_code=500, media_type="text/html")

    answer = odysseus.get("/api/film/session/status")

    assert (answer.status_code, answer.headers["content-type"].split(";")[0]) == (500, "text/plain")


def test_the_key_never_reaches_a_log(odysseus, upstream, add_endpoint, caplog):
    caplog.set_level("DEBUG")
    add_endpoint("alice", upstream.url + "/v1", "very-secret-key")
    for status in (200, 401, 500):
        upstream.reply = lambda _r, status=status: JSONResponse({}, status_code=status)
        odysseus.get("/api/film/session/status")
    add_endpoint("alice", "http://127.0.0.1:1/v1", "very-secret-other")
    assert odysseus.get("/api/film/session/status").status_code == 503

    assert "film" in caplog.text
    assert "very-secret" not in caplog.text


def test_stream_has_no_request_limit_and_is_no_foreground_activity():
    from pathlib import Path

    from src.interactive_gate import should_track_interactive_request

    source = (Path(__file__).parents[1] / "app.py").read_text()
    exempt = source.split("_TIMEOUT_EXEMPT_PREFIXES = (", 1)[1].split("\n)", 1)[0]
    assert '"/api/film/"' in exempt
    assert not should_track_interactive_request("/api/film/event", "GET")
