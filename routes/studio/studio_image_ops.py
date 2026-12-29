"""POST /api/studio/image-ops: masked edits, upscaling, cutouts, layers, SVG
and new pictures with a Google search.

Always a job and always with a client_request_id, because every call is paid.
The format lives in studio_google, the once-per-id rule in studio_requests.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import uuid
from datetime import datetime
from functools import partial
from typing import Annotated, Any, ClassVar, Dict, List, Literal, Optional, get_args

import httpx
from fastapi import HTTPException, Request
from pydantic import Field, model_validator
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
    operation: Literal["inpaint", "upscale", "cutout", "layers", "vectorize", "generate"]
    source_id: Optional[str] = None  # required except for generate
    # inpaint: PNG, white is changed and black stays; any size in the source's
    # shape. cutout: every separate white area marks one object.
    mask_id: Optional[str] = None
    prompt: str = Field(default="", max_length=20_000)
    reference_ids: List[str] = Field(default_factory=list, max_length=google.MAX_GENERATE_REFERENCES)
    # generate, required there so that nothing is searched by accident: facts
    # ("web"), pictures ("image", never of people) or both.
    search: Optional[List[Literal["web", "image"]]] = Field(default=None, min_length=1, max_length=2)
    aspect_ratio: Optional[str] = None
    # upscale: the target, 2K by default. Otherwise the size of the source,
    # except for inpaint, whose result always has the source's dimensions.
    image_size: Optional[Literal["1K", "2K", "4K", "8K"]] = None
    keep_unmasked: bool = True
    # layers, both optional: how many with the background (else the model
    # decides), or what goes on those above it, from back to front.
    layer_count: Optional[int] = Field(default=None, ge=3, le=google.MAX_LAYERS)
    layer_names: Optional[List[Annotated[str, Field(min_length=1, max_length=60)]]] = Field(
        default=None, min_length=2, max_length=google.MAX_LAYERS - 1)
    # cutout: several objects by name instead of the one in the prompt.
    object_names: Optional[List[Annotated[str, Field(min_length=1, max_length=60)]]] = Field(
        default=None, min_length=2, max_length=google.MAX_OBJECTS)
    hidden: bool = False  # as for generate/photo: kept, but not in the library
    # A repeat gets the pending item instead of waiting for the result.
    wait: ClassVar[bool] = False

    @model_validator(mode="after")
    def _source_fits(self):
        if self.operation == "generate":
            if self.source_id or self.mask_id:
                raise ValueError("generate starts from a prompt; pass pictures as reference_ids")
            if not self.search:
                raise ValueError('generate needs search: "web", "image" or both')
        elif not self.source_id:
            raise ValueError("source_id is required")
        return self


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
    """What Google's images and songs cost this month (UTC), for all accounts
    together.

    Running orders count with their estimate, and so do failed ones that may
    have been billed; for a withheld image Google can charge the input, and
    trying again and again must reach the limit too. Deleting an image does not give money back."""
    month = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    rows = db.query(
        StudioMedia.model, StudioMedia.job_status, StudioMedia.error_code,
        func.sum(func.coalesce(StudioMedia.cost_usd, StudioMedia.estimated_cost_usd, 0.0)),
    ).filter(
        StudioMedia.model.in_((google.GOOGLE_MODEL_ID, google.MUSIC_MODEL_ID)), StudioMedia.created_at >= month,
    ).group_by(StudioMedia.model, StudioMedia.job_status, StudioMedia.error_code).all()
    return sum(
        usd or 0.0 for model, status, code, usd in rows
        if status != "failed" or (code in ("content_blocked", "no_image") and model != google.MUSIC_MODEL_ID)
        or error_info(code)["outcome"] in (None, "unknown")
    )


def check_budget(db, usd: float) -> None:
    """Refuse what no longer fits into this month. No await between this and
    the commit of the order: two at once must not both fit."""
    limit, spent = monthly_limit(), spent_this_month(db)
    if spent + usd > limit:
        raise StudioError(
            402, f"The monthly limit of ${limit:.2f} for Google's images and music is reached (${spent:.2f} spent).",
            "budget_exceeded",
        )


@studio.router.get("/api/studio/image-ops")
def image_ops_status(request: Request) -> Dict[str, Any]:
    """Whether the operations can be used, and what is left of the budget."""
    require_studio_privilege(request)
    db = studio.SessionLocal()
    try:
        return {
            "available": bool(get_google_api_key()) and monthly_limit() > 0,
            "operations": list(get_args(ImageOpRequest.model_fields["operation"].annotation)),
            "upscale_sizes": list(google.UPSCALE_SIDE),
            "max_references": google.MAX_REFERENCES,
            "max_cutout_objects": google.MAX_OBJECTS,  # by object_names or mask_id
            "image_import": True,  # needs no key
            "monthly_limit_usd": monthly_limit(),
            "spent_this_month_usd": round(spent_this_month(db), 4),
        }
    finally:
        db.close()


@studio.router.post("/api/studio/image-ops")
async def image_op(request: Request, req: ImageOpRequest):
    user = require_studio_privilege(request)
    return await studio._paid(user, "image_op", req, lambda: _image_op(user, req))


def _build(user, req: ImageOpRequest, catalogue: google.Catalogue) -> google.GoogleOrder:
    def _read(file_id: str) -> bytes:
        with open(studio._resolve_media_path(file_id, user), "rb") as f:
            return f.read()

    if req.operation == "generate":
        return google.build_generate(
            req.prompt, [_read(i) for i in req.reference_ids], req.search, req.aspect_ratio, req.image_size, catalogue)
    source = _read(req.source_id)
    if req.operation == "upscale":
        if req.image_size == "1K":
            raise StudioError(422, "Upscaling starts at 2K.", "invalid_request")
        return google.build_upscale(source, req.image_size or "2K", catalogue)
    if req.operation == "cutout" and (req.object_names or req.mask_id):
        return google.build_objects(
            source, req.prompt, req.image_size, catalogue, req.object_names, _read(req.mask_id) if req.mask_id else None)
    if req.operation == "cutout":
        return google.build_cutout(source, req.prompt, req.image_size, catalogue)
    if req.operation == "layers":
        return google.build_layers(source, req.prompt, req.image_size, req.layer_count, catalogue, req.layer_names)
    if req.operation == "vectorize":
        return google.build_vectorize(source, req.prompt, req.image_size, catalogue)
    if req.image_size:
        raise StudioError(422, "An edited image keeps the size of its source; leave image_size out.", "invalid_request")
    if not req.mask_id:
        raise StudioError(422, "mask_id is required to change a part of an image.", "invalid_request")
    return google.build_inpaint(source, _read(req.mask_id), req.prompt, [_read(i) for i in req.reference_ids], catalogue)


async def _image_op(user, req: ImageOpRequest) -> Dict[str, Any]:
    db = studio.SessionLocal()
    try:
        api_key = get_google_api_key()
        if not api_key:
            raise StudioError(
                400, "Google API key not configured. Set ODYSSEUS_STUDIO_GOOGLE_API_KEY on the server.", "not_configured",
            )
        catalogue = await studio._google_catalogue()
        async with _build_slot:
            order = await asyncio.to_thread(_build, user, req, catalogue)

        async def _estimate():
            return order.cost
        await approve_cost(_estimate)

        check_budget(db, order.cost["usd"])
        media_id = f"st_{uuid.uuid4().hex[:12]}"
        media = StudioMedia(
            id=media_id, filename=f"{media_id}.png", media_type="photo", prompt=req.prompt,
            model=google.GOOGLE_MODEL_ID, owner=user, job_status="pending", generation_mode=req.operation,
            hidden=req.hidden,
        )
        studio._set_sources(media, studio._owned_media_ids(db, [req.source_id, *req.reference_ids], user))
        stamp(media)
        db.add(media)
        db.commit()
        parts: List[tuple] = []
        found: Dict[str, Any] = {}
        task = asyncio.create_task(studio._run_photo_job(
            media_id, lambda: _generate(api_key, req, order, parts, catalogue, found), "provider_error", "computed",
            lambda db, main: _add_results(db, main, parts, found),
        ))
        studio._local_photo_jobs[media_id] = (task, None)
        return _media_to_dict(media)
    finally:
        db.close()


async def _generate(
    api_key: str, req: ImageOpRequest, order: google.GoogleOrder, parts: List[tuple], catalogue: google.Catalogue,
    found: Dict[str, Any],
) -> tuple:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await submit(
            client, google.GOOGLE_URL, payload=order.body, headers={"x-goog-api-key": api_key},
            source="Google", error_status=502, max_text=500, classify=google.error_code,
        )
    data = resp.json()
    outputs = google.parse_outputs(data)
    if req.operation == "generate":
        found.update(google.parse_search(data))
    read = {
        "layers": partial(google.stack_layers, source=order.source), "vectorize": google.split_vector,
    }.get(req.operation, google.stack_objects if order.objects > 1 else google.single)
    async with _build_slot:
        image, extra = await asyncio.to_thread(read, outputs)
        if req.keep_unmasked and order.mask is not None:
            try:
                image = await asyncio.to_thread(google.keep_unmasked, image, order.source, order.mask)
            except Exception:
                # Paid for: better the image as Google sent it than none.
                logger.exception("Restoring the unmasked area failed")
    # By order, so only if as many came as were named.
    names = {"layers": [None, *(req.layer_names or [])], "cutout": req.object_names}.get(req.operation) or []
    names = names if len(names) == len(extra) else [None] * len(extra)
    # Files first; the rows follow in the commit that completes the main item.
    for index, (role, content) in enumerate(extra):
        part_id = f"st_{uuid.uuid4().hex[:12]}"
        filename = part_id + (".svg" if role == "vector" else studio._image_extension(content, None, None))
        details: Dict[str, Any] = {"name": names[index]}
        parts.append((part_id, filename, role, details))
        try:
            with open(os.path.join(studio.STUDIO_MEDIA_DIR, filename), "wb") as f:
                f.write(content)
        except OSError:
            for _, name, _, _ in parts:
                path = os.path.join(studio.STUDIO_MEDIA_DIR, name)
                if os.path.exists(path):
                    os.remove(path)
            raise
        if role != "vector":
            async with _build_slot:
                await asyncio.to_thread(_preview, part_id, role, content, details)
    return image, None, None, google.computed_cost(data, req.operation == "vectorize", catalogue)


def _preview(part_id: str, role: str, content: bytes, details: Dict[str, Any]) -> None:
    """Best effort: the layer itself is there, and it was paid for."""
    try:
        preview, details["bbox"] = google.preview_part(role, content)
        name = f"{part_id}_preview.webp"
        os.makedirs(studio.STUDIO_THUMBNAIL_DIR, exist_ok=True)
        with open(os.path.join(studio.STUDIO_THUMBNAIL_DIR, name), "wb") as f:
            f.write(preview)
        details["preview"] = name
    except Exception:
        logger.exception("No preview for layer %s", part_id)


def _add_results(db, main: StudioMedia, parts: List[tuple], found: Dict[str, Any]) -> None:
    if found:
        main.grounding = json.dumps(found)
    _add_parts(db, main, parts)


def _add_parts(db, main: StudioMedia, parts: List[tuple]) -> None:
    if not parts:
        return
    outputs = []
    for index, (part_id, filename, role, details) in enumerate(parts):
        path = os.path.join(studio.STUDIO_MEDIA_DIR, filename)
        part = StudioMedia(
            id=part_id, filename=filename, media_type="vector" if role == "vector" else "photo",
            prompt=main.prompt, model=main.model, owner=main.owner, job_status="completed",
            generation_mode=main.generation_mode, parent_media_id=main.id, file_size=os.path.getsize(path),
            thumbnail=details.get("preview"),
            source_media_id=main.source_media_id, source_media_ids=main.source_media_ids,
        )
        if role != "vector":
            studio._set_image_size(part, path)
        db.add(part)
        outputs.append({
            "media_id": part_id, "role": role, "index": index, "url": f"/api/studio/media/{filename}",
            "preview_url": f"/api/studio/thumbnail/{part.thumbnail}" if part.thumbnail else None,
            "width": part.width, "height": part.height, "bbox": details.get("bbox"),
            "name": details["name"],
        })
    main.outputs = json.dumps(outputs)
