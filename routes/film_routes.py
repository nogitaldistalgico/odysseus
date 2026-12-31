"""Film chat live view: ``/api/film/*`` relayed to the user's own assistant.

Unlike the opencode proxy this is not a catch-all. Only the calls listed below
exist, and the upstream is chosen from the signed-in user alone (see
``services/film_proxy.py``).

Status codes are part of the contract with clients: a 401 means "signed out of
Odysseus", so an upstream that rejects our key must not look like one.

- upstream 401 or 403, or a redirect: 502
- upstream not reachable: 503
- everything else, including 404 and 409, unchanged
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional

import anyio
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from starlette.responses import StreamingResponse

from services.film_proxy import (
    UPSTREAM_ERRORS,
    FilmEndpointAmbiguous,
    FilmProxy,
    FilmUnreachable,
    resolve_film_upstream,
)

log = logging.getLogger("film.routes")

_CHAT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,100}")
# The upstream allows 1 MB. This only keeps Odysseus from buffering more.
_MAX_BODY = 2 * 1024 * 1024
_NO_FILM_CHAT = "No film chat"

_proxy = FilmProxy()


async def close_film_proxy() -> None:
    """Release the pooled upstream connections on shutdown."""
    await _proxy.aclose()


async def _until_closed(upstream):
    """Upstream chunks until it ends, fails or the server shuts down.

    A stream never finishes by itself, and a graceful shutdown waits for it.
    """
    from src import shutdown

    chunks = upstream.aiter_raw()
    pending = None
    try:
        while not shutdown.is_shutting_down():
            if pending is None:
                pending = asyncio.ensure_future(anext(chunks))
            done, _ = await asyncio.wait({pending}, timeout=0.5)
            if not done:
                continue
            finished, pending = pending, None
            try:
                chunk = finished.result()
            except StopAsyncIteration:
                return
            except UPSTREAM_ERRORS as exc:
                # Headers are out: end cleanly, the client reconnects.
                log.info("film stream ended by upstream: %s", type(exc).__name__)
                return
            yield chunk
    finally:
        if pending is not None:
            pending.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(pending, return_exceptions=True)


class _RelayedStream(StreamingResponse):
    """Closes the upstream however the response ends.

    A ``finally`` inside the generator is not enough: it never runs when the
    client is gone before the first chunk, and its ``await`` is cancelled along
    with the response. The upstream allows two streams per person, so a leaked
    one pushes out a live one.
    """

    def __init__(self, upstream, **kwargs):
        super().__init__(_until_closed(upstream), **kwargs)
        self._upstream = upstream

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self.body_iterator.aclose()
                await self._upstream.aclose()


async def _read_body(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_BODY:
            raise HTTPException(413, "Request body too large")
    return bytes(body)


async def _relay(
    request: Request,
    path: str,
    *,
    chat: Optional[str] = None,
    params: Optional[dict] = None,
    stream: bool = False,
) -> Response:
    from src.auth_helpers import require_user_api_aware

    user = require_user_api_aware(request)
    if chat is not None and not _CHAT_ID_RE.fullmatch(chat):
        raise HTTPException(404, _NO_FILM_CHAT)
    try:
        target = resolve_film_upstream(user)
    except FilmEndpointAmbiguous as exc:
        log.warning("film: no unique endpoint for this user: %s", exc)
        raise HTTPException(503, "Several assistant endpoints are configured for this account") from exc
    if target is None:
        raise HTTPException(404, _NO_FILM_CHAT)

    body = await _read_body(request) if request.method == "POST" else None
    try:
        upstream = await _proxy.open(
            target, request.method, path, chat=chat, params=params, body=body, stream=stream
        )
    except FilmUnreachable as exc:
        raise HTTPException(503, "The assistant is not reachable") from exc

    status = upstream.status_code
    if status in (401, 403) or 300 <= status < 400:
        await upstream.aclose()
        log.warning("film: upstream answered %s", status)
        raise HTTPException(502, "The assistant rejected the request")

    content_type = upstream.headers.get("content-type", "application/json")
    if stream and status == 200 and content_type.startswith("text/event-stream"):
        return _RelayedStream(
            upstream,
            media_type="text/event-stream",
            headers={"cache-control": "no-cache", "x-accel-buffering": "no"},
        )

    try:
        content = await upstream.aread()
    except UPSTREAM_ERRORS as exc:
        raise HTTPException(503, "The assistant is not reachable") from exc
    finally:
        await upstream.aclose()
    if status == 204:
        return Response(status_code=204)
    # Never as HTML: this is served from the Odysseus origin.
    media_type = "application/json" if content_type.startswith("application/json") else "text/plain"
    return Response(content=content, status_code=status, media_type=media_type)


def setup_film_routes() -> APIRouter:
    router = APIRouter(prefix="/api/film", tags=["film"])

    @router.get("/event")
    async def film_event(request: Request, chat: str):
        return await _relay(request, "event", chat=chat, params={"chat": chat}, stream=True)

    @router.get("/session/status")
    async def film_status(request: Request):
        return await _relay(request, "session/status")

    @router.get("/session/{chat}/message")
    async def film_round(request: Request, chat: str):
        return await _relay(request, f"session/{chat}/message", chat=chat)

    @router.post("/session/{chat}/prompt_async")
    async def film_prompt(request: Request, chat: str):
        return await _relay(request, f"session/{chat}/prompt_async", chat=chat)

    @router.post("/session/{chat}/abort")
    async def film_abort(request: Request, chat: str):
        return await _relay(request, f"session/{chat}/abort", chat=chat)

    @router.get("/session/{chat}/board")
    async def film_board(request: Request, chat: str):
        return await _relay(request, f"session/{chat}/board", chat=chat)

    @router.post("/session/{chat}/board")
    async def film_board_change(request: Request, chat: str):
        return await _relay(request, f"session/{chat}/board", chat=chat)

    return router
