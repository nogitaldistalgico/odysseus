"""Relay for the live view of film chats, spoken by a passthrough assistant.

The assistant behind a passthrough model can serve a small ``/film`` API next to
its ``/v1`` API: a live event stream for one chat plus a few calls around it.
This module picks the upstream for a user and opens requests to it.

The upstream identifies the person by the API key alone, so the choice of the
endpoint is the access check. It depends on the signed-in user and on nothing a
client sends.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from typing import Optional

import httpcore
import httpx

log = logging.getLogger("film.proxy")

_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)
# The stream sends heartbeats, but silence is not ours to judge.
_STREAM_TIMEOUT = httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0)
# Until its headers arrive nobody notices that the client is gone, so an
# upstream that never answers would keep the pool slot for good.
_STREAM_START_TIMEOUT = 15.0
_LIMITS = httpx.Limits(max_connections=64, max_keepalive_connections=8)


# The pinned transport maps only some of httpcore's errors to httpx ones.
UPSTREAM_ERRORS = (
    httpx.HTTPError,
    httpx.InvalidURL,
    httpcore.NetworkError,
    httpcore.ProtocolError,
    httpcore.TimeoutException,
    OSError,  # refused by the outbound address policy
)


class FilmUnreachable(Exception):
    """The upstream could not be reached or spoke bad HTTP."""


class FilmEndpointAmbiguous(Exception):
    """The user owns several passthrough endpoints that disagree."""


@dataclass(frozen=True)
class FilmUpstream:
    root: str
    api_key: str = field(repr=False)


def resolve_film_upstream(user: str) -> Optional[FilmUpstream]:
    """The passthrough endpoint ``user`` owns, or None without one.

    Shared rows (no owner) never count: their key belongs to somebody else, and
    the upstream would answer as that person. Two rows with the same address and
    key are the same upstream; rows that differ raise instead of being guessed.
    """
    if not user:
        return None

    from core.database import ModelEndpoint, SessionLocal
    from src.endpoint_resolver import (
        _endpoint_enabled_models,
        build_chat_url,
        resolve_endpoint_runtime,
    )
    from src.passthrough import is_passthrough_model

    found: set[FilmUpstream] = set()
    db = SessionLocal()
    try:
        rows = (
            db.query(ModelEndpoint)
            .filter(ModelEndpoint.is_enabled.is_(True), ModelEndpoint.owner == user)
            .all()
        )
        for row in rows:
            if not any(is_passthrough_model(m) for m in _endpoint_enabled_models(row)):
                continue
            try:
                base, api_key = resolve_endpoint_runtime(row, owner=user)
                # Derived from the chat URL so both always reach the same server.
                chat_url = build_chat_url(base)
            except ValueError:
                log.warning("film: endpoint %s has an unusable address", row.id)
                continue
            root = chat_url.removesuffix("/chat/completions").removesuffix("/v1")
            found.add(FilmUpstream(root.rstrip("/"), api_key or ""))
    finally:
        db.close()

    if len(found) > 1:
        raise FilmEndpointAmbiguous(f"{len(found)} different passthrough endpoints")
    return next(iter(found), None)


class FilmProxy:
    """Pooled client for the upstream. Callers own closing what ``open`` returns."""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            from http.cookiejar import DefaultCookiePolicy

            from src.tls_overrides import llm_verify
            from src.url_safety import SafeAsyncTransport

            # The same direct, DNS-pinned route the chat takes to this endpoint.
            self._client = httpx.AsyncClient(
                transport=SafeAsyncTransport(
                    block_private=os.getenv("MODELENDPOINT_BLOCK_PRIVATE_IPS", "false").lower() == "true",
                    verify=llm_verify(),
                    limits=_LIMITS,
                ),
                trust_env=False,
                follow_redirects=False,
            )
            # One client serves every user: a cookie must not travel between them.
            self._client.cookies.jar.set_policy(DefaultCookiePolicy(allowed_domains=[]))
        return self._client

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    async def open(
        self,
        upstream: FilmUpstream,
        method: str,
        path: str,
        *,
        chat: Optional[str] = None,
        params: Optional[dict] = None,
        body: Optional[bytes] = None,
        stream: bool = False,
    ) -> httpx.Response:
        """Send one request and return the unread response."""
        from src.passthrough import PASSTHROUGH_CHAT_HEADER

        # Built from scratch: no cookie or token of the caller goes upstream.
        # `identity` keeps small stream events from waiting in a compressor.
        headers = {
            "Accept": "text/event-stream" if stream else "application/json",
            "Accept-Encoding": "identity",
        }
        if upstream.api_key:
            headers["Authorization"] = f"Bearer {upstream.api_key}"
        if chat:
            headers[PASSTHROUGH_CHAT_HEADER] = chat
        if body:
            headers["Content-Type"] = "application/json"

        client = self._http()
        try:
            sending = client.send(
                client.build_request(
                    method,
                    f"{upstream.root}/film/{path}",
                    params=params,
                    content=body,
                    headers=headers,
                    timeout=_STREAM_TIMEOUT if stream else _TIMEOUT,
                ),
                stream=True,
            )
            if stream:
                return await asyncio.wait_for(sending, _STREAM_START_TIMEOUT)
            return await sending
        except UPSTREAM_ERRORS as exc:
            log.warning("film request %s failed: %s", path.rsplit("/", 1)[-1], type(exc).__name__)
            raise FilmUnreachable(type(exc).__name__) from exc
