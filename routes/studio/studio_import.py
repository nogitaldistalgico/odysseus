"""POST /api/studio/import: an own upload becomes a picture of the Studio.

Nothing is generated and nothing is paid. Uploads are cleaned up some day and
cannot be told from other files by a client that expects Studio items; a copy
in the library can start a film or be edited like anything made here.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any, Dict

from fastapi import HTTPException, Request
from pydantic import Field

import routes.studio.studio_google as google
import routes.studio.studio_image_ops as image_ops
import routes.studio.studio_routes as studio
from core.database import StudioMedia
from routes.studio.studio_helpers import _media_to_dict, require_studio_privilege
from routes.studio.studio_requests import PaidRequest, StudioError, approve_cost, stamp

_EXTENSION = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}


class ImportRequest(PaidRequest):
    client_request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,100}$")
    upload_id: str = Field(min_length=1, max_length=200)
    hidden: bool = False


@studio.router.post("/api/studio/import")
async def import_picture(request: Request, req: ImportRequest):
    """Take over an own upload. The answer is the finished item."""
    user = require_studio_privilege(request)
    return await studio._paid(user, "import", req, lambda: _import(user, req))


def _own_upload(upload_id: str, user) -> str:
    path = None
    if studio.is_valid_upload_id(upload_id):
        path = studio._owned_upload_path(upload_id, user) if user else studio._any_upload_path(upload_id)
    if not (path and os.path.isfile(path) and studio._path_inside(studio.UPLOAD_DIR, path)):
        raise HTTPException(404, "Upload not found")
    return path


def _read_picture(path: str) -> tuple:
    """``(bytes, extension, upright size)``; only what every client can show."""
    with open(path, "rb") as f:
        data = f.read()
    image, fmt, _ = google._open(data, "upload", google._UPSCALE_MAX_PIXELS)
    if fmt not in _EXTENSION:
        raise StudioError(422, "Only PNG, JPEG and WebP pictures can be taken over.", "invalid_request")
    return data, _EXTENSION[fmt], image.size


def _write(path: str, data: bytes) -> None:
    with open(path, "wb") as f:
        f.write(data)


async def _import(user, req: ImportRequest) -> Dict[str, Any]:
    await approve_cost(studio._free_of_charge)
    path = _own_upload(req.upload_id, user)
    async with image_ops._build_slot:
        data, extension, (width, height) = await asyncio.to_thread(_read_picture, path)
    media_id = f"st_{uuid.uuid4().hex[:12]}"
    target = os.path.join(studio.STUDIO_MEDIA_DIR, media_id + extension)
    db = studio.SessionLocal()
    try:
        await asyncio.to_thread(_write, target, data)
        media = StudioMedia(
            id=media_id, filename=media_id + extension, media_type="photo", prompt="", owner=user,
            job_status="completed", generation_mode="upload", hidden=req.hidden,
            width=width, height=height, file_size=len(data),
        )
        stamp(media)
        db.add(media)
        db.commit()
        return _media_to_dict(media)
    except Exception:
        db.rollback()
        if os.path.exists(target):
            os.remove(target)
        raise
    finally:
        db.close()
