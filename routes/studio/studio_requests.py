"""Client-assigned request ids for paid Studio generations.

A client that loses the connection cannot tell whether its generation was
accepted, and asking again used to pay twice. With ``client_request_id`` the
order is stored before anything is sent to a provider, runs independently of
the client's connection, and every repeat of the id returns that same order.
The server itself never sends an order twice; it only tries again to connect.

Requests without the new fields do not pass through here at all.

The running tasks live in this process: the app runs one uvicorn worker, like
the local photo jobs in studio_routes assume too. An order without a task and
without a result was cut off by a restart.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

import httpx
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from core.database import StudioMedia, StudioRequest

logger = logging.getLogger(__name__)

REPLAY_HEADERS = {"X-Studio-Replayed": "1"}

# error_code -> (outcome, retryable).
#   rejected  nothing was generated
#   blocked   a content filter refused it
#   unknown   it left for the provider and may have been billed
# retryable is only true for temporary trouble: anything else fails the same
# way again, or might be paid for twice.
ERROR_CODES: Dict[str, Tuple[str, bool]] = {
    "rate_limited": ("rejected", True),
    "provider_unavailable": ("rejected", True),
    "local_failed": ("rejected", True),
    "invalid_request": ("rejected", False),
    "not_configured": ("rejected", False),
    "auth_failed": ("rejected", False),
    "insufficient_credits": ("rejected", False),
    "budget_exceeded": ("rejected", False),
    "cost_limit": ("rejected", False),
    "request_id_conflict": ("rejected", False),
    "internal_error": ("rejected", False),   # failed here, before anything was sent
    "no_image": ("rejected", False),
    "cancelled": ("rejected", False),
    "content_blocked": ("blocked", False),
    "timeout": ("unknown", False),
    "interrupted": ("unknown", False),
    "provider_error": ("unknown", False),
}

_INTERRUPTED = "Interrupted: the server restarted while this request was running. It may have been billed."


class PaidRequest(BaseModel):
    """Fields every paid generation request accepts."""
    client_request_id: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9_-]{8,100}$")
    max_cost_usd: Optional[float] = Field(default=None, ge=0)


class Order:
    """What the running request agreed to; None outside of one."""

    def __init__(self, request_id: Optional[str], max_cost_usd: Optional[float]):
        self.request_id = request_id
        self.max_cost_usd = max_cost_usd
        self.estimated: Optional[float] = None
        self.sent = False


# Set inside the order's own task, so its background tasks inherit it.
_order: contextvars.ContextVar[Optional[Order]] = contextvars.ContextVar("studio_order", default=None)


def stamp(media: StudioMedia) -> None:
    """Mark a new library item with its order, in the same commit that creates
    it: the item can then be found even if the order itself was not updated."""
    order = _order.get()
    if order is not None:
        media.client_request_id = order.request_id
        media.estimated_cost_usd = order.estimated


async def approve_cost(estimate: Callable[[], Awaitable[Dict[str, Any]]]) -> None:
    """Hold the finished payload against max_cost_usd, right before sending.

    Estimating the request as the client wrote it would miss what validation
    changed and what was left to the provider's defaults."""
    order = _order.get()
    if order is None:
        return
    try:
        result = await estimate()
    except Exception:
        logger.exception("Studio cost estimate failed")
        result = {"usd": None, "basis": "the estimate failed"}
    order.estimated = usd = result.get("usd")
    if order.max_cost_usd is None:
        return
    if usd is None:
        raise StudioError(422, f"The cost is unknown ({result.get('basis')}); max_cost_usd cannot be kept.", "cost_limit")
    if usd > order.max_cost_usd:
        raise StudioError(422, f"This can cost up to ${usd:.4f}, more than max_cost_usd ${order.max_cost_usd:.4f}.", "cost_limit")


class StudioError(HTTPException):
    """An HTTPException that also says what a client may do next."""

    def __init__(self, status_code: int, detail: str, error_code: str):
        super().__init__(status_code, detail)
        self.error_code = error_code


def error_info(error_code: Optional[str]) -> Dict[str, Any]:
    if not error_code:
        return {"outcome": None, "error_code": None, "retryable": None}
    outcome, retryable = ERROR_CODES.get(error_code, ("unknown", False))
    return {"outcome": outcome, "error_code": error_code, "retryable": retryable}


def media_outcome(media: StudioMedia) -> Dict[str, Any]:
    if media.job_status == "failed":
        return error_info(media.error_code)
    return {
        "outcome": "ok" if media.job_status == "completed" else None,
        "error_code": None, "retryable": None,
    }


def _code_for(error: HTTPException, sent: bool = True) -> str:
    # Handlers raise plain 4xx only before they send anything.
    return getattr(error, "error_code", None) or (
        "invalid_request" if error.status_code < 500 else "provider_error" if sent else "internal_error"
    )


