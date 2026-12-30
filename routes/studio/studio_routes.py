import os
import shutil
import asyncio
import uuid
import time
from datetime import datetime, timedelta
import httpx
import logging
import base64
import json
import re
from typing import Dict, Any, Literal, Optional, List

from fastapi import APIRouter, Request, HTTPException, Query, UploadFile, File
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from core.atomic_io import atomic_write_json
from core.database import SessionLocal, StudioMedia, StudioCharacter
from src.auth_helpers import get_current_user, effective_user, require_api_token_scope
from src.constants import DATA_DIR, STUDIO_MEDIA_DIR, STUDIO_CHARACTERS_DIR, STUDIO_THUMBNAIL_DIR, UPLOAD_DIR
from src.settings import load_settings, get_user_setting
from src.upload_limits import STUDIO_UPLOAD_MAX_BYTES, read_upload_limited
from src.upload_handler import is_valid_upload_id
from src.tool_utils import get_upload_handler
from routes.studio.studio_helpers import (
    _owner_filter, _media_to_dict, get_openrouter_api_key, require_studio_privilege,
    is_local_model_id, local_api_base, local_job_headers, local_studio_models, local_targets,
    resolve_local_photo_model, resolve_local_video_model, _local_catalog,
)
from routes.studio.studio_requests import (
    PaidRequest, StudioError, approve_cost, reported_cost, request_status, run_paid_request, stamp, submit,
)
from routes.studio.studio_preprocess import (
    get_model_constraints, preprocess_reference_image, validate_payload_params,
    supports_real_continuation, supports_video_editing, supports_character_reference,
    takes_reference_images, video_constraints,
)
from routes.studio.studio_ffmpeg import (
    get_video_info, extract_last_frame, extract_frame_at, concatenate_videos, is_ffmpeg_available,
)
from routes.studio.studio_video_edit import (
    already_joined, conversion_command, edit_parameters, extend_parameters, needs_conversion,
    refuse_unusable_images,
)
from src.s3_utils import upload_video_and_get_presigned_url
import mimetypes

os.makedirs(STUDIO_MEDIA_DIR, exist_ok=True)
os.makedirs(STUDIO_THUMBNAIL_DIR, exist_ok=True)
router = APIRouter()
logger = logging.getLogger(__name__)

STUDIO_VIDEO_EXTS = {"mp4", "mov", "webm", "mkv", "m4v"}

# Sent to OpenRouter for attribution. Was hardcoded to the upstream project;
# override with ODYSSEUS_STUDIO_REFERER if you want your own.
STUDIO_REFERER = os.getenv("ODYSSEUS_STUDIO_REFERER", "https://github.com/odysseus-dev/odysseus")

# Model used to expand a short prompt into a detailed one. claude-3.5-sonnet was
# hardcoded here; OpenRouter's alias always names the current one.
STUDIO_MAGIC_PROMPT_MODEL = os.getenv(
    "ODYSSEUS_STUDIO_MAGIC_PROMPT_MODEL", "~anthropic/claude-sonnet-latest"
)

import enum

class MediaReferenceRole(str, enum.Enum):
    REFERENCE = "reference"
    FIRST_FRAME = "first_frame"
    LAST_FRAME = "last_frame"

class MediaReference(BaseModel):
    id: str
    role: MediaReferenceRole = MediaReferenceRole.REFERENCE

class PhotoGenRequest(PaidRequest):
    prompt: str
    negative_prompt: Optional[str] = None
    model: Optional[str] = None
    aspect_ratio: Optional[str] = "16:9"
    base_media_id: Optional[str] = None
    media_references: Optional[List[MediaReference]] = None
    character_ids: Optional[List[str]] = None
    character_prompt_suffix: Optional[str] = None
    character_mapping_template: Optional[str] = None
    size: Optional[str] = None
    seed: Optional[int] = None
    steps: Optional[int] = None
    resolution: Optional[str] = None
    background: Optional[str] = None
    quality: Optional[str] = None
    output_format: Optional[str] = None
    # "original" sends references at full size; None keeps the 1024 px cap.
    reference_quality: Optional[Literal["original"]] = None
    # False: answer at once with job_status "pending" and finish in the background.
    wait: bool = True
    # A step on the way to a result: everything works as usual, but the library
    # does not list it. PATCH media with hidden=false brings it in.
    hidden: bool = False

class VideoGenRequest(PaidRequest):
    prompt: str
    negative_prompt: Optional[str] = None
    model: Optional[str] = None
    base_media_id: Optional[str] = None
    media_references: Optional[List[MediaReference]] = None
    character_ids: Optional[List[str]] = None
    character_prompt_suffix: Optional[str] = None
    character_mapping_template: Optional[str] = None
    duration: Optional[int] = None
    resolution: Optional[str] = None
    aspect_ratio: Optional[str] = None
    size: Optional[str] = None
    generate_audio: Optional[bool] = None
    upload_method: str = "s3"
    # Those of character_ids who speak: their recordings go along in this
    # order (studio_voices). Who is only seen is left out.
    voice_character_ids: Optional[List[str]] = None

class VideoExtendRequest(PaidRequest):
    source_video_id: str
    prompt: str
    model: Optional[str] = None
    duration: Optional[int] = None
    resolution: Optional[str] = None
    aspect_ratio: Optional[str] = None
    use_real_continuation: bool = False
    concatenate: bool = True
    generate_audio: Optional[bool] = None
    media_references: Optional[List[MediaReference]] = None
    character_ids: Optional[List[str]] = None
    character_prompt_suffix: Optional[str] = None
    character_mapping_template: Optional[str] = None
    upload_method: str = "s3"

class VideoEditRequest(PaidRequest):
    source_video_id: str
    prompt: str
    model: Optional[str] = None
    # Left out, the edit keeps what the source has. Settings a model does not
    # take come back in ignored_parameters.
    duration: Optional[int] = Field(default=None, ge=1, le=600)
    resolution: Optional[str] = None
    aspect_ratio: Optional[str] = None
    generate_audio: Optional[bool] = None
    media_references: Optional[List[MediaReference]] = None
    character_ids: Optional[List[str]] = None
    character_prompt_suffix: Optional[str] = None
    character_mapping_template: Optional[str] = None
    upload_method: str = "s3"

class MagicPromptRequest(BaseModel):
    prompt: str
    media_id: Optional[str] = None
    model: Optional[str] = None  # falls back to STUDIO_MAGIC_PROMPT_MODEL
    system_prompt: Optional[str] = None

_IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
)


def _image_extension(data: bytes, content_type: Optional[str], url: Optional[str]) -> str:
    """Pick a file extension that matches the bytes we actually received.

    Magic numbers first (authoritative), then the Content-Type header, then the
    URL, then PNG as the historical default.
    """
    for magic, ext in _IMAGE_MAGIC:
        if data.startswith(magic):
            return ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if content_type:
        guessed = mimetypes.guess_extension(content_type.split(";")[0].strip())
        if guessed:
            return ".jpg" if guessed == ".jpe" else guessed
    if url:
        url_ext = os.path.splitext(url.split("?")[0])[1].lower()
        if url_ext in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
            return url_ext
    return ".png"


def _has_image_magic(data: bytes) -> bool:
    return any(data.startswith(magic) for magic, _ in _IMAGE_MAGIC) or (
        data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    )


def _path_inside(root: str, path: str) -> bool:
    """True when *path* really resolves inside *root* (symlinks included)."""
    try:
        root_real = os.path.realpath(root)
        return os.path.commonpath([root_real, os.path.realpath(path)]) == root_real
    except Exception:
        return False


def _resolve_media_path(file_id: str, owner: Optional[str] = None) -> str:
    """Resolve a media reference to an absolute path on disk.

    ``file_id`` is attacker-controlled: it arrives straight from
    ``media_references[].id`` / ``base_media_id`` in the request body. Joining
    it onto UPLOAD_DIR unchecked let "../../../etc/passwd" resolve outside the
    data directory, and the caller then base64-encodes that file into an
    OpenRouter payload (or uploads it to S3 and hands back a presigned URL).
    So: the id must be a bare filename, and every candidate path is verified to
    resolve inside a permitted root.

    Studio-generated media is resolvable too (by media id or filename), which
    is what lets a library item be used as a reference for the next
    generation. That lookup is owner-scoped when *owner* is given, and so are
    uploads: a user only gets their own.
    """
    # A reference is a single filesystem name — never a path.
    if not file_id or file_id in (".", "..") or os.path.basename(file_id) != file_id:
        raise HTTPException(400, "Invalid media reference")

    # 1) Studio media, resolved through the DB so ownership is enforced.
    db = SessionLocal()
    try:
        q = db.query(StudioMedia).filter(
            (StudioMedia.id == file_id) | (StudioMedia.filename == file_id)
        )
        m = q.first()
        if m is not None:
            if owner is not None and m.owner and m.owner != owner:
                raise HTTPException(404, "Base media file not found")
            if m.media_type == "vector":
                raise HTTPException(400, "An SVG cannot be used as a source; use the picture it belongs to.")
            candidate = os.path.join(STUDIO_MEDIA_DIR, m.filename)
            if os.path.isfile(candidate) and _path_inside(STUDIO_MEDIA_DIR, candidate):
                return candidate
    finally:
        db.close()

    # 2) Uploads, only ones listed in the upload index. That also keeps the
    # index itself (uploads.json) and cache files from becoming a reference.
    if is_valid_upload_id(file_id):
        path = _owned_upload_path(file_id, owner) if owner else _any_upload_path(file_id)
        if path and os.path.isfile(path) and _path_inside(UPLOAD_DIR, path):
            return path

    raise HTTPException(404, "Base media file not found")


def _owned_upload_path(file_id: str, owner: str) -> Optional[str]:
    """The upload's path if the upload index says it belongs to *owner*. Same
    rule as GET /api/upload/{id}, without its administrator override."""
    handler = get_upload_handler()
    if handler is None:
        return None
    info = handler.resolve_upload(file_id, owner=owner, allow_admin=False)
    return info.get("path") if info else None


def _any_upload_path(file_id: str) -> Optional[str]:
    """Without a username only the single-user modes exist, where every upload
    is the operator's own. Mirrors _resolve_upload_path in upload_routes.py."""
    direct = os.path.join(UPLOAD_DIR, file_id)
    if os.path.isfile(direct):
        return direct
    for root, _dirs, files in os.walk(UPLOAD_DIR, followlinks=False):
        if file_id in files:
            return os.path.join(root, file_id)
    return None

def _get_base64_data_url(file_id: str, owner: Optional[str] = None) -> str:
    """Read a media file and return it as a base64 data-URL (unchanged)."""
    path = _resolve_media_path(file_id, owner)
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    with open(path, "rb") as f:
        b64_str = base64.b64encode(f.read()).decode("utf-8")
    return f"data:{mime};base64,{b64_str}"


def _get_preprocessed_base64_data_url(file_id: str, model_constraints: dict, owner: Optional[str] = None) -> str:
    """Read a media file, preprocess it (resize/crop) for the target video
    model, and return the result as a base64 data-URL."""
    path = _resolve_media_path(file_id, owner)
    with open(path, "rb") as f:
        raw_bytes = f.read()

    processed = preprocess_reference_image(raw_bytes, model_constraints)

    # After preprocessing the output is always PNG
    if processed is not raw_bytes:
        mime = "image/png"
    else:
        mime = mimetypes.guess_type(path)[0] or "application/octet-stream"

    b64_str = base64.b64encode(processed).decode("utf-8")
    return f"data:{mime};base64,{b64_str}"

async def _get_s3_url(file_id: str, expiration: int = 300, owner: Optional[str] = None) -> str:
    from src.s3_utils import upload_video_and_get_presigned_url
    path = _resolve_media_path(file_id, owner)
    object_name = f"studio_refs/{file_id}"
    return await upload_video_and_get_presigned_url(path, object_name, expiration)

async def _get_preprocessed_s3_url(file_id: str, model_constraints: dict, expiration: int = 300, owner: Optional[str] = None) -> str:
    import tempfile
    from src.s3_utils import upload_video_and_get_presigned_url
    path = _resolve_media_path(file_id, owner)
    with open(path, "rb") as f:
        raw_bytes = f.read()

    processed = preprocess_reference_image(raw_bytes, model_constraints)
    
    ext = ".png" if processed is not raw_bytes else os.path.splitext(path)[1]
    with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
        tmp.write(processed)
        tmp_path = tmp.name

    object_name = f"studio_refs/{file_id}_preprocessed{ext}"
    try:
        url = await upload_video_and_get_presigned_url(tmp_path, object_name, expiration)
    finally:
        os.remove(tmp_path)
    return url

# Take a recording as the voice of somebody in the video. The catalogue only
# says "audio", which for avatar models means the sound to speak to.
VOICE_MODELS = {"alibaba/wan-3.0", "alibaba/wan-3.0-prime"}

_studio_models_cache = None
_studio_models_cache_time = 0
CACHE_TTL = 3600  # 1 hour
# When OpenRouter is down, every request used to re-issue four upstream calls
# with a 15s timeout before falling back. Remember the failure briefly and
# serialise the refresh so one outage can't turn into a thundering herd.
_studio_models_error_time = 0.0
STUDIO_MODELS_ERROR_TTL = 60.0
_studio_models_lock = asyncio.Lock()
# Photo models whose listing states input_references.max. The public
# max_image_references guesses 1 when it doesn't; a guess must not cut images.
_declared_photo_ref_limits: Dict[str, int] = {}

@router.get("/api/studio/models")
async def get_studio_models(request: Request):
    """Returns a dynamic list of OpenRouter models for image and video generation.
    
    Video model entries include constraint metadata (supported_resolutions,
    supported_aspect_ratios, supported_sizes, supported_durations) so that
    clients can populate dropdowns with only valid values.
    
    Both photo and video entries include ``supports_character_reference``
    derived from each model's ``architecture.input_modalities``.

    The user's local image endpoints (Settings -> Models, model_type "image")
    are prepended to the photo and video lists per request. They are never
    written into the OpenRouter cache, and they show up even when OpenRouter
    is unreachable or has no key. Photo capabilities (max_image_references,
    supports_seed) come from each endpoint's own GET /models, video models
    and their constraints from its GET /videos/models.
    """
    require_api_token_scope(request, "chat")
    models = await _openrouter_studio_models()
    photos, videos = [], []
    try:
        db = SessionLocal()
        try:
            targets = local_targets(db, effective_user(request))
        finally:
            db.close()
        photos, videos = await local_studio_models(targets)
    except Exception:
        logger.exception("Failed to list local image endpoints for the studio")
    try:
        from routes.studio import studio_upscale
        upscale = await studio_upscale.feature()
        if upscale:
            models = {**models, "video_upscale": upscale}
    except Exception:
        logger.exception("Failed to check video upscaling")
    if not photos and not videos:
        return models
    # A new dict: the cached OpenRouter list must stay free of local entries.
    return {
        **models,
        "photo": photos + list(models.get("photo") or []),
        "video": videos + list(models.get("video") or []),
    }


async def _openrouter_studio_models():
    global _studio_models_cache, _studio_models_cache_time, _studio_models_error_time

    if _studio_models_cache and (time.time() - _studio_models_cache_time) < CACHE_TTL:
        return _studio_models_cache

    async with _studio_models_lock:
        # Another request may have refreshed while we waited for the lock.
        if _studio_models_cache and (time.time() - _studio_models_cache_time) < CACHE_TTL:
            return _studio_models_cache
        if (time.time() - _studio_models_error_time) < STUDIO_MODELS_ERROR_TTL:
            return _studio_models_cache or _STUDIO_MODELS_FALLBACK
        return await _fetch_studio_models()


