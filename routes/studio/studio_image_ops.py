"""POST /api/studio/image-ops: edits under a mask and upscaling, by Google.

Always a job and always with a client_request_id, because every call is paid.
The format lives in studio_google, the once-per-id rule in studio_requests.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import uuid
from datetime import datetime
from typing import Any, ClassVar, Dict, List, Literal, Optional

import httpx
from fastapi import HTTPException, Request
from pydantic import Field
from sqlalchemy import func

import routes.studio.studio_google as google
import routes.studio.studio_routes as studio
from core.database import StudioMedia
from routes.studio.studio_helpers import _media_to_dict, get_google_api_key, require_studio_privilege
from routes.studio.studio_requests import PaidRequest, StudioError, approve_cost, error_info, stamp, submit

logger = logging.getLogger(__name__)

DEFAULT_MONTHLY_LIMIT_USD = 10.0
# Google asks for at least 300 s for large results.
# Decoded images take hundreds of megabytes, so they are prepared one by one.
_build_slot = asyncio.Semaphore(1)
_TIMEOUT = httpx.Timeout(connect=30.0, read=600.0, write=120.0, pool=30.0)


class ImageOpRequest(PaidRequest):
    client_request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,100}$")
    operation: Literal["inpaint", "upscale"]
    source_id: str
    # PNG, white is changed and black stays; any size in the source's shape.
    mask_id: Optional[str] = None
    prompt: str = Field(default="", max_length=20_000)
    reference_ids: List[str] = Field(default_factory=list, max_length=google.MAX_REFERENCES)
    image_size: Literal["2K", "4K", "8K"] = "2K"  # upscale only
    keep_unmasked: bool = True
    # A repeat gets the pending item instead of waiting for the result.
    wait: ClassVar[bool] = False


def monthly_limit() -> float:
    # Not an app setting on purpose: an agent that may change settings could
    # raise its own limit.
    try:
        limit = float(os.environ.get("ODYSSEUS_STUDIO_GOOGLE_MONTHLY_LIMIT_USD", "").strip() or DEFAULT_MONTHLY_LIMIT_USD)
    except ValueError:
        limit = math.nan
    if not math.isfinite(limit) or limit < 0:
        logger.warning("ODYSSEUS_STUDIO_GOOGLE_MONTHLY_LIMIT_USD is not a valid amount; using $%.2f", DEFAULT_MONTHLY_LIMIT_USD)
        return DEFAULT_MONTHLY_LIMIT_USD
    return limit


def spent_this_month(db) -> float:
    """What Google's images cost this month (UTC), for all accounts together.

    Running orders count with their estimate, and so do failed ones that may
    have been billed; for a withheld image Google can charge the input, and
    trying again and again must reach the limit too. Deleting an image does not give money back."""
    month = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    rows = db.query(
        StudioMedia.job_status, StudioMedia.error_code,
        func.sum(func.coalesce(StudioMedia.cost_usd, StudioMedia.estimated_cost_usd, 0.0)),
    ).filter(
        StudioMedia.model == google.GOOGLE_MODEL_ID, StudioMedia.created_at >= month,
    ).group_by(StudioMedia.job_status, StudioMedia.error_code).all()
    return sum(
        usd or 0.0 for status, code, usd in rows
        if status != "failed" or code in ("content_blocked", "no_image")
        or error_info(code)["outcome"] in (None, "unknown")
    )


@studio.router.get("/api/studio/image-ops")
def image_ops_status(request: Request) -> Dict[str, Any]:
    """Whether the operations can be used, and what is left of the budget."""
    require_studio_privilege(request)
    db = studio.SessionLocal()
    try:
        return {
            "available": bool(get_google_api_key(db)),
            "operations": ["inpaint", "upscale"],
            "upscale_sizes": list(google.UPSCALE_SIDE),
            "max_references": google.MAX_REFERENCES,
            "monthly_limit_usd": monthly_limit(),
            "spent_this_month_usd": round(spent_this_month(db), 4),
        }
    finally:
        db.close()


@studio.router.post("/api/studio/image-ops")
async def image_op(request: Request, req: ImageOpRequest):
    user = require_studio_privilege(request)
    return await studio._paid(user, "image_op", req, lambda: _image_op(user, req))


def _build(user, req: ImageOpRequest) -> google.GoogleOrder:
    def _read(file_id: str) -> bytes:
        with open(studio._resolve_media_path(file_id, user), "rb") as f:
            return f.read()

    source = _read(req.source_id)
    if req.operation == "upscale":
        return google.build_upscale(source, req.image_size)
    if not req.mask_id:
        raise StudioError(422, "mask_id is required to change a part of an image.", "invalid_request")
    return google.build_inpaint(source, _read(req.mask_id), req.prompt, [_read(i) for i in req.reference_ids])


async def _image_op(user, req: ImageOpRequest) -> Dict[str, Any]:
    db = studio.SessionLocal()
    try:
        api_key = get_google_api_key(db)
        if not api_key:
            raise StudioError(
                400, f"Google API key not configured. Add an endpoint for {google.GOOGLE_HOST} in Settings -> Models.",
                "not_configured",
            )
        async with _build_slot:
            order = await asyncio.to_thread(_build, user, req)

        async def _estimate():
            return order.cost
        await approve_cost(_estimate)

        # No await from here to the commit: two orders at once must not both
        # fit into what is left of the budget.
        limit, spent = monthly_limit(), spent_this_month(db)
        if spent + order.cost["usd"] > limit:
            raise StudioError(
                402, f"The monthly limit of ${limit:.2f} for Google images is reached (${spent:.2f} spent).",
                "budget_exceeded",
            )
        media_id = f"st_{uuid.uuid4().hex[:12]}"
        media = StudioMedia(
            id=media_id, filename=f"{media_id}.png", media_type="photo", prompt=req.prompt,
            model=google.GOOGLE_MODEL_ID, owner=user, job_status="pending", generation_mode=req.operation,
        )
        studio._set_sources(media, studio._owned_media_ids(db, [req.source_id, *req.reference_ids], user))
        stamp(media)
        db.add(media)
        db.commit()
        task = asyncio.create_task(studio._run_photo_job(
            media_id, lambda: _generate(api_key, order, req.keep_unmasked), "provider_error", "computed",
        ))
        studio._local_photo_jobs[media_id] = (task, None)
        return _media_to_dict(media)
    finally:
        db.close()


async def _generate(api_key: str, order: google.GoogleOrder, keep_unmasked: bool) -> tuple:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await submit(
            client, google.GOOGLE_URL, payload=order.body, headers={"x-goog-api-key": api_key},
            source="Google", error_status=502, max_text=500, classify=google.error_code,
        )
    data = resp.json()
    image = google.parse_images(data)[0]
    if keep_unmasked and order.mask is not None:
        try:
            image = await asyncio.to_thread(google.keep_unmasked, image, order.source, order.mask)
        except Exception:
            # Paid for: better the image as Google sent it than none.
            logger.exception("Restoring the unmasked area failed")
    return image, None, None, google.computed_cost(data)