def _provider_code(status: int) -> str:
    if status in (400, 404, 413, 422):
        return "invalid_request"
    return {
        401: "auth_failed", 402: "insufficient_credits", 403: "content_blocked",
        # Not 502: the model may have worked and only its answer been unusable.
        429: "rate_limited", 503: "provider_unavailable",
    }.get(status, "provider_error")


# Between attempts to reach a provider. Only for connections that never came
# about: then nothing was sent, and trying again cannot be paid for twice.
CONNECT_RETRIES = (1.0, 3.0)
_CONNECT_PATIENCE = 20.0  # no further attempt after this many seconds


def _reasons(error: Optional[BaseException]) -> str:
    """What the system said for each address. The message itself is only
    "All connection attempts failed"."""
    if isinstance(error, BaseExceptionGroup):
        return "; ".join(_reasons(e) for e in error.exceptions)
    deeper = error and (error.__cause__ or error.__context__)
    return _reasons(deeper) if deeper else repr(error)


async def _post_once(client, url: str, payload: dict, headers: dict, source: str):
    """POST, and again only while the provider could not be reached at all."""
    started = time.monotonic()
    for wait in (*CONNECT_RETRIES, None):
        try:
            return await client.post(url, json=payload, headers=headers)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            logger.warning("%s could not be reached: %s", source, _reasons(e))
            try:
                # After a redirect the order had already arrived somewhere.
                redirected = str(e.request.url) != url
            except RuntimeError:
                redirected = False
            if wait is None or redirected or time.monotonic() - started > _CONNECT_PATIENCE:
                raise
        await asyncio.sleep(wait)


async def submit(client, url: str, *, payload: dict, headers: dict, source: str,
                 ok: tuple = (200,), error_status: int = 500, max_text: Optional[int] = None,
                 classify: Optional[Callable[[int, Any], str]] = None):
    """POST a paid order exactly once and say precisely how it failed."""
    order = _order.get()
    if order is not None:
        order.sent = True
    try:
        resp = await _post_once(client, url, payload, headers, source)
    except httpx.HTTPError as e:
        if isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
            code = "provider_unavailable"  # it never got through
        else:
            code = "timeout" if isinstance(e, httpx.TimeoutException) else "provider_error"
        raise StudioError(500, str(e) or f"{source}: {type(e).__name__}", code)
    if resp.status_code not in ok:
        text = resp.text if max_text is None else resp.text[:max_text]
        if classify is None:
            code = _provider_code(resp.status_code)
        else:
            try:
                body = resp.json()
            except ValueError:
                body = None
            code = classify(resp.status_code, body)
        raise StudioError(error_status, f"{source} error: {resp.status_code} {text}", code)
    return resp


def reported_cost(data: Any) -> Optional[float]:
    """The cost a provider states in its response, never a computed one."""
    usage = data.get("usage") if isinstance(data, dict) else None
    cost = usage.get("cost") if isinstance(usage, dict) else None
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
        return float(cost)
    return None


def _fingerprint(operation: str, req: BaseModel) -> str:
    # What the client sent, not our defaults: changing a default later must
    # not turn an honest repeat into a conflict.
    sent = req.model_dump(
        mode="json", exclude_unset=True, exclude={"client_request_id", "max_cost_usd", "wait"},
    )
    return hashlib.sha256(json.dumps([operation, sent], sort_keys=True).encode()).hexdigest()


def _error_response(
    error: HTTPException, request_id: Optional[str], replayed: bool = False, sent: bool = True,
) -> JSONResponse:
    return JSONResponse(
        {"detail": error.detail, "client_request_id": request_id, **error_info(_code_for(error, sent))},
        status_code=error.status_code, headers=REPLAY_HEADERS if replayed else None,
    )


_running: Dict[Tuple[str, str], asyncio.Task] = {}


def _find(db, owner: str, request_id: str) -> Optional[StudioRequest]:
    return db.query(StudioRequest).filter(
        StudioRequest.owner == owner, StudioRequest.client_request_id == request_id,
    ).first()


def _media_for(db, row: StudioRequest) -> Optional[StudioMedia]:
    """The order's library item. An item stamped with the id counts even when
    the order does not name it yet, or could not be updated any more."""
    if row.media_id:
        return db.get(StudioMedia, row.media_id)
    media = db.query(StudioMedia).filter(StudioMedia.client_request_id == row.client_request_id).all()
    return next((m for m in media if (m.owner or "") == row.owner), None)


def _settle_interrupted(db, row: StudioRequest) -> None:
    if (row.error_code or (row.owner, row.client_request_id) in _running or _media_for(db, row)):
        return
    row.status_code, row.error, row.error_code = 502, _INTERRUPTED, "interrupted"
    db.commit()


def _media_answer(row: StudioRequest, media: StudioMedia, to_dict) -> Dict[str, Any]:
    extras = json.loads(row.extras) if row.extras else {}
    return {**to_dict(media), **extras, "client_request_id": row.client_request_id}


