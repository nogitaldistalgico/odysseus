"""POST /api/studio/compose: put existing layers back together to one picture.

Pillow on this server, no model and no cost. Needed after a single layer of a
taken-apart picture was changed.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from typing import Annotated, Any, ClassVar, Dict, List, Tuple

from fastapi import HTTPException, Request
from pydantic import Field

import routes.studio.studio_google as google
import routes.studio.studio_image_ops as image_ops
import routes.studio.studio_routes as studio
from core.database import StudioMedia
from routes.studio.studio_helpers import _media_to_dict, require_studio_privilege
from routes.studio.studio_requests import PaidRequest, StudioError, approve_cost, stamp

MODE = "compose"  # generation_mode of pictures made here
MAX_LAYERS = 12
_ROTATED = (5, 6, 7, 8)  # EXIF orientations that swap width and height


class ComposeRequest(PaidRequest):
    # Studio items from back to front, the first is the background. Parts of
    # another picture and hidden ones count too.
    layers: List[Annotated[str, Field(min_length=1, max_length=100)]] = Field(min_length=2, max_length=MAX_LAYERS)
    hidden: bool = False
    wait: ClassVar[bool] = False


def _own_picture(db, media_id: str, user) -> str:
    m = db.get(StudioMedia, media_id)
    if m is None or (m.owner and m.owner != user):
        raise HTTPException(404, f"Layer {media_id} not found")
    if m.media_type != "photo":
        raise StudioError(422, f"Layer {media_id} is not a picture.", "invalid_request")
    if m.job_status in ("pending", "failed"):
        raise StudioError(422, f"Layer {media_id} is not finished.", "invalid_request")
    path = os.path.join(studio.STUDIO_MEDIA_DIR, m.filename)
    if not (os.path.isfile(path) and studio._path_inside(studio.STUDIO_MEDIA_DIR, path)):
        raise HTTPException(404, f"Layer {media_id} not found")
    return path


def _upright_size(media_id: str, path: str) -> Tuple[int, int]:
    """From the header alone, nothing is decoded."""
    from PIL import Image
    try:
        with Image.open(path) as image:
            width, height = image.size
            turned = image.getexif().get(0x0112, 1) in _ROTATED
    except Exception:
        raise StudioError(422, f"Layer {media_id} is not a readable image.", "invalid_request")
    return (height, width) if turned else (width, height)


def _check_shapes(layers: List[Tuple[str, str]]) -> None:
    """Another pixel count is fine, another shape would distort the object."""
    sizes = [_upright_size(*layer) for layer in layers]
    width, height = sizes[0]
    for (media_id, _), (w, h) in zip(layers[1:], sizes[1:]):
        if not 0.98 <= (w / h) / (width / height) <= 1.02:
            raise StudioError(
                422, f"Layer {media_id} is {w}x{h} and does not have the shape of the background ({width}x{height}).",
                "invalid_request",
            )


def stack(layers: List[Tuple[str, str]]) -> bytes:
    """``(id, path)`` from back to front as one PNG in the background's size."""
    canvas = None
    for media_id, path in layers:
        with open(path, "rb") as f:
            image = google._open(f.read(), f"layer {media_id}", google._UPSCALE_MAX_PIXELS)[0]
        if canvas is None:
            canvas = image.convert("RGBA")
            continue
        if google._is_opaque(image):
            raise StudioError(
                422, f"Layer {media_id} has no transparency and would hide everything below it.", "invalid_request",
            )
        canvas = google.lay_over(canvas, image.convert("RGBA"))
    return google._png(canvas)


@studio.router.post("/api/studio/compose")
async def compose(request: Request, req: ComposeRequest):
    """Lay own pictures over each other. Answers at once with a pending
    picture; poll GET /api/studio/jobs/{id}."""
    user = require_studio_privilege(request)
    return await studio._paid(user, MODE, req, lambda: _compose(user, req))


async def _compose(user, req: ComposeRequest) -> Dict[str, Any]:
    await approve_cost(studio._free_of_charge)
    db = studio.SessionLocal()
    try:
        layers = [(media_id, _own_picture(db, media_id, user)) for media_id in req.layers]
        await asyncio.to_thread(_check_shapes, layers)
        media_id = f"st_{uuid.uuid4().hex[:12]}"
        media = StudioMedia(
            id=media_id, filename=f"{media_id}.png", media_type="photo", prompt="", owner=user,
            job_status="pending", generation_mode=MODE, hidden=req.hidden,
        )
        # In the client's order: it can go on from here with the same layers.
        studio._set_sources(media, req.layers)
        stamp(media)
        db.add(media)
        db.commit()

        async def _produce():
            # Shared with the image operations: decoded pictures are large.
            async with image_ops._build_slot:
                return await asyncio.to_thread(stack, layers), None, None, None

        # No await between the commit and this, or the job looks orphaned.
        task = asyncio.create_task(studio._run_photo_job(media_id, _produce, "local_failed"))
        studio._local_photo_jobs[media_id] = (task, None)
        return _media_to_dict(media)
    finally:
        db.close()