# The last good list of an earlier run: without it, one failed call after a
# restart left clients with the stub below.
_STUDIO_MODELS_COPY = os.path.join(DATA_DIR, "studio_models.json")
_STUDIO_MODELS_RETRY_AFTER = 1.0  # seconds


def _load_studio_models_copy() -> Optional[Dict[str, Any]]:
    global _declared_photo_ref_limits
    try:
        with open(_STUDIO_MODELS_COPY, encoding="utf-8") as f:
            copy = json.load(f)
        models = {kind: copy[kind] for kind in ("photo", "video")}
        limits = {str(k): int(v) for k, v in copy["photo_reference_limits"].items()}
        if not all(isinstance(m["id"], str) for kind in models.values() for m in kind) or not all(models.values()):
            return None
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    _declared_photo_ref_limits = limits
    return models


async def _get_studio_catalogues() -> list:
    async def _all():
        async with httpx.AsyncClient(timeout=15) as client:
            return await asyncio.gather(
                client.get("https://openrouter.ai/api/v1/models?output_modalities=image"),
                client.get("https://openrouter.ai/api/v1/models?output_modalities=video"),
                client.get("https://openrouter.ai/api/v1/videos/models"),
                client.get("https://openrouter.ai/api/v1/images/models"),
            )
    try:
        return await _all()
    except httpx.TransportError:
        await asyncio.sleep(_STUDIO_MODELS_RETRY_AFTER)
        return await _all()


_STUDIO_MODELS_FALLBACK = {
    "fallback": True,  # not the catalogue: do not keep it, ask again
    "photo": [{"id": "google/gemini-3-pro-image", "name": "Google Nano Banana Pro (Gemini 3)",
               "supports_character_reference": True}],
    "video": [{"id": "google/veo-3.1", "name": "Google Veo 3.1",
               "supports_character_reference": True}],
}


async def _fetch_studio_models():
    global _studio_models_cache, _studio_models_cache_time, _studio_models_error_time
    global _declared_photo_ref_limits
    try:
        img_resp, vid_resp, vid_constraints_resp, img_constraints_resp = await _get_studio_catalogues()
        
        if img_resp.status_code != 200 or vid_resp.status_code != 200:
            raise Exception(f"OpenRouter returned non-200 status: img={img_resp.status_code}, vid={vid_resp.status_code}")

        # Parse Image Constraints
        img_constraints_by_id: Dict[str, Any] = {}
        if img_constraints_resp.status_code == 200:
            for m in img_constraints_resp.json().get("data", []):
                mid = m.get("id")
                if mid:
                    img_constraints_by_id[mid] = m.get("supported_parameters", {})

        # ----------------------------------------------------------
        # Photo models — parse exact capabilities
        # ----------------------------------------------------------
        photos = []
        declared_limits: Dict[str, int] = {}
        for m in img_resp.json().get("data", []):
            mid = m["id"]
            c = img_constraints_by_id.get(mid, {})
            
            # Default to fallback heuristic if exact constraints not found
            arch = m.get("architecture", {})
            input_mods = arch.get("input_modalities") or []
            fallback_supports_image = "image" in input_mods
            
            # Check for input_references in supported_parameters
            input_refs = c.get("input_references", {})
            max_refs = input_refs.get("max")
            if isinstance(max_refs, int):
                declared_limits[mid] = max_refs
            
            if max_refs is not None:
                supports_character = max_refs > 0
            else:
                supports_character = fallback_supports_image
                max_refs = 1 if fallback_supports_image else 0
            
            entry = {
                "id": mid,
                "name": m.get("name", mid),
                "supports_character_reference": supports_character,
                "max_image_references": max_refs,
                "supports_seed": "seed" in c,
                "supported_parameters": c,
                "max_output_tokens": (m.get("top_provider") or {}).get("max_completion_tokens"),
                "pricing": m.get("pricing", {}),
            }
            photos.append(entry)

        # ----------------------------------------------------------
        # Video constraints from the dedicated /videos/models endpoint
        # ----------------------------------------------------------
        constraints_by_id: Dict[str, Any] = {}
        if vid_constraints_resp.status_code == 200:
            for m in vid_constraints_resp.json().get("data", []):
                mid = m.get("id")
                if mid:
                    constraints_by_id[mid] = video_constraints(m)

        # ----------------------------------------------------------
        # Video models
        # ----------------------------------------------------------
        videos = []
        for m in vid_resp.json().get("data", []):
            arch = m.get("architecture", {})
            input_mods = arch.get("input_modalities") or []
            
            entry: Dict[str, Any] = {
                "id": m["id"],
                "name": m.get("name", m["id"]),
            }
            # Merge constraints if available
            c = constraints_by_id.get(m["id"], {})
            entry["supported_resolutions"] = c.get("supported_resolutions", [])
            entry["supported_aspect_ratios"] = c.get("supported_aspect_ratios", [])
            entry["supported_sizes"] = c.get("supported_sizes", [])
            entry["supported_durations"] = c.get("supported_durations", [])
            
            if "supported_frame_images" in c:
                entry["supported_frame_images"] = c["supported_frame_images"]
                
            entry["supports_audio"] = c.get("generate_audio")
            entry["supports_seed"] = c.get("seed")
            entry["supports_voice_references"] = m["id"] in VOICE_MODELS
            
            entry["supports_continuation"] = supports_real_continuation(c)
            entry["supports_video_editing"] = supports_video_editing(c)
            entry["supported_tasks"] = c.get("supported_tasks")
            entry["pricing"] = c.get("pricing_skus", {})
            
            # ------------------------------------------------------
            # Capability flags are TRI-STATE: True / False / None.
            # None means "OpenRouter tells us nothing", which is not the
            # same as "unsupported" — a client must not filter a model out
            # on None. Two separate capabilities live here and used to be
            # conflated:
            #
            #   supports_frame_images     — first/last frame conditioning
            #   supports_character_reference — the character library
            #
            # gating a reference-image UI on the character flag hid frame
            # conditioning on models that support it.
            # ------------------------------------------------------
            frame_images = c.get("supported_frame_images")
            entry["supports_frame_images"] = (
                None if frame_images is None else bool(frame_images)
            )

            supported_params = c.get("supported_parameters") or []
            if isinstance(supported_params, dict):
                supported_params = list(supported_params.keys())
            param_names = {str(x).lower() for x in supported_params}
            allowed_passthrough = {
                str(x).lower() for x in (c.get("allowed_passthrough_parameters") or [])
            }
            ref_params = {"input_references", "reference_images", "references", "images"}

            supports_refs: Optional[bool] = None
            max_refs: Optional[int] = None

            raw_refs = c.get("input_references")
            if isinstance(raw_refs, dict) and raw_refs.get("max") is not None:
                max_refs = int(raw_refs["max"])
                supports_refs = max_refs > 0
            elif ref_params & (param_names | allowed_passthrough):
                supports_refs = True
            elif (published := takes_reference_images(c)) is not None:
                supports_refs = published
            else:
                # The catalogue names images only as first or last frames,
                # also for models that take references. The description
                # is all there is then. A hit
                # is meaningful; a miss is NOT evidence of absence, so it
                # stays None rather than becoming a false negative — with
                # `False` most of the catalogue would be wrongly excluded.
                desc = str(c.get("description", "")).lower()
                if any(kw in desc for kw in [
                    "reference-to-video", "reference-based", "reference images",
                    "reference-conditioned", "character consistency",
                ]):
                    supports_refs = True

            entry["supports_character_reference"] = supports_refs
            # Only a number we actually know; not derived from the flag.
            entry["max_image_references"] = max_refs
            
            videos.append(entry)
            
        _declared_photo_ref_limits = declared_limits
        _studio_models_cache = {
            "photo": photos,
            "video": videos
        }
        _studio_models_cache_time = time.time()
        if photos and videos:
            try:
                await asyncio.to_thread(atomic_write_json, _STUDIO_MODELS_COPY, {
                    **_studio_models_cache, "photo_reference_limits": declared_limits})
            except Exception as e:
                logger.warning("The studio models could not be kept: %s", e)
        return _studio_models_cache
    except Exception as e:
        logger.error(f"Failed to fetch studio models from OpenRouter: {e}")
        _studio_models_error_time = time.time()
        # Serve the last good list when we have one; otherwise a minimal stub.
        if _studio_models_cache is None:
            _studio_models_cache = await asyncio.to_thread(_load_studio_models_copy)
        return _studio_models_cache or _STUDIO_MODELS_FALLBACK


@router.get("/api/studio/model-constraints/{model_id:path}")
async def get_model_constraints_endpoint(request: Request, model_id: str):
    """Return the generation constraints for a specific video model.
    
    The iOS client should call this when the user selects a video model,
    to populate dropdowns for resolution, aspect ratio, duration, etc.
    with only the values that the chosen model actually supports.
    
    Response example:
    ```json
    {
        "model_id": "google/veo-3.1",
        "supported_resolutions": ["720p", "1080p"],
        "supported_aspect_ratios": ["16:9", "9:16", "1:1"],
        "supported_sizes": ["1280x720", "720x1280", "1920x1080", "1080x1920", "1080x1080"],
        "supported_durations": [5, 8]
    }
    ```
    """
    require_api_token_scope(request, "chat")
    if is_local_model_id(model_id):
        # Local models are described by their endpoint's /videos/models, not
        # the OpenRouter cache; a local photo model has no video constraints.
        db = SessionLocal()
        try:
            _, _, _, constraints = await resolve_local_video_model(db, model_id, effective_user(request))
        except HTTPException:
            constraints = {}
        finally:
            db.close()
    else:
        constraints = await get_model_constraints(model_id)
    return {
        "model_id": model_id,
        "supported_resolutions": constraints.get("supported_resolutions", []),
        "supported_aspect_ratios": constraints.get("supported_aspect_ratios", []),
        "supported_sizes": constraints.get("supported_sizes", []),
        "supported_durations": constraints.get("supported_durations", []),
        "supported_frame_images": constraints.get("supported_frame_images"),
        "supports_continuation": supports_real_continuation(constraints),
        "supports_video_editing": supports_video_editing(constraints),
        "supported_tasks": constraints.get("supported_tasks"),
        "supports_character_reference": supports_character_reference(constraints),
    }

class CostEstimateRequest(BaseModel):
    model: str = ""  # required, except for upscale_video
    duration: Optional[float] = None
    resolution: Optional[str] = None
    aspect_ratio: Optional[str] = None
    generate_audio: Optional[bool] = None
    reference_image_count: int = 0
    is_continuation: bool = False
    # Images only.
    quality: Optional[str] = None
    output_count: int = Field(default=1, ge=1, le=10)
    # One of image-ops; resolution is then the size of the result.
    object_count: Optional[int] = Field(default=None, ge=1, le=6)  # cutout by object_names or mask_id
    operation: Optional[Literal["inpaint", "upscale", "cutout", "layers", "vectorize", "generate", "edit_video",
                                "extend_video", "upscale_video", "speech", "music"]] = None
    source_video_id: Optional[str] = None  # edit_video, extend_video, upscale_video
    layer_count: Optional[int] = Field(default=None, ge=3, le=6)  # left open, 6 count
    prompt: str = ""  # speech: the text


@router.post("/api/studio/estimate-cost")
async def estimate_cost(request: Request, req: CostEstimateRequest):
    """What one generation with these parameters will cost, in USD.

    The pricing data already travels with /api/studio/models but was only ever
    passed through; this turns it into a number the client can show before the
    user commits to a run. Token-priced models return usd=null with a reason
    rather than a guessed figure.

    ``usd`` is the likely price, ``max_usd`` what the order is held against:
    with this much as max_cost_usd it goes through. None: no cap can be kept.
    """
    user = require_studio_privilege(request)
    result = await _estimate_for(user, req)
    # Only new videos and Google's images have a ceiling of their own, the
    # rest is priced the same way before and with the order.
    result.setdefault("max_usd", result["usd"])
    return result


async def _estimate_for(user, req: CostEstimateRequest) -> Dict[str, Any]:
    if req.operation == "upscale_video":
        from routes.studio import studio_upscale
        if not req.source_video_id:
            raise HTTPException(422, "source_video_id is required to price this")
        return await studio_upscale.estimate(user, req.source_video_id, req.resolution)
    if not req.model:
        raise HTTPException(422, "model is required")
    if req.operation in ("edit_video", "extend_video"):
        return await _estimate_source_video(user, req)
    return await _estimate(req)


async def _google_catalogue():
    from routes.studio import studio_google as google
    return google.read_catalogue(await _openrouter_photo_entry(google.CATALOGUE_ID))


async def _estimate_source_video(user, req: CostEstimateRequest) -> Dict[str, Any]:
    """The most editing or really continuing this video can cost."""
    if not req.source_video_id:
        raise HTTPException(422, "source_video_id is required to price this")
    db = SessionLocal()
    try:
        source, path = _source_video(db, req.source_video_id, user)
        seconds = await _source_seconds(source, path)
    finally:
        db.close()
    constraints = await get_model_constraints(req.model)
    editing = req.operation == "edit_video"
    if not (supports_video_editing if editing else supports_real_continuation)(constraints):
        raise HTTPException(400, f"Model '{req.model}' cannot {'edit' if editing else 'continue'} videos.")
    if editing:
        params, _ = edit_parameters(req.model, constraints, req.model_dump(), seconds)
    elif "extend" in (constraints.get("supported_tasks") or []):
        params, _ = extend_parameters(req.model, constraints, req.model_dump(), seconds)
    else:
        params = {k: v for k in ("duration", "resolution", "generate_audio") if (v := getattr(req, k)) is not None}
    refuse_unusable_images(req.model, constraints, max(0, req.reference_image_count))
    payload = validate_payload_params({
        **params, "input_references": [{"type": "video_url"}] + [{"type": "image_url"}] * max(0, req.reference_image_count),
    }, constraints)
    result = _video_ceiling(payload, constraints, seconds)
    return {**result, "model": req.model, "duration": payload.get("duration") or seconds, "currency": "USD"}


def _source_video(db, media_id: str, user) -> tuple:
    source = db.query(StudioMedia).filter(
        StudioMedia.id == media_id,
        StudioMedia.is_active == True,
    ).first()
    if not source or (source.owner and source.owner != user):
        raise HTTPException(404, "Source video not found")
    if source.media_type != "video":
        raise HTTPException(400, "Source media is not a video")
    if source.job_status != "completed":
        raise HTTPException(400, "Source video is not yet ready (still generating)")
    path = os.path.join(STUDIO_MEDIA_DIR, source.filename)
    if not os.path.isfile(path):
        raise HTTPException(404, "Source video file not found on disk")
    return source, path


async def _source_seconds(source: StudioMedia, path: str) -> Optional[float]:
    if not source.duration and is_ffmpeg_available():
        # Kept, so the finished extension can be compared with it.
        source.duration = (await get_video_info(path)).get("duration")
    return source.duration