def request_status(session_factory, owner: Optional[str], request_id: str, to_dict) -> Optional[Dict[str, Any]]:
    db = session_factory()
    try:
        row = _find(db, owner or "", request_id)
        if row is None:
            return None
        _settle_interrupted(db, row)
        media = _media_for(db, row)
        if media is not None:
            state = {"job_status": media.job_status, "error": media.error, **media_outcome(media)}
        else:
            state = {
                "job_status": "failed" if row.error_code else "pending",
                "error": row.error, **error_info(row.error_code),
            }
        return {
            "client_request_id": request_id, "operation": row.operation, **state,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "media": _media_answer(row, media, to_dict) if media is not None else None,
        }
    finally:
        db.close()


async def run_paid_request(
    session_factory, *, owner: Optional[str], operation: str, req: PaidRequest,
    work: Callable[[], Awaitable[Dict[str, Any]]],
    to_dict: Callable[[StudioMedia], Dict[str, Any]],
):
    """Run *work*, which generates and returns a media dict, at most once per id."""
    request_id = req.client_request_id
    if request_id is None and req.max_cost_usd is None:
        return await work()

    order = Order(request_id, req.max_cost_usd)
    if request_id is None:
        token = _order.set(order)
        try:
            return await work()
        except HTTPException as e:
            return _error_response(e, None, sent=order.sent)
        finally:
            _order.reset(token)

    key = (owner or "", request_id)
    fingerprint = _fingerprint(operation, req)
    wait = getattr(req, "wait", True)
    replay = await _replay(session_factory, key, fingerprint, to_dict, wait)
    if replay is not None:
        return replay

    db = session_factory()
    try:
        db.add(StudioRequest(
            owner=key[0], client_request_id=request_id, operation=operation, fingerprint=fingerprint,
        ))
        db.commit()
    except IntegrityError:
        # The same id arrived twice at once and the other one was first.
        db.rollback()
        task = None
    else:
        # No await between the commit and registering the task, so nobody can
        # see the order without its task and call it interrupted.
        task = asyncio.create_task(_execute(session_factory, key, order, work, to_dict))
        _running[key] = task
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
    finally:
        db.close()
    if task is None:
        return await _replay(session_factory, key, fingerprint, to_dict, wait)
    try:
        # Shielded: the order outlives a client that hangs up.
        return await asyncio.shield(task)
    except HTTPException as e:
        return _error_response(e, request_id, sent=order.sent)


async def _execute(session_factory, key, order: Order, work, to_dict) -> Dict[str, Any]:
    _order.set(order)
    result, error = None, None
    try:
        result = await work()
    except HTTPException as e:
        error = e
    except Exception as e:
        logger.exception("Studio request failed")
        error = HTTPException(500, str(e) or type(e).__name__)
    try:
        db = session_factory()
        try:
            row = _find(db, *key)
            if error is None:
                row.media_id = result["id"]
                known = to_dict(db.get(StudioMedia, row.media_id))
                extras = {k: v for k, v in result.items() if k not in known}
                row.extras = json.dumps(extras) if extras else None
            elif getattr(error, "error_code", None) == "cost_limit":
                # Nothing was sent: the id stays free for a higher cap.
                db.delete(row)
            else:
                row.status_code, row.error, row.error_code = (
                    error.status_code, str(error.detail)[:2000], _code_for(error, order.sent),
                )
            db.commit()
        finally:
            db.close()
    except Exception:
        # The item carries the id itself, so the order still finds it.
        logger.exception("Recording studio request %s failed", key[1])
    finally:
        _running.pop(key, None)
    if error is not None:
        raise error
    return {**result, "client_request_id": key[1]}


async def _replay(session_factory, key, fingerprint, to_dict, wait: bool) -> Optional[JSONResponse]:
    db = session_factory()
    try:
        row = _find(db, *key)
        if row is None:
            return None
        if row.fingerprint != fingerprint:
            return _error_response(StudioError(
                409, "This client_request_id was already used for a different request.", "request_id_conflict",
            ), key[1])
        task = _running.get(key)
        media = _media_for(db, row)
        failed = bool(row.error_code) and media is not None and media.job_status == "failed"
        if media is not None and (not wait or (task is None and not failed)):
            return JSONResponse(jsonable_encoder(_media_answer(row, media, to_dict)), headers=REPLAY_HEADERS)
        if task is None:
            _settle_interrupted(db, row)
            return _error_response(StudioError(
                row.status_code or 502, row.error or _INTERRUPTED, row.error_code or "interrupted",
            ), key[1], replayed=True)
    finally:
        db.close()
    try:
        result = await asyncio.shield(task)
    except HTTPException as e:
        return _error_response(e, key[1], replayed=True)
    return JSONResponse(jsonable_encoder(result), headers=REPLAY_HEADERS)
