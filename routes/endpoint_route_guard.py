"""Reject chat turns whose model endpoint route is unknown, disabled or ambiguous.

Without this guard the chat routes fall back silently: an unknown or disabled
``selected_endpoint_id`` is ignored and the chat keeps its previous route, and
an unbound chat whose URL matches several endpoints borrows the oldest one's
credentials. With endpoints that share a URL (for example two accounts on the
same proxy) that sends a turn through someone else's key without any sign.

Contract (HTTP 409, raised before the stream starts, chat binding untouched):

    {"detail": {"code": "endpoint_disabled" | "endpoint_unknown" | "endpoint_ambiguous",
                "message": "...", "endpoint_id": "<id>" | null}}

Messages must not contain "tool" or "auto": the web UI treats such errors as a
missing tool capability and switches the composer to chat mode.
"""

from __future__ import annotations

import logging
from typing import Callable, Iterable, Optional

from fastapi import HTTPException

from core.database import ModelEndpoint, SessionLocal
from routes.chat_helpers import _has_auth_keys, _session_url_matches_endpoint
from src.auth_helpers import owner_filter

logger = logging.getLogger(__name__)

ENDPOINT_DISABLED = "endpoint_disabled"
ENDPOINT_UNKNOWN = "endpoint_unknown"
ENDPOINT_AMBIGUOUS = "endpoint_ambiguous"

_MESSAGES = {
    ENDPOINT_DISABLED: "Selected model endpoint is disabled. Pick another model.",
    ENDPOINT_UNKNOWN: "Selected model endpoint does not exist. Pick another model.",
    ENDPOINT_AMBIGUOUS: "Several model endpoints match this chat. Pick one.",
}


_ROUTE_FIELDS = ("selected_model", "selected_endpoint_id", "selected_endpoint_url")


def selected_route_fields(form_data, body=None) -> dict:
    """Route fields from FormData, falling back to a JSON body.

    API clients post JSON to /api/chat_stream; without this their selected
    route reached the guard but never the route reconciliation.
    """
    body = body if isinstance(body, dict) else {}
    return {
        key: str(form_data.get(key) or body.get(key) or "").strip()
        for key in _ROUTE_FIELDS
    }


def endpoint_route_error(code: str, endpoint_id: Optional[str] = None) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={"code": code, "message": _MESSAGES[code], "endpoint_id": endpoint_id or None},
    )


def check_selected_endpoint(
    selected_endpoint_id: Optional[str],
    owner: Optional[str],
    aliases: Iterable[str] = (),
    session_factory: Callable = SessionLocal,
) -> None:
    """Raise 409 when an explicit endpoint id cannot be used by ``owner``.

    Route aliases that are not endpoint rows (see ``aliases``) pass through.
    Endpoints owned by someone else count as unknown, so the answer does not
    reveal that they exist. Callers pass their own ``session_factory`` so the
    guard reads the same database as the route around it.
    """
    endpoint_id = str(selected_endpoint_id or "").strip()
    if not endpoint_id or endpoint_id in set(aliases):
        return
    db = session_factory()
    try:
        q = db.query(ModelEndpoint).filter(ModelEndpoint.id == endpoint_id)
        if owner:
            q = owner_filter(q, ModelEndpoint, owner)
        ep = q.first()
        if ep is None:
            raise endpoint_route_error(ENDPOINT_UNKNOWN, endpoint_id)
        if not ep.is_enabled:
            raise endpoint_route_error(ENDPOINT_DISABLED, endpoint_id)
    finally:
        db.close()


def _drops_stored_headers(url: str) -> bool:
    # ChatGPT subscription sessions never reuse stored bearers; the resolver
    # re-derives them from the endpoint table on every turn.
    try:
        from src.chatgpt_subscription import is_chatgpt_subscription_base
        return bool(is_chatgpt_subscription_base(url))
    except Exception:
        return False


def check_unbound_route(sess, owner: Optional[str], session_factory: Callable = SessionLocal) -> None:
    """Raise 409 when an unbound chat would have to guess between endpoints.

    Only chats that still need credentials from the endpoint table are
    checked: a bound chat keeps its binding, and a chat that already carries
    auth headers keeps using them. Exactly one matching endpoint is fine; the
    regular resolver binds it as before.
    """
    if getattr(sess, "endpoint_id", None):
        return
    target_url = (getattr(sess, "endpoint_url", "") or "").strip()
    if not target_url:
        return
    if _has_auth_keys(getattr(sess, "headers", None)) and not _drops_stored_headers(target_url):
        return
    db = session_factory()
    try:
        q = db.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True)  # noqa: E712
        if owner:
            q = owner_filter(q, ModelEndpoint, owner)
        matching = [
            ep for ep in q.all()
            if _session_url_matches_endpoint(target_url, ep.base_url or "")
        ]
    finally:
        db.close()
    if len(matching) > 1:
        raise endpoint_route_error(ENDPOINT_AMBIGUOUS)


def guard_selected_route(
    sess,
    selected_endpoint_id: Optional[str],
    owner: Optional[str],
    aliases: Iterable[str] = (),
    session_factory: Callable = SessionLocal,
) -> None:
    """Entry point for the chat routes, called before route reconciliation.

    An explicit endpoint id must be usable; it then becomes the binding, so the
    unbound check only runs for turns without one. A failing lookup (anything
    but the 409 itself) lets the turn through, like the reconciliation that
    follows: the guard must never be the reason a working chat stops.
    """
    try:
        if str(selected_endpoint_id or "").strip():
            check_selected_endpoint(selected_endpoint_id, owner, aliases, session_factory)
        else:
            check_unbound_route(sess, owner, session_factory)
    except HTTPException:
        raise
    except Exception as e:
        logger.warning("Endpoint route guard skipped: %s", type(e).__name__)