async def _estimate(req: CostEstimateRequest) -> Dict[str, Any]:
    from routes.studio.studio_pricing import estimate_image_cost, estimate_video_cost

    if req.operation in ("speech", "music"):
        from routes.studio import studio_audio
        return {
            **await studio_audio.estimate(req.operation, req.model, req.prompt),
            "model": req.model, "duration": None, "currency": "USD",
        }

    if req.operation:
        from routes.studio import studio_google as google
        # Left open, a cutout or its layers take the size of the source, which
        # is not known here: the largest counts.
        size = str(req.resolution or {
            "inpaint": "2K", "upscale": "2K", "vectorize": "2K", "generate": "1K",
        }.get(req.operation, "4K")).upper()
        if size not in google.IMAGE_TOKENS:
            raise HTTPException(422, f"Unknown resolution '{req.resolution}'.")
        # The source always goes along, for an edit also its mask.
        objects = (req.object_count or 1) if req.operation == "cutout" else 1
        # Marked objects need a second copy of the source.
        inputs = {"inpaint": 2, "generate": 0, "cutout": 2 if req.object_count else 1}.get(req.operation, 1)
        if req.operation in ("inpaint", "generate"):
            inputs += max(0, req.reference_image_count)
        catalogue = await _google_catalogue()

        def price(prompt):
            return google.estimate(req.operation, size, inputs, prompt, req.layer_count, catalogue, objects)
        return {
            **price(req.prompt),
            "max_usd": price(req.prompt + " " * google.OWN_WORDS)["usd"],
            "model": google.GOOGLE_MODEL_ID, "duration": None, "currency": "USD",
        }

    if is_local_model_id(req.model):
        return {
            "usd": 0.0, "basis": "local model, free", "sku": None,
            "model": req.model, "duration": req.duration, "currency": "USD",
        }

    photo = await _openrouter_photo_entry(req.model)
    if photo is not None:
        result = estimate_image_cost(
            await _openrouter_image_endpoints(req.model), model=req.model,
            resolution=req.resolution, quality=req.quality,
            reference_image_count=req.reference_image_count, output_count=req.output_count,
            prompt_token_usd=(photo.get("pricing") or {}).get("prompt"),
            completion_token_usd=(photo.get("pricing") or {}).get("completion"), prompt=req.prompt,
        )
        return {**result, "model": req.model, "duration": None, "currency": "USD"}

    constraints = await get_model_constraints(req.model)
    skus = constraints.get("pricing_skus") or {}

    duration = req.duration
    if duration is None:
        supported = constraints.get("supported_durations") or []
        duration = supported[0] if supported else None

    result = estimate_video_cost(
        skus,
        duration=duration,
        resolution=req.resolution,
        generate_audio=req.generate_audio,
        reference_image_count=req.reference_image_count,
        is_continuation=req.is_continuation,
    )
    result["max_usd"] = _new_video_ceiling(req, constraints)["usd"]
    result["model"] = req.model
    result["duration"] = duration
    result["currency"] = "USD"
    return result


def _new_video_ceiling(req: CostEstimateRequest, constraints: dict) -> Dict[str, Any]:
    """The most this new video can cost, from the payload its order would send."""
    references = [{"type": "image_url"}] * max(0, req.reference_image_count)
    if req.is_continuation:
        # The length of the source is not known here: where it counts, the
        # ceiling is unknown. With source_video_id, extend_video knows it.
        references.insert(0, {"type": "video_url"})
    payload = {**_video_settings(req, constraints), "input_references": references}
    if req.is_continuation and "extend" in (constraints.get("supported_tasks") or []):
        payload["task"] = "extend"
    return _video_ceiling(validate_payload_params(payload, constraints), constraints)


# model id -> (fetched at, endpoints)
_image_endpoints_cache: Dict[str, tuple] = {}


async def _openrouter_image_endpoints(model_id: str) -> Optional[list]:
    """The model's providers with their image prices, or None when unknown."""
    cached = _image_endpoints_cache.get(model_id)
    if cached and time.time() - cached[0] < CACHE_TTL:
        return cached[1]
    if not re.fullmatch(r"[\w.-]+/[\w.:-]+", model_id):
        return None
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(f"https://openrouter.ai/api/v1/images/models/{model_id}/endpoints")
        resp.raise_for_status()
        endpoints = resp.json().get("endpoints")
    except Exception as e:
        logger.warning("No image prices for %s: %s", model_id, e)
        return cached[1] if cached else None
    if not isinstance(endpoints, list):
        return None
    _image_endpoints_cache[model_id] = (time.time(), endpoints)
    return endpoints


async def _estimate_photo_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The price of a finished OpenRouter image payload."""
    return await _estimate(CostEstimateRequest(
        model=payload["model"], quality=payload.get("quality"), prompt=payload["prompt"],
        resolution="custom" if payload.get("size") else payload.get("resolution"),
        reference_image_count=len(payload.get("input_references") or []),
    ))


def _video_ceiling(payload: Dict[str, Any], constraints: dict, source_duration: Optional[float] = None) -> Dict[str, Any]:
    from routes.studio.studio_pricing import video_cost_ceiling
    return video_cost_ceiling(
        constraints.get("pricing_skus"), payload,
        supported_durations=constraints.get("supported_durations"), source_duration=source_duration,
        default_resolution=constraints.get("default_resolution"),
    )


async def _approve_video_cost(payload: Dict[str, Any], constraints: dict, source_duration: Optional[float] = None) -> None:
    async def _ceiling():
        return _video_ceiling(payload, constraints, source_duration)
    await approve_cost(_ceiling)


async def _free_of_charge() -> Dict[str, Any]:
    return {"usd": 0.0, "basis": "local model, free"}


async def _paid(user, operation: str, req: PaidRequest, work):
    return await run_paid_request(
        SessionLocal, owner=user, operation=operation, req=req, work=work, to_dict=_media_to_dict,
    )


@router.get("/api/studio/requests/{client_request_id}")
async def get_studio_request(request: Request, client_request_id: str):
    """What became of an order. 404: it never arrived, so send it again under
    the same id."""
    # async on purpose: from a worker thread this could look at an order
    # between its commit and its task and call it interrupted.
    user = require_studio_privilege(request)
    status = request_status(SessionLocal, user, client_request_id, _media_to_dict)
    media = (status or {}).get("media") or {}
    if media.get("media_type") in _TASK_MEDIA and media.get("job_status") == "pending":
        db = SessionLocal()
        try:
            lost = fail_orphaned_photo_jobs(db, media["id"])
        finally:
            db.close()
        if lost:
            status = request_status(SessionLocal, user, client_request_id, _media_to_dict)
    if status is None:
        raise HTTPException(404, "Unknown client_request_id")
    return status


@router.get("/api/studio/library")
def studio_library(
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(24, ge=1, le=100),
    # Opt-in: older clients know only photos and videos.
    include_audio: bool = False,
) -> Dict[str, Any]:
    require_api_token_scope(request, "chat")
    user = effective_user(request)
    db = SessionLocal()
    try:
        try:
            q = db.query(StudioMedia).filter(
                StudioMedia.is_active == True, StudioMedia.parent_media_id.is_(None),
                StudioMedia.hidden.isnot(True),
            )
            if not include_audio:
                q = q.filter(StudioMedia.media_type != "audio")
            q = _owner_filter(q, user)
            total = q.count()
            rows = q.order_by(StudioMedia.created_at.desc()).offset(offset).limit(limit).all()
        except Exception as e:
            logger.error(f"Error executing DB query in studio_library: {repr(e)}", exc_info=True)
            raise
        try:
            return {
                "media": [_media_to_dict(m) for m in rows],
                "total": total,
                "offset": offset,
                "limit": limit
            }
        except Exception as e:
            logger.error(f"Error dictifying media in studio_library: {repr(e)}", exc_info=True)
            raise
    finally:
        db.close()

@router.get("/api/studio/media/{filename}")
def get_studio_media(request: Request, filename: str):
    require_api_token_scope(request, "chat")
    user = effective_user(request)
    db = SessionLocal()
    try:
        m = db.query(StudioMedia).filter(StudioMedia.filename == filename).first()
        if not m or (m.owner and m.owner != user):
            raise HTTPException(404, "Media not found")
        
        path = os.path.join(STUDIO_MEDIA_DIR, filename)
        if not os.path.exists(path):
            raise HTTPException(404, "File not found on disk")
        if filename.lower().endswith(".svg"):
            # An SVG can carry scripts, and this is the app's own origin: only
            # a download, and core/middleware.py adds a CSP that runs nothing.
            return FileResponse(path, media_type="image/svg+xml", filename=filename)
        return FileResponse(path)
    finally:
        db.close()

async def _openrouter_photo_ref_limit(model_id: str) -> Optional[int]:
    """The reference-image limit OpenRouter states for a photo model, or None
    when it states none. Its video listing has no such field, so video
    requests are sent as they are."""
    await _openrouter_studio_models()
    return _declared_photo_ref_limits.get(model_id)


def _images_per_character(available: List[int], attached: int, max_refs: Optional[int]) -> List[int]:
    """How many of each character's *available* images fit next to the
    *attached* references. The free slots are dealt out one at a time, so every
    character keeps a share. A limit of None or 0 means unknown.

    A character whose images would all be cut raises: the generation would
    be paid for and show a stranger.
    """
    if not max_refs or max_refs < 0:
        return list(available)
    free = max(max_refs - attached, 0)
    if sum(1 for count in available if count) > free:
        raise HTTPException(
            400,
            f"This model accepts at most {max_refs} reference image(s), which leaves no room "
            "for every selected character. Remove references or characters, or pick another model.",
        )
    quota = [0] * len(available)
    while free and quota != available:
        for i, count in enumerate(available):
            if free and quota[i] < count:
                quota[i] += 1
                free -= 1
    return quota


async def _apply_character_references(prompt: str, character_ids: List[str], db, refs: List[Dict], suffix: Optional[str] = None, mapping_template: Optional[str] = None, use_s3: bool = False, owner: Optional[str] = None, max_refs: Optional[int] = None) -> str:
    """Replaces character names in the prompt with pseudonyms and appends their images to refs.

    The character lookup is owner-scoped: without it any studio user could pull
    another user's characters — and therefore their reference face images —
    into their own generation payload just by passing the id.

    *max_refs* is the model's reference-image limit. Character images are
    thinned out to fit it; references already in *refs* are never dropped.
    """
    import json
    import re
    import string
    
    if not character_ids:
        return prompt
        
    q = db.query(StudioCharacter).filter(StudioCharacter.id.in_(character_ids))
    if owner is not None:
        q = q.filter(StudioCharacter.owner_id == owner)
    chars = q.all()

    # Whether the caller had already staged a scene reference before we append
    # character images. This used to be read off the *last* character's
    # start_idx after the loop, so with two or more characters the scene suffix
    # was appended even when no scene image existed.
    had_scene_reference = len(refs) > 0

    meta_instructions = []

    char_images = []
    for char in chars:
        names = json.loads(char.images_json) if char.images_json else []
        paths = [os.path.join(STUDIO_CHARACTERS_DIR, char.id, name) for name in names]
        char_images.append([(name, path) for name, path in zip(names, paths) if os.path.exists(path)])
    quota = _images_per_character([len(images) for images in char_images], len(refs), max_refs)
    
    for i, char in enumerate(chars):
        pseudo = f"[Person {string.ascii_uppercase[i]}]"
        
        # Replace name with pseudo (case-insensitive) using word boundaries
        pattern = re.compile(rf'\b{re.escape(char.name)}\b', re.IGNORECASE)
        prompt = pattern.sub(pseudo, prompt)
        
        # Load images
        start_idx = len(refs) + 1
        
        for img_filename, filepath in char_images[i][:quota[i]]:
            with open(filepath, "rb") as f:
                raw_bytes = f.read()
            
            # Downscale character images to prevent massive JSON payloads that cause timeouts
            processed_bytes = preprocess_reference_image(raw_bytes, {})
            
            if use_s3:
                import tempfile
                from src.s3_utils import upload_video_and_get_presigned_url
                ext = ".png" if processed_bytes is not raw_bytes else os.path.splitext(filepath)[1]
                with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
                    tmp.write(processed_bytes)
                    tmp_path = tmp.name
                object_name = f"studio_chars/{char.id}_{img_filename}_preprocessed{ext}"
                try:
                    url = await upload_video_and_get_presigned_url(tmp_path, object_name, expiration=300)
                finally:
                    os.remove(tmp_path)
            else:
                b64_data = base64.b64encode(processed_bytes).decode('utf-8')
                mime_type, _ = mimetypes.guess_type(filepath)
                if not mime_type:
                    mime_type = "image/png"
                url = f"data:{mime_type};base64,{b64_data}"
                
            refs.append({
                "type": "image_url",
                "image_url": {
                    "url": url
                }
            })
        end_idx = len(refs)
        
        if start_idx <= end_idx:
            if mapping_template:
                try:
                    meta = mapping_template.format(pseudo=pseudo, start_idx=start_idx, end_idx=end_idx)
                except Exception:
                    # Fallback to default if the template format fails
                    meta = f"Character {pseudo} is depicted in reference images {start_idx} to {end_idx}. Ensure exact facial consistency."
            else:
                meta = f"Character {pseudo} is depicted in reference images {start_idx} to {end_idx}. Ensure exact facial consistency."
            meta_instructions.append(meta)
            
    if meta_instructions:
        prompt += "\n\n" + " ".join(meta_instructions)
        # If there's an initial reference image (idx 1), it's the scene.
        if had_scene_reference:
            if suffix:
                prompt += " " + suffix
            else:
                prompt += " The first reference image dictates the overall scene composition and style."
            
    return prompt

@router.get("/api/studio/thumbnail/{filename}")
def get_studio_thumbnail(request: Request, filename: str):
    """Serve a video poster frame.

    Ownership is resolved through the owning media row, the same way
    /api/studio/media/{filename} does it.
    """
    require_api_token_scope(request, "chat")
    user = effective_user(request)
    if os.path.basename(filename) != filename or filename in (".", ".."):
        raise HTTPException(404, "Thumbnail not found")

    db = SessionLocal()
    try:
        m = db.query(StudioMedia).filter(StudioMedia.thumbnail == filename).first()
        if not m or (m.owner and m.owner != user):
            raise HTTPException(404, "Thumbnail not found")
    finally:
        db.close()

    path = os.path.join(STUDIO_THUMBNAIL_DIR, filename)
    if not os.path.isfile(path) or not _path_inside(STUDIO_THUMBNAIL_DIR, path):
        raise HTTPException(404, "Thumbnail not found")
    # Poster frames are immutable once written.
    return FileResponse(path, headers={"Cache-Control": "private, max-age=604800"})


class MediaPatchRequest(BaseModel):
    favorite: Optional[bool] = None
    prompt: Optional[str] = None
    hidden: Optional[bool] = None


def _lookup_owned_media(db, media_id: str, user: Optional[str]):
    """Resolve a library item by id *or* filename, enforcing ownership.

    GET /api/studio/media/{filename} keys on the filename while clients
    naturally hold the id, so both are accepted rather than making callers
    guess which one a given verb wants.
    """
    m = (
        db.query(StudioMedia)
        .filter((StudioMedia.id == media_id) | (StudioMedia.filename == media_id))
        .first()
    )
    if not m or (m.owner and m.owner != user):
        raise HTTPException(404, "Media not found")
    return m


async def _update_studio_media(request: Request, media_id: str, req: MediaPatchRequest):
    user = require_studio_privilege(request)
    db = SessionLocal()
    try:
        m = _lookup_owned_media(db, media_id, user)
        if req.favorite is not None:
            m.favorite = req.favorite
        if req.prompt is not None:
            m.prompt = req.prompt[:8000]
        if req.hidden is not None:
            m.hidden = req.hidden
        db.commit()
        return _media_to_dict(m)
    finally:
        db.close()


@router.patch("/api/studio/media/{media_id}")
async def update_studio_media(request: Request, media_id: str, req: MediaPatchRequest):
    """Update mutable fields on a library item.

    `favorite` existed on the model and was returned by the API, but there was
    no way to set it — the flag was effectively dead.
    """
    return await _update_studio_media(request, media_id, req)


@router.patch("/api/studio/{media_id}", include_in_schema=False)
async def update_studio_media_legacy(request: Request, media_id: str, req: MediaPatchRequest):
    """Deprecated alias. Prefer PATCH /api/studio/media/{media_id}."""
    return await _update_studio_media(request, media_id, req)


async def _delete_studio_media(request: Request, media_id: str):
    user = require_studio_privilege(request)
    db = SessionLocal()
    try:
        m = _lookup_owned_media(db, media_id, user)
        m.is_active = False
        # Layers and stills are not listed anywhere else.
        db.query(StudioMedia).filter(StudioMedia.parent_media_id == m.id).update({"is_active": False})
        cancel = None
        if m.job_status == "pending" and m.generation_mode == "concat":
            job = _local_photo_jobs.get(m.id)
            if job:
                job[0].cancel()
            m.job_status, m.error, m.error_code = "failed", "Cancelled.", "cancelled"
        if m.job_status == "pending" and m.media_type == "video" and is_local_model_id(m.model):
            # Local servers render one job at a time, so a deleted job would
            # still hold up everything queued behind it: cancel it upstream.
            cancel = _local_cancel_request(db, m)
            m.job_status = "failed"
            m.error = "Cancelled."
            m.error_code = "cancelled"
        db.commit()
    finally:
        db.close()
    if cancel:
        url, headers = cancel
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                await client.delete(url, headers=headers)
        except Exception as e:
            logger.warning("Cancelling local video job %s failed: %s", media_id, e)
    return {"status": "ok"}


def _local_cancel_request(db, m: StudioMedia):
    """``(url, headers)`` for DELETE <base>/videos/{id} of a local video job,
    or None when the endpoint is gone. The upstream id is the last segment of
    the stored polling URL."""
    from routes.studio.studio_helpers import _split_local_id, _visible_local_image_endpoints
    ep_id, _ = _split_local_id(m.model)
    upstream_id = str(m.job_id or "").rstrip("/").rsplit("/", 1)[-1]
    if not upstream_id:
        return None
    for ep in _visible_local_image_endpoints(db, m.owner):
        if ep.id == ep_id:
            base, headers = local_api_base(ep, m.owner)
            return f"{base}/videos/{upstream_id}", headers
    return None


@router.delete("/api/studio/media/{media_id}")
async def delete_studio_media(request: Request, media_id: str):
    """Soft-delete a library item (the file is kept on disk)."""
    return await _delete_studio_media(request, media_id)


@router.delete("/api/studio/{media_id}", include_in_schema=False)
async def delete_studio_media_legacy(request: Request, media_id: str):
    """Deprecated alias.

    A single-segment catch-all directly under /api/studio sits alongside the
    named collections (/models, /library, /characters, /upload, ...), so a
    future DELETE /api/studio/<collection> would land here as
    media_id="<collection>". Prefer DELETE /api/studio/media/{media_id}.
    """
    return await _delete_studio_media(request, media_id)

# A FLUX-class model on a Mac takes 4-7 minutes per image, and about twice
# that with reference images; the OpenRouter path's 180 s cut those off
# mid-generation.
LOCAL_IMAGE_TIMEOUT = httpx.Timeout(connect=30.0, read=1800.0, write=60.0, pool=30.0)
# 4K and 8K images can take minutes; as a job nobody waits on the connection.
CLOUD_PHOTO_JOB_TIMEOUT = httpx.Timeout(connect=30.0, read=600.0, write=120.0, pool=30.0)


def _vetted_local_url(base: str, url: Optional[str]) -> Optional[str]:
    """Resolve a URL a local endpoint handed back (possibly relative) against
    the endpoint and vet it like the gallery does; None when unusable."""
    from urllib.parse import urljoin
    from src.url_safety import check_outbound_url
    if not url or not isinstance(url, str):
        return None
    url = urljoin(base + "/", url)
    ok, _reason = check_outbound_url(
        url, block_private=os.getenv("IMAGE_BLOCK_PRIVATE_IPS", "false").lower() == "true",
    )
    return url if ok else None


async def _photo_references(db, req: PhotoGenRequest, user, max_refs: Optional[int] = None):
    """``(prompt, input_references)`` for a photo request: base_media_id and
    media_references plus character images, all as base64 data URLs, with
    the character pseudonyms applied to the prompt."""
    refs = []
    # Reference images are downscaled before they go out. The video path
    # already did this; photos sent the original, so a 12 MP phone photo
    # became ~16 MB of base64 in the request body. An empty constraints
    # dict makes find_best_size fall back to its 1024 px cap.
    def _reference_url(file_id: str) -> str:
        if req.reference_quality == "original":
            return _get_base64_data_url(file_id, user)
        return _get_preprocessed_base64_data_url(file_id, {}, user)

    # Backward compatibility for base_media_id string
    if req.base_media_id:
        for m_id in req.base_media_id.split(","):
            m_id = m_id.strip()
            if m_id:
                refs.append({
                    "type": "image_url",
                    "image_url": {
                        "url": _reference_url(m_id)
                    }
                })
                
    # New structured references
    if req.media_references:
        for m_ref in req.media_references:
            if m_ref.id:
                # For photos, all references are treated as input_references regardless of role
                refs.append({
                    "type": "image_url",
                    "image_url": {
                        "url": _reference_url(m_ref.id)
                    }
                })

    prompt = req.prompt
    if req.character_ids:
        prompt = await _apply_character_references(
            prompt, req.character_ids, db, refs, 
            req.character_prompt_suffix, req.character_mapping_template,
            owner=user, max_refs=max_refs,
        )
    return prompt, refs


# Request fields OpenRouter takes only from models that list them.
_PHOTO_MODEL_PARAMETERS = ("resolution", "aspect_ratio", "background", "quality", "output_format")


async def _photo_model_parameters(req: PhotoGenRequest, target_model: str) -> tuple:
    """``(parameters, ignored)``: what the client explicitly chose, split into
    what the model lists and what it does not. The aspect_ratio default is not
    a choice and stays out, as it always has."""
    chosen = {
        name: getattr(req, name) for name in _PHOTO_MODEL_PARAMETERS
        if name in req.model_fields_set and getattr(req, name)
    }
    if not chosen:
        return {}, []
    entry = await _openrouter_photo_entry(target_model)
    supported = (entry or {}).get("supported_parameters") or {}
    sent, ignored = {}, []
    for name, value in chosen.items():
        spec = supported.get(name)
        values = spec.get("values") if isinstance(spec, dict) else None
        # An explicit size already fixes shape and resolution.
        clash = bool(req.size) and name in ("resolution", "aspect_ratio")
        if spec is None or clash or (isinstance(values, list) and value not in values):
            ignored.append(name)
        else:
            sent[name] = value
    return sent, ignored


async def _openrouter_photo_entry(model_id: str) -> Optional[Dict[str, Any]]:
    models = await _openrouter_studio_models()
    return next((m for m in models.get("photo") or [] if m.get("id") == model_id), None)


async def _prepare_openrouter_photo(db, req: PhotoGenRequest, target_model: str, user) -> tuple:
    """``(headers, payload, ignored_parameters)`` for one OpenRouter image."""
    api_key = get_openrouter_api_key(db)
    if not api_key:
        raise StudioError(400, "OpenRouter API key not configured. Add OpenRouter in Settings -> Models.", "not_configured")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "HTTP-Referer": STUDIO_REFERER,
        "X-OpenRouter-Title": "Odysseus Studio"
    }
    
    max_refs = await _openrouter_photo_ref_limit(target_model) if req.character_ids else None
    prompt, refs = await _photo_references(db, req, user, max_refs)
    payload = {
        "model": target_model,
        "prompt": prompt,
    }
    
    if refs:
        payload["input_references"] = refs

    if req.negative_prompt:
        payload["negative_prompt"] = req.negative_prompt
    if req.size:
        payload["size"] = req.size
    if req.seed is not None:
        payload["seed"] = req.seed
    if req.steps is not None:
        payload["steps"] = req.steps
    parameters, ignored = await _photo_model_parameters(req, target_model)
    payload.update(parameters)
    return headers, payload, ignored


async def _call_openrouter_photo(client, headers: dict, payload: dict) -> tuple:
    """Generate on OpenRouter. Returns ``(image_bytes, content_type, url, cost)``."""
    resp = await submit(
        client, "https://openrouter.ai/api/v1/images", payload=payload, headers=headers, source="OpenRouter API",
    )
    data = resp.json()
    b64_data = data.get("data", [{}])[0].get("b64_json")
    url_data = data.get("data", [{}])[0].get("url")
    
    if not b64_data and not url_data:
        raise StudioError(500, "No image data returned from OpenRouter.", "provider_error")

    if b64_data:
        return base64.b64decode(b64_data), None, None, reported_cost(data)
    img_resp = await client.get(url_data)
    img_resp.raise_for_status()
    return img_resp.content, img_resp.headers.get("content-type"), url_data, reported_cost(data)


def _photo_source_ids(db, req: BaseModel, user) -> List[str]:
    """Ids of the caller's Studio items this photo or video is based on, the
    video it continues or changes first; uploads have none."""
    wanted = [getattr(req, "source_video_id", None)]
    wanted += [m.strip() for m in (getattr(req, "base_media_id", None) or "").split(",")]
    wanted += [r.id for r in getattr(req, "media_references", None) or []]
    return _owned_media_ids(db, wanted, user)


def _owned_media_ids(db, file_ids: List[str], user) -> List[str]:
    found = []
    for file_id in filter(None, file_ids):
        m = db.query(StudioMedia).filter(
            (StudioMedia.id == file_id) | (StudioMedia.filename == file_id)
        ).first()
        if m is not None and (not m.owner or m.owner == user) and m.id not in found:
            found.append(m.id)
    return found


def _set_sources(media: StudioMedia, source_ids: List[str]) -> None:
    if source_ids:
        media.source_media_id = source_ids[0]
        media.source_media_ids = json.dumps(source_ids)


def _list_sources(media: StudioMedia, source_ids: List[str]) -> None:
    """Only the full list: source_media_id says which video is continued."""
    media.source_media_ids = json.dumps(source_ids) if source_ids else None


def _set_cost(media: StudioMedia, cost: Optional[float], basis: str = "provider") -> None:
    if cost is not None:
        media.cost_usd, media.cost_basis = cost, basis


def _set_image_size(media: StudioMedia, path: str) -> None:
    try:
        from PIL import Image
        with Image.open(path) as image:
            media.width, media.height = image.size
    except Exception:
        logger.debug("No image size for %s", path, exc_info=True)


async def _start_cloud_photo_job(db, req: PhotoGenRequest, target_model: str, user) -> Dict[str, Any]:
    """An OpenRouter photo as a job, polled like a local one."""
    headers, payload, ignored = await _prepare_openrouter_photo(db, req, target_model, user)
    await approve_cost(lambda: _estimate_photo_payload(payload))
    media_id = f"st_{uuid.uuid4().hex[:12]}"
    media = StudioMedia(
        id=media_id, filename=f"{media_id}.png", media_type="photo", prompt=req.prompt,
        model=target_model, owner=user, seed=req.seed, job_status="pending", generation_mode="generate",
        hidden=req.hidden,
    )
    _set_sources(media, _photo_source_ids(db, req, user))
    stamp(media)
    db.add(media)
    db.commit()

    async def _produce():
        async with httpx.AsyncClient(timeout=CLOUD_PHOTO_JOB_TIMEOUT, follow_redirects=True) as client:
            return await _call_openrouter_photo(client, headers, payload)

    # As for local photos: no await between the commit and the registration.
    task = asyncio.create_task(_run_photo_job(media_id, _produce, "provider_error"))
    _local_photo_jobs[media_id] = (task, None)
    return {**_media_to_dict(media), "ignored_parameters": ignored}


async def _prepare_local_photo(db, req: PhotoGenRequest, target_model: str, user):
    """Resolve a local image model (ids "local/<endpoint_id>/<model>") and
    build its request. Returns ``(base, headers, payload)``.

    No OpenRouter key is involved; the endpoint's own key goes along as a
    bearer token. Reference images and characters travel exactly as on
    OpenRouter (``input_references`` with base64 data URLs; the local servers
    take no http links). There is no negative prompt locally, so it is dropped.
    """
    ep, model = resolve_local_photo_model(db, target_model, user)
    base, headers = local_api_base(ep, user)
    max_refs = None
    if req.character_ids:
        entry = (await _local_catalog(base, headers)).get(model) or {}
        declared = entry.get("max_image_references")
        max_refs = declared if isinstance(declared, int) else None
    prompt, refs = await _photo_references(db, req, user, max_refs)

    payload: Dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "n": 1,
        "response_format": "b64_json",
    }
    if refs:
        payload["input_references"] = refs
    if req.size:
        payload["size"] = req.size
    if req.seed is not None:
        payload["seed"] = req.seed
    if req.steps is not None:
        payload["steps"] = req.steps
    return base, headers, payload


async def _call_local_image_endpoint(base: str, headers: dict, payload: dict):
    """POST *payload* to ``<base>/images/generations``. Returns
    ``(image_bytes, url)``; raises HTTPException with a readable reason."""
    from urllib.parse import urljoin, urlsplit
    from src.url_safety import check_outbound_url

    logger.info(
        "Studio local photo: base=%s model=%s size=%s refs=%d",
        base, payload.get("model"), payload.get("size"), len(payload.get("input_references") or []),
    )
    async with httpx.AsyncClient(timeout=LOCAL_IMAGE_TIMEOUT) as client:
        try:
            resp = await client.post(f"{base}/images/generations", json=payload, headers=headers)
        except httpx.TimeoutException:
            raise HTTPException(504, "Local image endpoint timed out.")
        except httpx.RequestError as e:
            raise HTTPException(502, f"Local image endpoint unreachable: {e}")
        if resp.status_code != 200:
            raise HTTPException(502, f"Local image endpoint error: {resp.status_code} {resp.text[:500]}")

        item = (resp.json().get("data") or [{}])[0]
        b64_data = item.get("b64_json")
        url_data = item.get("url")
        if b64_data:
            image_bytes = base64.b64decode(b64_data)
            url_data = None
        elif url_data:
            # The URL comes from the endpoint's response, not our config:
            # resolve relative paths against the endpoint, vet it like the
            # gallery does, and only hand the endpoint's key to the endpoint
            # itself (same scheme and host).
            url_data = urljoin(base + "/", url_data)
            ok, reason = check_outbound_url(
                url_data,
                block_private=os.getenv("IMAGE_BLOCK_PRIVATE_IPS", "false").lower() == "true",
            )
            if not ok:
                raise HTTPException(502, f"Local image endpoint returned an unsafe image URL: {reason}")
            target, origin = urlsplit(url_data), urlsplit(base)
            same_origin = (target.scheme, target.netloc) == (origin.scheme, origin.netloc)
            img_resp = await client.get(url_data, headers=headers if same_origin else None)
            img_resp.raise_for_status()
            image_bytes = img_resp.content
        else:
            raise HTTPException(502, "No image data returned from the local image endpoint.")

    # Only real image bytes get stored, and the extension comes from them
    # alone: a Content-Type of text/html would otherwise be saved as .html
    # and served inline from the app origin.
    if not _has_image_magic(image_bytes):
        raise HTTPException(502, "The local image endpoint did not return an image.")
    return image_bytes, url_data


# ---------------------------------------------------------------------------
# Local photo jobs
# ---------------------------------------------------------------------------
# A local model needs minutes per image (one at a time on the server), so a
# synchronous request outlived client timeouts: the iOS app gave up, the user
# resent, and every retry queued another image. Local photos therefore work
# like videos: generate/photo answers at once with job_status "pending" and
# clients poll GET /api/studio/jobs/{media_id}.
#
# The work runs as a task in this process (the app runs one uvicorn worker).
# The map holds each running task, which also keeps it from being garbage
# collected, plus a key of the request so an identical resubmission gets the
# running job back instead of queueing a duplicate. A pending photo that is
# not in the map was cut off by a restart and is marked failed.
_local_photo_jobs: Dict[str, tuple] = {}


def _local_photo_request_key(user, target_model: str, payload: dict) -> str:
    import hashlib
    import json
    raw = json.dumps([user, target_model, payload], sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


async def _start_local_photo_job(db, req: PhotoGenRequest, target_model: str, user) -> Dict[str, Any]:
    await approve_cost(_free_of_charge)
    base, headers, payload = await _prepare_local_photo(db, req, target_model, user)

    key = _local_photo_request_key(user, target_model, payload)
    for running_id, (_task, running_key) in list(_local_photo_jobs.items()):
        if running_key == key:
            running = db.query(StudioMedia).filter(StudioMedia.id == running_id).first()
            if running is not None and running.job_status == "pending":
                return _media_to_dict(running)

    media_id = f"st_{uuid.uuid4().hex[:12]}"
    media = StudioMedia(
        id=media_id,
        # The real extension is only known from the bytes; the job renames
        # the file if the server answers with something other than PNG.
        filename=f"{media_id}.png",
        media_type="photo",
        prompt=req.prompt,
        model=target_model,
        owner=user,
        seed=req.seed,
        job_status="pending",
        generation_mode="generate",
        hidden=req.hidden,
    )
    _set_sources(media, _photo_source_ids(db, req, user))
    stamp(media)
    db.add(media)
    db.commit()
    # No await between the commit and registering the task, so the orphan
    # sweep (same event loop) can never see this row without its task.
    task = asyncio.create_task(_run_local_photo_job(media_id, base, headers, payload))
    _local_photo_jobs[media_id] = (task, key)
    return _media_to_dict(media)


async def _run_local_photo_job(media_id: str, base: str, headers: dict, payload: dict) -> None:
    async def _produce():
        image_bytes, url_data = await _call_local_image_endpoint(base, headers, payload)
        return image_bytes, None, url_data, None

    await _run_photo_job(media_id, _produce, "local_failed")


async def _run_photo_job(media_id: str, produce, failed_code: str, cost_basis: str = "provider", add_parts=None) -> None:
    """Finish a pending photo with what *produce* returns:
    ``(image_bytes, content_type, url, cost)``. *add_parts* may add rows for
    further results to the same commit."""
    filename = filepath = None
    error = error_code = cost = None
    try:
        image_bytes, content_type, url_data, cost = await produce()
        filename = f"{media_id}{_image_extension(image_bytes, content_type, url_data)}"
        filepath = os.path.join(STUDIO_MEDIA_DIR, filename)
        with open(filepath, "wb") as f:
            f.write(image_bytes)
    except HTTPException as e:
        error = str(e.detail)
        error_code = getattr(e, "error_code", None) or failed_code
    except Exception as e:
        logger.exception("Photo job %s failed", media_id)
        error, error_code = str(e) or type(e).__name__, failed_code

    # Synchronous from here on: the row is final before the task leaves the
    # map, so the orphan sweep cannot fail a job that just finished.
    db = SessionLocal()
    try:
        m = db.query(StudioMedia).filter(StudioMedia.id == media_id).first()
        if m is None:
            # Deleted while it was generating.
            if filepath and os.path.exists(filepath):
                os.remove(filepath)
            return
        if error is None:
            m.filename = filename
            m.file_size = os.path.getsize(filepath)
            m.job_status = "completed"
            m.error = m.error_code = None
            _set_image_size(m, filepath)
            _set_cost(m, cost, cost_basis)
            if add_parts is not None:
                add_parts(db, m)
        else:
            m.job_status = "failed"
            m.error = error[:2000]
            m.error_code = error_code
        db.commit()
    except Exception:
        logger.exception("Saving photo job %s failed", media_id)
    finally:
        db.close()
        _local_photo_jobs.pop(media_id, None)


_ORPHANED_PHOTO_ERROR = "Interrupted: the server restarted while this was being generated."
# Generated by a task of this process alone; there is nobody to poll.
_TASK_MEDIA = ("photo", "audio")


def fail_orphaned_photo_jobs(db, media_id: Optional[str] = None) -> int:
    """Mark pending photos and sounds without a running task as failed."""
    q = db.query(StudioMedia).filter(
        StudioMedia.media_type.in_(_TASK_MEDIA), StudioMedia.job_status == "pending",
    )
    if media_id is not None:
        q = q.filter(StudioMedia.id == media_id)
    orphans = [m for m in q.all() if m.id not in _local_photo_jobs]
    for m in orphans:
        m.job_status = "failed"
        m.error = _ORPHANED_PHOTO_ERROR
        # Composed here without a provider, so it cannot have been billed.
        free = is_local_model_id(m.model) or m.generation_mode == "compose"
        m.error_code = "local_failed" if free else "interrupted"
    if orphans:
        db.commit()
    return len(orphans)


@router.post("/api/studio/generate/photo")
async def generate_photo(request: Request, req: PhotoGenRequest):
    user = require_studio_privilege(request)
    return await _paid(
        user, "generate_photo", req, lambda: _generate_photo(user, req),
    )


async def _generate_photo(user, req: PhotoGenRequest):
    db = SessionLocal()
    try:
        settings = load_settings()
        target_model = req.model or get_user_setting("studio_openrouter_photo_model", user, settings.get("studio_openrouter_photo_model", ""))
        if not target_model:
            raise HTTPException(400, "No photo model specified. Set a default in Settings -> Studio or pass a model.")

        if is_local_model_id(target_model):
            return await _start_local_photo_job(db, req, target_model, user)

        if not req.wait:
            return await _start_cloud_photo_job(db, req, target_model, user)
        if req.client_request_id:
            # The item exists from the start, so a repeat can find it.
            media = await _start_cloud_photo_job(db, req, target_model, user)
            await _local_photo_jobs[media["id"]][0]
            db.expire_all()
            done = db.get(StudioMedia, media["id"])
            if done.job_status == "failed":
                raise StudioError(500, done.error or "The image failed.", done.error_code or "provider_error")
            return {**_media_to_dict(done), "ignored_parameters": media["ignored_parameters"]}

        headers, payload, ignored = await _prepare_openrouter_photo(db, req, target_model, user)
        await approve_cost(lambda: _estimate_photo_payload(payload))
        async with httpx.AsyncClient(timeout=180, follow_redirects=True) as client:
            image_bytes, content_type, url_data, cost = await _call_openrouter_photo(client, headers, payload)

        media_id = f"st_{uuid.uuid4().hex[:12]}"

        # The extension used to be hardcoded to .png even when the model
        # answered with a JPEG or WebP URL, so the stored file's type and
        # its name disagreed and clients mis-rendered it.
        ext = _image_extension(image_bytes, content_type, url_data)
        filename = f"{media_id}{ext}"
        filepath = os.path.join(STUDIO_MEDIA_DIR, filename)
        with open(filepath, "wb") as f:
            f.write(image_bytes)

        new_media = StudioMedia(
            id=media_id,
            filename=filename,
            media_type="photo",
            prompt=req.prompt,
            model=target_model,
            owner=user,
            seed=req.seed,
            generation_mode="generate",
            file_size=os.path.getsize(filepath),
            hidden=req.hidden,
        )
        _set_sources(new_media, _photo_source_ids(db, req, user))
        _set_image_size(new_media, filepath)
        _set_cost(new_media, cost)
        stamp(new_media)
        db.add(new_media)
        db.commit()
        
        return {**_media_to_dict(new_media), "ignored_parameters": ignored}
    except HTTPException:
        # HTTPException is an Exception, so without this the deliberate 400s
        # above ("OpenRouter API key not configured", "No photo model
        # specified") were re-raised as 500s and the client could no longer
        # tell a misconfiguration from a server fault.
        raise
    except Exception as e:
        logger.exception("Photo generation failed")
        raise HTTPException(500, str(e))
    finally:
        db.close()


def _video_settings(req, constraints: dict) -> Dict[str, Any]:
    """The settings of a new video that go to the provider.

    Only what the model publishes a list for. Clients carry values over from a
    previously selected model (a duration from Veo while Aleph is selected,
    say) and OpenRouter rejects parameters a model does not take;
    validate_payload_params only clamps against a non-empty list, so an
    unlisted parameter is dropped here."""
    settings: Dict[str, Any] = {}
    if req.duration is not None and constraints.get("supported_durations"):
        settings["duration"] = req.duration
    if req.resolution and constraints.get("supported_resolutions"):
        settings["resolution"] = req.resolution
    if req.aspect_ratio and constraints.get("supported_aspect_ratios"):
        settings["aspect_ratio"] = req.aspect_ratio
    if req.generate_audio is not None and constraints.get("generate_audio"):
        settings["generate_audio"] = req.generate_audio
    return settings


@router.post("/api/studio/generate/video")
async def generate_video(request: Request, req: VideoGenRequest):
    user = require_studio_privilege(request)
    return await _paid(
        user, "generate_video", req, lambda: _generate_video(user, req),
    )


async def _generate_video(user, req: VideoGenRequest):
    db = SessionLocal()
    try:
        settings = load_settings()
        target_model = req.model or get_user_setting("studio_openrouter_video_model", user, settings.get("studio_openrouter_video_model", ""))
        if not target_model:
            raise HTTPException(400, "No video model specified. Set a default in Settings -> Studio or pass a model.")

        from routes.studio import studio_voices as voices
        speakers = voices.speakers(db, req, target_model, user) if req.voice_character_ids else []
        local = is_local_model_id(target_model)
        if local:
            # A local endpoint (model id "local/<endpoint_id>/<model>") takes
            # the OpenRouter payload at <base>/videos with its own key. It
            # accepts images only inline and has no reference images or
            # characters, only first/last frames.
            local_base, headers, upstream_model, constraints = await resolve_local_video_model(db, target_model, user)
            references = [r for r in (req.media_references or []) if r.id and r.role == MediaReferenceRole.REFERENCE]
            if req.character_ids or references:
                raise HTTPException(
                    400,
                    "This local video model takes no reference images or characters; "
                    "use a first or last frame instead.",
                )
            req.upload_method = "base64"
            submit_url = f"{local_base}/videos"
        else:
            api_key = get_openrouter_api_key(db)
            if not api_key:
                raise StudioError(400, "OpenRouter API key not configured. Add OpenRouter in Settings -> Models.", "not_configured")
            headers = {
                "Authorization": f"Bearer {api_key}",
                "HTTP-Referer": STUDIO_REFERER,
                "X-OpenRouter-Title": "Odysseus Studio"
            }
            upstream_model = target_model
            submit_url = "https://openrouter.ai/api/v1/videos"
            # Fetch model constraints for preprocessing and validation
            constraints = await get_model_constraints(target_model)

        payload = {
            "model": upstream_model,
        }
        
        refs = []
        frame_imgs = []
        
        # Backward compatibility: base_media_id forces idx=0 to first_frame and idx=1 to last_frame
        if req.base_media_id:
            for idx, m_id in enumerate(req.base_media_id.split(",")):
                m_id = m_id.strip()
                if m_id:
                    url = _get_preprocessed_base64_data_url(m_id, constraints, user)
                    # For legacy base_media_id, we always put it in refs as
                    # well (local models take frames only).
                    if not local:
                        refs.append({
                            "type": "image_url",
                            "image_url": {
                                "url": url
                            }
                        })
                    if idx == 0:
                        frame_imgs.append({
                            "type": "image_url",
                            "image_url": {
                                "url": url
                            },
                            "frame_type": "first_frame"
                        })
                    elif idx == 1:
                        frame_imgs.append({
                            "type": "image_url",
                            "image_url": {
                                "url": url
                            },
                            "frame_type": "last_frame"
                        })
                        
        # New structured references: Gives full control to the client over roles
        if req.media_references:
            for m_ref in req.media_references:
                if m_ref.id:
                    if m_ref.role == MediaReferenceRole.FIRST_FRAME:
                        url = _get_preprocessed_base64_data_url(m_ref.id, constraints, user)
                        frame_imgs.append({
                            "type": "image_url",
                            "image_url": {
                                "url": url
                            },
                            "frame_type": "first_frame"
                        })
                    elif m_ref.role == MediaReferenceRole.LAST_FRAME:
                        url = _get_preprocessed_base64_data_url(m_ref.id, constraints, user)
                        frame_imgs.append({
                            "type": "image_url",
                            "image_url": {
                                "url": url
                            },
                            "frame_type": "last_frame"
                        })
                    else:
                        # Default is REFERENCE, which goes into input_references via S3
                        if req.upload_method == "s3":
                            url = await _get_preprocessed_s3_url(m_ref.id, constraints, expiration=300, owner=user)
                        else:
                            url = _get_preprocessed_base64_data_url(m_ref.id, constraints, user)
                        refs.append({
                            "type": "image_url",
                            "image_url": {
                                "url": url
                            }
                        })


        prompt = req.prompt
        if req.character_ids:
            # We pass refs by reference, so characters are appended to refs, but NOT to frame_imgs
            prompt = await _apply_character_references(
                prompt, req.character_ids, db, refs, 
                req.character_prompt_suffix, req.character_mapping_template,
                use_s3=(req.upload_method == "s3"), owner=user,
            )
            
        payload["prompt"] = prompt

        if refs:
            payload["input_references"] = refs
        if frame_imgs:
            payload["frame_images"] = frame_imgs

        payload.update(_video_settings(req, constraints))
        if speakers and req.generate_audio is None and constraints.get("generate_audio"):
            payload["generate_audio"] = True

        # Validate / correct resolution, aspect_ratio, duration against
        # what the target model actually supports.
        payload = validate_payload_params(payload, constraints)
        if local:
            await approve_cost(_free_of_charge)
        else:
            await _approve_video_cost(payload, constraints)

        # Last of all, so nothing that is refused has sent a recording away.
        async with voices.uploaded(speakers) as sounds, \
                httpx.AsyncClient(timeout=180, follow_redirects=not local) as client:
            if speakers:
                payload["input_references"] = [*(payload.get("input_references") or []), *sounds.references]
            # OpenRouter typically returns job/polling info with 202 Accepted
            resp = await submit(
                client, submit_url, payload=payload, headers=headers, ok=(200, 202),
                source="Local video endpoint" if local else "OpenRouter API",
                error_status=502 if local else 500, max_text=500 if local else None,
            )
            
            data = resp.json()
            # If it returns synchronous result (unlikely but possible)
            first = data.get("data") if isinstance(data.get("data"), list) else []
            url_data = first[0].get("url") if first and isinstance(first[0], dict) else None
            polling_url = data.get("polling_url")
            job_id = data.get("id")
            if local:
                # The finaliser polls whatever is stored here, so it must be
                # an absolute, vetted URL; a bare id would be read as an
                # OpenRouter generation id.
                polling_url = _vetted_local_url(local_base, polling_url)
                if not polling_url:
                    raise HTTPException(502, "The local video endpoint returned no usable polling URL.")
                url_data = None

            media_id = f"stv_{uuid.uuid4().hex[:12]}"
            filename = f"{media_id}.mp4"
            
            new_media = StudioMedia(
                id=media_id,
                filename=filename,
                media_type="video",
                prompt=req.prompt,
                model=target_model,
                owner=user,
                job_id=polling_url or job_id, # store polling url as job id for simplicity
                job_status="pending" if polling_url else "completed"
            )
            
            if url_data:
                # Sync completion
                filepath = os.path.join(STUDIO_MEDIA_DIR, filename)
                req_headers = headers if "openrouter.ai" in url_data else None
                vid_resp = await client.get(url_data, headers=req_headers)
                vid_resp.raise_for_status()
                with open(filepath, "wb") as f:
                    f.write(vid_resp.content)
                new_media.file_size = os.path.getsize(filepath)

            _list_sources(new_media, _photo_source_ids(db, req, user))
            if speakers:
                new_media.voice_character_ids = json.dumps([s.character_id for s in speakers])
                if polling_url:
                    new_media.voice_uploads = json.dumps(sounds.names)
            stamp(new_media)
            db.add(new_media)
            db.commit()
            # The provider fetches them while it works; finalize_video_job
            # deletes them then.
            sounds.keep = bool(polling_url)

            if new_media.job_status == "completed":
                thumb = await _generate_thumbnail(new_media)
                if thumb:
                    new_media.thumbnail = thumb
                    db.commit()

            return _media_to_dict(new_media)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Video generation failed")
        raise HTTPException(500, str(e))
    finally:
        db.close()

# ---------------------------------------------------------------------------
# Video job finalisation
#
# A generated video only becomes a file on disk once somebody polls OpenRouter
# and downloads the result. That used to happen exclusively inside the client's
# poll request, so a job whose client went away — app backgrounded, killed,
# network lost — stayed "pending" forever and the paid generation was lost.
# The logic lives here so both the poll endpoint and the background finaliser
# (see _studio_job_finaliser_loop in app.py) can drive it.
# ---------------------------------------------------------------------------

# One in-flight finalisation per media id: the request path and the background
# loop can otherwise download and concatenate the same job twice.
_job_locks: Dict[str, asyncio.Lock] = {}

# Last queue_position a local video server reported per pending job. The
# local servers render one job at a time, so "position 3" explains a long
# wait; GET /api/studio/jobs passes it on while the job is pending.
_job_queue_positions: Dict[str, int] = {}


def _job_lock(media_id: str) -> asyncio.Lock:
    lock = _job_locks.get(media_id)
    if lock is None:
        # Keep the map from growing for the lifetime of the process. Only
        # unlocked entries are dropped, so nothing waiting is disturbed.
        if len(_job_locks) > 512:
            for key in [k for k, v in _job_locks.items() if not v.locked()]:
                _job_locks.pop(key, None)
        lock = asyncio.Lock()
        _job_locks[media_id] = lock
    return lock


def _poll_url_for(job_id: Optional[str]) -> Optional[str]:
    """Build the OpenRouter polling URL from a stored job id.

    Returns None when there is nothing to poll — job_id could be NULL, which
    previously reached `.startswith` and raised AttributeError inside the
    request.
    """
    if not job_id:
        return None
    poll_url = str(job_id)
    if not poll_url.startswith("http"):
        if not poll_url.startswith("/"):
            poll_url = f"/api/v1/generation?id={poll_url}"
        poll_url = f"https://openrouter.ai{poll_url}"
    return poll_url


async def _generate_thumbnail(media: StudioMedia) -> Optional[str]:
    """Write a poster frame for a video and return its filename.

    The library previously handed out only the full-size asset, so scrolling it
    on a phone pulled entire videos just to draw tiles.
    """
    if media.media_type != "video" or not is_ffmpeg_available():
        return None
    src = os.path.join(STUDIO_MEDIA_DIR, media.filename)
    if not os.path.isfile(src):
        return None
    try:
        info = await get_video_info(src)
        # A frame slightly into the clip is more representative than frame 0,
        # which is often black.
        at = min(1.0, max(0.0, (info.get("duration") or 2.0) * 0.25))
        frame = await extract_frame_at(src, at)
        thumb_name = f"{os.path.splitext(media.filename)[0]}_thumb.jpg"
        thumb_path = os.path.join(STUDIO_THUMBNAIL_DIR, thumb_name)
        os.makedirs(STUDIO_THUMBNAIL_DIR, exist_ok=True)

        from routes.studio.studio_preprocess import _ensure_pil
        if _ensure_pil():
            from PIL import Image
            import io as _io
            img = Image.open(_io.BytesIO(frame)).convert("RGB")
            img.thumbnail((640, 640), Image.LANCZOS)
            img.save(thumb_path, format="JPEG", quality=82)
        else:
            thumb_name = f"{os.path.splitext(media.filename)[0]}_thumb.png"
            thumb_path = os.path.join(STUDIO_THUMBNAIL_DIR, thumb_name)
            with open(thumb_path, "wb") as f:
                f.write(frame)
        return thumb_name
    except Exception as e:
        logger.warning("Thumbnail generation failed for %s: %s", media.id, e)
        return None


# How long a request waits for a job. Polling the provider and fetching a small
# file fit in; converting a large one goes on without the client.
_POLL_WAIT_SECONDS = 8.0
_finalising: Dict[str, asyncio.Task] = {}
# One conversion at a time: a large video takes all the processor there is.
_converting = asyncio.Lock()


async def _finalize_within(media_id: str, seconds: float) -> bool:
    """Work on a job for up to *seconds*; what takes longer continues in the
    background. Whoever comes meanwhile waits for the same work. Returns whether
    the job is over."""
    task = _finalising.get(media_id)
    if task is None:
        task = _finalising[media_id] = asyncio.create_task(finalize_video_job(media_id))
        task.add_done_callback(lambda _: _finalising.pop(media_id, None))
    done, _ = await asyncio.wait({task}, timeout=seconds)
    return bool(done) and task.result()


async def _download(client, url: str, headers, target: str) -> int:
    """Fetch *url* into *target* without holding it in memory. Returns the
    status; the file is only there, and complete, after a 200."""
    part = f"{target}.part"
    try:
        async with client.stream("GET", url, headers=headers) as resp:
            if resp.status_code != 200:
                return resp.status_code
            with open(part, "wb") as f:
                async for chunk in resp.aiter_bytes():
                    f.write(chunk)
        os.replace(part, target)
        return 200
    finally:
        if os.path.exists(part):
            os.remove(part)


def _start_from(delivered: str, filepath: str) -> None:
    """Put the delivered video where the work on it begins. A second name for
    the same data where the disk allows it: every step after this writes a new
    file and moves it over *filepath*, so the delivered one stays as it is."""
    if os.path.exists(filepath):
        os.remove(filepath)
    try:
        os.link(delivered, filepath)
    except OSError:
        shutil.copyfile(delivered, filepath)


async def finalize_video_job(media_id: str) -> bool:
    """Poll one pending video job, see _finalize_video_job. When it is over,
    also if it failed, the copies in the storage are deleted: recordings sent
    along and the source video."""
    done = await _finalize_video_job(media_id)
    if done:
        from routes.studio import studio_exports as exports, studio_voices as voices
        await voices.forget(media_id)
        await exports.forget(media_id)
    return done


async def _finalize_video_job(media_id: str) -> bool:
    """Poll one pending video job and, when it is done, persist the result.

    Returns True when the job reached a terminal state (completed or failed).
    Safe to call concurrently for the same id and safe to call repeatedly.
    """
    async with _job_lock(media_id):
        db = SessionLocal()
        try:
            m = db.query(StudioMedia).filter(StudioMedia.id == media_id).first()
            if not m:
                return True
            if m.job_status in ("completed", "failed"):
                return True

            if m.generation_mode == "concat":
                # Rendered here by studio_clips; there is nobody to poll.
                if media_id in _local_photo_jobs:
                    return False
                m.job_status = "failed"
                m.error = "Interrupted: the server restarted while this film was being joined."
                partial = os.path.join(STUDIO_MEDIA_DIR, f"{m.filename}.part.mp4")
                if os.path.exists(partial):
                    os.remove(partial)
                m.error_code = "local_failed"
                db.commit()
                return True

            # A failed cloud video may still have been billed; a local one is free.
            failed_code = "local_failed" if is_local_model_id(m.model) else "provider_error"
            poll_url = _poll_url_for(m.job_id)
            if not poll_url:
                m.job_status = "failed"
                m.error_code = failed_code
                m.error = "No polling URL was returned for this generation."
                db.commit()
                return True

            local = is_local_model_id(m.model)
            if local:
                # Never send the OpenRouter key to a local server; its own
                # key only goes to its own host.
                headers = local_job_headers(db, m.model, m.owner, poll_url)
            else:
                api_key = get_openrouter_api_key(db)
                headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

            async with httpx.AsyncClient(timeout=300, follow_redirects=not local) as client:
                filepath = os.path.join(STUDIO_MEDIA_DIR, m.filename)
                # The video as the provider delivered it, complete. It stays until
                # the job is over, so work cut off by a restart starts from it
                # again, also when the provider's link has expired by then.
                delivered = f"{filepath}.delivered"
                have = os.path.isfile(delivered)
                try:
                    resp = await client.get(poll_url, headers=headers)
                except httpx.HTTPError:
                    if not have:
                        raise
                    resp = None
                if have:
                    # Only the reported cost is still wanted from the provider.
                    try:
                        data = resp.json() if resp is not None and resp.status_code == 200 else {}
                    except ValueError:
                        data = {}
                else:
                    if local and (resp.status_code in (401, 403, 404) or 300 <= resp.status_code < 400):
                        # Not transient for a local server: the job is gone, or
                        # the endpoint (or its key) changed. Retrying would leave
                        # the job pending for the finaliser's whole 48 h.
                        m.job_status = "failed"
                        m.error_code = failed_code
                        m.error = (
                            "The local server no longer knows this job (was it restarted?)."
                            if resp.status_code == 404
                            else f"The local server refused the status request ({resp.status_code}); check the endpoint and its API key."
                        )
                        db.commit()
                        return True
                    if resp.status_code not in (200, 202):
                        # Transient upstream trouble: leave the job pending so the
                        # next tick retries rather than burning the generation.
                        logger.warning(
                            "Polling %s failed: %s %s", media_id, resp.status_code, resp.text[:300]
                        )
                        return False

                    data = resp.json()
                    status = data.get("status")
                    position = data.get("queue_position")
                    if isinstance(position, int) and not isinstance(position, bool):
                        _job_queue_positions[media_id] = position

                    if status in ("failed", "cancelled", "canceled", "expired"):
                        m.job_status = "failed"
                        m.error_code = failed_code
                        m.error = str(
                            data.get("error") or data.get("message") or "The provider reported a failure."
                        )[:2000]
                        db.commit()
                        return True

                    if status != "completed":
                        return False

                    url_data = None
                    if "unsigned_urls" in data and data["unsigned_urls"]:
                        url_data = data["unsigned_urls"][0]
                    elif (
                        "data" in data and isinstance(data["data"], list)
                        and len(data["data"]) > 0 and "url" in data["data"][0]
                    ):
                        url_data = data["data"][0]["url"]

                    if not url_data:
                        m.job_status = "failed"
                        m.error_code = failed_code
                        m.error = "The provider reported success but returned no video URL."
                        db.commit()
                        return True

                    if local:
                        url_data = _vetted_local_url(poll_url, url_data)
                        if not url_data:
                            m.job_status = "failed"
                            m.error_code = failed_code
                            m.error = "The local server returned an unsafe video URL."
                            db.commit()
                            return True
                        req_headers = local_job_headers(db, m.model, m.owner, url_data) or None
                    else:
                        req_headers = headers if "openrouter.ai" in url_data else None
                    status_code = await _download(client, url_data, req_headers, delivered)
                    if local and status_code != 200:
                        m.job_status = "failed"
                        m.error_code = failed_code
                        m.error = f"Downloading the finished video from the local server failed ({status_code})."
                        db.commit()
                        return True
                    if status_code != 200:
                        raise RuntimeError(f"Downloading the finished video failed ({status_code}).")

            await asyncio.to_thread(_start_from, delivered, filepath)

            # What to tell about the finished video. It replaces the reason an
            # earlier attempt left in m.error, also when there is nothing to tell.
            note = None
            if m.generation_mode == "upscale":
                from routes.studio import studio_upscale
                origin = db.query(StudioMedia).filter(StudioMedia.id == m.source_media_id).first()
                async with _converting:
                    note = await studio_upscale.finish(
                        filepath, os.path.join(STUDIO_MEDIA_DIR, origin.filename) if origin else None)

            # Deferred concatenation for extend jobs.
            if m.source_media_id and str(m.source_media_id).endswith(":concat"):
                real_source_id = str(m.source_media_id).split(":")[0]
                source = db.query(StudioMedia).filter(StudioMedia.id == real_source_id).first()
                if source:
                    source_path = os.path.join(STUDIO_MEDIA_DIR, source.filename)
                    if m.generation_mode == "extend_continuation" and is_ffmpeg_available() and already_joined(
                        (await get_video_info(filepath)).get("duration"), source.duration, m.duration,
                    ):
                        logger.info("%s already contains its source", m.id)
                    elif os.path.exists(source_path):
                        try:
                            concat_path = os.path.join(
                                STUDIO_MEDIA_DIR, f"stv_{uuid.uuid4().hex[:12]}.mp4"
                            )
                            async with _converting:
                                await concatenate_videos(source_path, filepath, concat_path)
                            os.replace(concat_path, filepath)
                            logger.info("Concatenated extended video for %s", m.id)
                        except Exception as e:
                            logger.warning("Concatenation failed, keeping segment: %s", e)
                            note = f"Extension generated, but joining it to the source failed: {e}"
                m.source_media_id = real_source_id

            if is_ffmpeg_available():
                info = await get_video_info(filepath)
                m.duration = info.get("duration") or m.duration
                m.width = info.get("width") or m.width
                m.height = info.get("height") or m.height
                m.fps = info.get("fps") or m.fps

            m.file_size = os.path.getsize(filepath)
            m.job_status = "completed"
            m.error = note
            _set_cost(m, reported_cost(data))
            db.commit()
            os.remove(delivered)

            thumb = await _generate_thumbnail(m)
            if thumb:
                m.thumbnail = thumb
                db.commit()

            return True
        except Exception as e:
            logger.exception("Finalising video job %s failed", media_id)
            try:
                m = db.query(StudioMedia).filter(StudioMedia.id == media_id).first()
                if m and m.job_status == "pending":
                    m.error = str(e)[:2000]
                    db.commit()
            except Exception:
                pass
            return False
        finally:
            db.close()


# What the work on a delivered video leaves when it is cut off: the delivery
# itself, and results studio_upscale had not finished writing.
_LEFTOVER = re.compile(r"(stv_.+?)\.(delivered|delivered\.part|fit\.mp4|sound\.mp4)")


def _clear_deliveries(db, max_age_hours: int) -> List[str]:
    """Remove what is left of deliveries nobody works on any more. Returns the
    pending jobs whose video is here and still to be finished. When that has not
    worked for *max_age_hours* since the delivery, the job is given up: the video
    is paid for, so it is kept as it was delivered."""
    unfinished = []
    for name in os.listdir(STUDIO_MEDIA_DIR):
        match = _LEFTOVER.fullmatch(name)
        if not match:
            continue
        filename, kind = match.groups()
        path = os.path.join(STUDIO_MEDIA_DIR, name)
        m = db.query(StudioMedia).filter(StudioMedia.filename == filename).first()
        if m is not None and _job_lock(m.id).locked():
            continue
        if m is not None and m.job_status == "pending" and kind == "delivered":
            if time.time() - os.path.getmtime(path) < max_age_hours * 3600:
                unfinished.append(m.id)
                continue
            # Not moved: both names may be the same data, and then a move
            # does nothing.
            _start_from(path, os.path.join(STUDIO_MEDIA_DIR, filename))
            m.source_media_id = str(m.source_media_id).split(":")[0] if m.source_media_id else None
            m.file_size = os.path.getsize(os.path.join(STUDIO_MEDIA_DIR, filename))
            m.job_status = "completed"
            m.error = "The video could not be finished; it is as the provider delivered it."
            db.commit()
        os.remove(path)
    return unfinished


async def finalize_pending_video_jobs(max_age_hours: int = 48) -> int:
    """Finalise every still-pending video job. Driven by the background loop,
    which also fails local photo jobs a restart cut off."""
    db = SessionLocal()
    try:
        fail_orphaned_photo_jobs(db)
        from routes.studio import studio_exports as exports, studio_voices as voices
        await voices.sweep()
        await exports.sweep()
        cutoff = datetime.utcnow() - timedelta(hours=max_age_hours)
        delivered = []
        try:
            delivered = _clear_deliveries(db, max_age_hours)
        except Exception:
            db.rollback()
            logger.exception("Left-over deliveries could not be cleared")
        rows = (
            db.query(StudioMedia.id)
            .filter(StudioMedia.media_type == "video")
            .filter(StudioMedia.job_status == "pending")
            .filter(StudioMedia.created_at >= cutoff)
            .all()
        )
        ids = [r[0] for r in rows]
        ids += [i for i in delivered if i not in ids]
    finally:
        db.close()
    for stale in [k for k in _job_queue_positions if k not in ids]:
        _job_queue_positions.pop(stale, None)

    done = 0
    for media_id in ids:
        try:
            if await _finalize_within(media_id, _POLL_WAIT_SECONDS):
                done += 1
        except Exception:
            logger.debug("Finaliser skipped %s", media_id, exc_info=True)
    return done


@router.get("/api/studio/jobs/{media_id}")
async def check_video_job(request: Request, media_id: str):
    user = require_studio_privilege(request)
    db = SessionLocal()
    try:
        m = db.query(StudioMedia).filter(StudioMedia.id == media_id).first()
        if not m or (m.owner and m.owner != user):
            raise HTTPException(404, "Media not found")
        if m.job_status in ("completed", "failed"):
            return _media_to_dict(m)
        if m.media_type in _TASK_MEDIA:
            # These jobs finish on their own task; there is nothing to
            # poll upstream. Only a job lost to a restart needs resolving.
            if fail_orphaned_photo_jobs(db, m.id):
                db.refresh(m)
            return _media_to_dict(m)
    finally:
        db.close()

    # Whoever gets there first finalises; the lock keeps the background loop
    # and this request from doing the work twice. While a long conversion runs,
    # the answer is that the job is still pending.
    await _finalize_within(media_id, _POLL_WAIT_SECONDS)

    db = SessionLocal()
    try:
        m = db.query(StudioMedia).filter(StudioMedia.id == media_id).first()
        if not m:
            raise HTTPException(404, "Media not found")
        result = _media_to_dict(m)
        if m.job_status == "pending" and media_id in _job_queue_positions:
            result["queue_position"] = _job_queue_positions[media_id]
        else:
            _job_queue_positions.pop(media_id, None)
        return result
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Video Upload
# ---------------------------------------------------------------------------

@router.post("/api/studio/upload")
async def studio_upload_video(request: Request, file: UploadFile = File(...)):
    """Upload a video file to the Studio library.

    Accepts mp4, mov, webm, mkv, m4v up to 100 MB (configurable via
    ODYSSEUS_STUDIO_UPLOAD_MAX_BYTES).  Video metadata (duration, resolution,
    fps) is extracted via FFmpeg/ffprobe when available.
    """
    user = require_studio_privilege(request)

    # Validate file extension
    ext = (file.filename or "").rsplit(".", 1)[-1].lower() if file.filename else ""
    if ext not in STUDIO_VIDEO_EXTS:
        raise HTTPException(
            400,
            f"Unsupported file type '.{ext}'. Accepted: {', '.join(sorted(STUDIO_VIDEO_EXTS))}",
        )

    data = await read_upload_limited(file, STUDIO_UPLOAD_MAX_BYTES, "Studio video upload")

    media_id = f"stu_{uuid.uuid4().hex[:12]}"
    filename = f"{media_id}.{ext}"
    filepath = os.path.join(STUDIO_MEDIA_DIR, filename)

    with open(filepath, "wb") as f:
        f.write(data)

    # Extract video metadata via FFmpeg (best-effort)
    info = {}
    if is_ffmpeg_available():
        try:
            info = await get_video_info(filepath)
        except Exception as e:
            logger.warning("Failed to read video metadata for %s: %s", filename, e)

    db = SessionLocal()
    try:
        new_media = StudioMedia(
            id=media_id,
            filename=filename,
            media_type="video",
            prompt="",
            owner=user,
            job_status="completed",
            file_size=len(data),
            width=info.get("width"),
            height=info.get("height"),
            duration=info.get("duration"),
            fps=info.get("fps"),
            generation_mode="upload",
        )
        db.add(new_media)
        db.commit()

        thumb = await _generate_thumbnail(new_media)
        if thumb:
            new_media.thumbnail = thumb
            db.commit()

        return _media_to_dict(new_media)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Video Extension (Continuation)
# ---------------------------------------------------------------------------

@router.post("/api/studio/extend-video")
async def extend_video(request: Request, req: VideoExtendRequest):
    """Extend an existing video by generating a new segment and optionally
    concatenating it to the original.

    Supports two modes:
    - ``use_real_continuation=false`` (default): extracts the last frame of the
      source video and sends it as ``first_frame`` to the model.  Works with
      any model that supports ``first_frame``.  Cheaper.
    - ``use_real_continuation=true``: sends the entire source video as reference
      input so the model can continue the motion.  Only available for models
      whose ``pricing_skus`` contain ``video_input`` or ``video_continuation``.
      More expensive but produces seamless results.
    """
    user = require_studio_privilege(request)
    return await _paid(
        user, "extend_video", req, lambda: _extend_video(user, req),
    )


async def _extend_video(user, req: VideoExtendRequest):
    from routes.studio import studio_exports as exports
    db = SessionLocal()
    copy = None  # of the source in the storage
    try:
        # 1. Load source video
        source = db.query(StudioMedia).filter(
            StudioMedia.id == req.source_video_id,
            StudioMedia.is_active == True,
        ).first()
        if not source or (source.owner and source.owner != user):
            raise HTTPException(404, "Source video not found")
        if source.media_type != "video":
            raise HTTPException(400, "Source media is not a video")
        if source.job_status != "completed":
            raise HTTPException(400, "Source video is not yet ready (still generating)")

        source_path = os.path.join(STUDIO_MEDIA_DIR, source.filename)
        if not os.path.isfile(source_path):
            raise HTTPException(404, "Source video file not found on disk")

        # 2. Resolve model & constraints
        api_key = get_openrouter_api_key(db)
        if not api_key:
            raise StudioError(400, "OpenRouter API key not configured.", "not_configured")

        settings = load_settings()
        target_model = req.model or get_user_setting(
            "studio_openrouter_video_model", user,
            settings.get("studio_openrouter_video_model", ""),
        )
        if not target_model:
            raise HTTPException(400, "No video model specified.")
        if is_local_model_id(target_model):
            raise HTTPException(400, "Local video models can't extend or edit videos; pick an OpenRouter model.")

        constraints = await get_model_constraints(target_model)

        headers = {
            "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": STUDIO_REFERER,
            "X-OpenRouter-Title": "Odysseus Studio",
        }

        refs = []
        if req.media_references:
            for m_ref in req.media_references:
                # In extend mode, we only respect "reference" role since the video drives the timeline
                if m_ref.id and m_ref.role == MediaReferenceRole.REFERENCE:
                    url = await _get_preprocessed_s3_url(m_ref.id, constraints, expiration=300, owner=user)
                    refs.append({
                        "type": "image_url",
                        "image_url": {"url": url}
                    })

        prompt = req.prompt
        if req.character_ids:
            prompt = await _apply_character_references(
                prompt, req.character_ids, db, refs,
                req.character_prompt_suffix, req.character_mapping_template,
                use_s3=(req.upload_method == "s3"), owner=user,
            )

        # 3. Build payload
        payload: Dict[str, Any] = {
            "model": target_model,
            "prompt": prompt,
        }
        if req.duration is not None:
            payload["duration"] = req.duration
        if req.resolution:
            payload["resolution"] = req.resolution
        if req.aspect_ratio:
            payload["aspect_ratio"] = req.aspect_ratio
        if req.generate_audio is not None:
            payload["generate_audio"] = req.generate_audio

        generation_mode: str
        ignored: List[str] = []
        source_seconds = source.duration

        if req.use_real_continuation:
            # --- Real continuation: send entire video as reference ---
            if not supports_real_continuation(constraints):
                raise HTTPException(
                    400,
                    f"Model '{target_model}' does not support real video continuation. "
                    "Set use_real_continuation=false to use frame-based extension instead.",
                )

            # Without the task, models that know it treat the video as a mere
            # reference and make a new one.
            as_task = "extend" in (constraints.get("supported_tasks") or [])
            if as_task:
                source_seconds = await _source_seconds(source, source_path)
                params, ignored = extend_parameters(target_model, constraints, req.model_dump(), source_seconds)
                refuse_unusable_images(target_model, constraints, len(refs))
                payload = {"model": target_model, "prompt": prompt, **params}

            # Upload source video to user's private S3 bucket and generate a presigned HTTPS URL for OpenRouter
            if as_task and needs_conversion(target_model):
                copy = exports.Copy(".mp4")
                video_url = await _upload_converted(target_model, source_path, copy)
            else:
                copy = exports.Copy(os.path.splitext(source_path)[1])
                video_url = await copy.upload(source_path)

            if not as_task:
                payload["input_video"] = {
                    "type": "video_url",
                    "video_url": {"url": video_url},
                }
            # OpenRouter allows multiple references, including video + images
            payload["input_references"] = [
                {
                    "type": "video_url",
                    "video_url": {"url": video_url},
                }
            ] + refs
            generation_mode = "extend_continuation"
            logger.info("Video extend: using real continuation for model %s", target_model)
        else:
            # --- Frame-based fallback: extract last frame ---
            if not is_ffmpeg_available():
                raise HTTPException(
                    500,
                    "FFmpeg is not installed on the server. Cannot extract video frames.",
                )

            last_frame_png = await extract_last_frame(source_path)
            frame_b64 = base64.b64encode(last_frame_png).decode("utf-8")
            frame_data_url = f"data:image/png;base64,{frame_b64}"

            # Preprocess the frame for the target model
            preprocessed = preprocess_reference_image(last_frame_png, constraints)
            if preprocessed is not last_frame_png:
                frame_b64 = base64.b64encode(preprocessed).decode("utf-8")
                frame_data_url = f"data:image/png;base64,{frame_b64}"

            payload["frame_images"] = [{
                "type": "image_url",
                "image_url": {"url": frame_data_url},
                "frame_type": "first_frame",
            }]
            generation_mode = "extend_frame"
            logger.info("Video extend: using last-frame fallback for model %s", target_model)
            if refs:
                payload["input_references"] = refs

        # Validate payload params
        payload = validate_payload_params(payload, constraints)
        await _approve_video_cost(payload, constraints, source_seconds)

        # 4. Send to OpenRouter
        async with httpx.AsyncClient(timeout=180, follow_redirects=True) as client:
            order = submit(
                client, "https://openrouter.ai/api/v1/videos", payload=payload, headers=headers,
                source="OpenRouter API", ok=(200, 202),
            )
            resp = await (copy.send(order) if copy else order)

            data = resp.json()
            url_data = data.get("data", [{}])[0].get("url")
            polling_url = data.get("polling_url")
            job_id = data.get("id")
            if copy and url_data and not polling_url:
                copy.keep = False  # the result is here already

            media_id = f"stv_{uuid.uuid4().hex[:12]}"
            filename = f"{media_id}.mp4"

            new_media = StudioMedia(
                id=media_id,
                filename=filename,
                media_type="video",
                prompt=req.prompt,
                model=target_model,
                owner=user,
                job_id=polling_url or job_id,
                job_status="pending" if polling_url else "completed",
                source_media_id=f"{req.source_video_id}:concat" if req.concatenate else req.source_video_id,
                generation_mode=generation_mode,
                # What was ordered, until the finished file says how long it is.
                duration=payload.get("duration"),
            )

            if url_data:
                filepath = os.path.join(STUDIO_MEDIA_DIR, filename)
                req_headers = headers if "openrouter.ai" in url_data else None
                vid_resp = await client.get(url_data, headers=req_headers)
                vid_resp.raise_for_status()
                with open(filepath, "wb") as f:
                    f.write(vid_resp.content)
                new_media.file_size = os.path.getsize(filepath)

                # Concatenate if requested and sync-completed
                joined = req.use_real_continuation and is_ffmpeg_available() and already_joined(
                    (await get_video_info(filepath)).get("duration"), source_seconds, new_media.duration)
                if req.concatenate and not joined:
                    try:
                        concat_id = f"stv_{uuid.uuid4().hex[:12]}"
                        concat_filename = f"{concat_id}.mp4"
                        concat_path = os.path.join(STUDIO_MEDIA_DIR, concat_filename)
                        await concatenate_videos(source_path, filepath, concat_path)

                        concat_info = await get_video_info(concat_path) if is_ffmpeg_available() else {}
                        new_media.id = concat_id
                        new_media.filename = concat_filename
                        new_media.file_size = os.path.getsize(concat_path)
                        new_media.duration = concat_info.get("duration")
                        new_media.width = concat_info.get("width")
                        new_media.height = concat_info.get("height")
                        new_media.fps = concat_info.get("fps")
                        # Clean up the un-concatenated segment
                        os.remove(filepath)
                        logger.info("Concatenated extended video: %s", concat_filename)
                    except Exception as e:
                        logger.warning("Concatenation failed, keeping segment only: %s", e)

            _list_sources(new_media, _photo_source_ids(db, req, user))
            if copy and polling_url:
                new_media.export_upload = copy.name  # finalize_video_job deletes it
            stamp(new_media)
            db.add(new_media)
            db.commit()

            result = _media_to_dict(new_media)
            result["concatenated"] = req.concatenate
            result["continuation_mode"] = generation_mode
            result["ignored_parameters"] = ignored
            return result
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Video extension failed")
        raise HTTPException(500, str(e))
    finally:
        db.close()
        if copy:
            await copy.close()


# ---------------------------------------------------------------------------
# Video Editing
# ---------------------------------------------------------------------------

@router.post("/api/studio/edit-video")
async def edit_video(request: Request, req: VideoEditRequest):
    """Edit an existing video using AI (e.g. Runway Aleph 2.0).

    Sends the source video and a text prompt describing the desired changes
    to a video-editing model.  The original video is preserved; the edited
    result is stored as a new StudioMedia entry.
    """
    user = require_studio_privilege(request)
    return await _paid(
        user, "edit_video", req, lambda: _edit_video(user, req),
    )


async def _edit_video(user, req: VideoEditRequest):
    from routes.studio import studio_exports as exports
    db = SessionLocal()
    copy = None  # of the source in the storage
    try:
        # 1. Load source video
        source, source_path = _source_video(db, req.source_video_id, user)

        # 2. Resolve model & constraints
        api_key = get_openrouter_api_key(db)
        if not api_key:
            raise StudioError(400, "OpenRouter API key not configured.", "not_configured")

        settings = load_settings()
        target_model = req.model or get_user_setting(
            "studio_openrouter_video_model", user,
            settings.get("studio_openrouter_video_model", ""),
        )
        if not target_model:
            raise HTTPException(400, "No video model specified.")
        if is_local_model_id(target_model):
            raise HTTPException(400, "Local video models can't extend or edit videos; pick an OpenRouter model.")

        constraints = await get_model_constraints(target_model)

        if not supports_video_editing(constraints):
            raise HTTPException(
                400,
                f"Model '{target_model}' does not support video editing. "
                "Use a video editing model like 'runway/aleph-2'.",
            )
        source_seconds = await _source_seconds(source, source_path)
        edit_params, ignored = edit_parameters(target_model, constraints, req.model_dump(), source_seconds)
        refuse_unusable_images(target_model, constraints, len(req.character_ids or []) + len([
            r for r in req.media_references or [] if r.id and r.role == MediaReferenceRole.REFERENCE]))

        headers = {
            "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": STUDIO_REFERER,
            "X-OpenRouter-Title": "Odysseus Studio",
        }

        refs = []
        if req.media_references:
            for m_ref in req.media_references:
                if m_ref.id and m_ref.role == MediaReferenceRole.REFERENCE:
                    url = await _get_preprocessed_s3_url(m_ref.id, constraints, expiration=1800, owner=user)
                    refs.append({
                        "type": "image_url",
                        "image_url": {"url": url}
                    })

        prompt = req.prompt
        if req.character_ids:
            prompt = await _apply_character_references(
                prompt, req.character_ids, db, refs,
                req.character_prompt_suffix, req.character_mapping_template,
                use_s3=(req.upload_method == "s3"), owner=user,
            )

        # 3. Build payload — upload source video to S3 and generate Presigned URL
        # The link has to last until the provider starts on the job.
        if needs_conversion(target_model):
            copy = exports.Copy(".mp4")
            video_url = await _upload_converted(target_model, source_path, copy)
        else:
            copy = exports.Copy(os.path.splitext(source_path)[1])
            video_url = await copy.upload(source_path)

        payload: Dict[str, Any] = {
            "model": target_model,
            "prompt": prompt,
            # Models that know the task take the source from input_references;
            # the older ones got it here as well.
            **({} if "task" in edit_params else {
                "input_video": {"type": "video_url", "video_url": {"url": video_url}},
            }),
            "input_references": [
                {
                    "type": "video_url",
                    "video_url": {"url": video_url},
                }
            ] + refs,
        }
        payload.update(edit_params)

        payload = validate_payload_params(payload, constraints)
        await _approve_video_cost(payload, constraints, source_seconds)

        # 4. Send to OpenRouter
        async with httpx.AsyncClient(timeout=180, follow_redirects=True) as client:
            order = submit(
                client, "https://openrouter.ai/api/v1/videos", payload=payload, headers=headers,
                source="OpenRouter API", ok=(200, 202),
            )
            resp = await (copy.send(order) if copy else order)

            data = resp.json()
            url_data = data.get("data", [{}])[0].get("url")
            polling_url = data.get("polling_url")
            job_id = data.get("id")
            if copy and url_data and not polling_url:
                copy.keep = False  # the result is here already

            media_id = f"stv_{uuid.uuid4().hex[:12]}"
            filename = f"{media_id}.mp4"

            new_media = StudioMedia(
                id=media_id,
                filename=filename,
                media_type="video",
                prompt=req.prompt,
                model=target_model,
                owner=user,
                job_id=polling_url or job_id,
                job_status="pending" if polling_url else "completed",
                source_media_id=req.source_video_id,
                generation_mode="edit",
            )

            if url_data:
                filepath = os.path.join(STUDIO_MEDIA_DIR, filename)
                req_headers = headers if "openrouter.ai" in url_data else None
                vid_resp = await client.get(url_data, headers=req_headers)
                vid_resp.raise_for_status()
                with open(filepath, "wb") as f:
                    f.write(vid_resp.content)
                new_media.file_size = os.path.getsize(filepath)

                if is_ffmpeg_available():
                    try:
                        info = await get_video_info(filepath)
                        new_media.duration = info.get("duration")
                        new_media.width = info.get("width")
                        new_media.height = info.get("height")
                        new_media.fps = info.get("fps")
                    except Exception:
                        pass

            _list_sources(new_media, _photo_source_ids(db, req, user))
            if copy and polling_url:
                new_media.export_upload = copy.name  # finalize_video_job deletes it
            stamp(new_media)
            db.add(new_media)
            db.commit()
            return {**_media_to_dict(new_media), "ignored_parameters": ignored}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Video editing failed")
        raise HTTPException(500, str(e))
    finally:
        db.close()
        if copy:
            await copy.close()


async def _upload_converted(model: str, source_path: str, copy) -> str:
    """Upload a copy of the video in the format the model insists on."""
    import tempfile
    from routes.studio.studio_ffmpeg import _run_ffmpeg

    if not is_ffmpeg_available():
        raise StudioError(503, "FFmpeg is not installed on the server; this model needs a converted video.", "not_configured")
    command = conversion_command(model, await get_video_info(source_path), source_path, "")
    with tempfile.TemporaryDirectory(prefix="studio_edit_") as folder:
        converted = os.path.join(folder, "source.mp4")
        code, log = await _run_ffmpeg([*command[:-1], converted], timeout=600)
        if code != 0:
            logger.warning("Converting %s for editing failed: %s", source_path, log[-2000:])
            raise StudioError(422, "The source video could not be converted for this model.", "invalid_request")
        return await copy.upload(converted)


# ---------------------------------------------------------------------------
# Studio Characters (Consistent Characters)
# ---------------------------------------------------------------------------

class CreateCharacterRequest(BaseModel):
    name: str


def character_to_dict(c: StudioCharacter) -> Dict[str, Any]:
    return {
        "id": c.id,
        "name": c.name,
        "images": json.loads(c.images_json) if c.images_json else [],
        "has_voice": bool(c.voice_file),
        "voice_enabled": bool(c.voice_file and c.voice_enabled),
        "voice_seconds": c.voice_seconds if c.voice_file else None,
    }


@router.post("/api/studio/characters")
async def create_character(req: CreateCharacterRequest, request: Request):
    user_id = require_studio_privilege(request)
    char_id = f"char_{uuid.uuid4().hex[:12]}"
    
    char_dir = os.path.join(STUDIO_CHARACTERS_DIR, char_id)
    os.makedirs(char_dir, exist_ok=True)
    
    db = SessionLocal()
    try:
        new_char = StudioCharacter(
            id=char_id,
            owner_id=user_id,
            name=req.name,
            images_json="[]"
        )
        db.add(new_char)
        db.commit()
        db.refresh(new_char)
        return character_to_dict(new_char)
    finally:
        db.close()

@router.get("/api/studio/characters")
def get_characters(request: Request):
    user_id = require_studio_privilege(request)
    db = SessionLocal()
    try:
        chars = db.query(StudioCharacter).filter(StudioCharacter.owner_id == user_id).all()
        return [character_to_dict(c) for c in chars]
    finally:
        db.close()

@router.post("/api/studio/characters/{char_id}/images")
async def upload_character_image(char_id: str, request: Request, file: UploadFile = File(...)):
    user_id = require_studio_privilege(request)
    db = SessionLocal()
    try:
        char = db.query(StudioCharacter).filter(
            StudioCharacter.id == char_id,
            StudioCharacter.owner_id == user_id
        ).first()
        if not char:
            raise HTTPException(status_code=404, detail="Character not found")
            
        ext = file.filename.split('.')[-1].lower() if file.filename else "jpg"
        if ext not in ["jpg", "jpeg", "png", "webp"]:
            raise HTTPException(status_code=400, detail="Invalid image extension")
            
        filename = f"{uuid.uuid4().hex[:8]}.{ext}"
        char_dir = os.path.join(STUDIO_CHARACTERS_DIR, char_id)
        os.makedirs(char_dir, exist_ok=True)
        filepath = os.path.join(char_dir, filename)
        
        file_bytes = await read_upload_limited(file, 10_000_000) # 10MB limit
        with open(filepath, "wb") as f:
            f.write(file_bytes)
            
        import json
        images = json.loads(char.images_json) if char.images_json else []
        images.append(filename)
        char.images_json = json.dumps(images)
        db.commit()
        
        return {"filename": filename}
    finally:
        db.close()

@router.delete("/api/studio/characters/{char_id}/images/{filename}")
async def delete_character_image(char_id: str, filename: str, request: Request):
    user_id = require_studio_privilege(request)
    db = SessionLocal()
    try:
        char = db.query(StudioCharacter).filter(
            StudioCharacter.id == char_id,
            StudioCharacter.owner_id == user_id
        ).first()
        if not char:
            raise HTTPException(status_code=404, detail="Character not found")
            
        import json
        images = json.loads(char.images_json) if char.images_json else []
        if filename in images:
            images.remove(filename)
            char.images_json = json.dumps(images)
            db.commit()
            
            filepath = os.path.join(STUDIO_CHARACTERS_DIR, char_id, filename)
            if os.path.exists(filepath):
                os.remove(filepath)
                
        return {"status": "ok"}
    finally:
        db.close()

@router.delete("/api/studio/characters/{char_id}")
async def delete_character(char_id: str, request: Request):
    user_id = require_studio_privilege(request)
    db = SessionLocal()
    try:
        char = db.query(StudioCharacter).filter(
            StudioCharacter.id == char_id,
            StudioCharacter.owner_id == user_id
        ).first()
        if not char:
            raise HTTPException(status_code=404, detail="Character not found")
            
        db.delete(char)
        db.commit()
        
        import shutil
        char_dir = os.path.join(STUDIO_CHARACTERS_DIR, char_id)
        if os.path.exists(char_dir):
            shutil.rmtree(char_dir)
            
        return {"status": "ok"}
    finally:
        db.close()

@router.get("/api/studio/characters/{char_id}/images/{filename}")
def get_character_image(char_id: str, filename: str, request: Request):
    """Serve a character image directly.

    This route only checked the *privilege*, not ownership — every other
    character route filters on owner_id, so anyone who knew a char_id could
    read another user's reference faces. Both path segments are also joined
    onto a directory, so they are constrained to bare names and the result is
    verified to stay inside STUDIO_CHARACTERS_DIR.
    """
    user_id = require_studio_privilege(request)

    if os.path.basename(char_id) != char_id or os.path.basename(filename) != filename \
            or char_id in (".", "..") or filename in (".", ".."):
        raise HTTPException(status_code=404, detail="Image not found")

    db = SessionLocal()
    try:
        char = db.query(StudioCharacter).filter(
            StudioCharacter.id == char_id,
            StudioCharacter.owner_id == user_id,
        ).first()
        if not char:
            raise HTTPException(status_code=404, detail="Image not found")

        import json
        images = json.loads(char.images_json) if char.images_json else []
        if filename not in images:
            raise HTTPException(status_code=404, detail="Image not found")
    finally:
        db.close()

    filepath = os.path.join(STUDIO_CHARACTERS_DIR, char_id, filename)
    if not os.path.isfile(filepath) or not _path_inside(STUDIO_CHARACTERS_DIR, filepath):
        raise HTTPException(status_code=404, detail="Image not found")
    return FileResponse(filepath)


@router.post("/api/studio/magic-prompt")
async def generate_magic_prompt(request: Request, req: MagicPromptRequest):
    user = require_studio_privilege(request)
    db = SessionLocal()
    try:
        api_key = get_openrouter_api_key(db)
        if not api_key:
            raise StudioError(400, "OpenRouter API key not configured. Add OpenRouter in Settings -> Models.", "not_configured")
            
        sys_prompt = req.system_prompt or "You are an expert prompt engineer for AI video and image generators. Enhance the user's short prompt into a highly detailed, descriptive prompt suitable for Midjourney or Sora. Output ONLY the enhanced prompt, nothing else."
        
        messages = [
            {"role": "system", "content": sys_prompt}
        ]
        
        user_content = [{"type": "text", "text": req.prompt}]
        
        if req.media_id:
            path = _resolve_media_path(req.media_id, user)
            mime_type, _ = mimetypes.guess_type(path)
            if mime_type and mime_type.startswith("video"):
                if is_ffmpeg_available():
                    try:
                        frame_bytes = await extract_last_frame(path)
                        b64_str = base64.b64encode(frame_bytes).decode('utf-8')
                        user_content.append({
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{b64_str}"}
                        })
                    except Exception as e:
                        logger.warning(f"Failed to extract frame for magic prompt: {e}")
            else:
                user_content.append({
                    "type": "image_url",
                    "image_url": {"url": _get_base64_data_url(req.media_id, user)}
                })
                
        messages.append({"role": "user", "content": user_content})
        
        payload = {
            "model": req.model or STUDIO_MAGIC_PROMPT_MODEL,
            "messages": messages,
            "max_tokens": 1000
        }
        
        headers = {
            "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": STUDIO_REFERER,
            "X-OpenRouter-Title": "Odysseus Studio"
        }
        
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post("https://openrouter.ai/api/v1/chat/completions", json=payload, headers=headers)
            if resp.status_code != 200:
                raise HTTPException(500, f"OpenRouter API error: {resp.text}")
                
            data = resp.json()
            enhanced = data["choices"][0]["message"]["content"].strip()
            
            return {"enhanced_prompt": enhanced}
            
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Magic prompt failed")
        raise HTTPException(500, str(e))
    finally:
        db.close()


# These register themselves on this router.
import routes.studio.studio_audio  # noqa: E402,F401
import routes.studio.studio_clips  # noqa: E402,F401
import routes.studio.studio_image_ops  # noqa: E402,F401
import routes.studio.studio_compose  # noqa: E402,F401
import routes.studio.studio_import  # noqa: E402,F401
import routes.studio.studio_voices  # noqa: E402,F401
import routes.studio.studio_upscale  # noqa: E402,F401
import routes.studio.studio_exports  # noqa: E402,F401
