"""Scaling an own video up with FLUX Video Upscale through OpenRouter.

The order takes the same way as editing a video: stored under its request id,
held against max_cost_usd, sent once and polled by studio_routes. What the
model is, takes and costs comes from the catalogue. From OpenRouter's video
generation guide (read 2026-12-29): the source is one ``video_url`` entry in
``input_references`` behind a public https link, ``upscale_factor`` and
``creativity`` are top-level fields. It says nothing about the longest source,
about its sound or about the format of the result, so the sound is put back
and the file checked here.
"""
from __future__ import annotations

import json
import logging
import math
import os
import uuid
from typing import Any, Dict, Literal, Optional

import httpx
from fastapi import HTTPException, Request

import routes.studio.studio_exports as exports
import routes.studio.studio_ffmpeg as ff
import routes.studio.studio_routes as studio
from core.database import StudioMedia
from routes.studio.studio_helpers import _media_to_dict, require_studio_privilege
from routes.studio.studio_preprocess import input_modality
from routes.studio.studio_requests import PaidRequest, StudioError, approve_cost, stamp, submit

logger = logging.getLogger(__name__)

MODEL = "black-forest-labs/flux-video-upscale"
UPSCALE_MODE = "upscale"  # generation_mode of the results
RESOLUTIONS = {"1080p": 1080, "2K": 1440, "4K": 2160}  # the shorter side
CREATIVITY = 0  # precise: keeps what is there, and is the cheaper one
MAX_FACTOR = 3  # what precise mode takes
MAX_SECONDS = 300  # ours, as long as the catalogue names no limit
_PRICE_SKU = "cents_per_megapixel_second_precise"
_SYNC_TOLERANCE = 0.1  # seconds the picture may differ before the sound is off
_MUTE_DB = -60.0  # a track whose loudest sample is below this cannot be heard
_MAX_LEVEL = 52
# What H.264 level 5.2 allows for one picture (e.g. 4096x2304) and per second.
_MAX_MACROBLOCKS, _MAX_MACROBLOCK_RATE = 36864, 2_073_600


class VideoUpscaleRequest(PaidRequest):
    source_video_id: str
    resolution: Literal["1080p", "2K", "4K"] = "1080p"
    hidden: bool = False


def _refuse(reason: str) -> StudioError:
    return StudioError(422, reason, "invalid_request")


async def _source(db, media_id: str, user) -> tuple:
    """``(media, path, info)`` of an own finished video."""
    media, path = studio._source_video(db, media_id, user)
    if not ff.is_ffmpeg_available():
        raise StudioError(503, "FFmpeg is not installed on the server.", "not_configured")
    info = await ff.get_video_info(path)
    # For the price the longer of picture and file: a ceiling must not be short.
    info["billed"] = max(info.get("duration") or 0, info.get("video_duration") or 0)
    info["duration"] = info.get("video_duration") or info.get("duration")
    if not (info.get("duration") and info.get("width") and info.get("height")):
        raise _refuse("The source video cannot be read.")
    return media, path, info


def _max_seconds(constraints: Dict[str, Any]) -> float:
    published = (input_modality(constraints, "video") or {}).get("max_duration_seconds")
    return float(published["value"]) if isinstance(published, dict) and published.get("value") else MAX_SECONDS


def _plan(constraints: Dict[str, Any], info: Dict[str, Any], resolution: str) -> Dict[str, Any]:
    """Factor and size of the result, or why this cannot be ordered."""
    if resolution not in RESOLUTIONS:
        raise _refuse(f"resolution is one of {', '.join(RESOLUTIONS)}.")
    width, height = info["width"], info["height"]
    target, short = RESOLUTIONS[resolution], min(width, height)
    if short >= target:
        raise _refuse(f"The source is {width}x{height}, already {resolution} or larger.")
    # Rounded up, or the result would come out a pixel short.
    factor = math.ceil(target / short * 10000) / 10000
    if factor > MAX_FACTOR:
        raise _refuse(f"{resolution} is more than {MAX_FACTOR} times {width}x{height}.")
    size = {"width": round(width * factor), "height": round(height * factor)}
    # Wide or very fast films in 4K: paid for, and then no phone takes the file.
    blocks, fps = math.ceil(size["width"] / 16) * math.ceil(size["height"] / 16), info.get("average_fps") or 0
    if blocks > _MAX_MACROBLOCKS or blocks * fps > _MAX_MACROBLOCK_RATE:
        raise _refuse(f"{resolution} would be {size['width']}x{size['height']}"
                      f"{f' at {fps:.0f} frames per second' if fps else ''}, too much for the Photos app.")
    most = _max_seconds(constraints)
    if info["duration"] > most + 0.2:
        raise _refuse(f"Videos of up to {most:g} s can be upscaled; this one has {info['duration']:.1f} s.")
    return {"factor": factor, **size}


def _cost(constraints: Dict[str, Any], plan: Dict[str, Any], seconds: float) -> Dict[str, Any]:
    """The catalogue price for the pixels of the result, seconds rounded up."""
    try:
        cents = float((constraints.get("pricing_skus") or {})[_PRICE_SKU])
    except (KeyError, TypeError, ValueError):
        return {"usd": None, "basis": "no price per megapixel and second published", "sku": None}
    megapixels = plan["width"] * plan["height"] / 1_000_000
    usd = math.ceil(cents * megapixels * math.ceil(seconds) * 100) / 10000
    return {"usd": usd, "basis": "megapixels of the result times whole seconds", "sku": _PRICE_SKU}


async def _constraints() -> Dict[str, Any]:
    constraints = await studio.get_model_constraints(MODEL)
    if not constraints:
        raise StudioError(503, "OpenRouter does not list the upscaling model right now.", "provider_unavailable")
    return constraints


async def feature() -> Optional[Dict[str, Any]]:
    """For /api/studio/models: None when this server cannot do it."""
    if not ff.is_ffmpeg_available() or not all(os.environ.get(f"S3_{name}") for name in (
            "ENDPOINT_URL", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "BUCKET_NAME")):
        return None
    db = studio.SessionLocal()
    try:
        if not studio.get_openrouter_api_key(db):
            return None
    finally:
        db.close()
    constraints = await studio.get_model_constraints(MODEL)
    if not constraints:
        return None
    return {
        "available": True, "model": MODEL, "model_name": constraints.get("name") or MODEL,
        "resolutions": list(RESOLUTIONS), "max_factor": MAX_FACTOR,
        "max_seconds": _max_seconds(constraints),
    }


async def estimate(user, source_video_id: str, resolution: Optional[str]) -> Dict[str, Any]:
    """For estimate-cost."""
    constraints = await _constraints()
    db = studio.SessionLocal()
    try:
        _, _, info = await _source(db, source_video_id, user)
    finally:
        db.close()
    plan = _plan(constraints, info, resolution or "1080p")
    return {
        **_cost(constraints, plan, info["billed"]),
        "model": MODEL, "duration": info["duration"], "currency": "USD",
    }


@studio.router.post("/api/studio/upscale-video")
async def upscale_video(request: Request, req: VideoUpscaleRequest):
    """Scale an own video up. The result is a new video with the same sound;
    poll GET /api/studio/jobs/{id}."""
    user = require_studio_privilege(request)
    return await studio._paid(user, "upscale_video", req, lambda: _upscale(user, req))


async def _upscale(user, req: VideoUpscaleRequest) -> Dict[str, Any]:
    db = studio.SessionLocal()
    copy = None  # of the source in the storage
    try:
        source, source_path, info = await _source(db, req.source_video_id, user)
        api_key = studio.get_openrouter_api_key(db)
        if not api_key:
            raise StudioError(400, "OpenRouter API key not configured.", "not_configured")
        constraints = await _constraints()
        plan = _plan(constraints, info, req.resolution)

        async def _ceiling():
            return _cost(constraints, plan, info["billed"])
        # Before the upload: a refused order leaves nothing behind.
        await approve_cost(_ceiling)

        copy = exports.Copy(os.path.splitext(source_path)[1])
        video_url = await copy.upload(source_path)
        payload = {
            "model": MODEL,
            # The guide needs none, the model's own page lists one.
            "prompt": "Upscale this clip.",
            "input_references": [{"type": "video_url", "video_url": {"url": video_url}}],
            "upscale_factor": plan["factor"],
            "creativity": CREATIVITY,
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": studio.STUDIO_REFERER,
            "X-OpenRouter-Title": "Odysseus Studio",
        }
        async with httpx.AsyncClient(timeout=180, follow_redirects=True) as client:
            resp = await copy.send(submit(
                client, "https://openrouter.ai/api/v1/videos", payload=payload, headers=headers,
                source="OpenRouter API", ok=(200, 202),
            ))
        data = resp.json()
        # Without the link, the documented address: the video is paid for.
        polling = data.get("polling_url") or (data.get("id") and f"/api/v1/videos/{data['id']}")
        media_id = f"stv_{uuid.uuid4().hex[:12]}"
        media = StudioMedia(
            id=media_id, filename=f"{media_id}.mp4", media_type="video", prompt=source.prompt or "",
            model=MODEL, owner=user, job_id=polling, job_status="pending",
            source_media_id=req.source_video_id, generation_mode=UPSCALE_MODE, hidden=req.hidden,
            # What was ordered, until the finished file says how large it is.
            duration=info["duration"], width=plan["width"], height=plan["height"],
        )
        media.source_media_ids = json.dumps([req.source_video_id])
        if polling:
            media.export_upload = copy.name  # finalize_video_job deletes it
        stamp(media)
        db.add(media)
        db.commit()
        return _media_to_dict(media)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Video upscaling failed")
        raise HTTPException(500, str(e))
    finally:
        db.close()
        if copy:
            await copy.close()


def _photos_command(info: Dict[str, Any], source: str, output: str) -> Optional[list]:
    """What makes *source* fit the Photos app, or None when it already does."""
    codec, level = info.get("codec"), info.get("level") or 0
    pixels = info.get("pix_fmt")
    plain = pixels in ("yuv420p", "yuvj420p")
    deep = plain or pixels == "yuv420p10le"  # iPhones take ten bits in HEVC only
    if codec == "h264" and plain and 0 < level <= _MAX_LEVEL:
        return None
    if codec == "hevc" and deep and info.get("codec_tag") == "hvc1":
        return None
    picture = (["copy", "-tag:v", "hvc1"] if codec == "hevc" and deep
               else ["libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p"])
    return ["ffmpeg", "-nostdin", "-y", *ff.INPUT_GUARD, "-i", source, "-map", "0:v:0", "-map", "0:a?",
            "-c:v", *picture, "-c:a", "copy", "-movflags", "+faststart", "-f", "mp4", output]


async def _rewrite(command: list) -> None:
    """Run *command* and put its output where its first input was."""
    source, output = command[command.index("-i") + 1], command[-1]
    try:
        code, log = await ff._run_ffmpeg(command, timeout=1800)
        if code != 0:
            raise RuntimeError(log[-500:])
        os.replace(output, source)
    finally:
        if os.path.exists(output):
            os.remove(output)


async def _mute(path: str) -> Optional[bool]:
    """Whether the sound of a file cannot be heard; None when it has none or it
    cannot be measured."""
    peak = await ff.get_peak_volume(path)
    return None if peak is None else peak <= _MUTE_DB


async def finish(path: str, source_path: Optional[str]) -> Optional[str]:
    """Make the delivered file at *path* fit for keeping: a format the Photos
    app takes, and the sound of the source if it came without or mute. Returns a note
    for the media item when something of this did not work: the video is paid
    for and stays either way."""
    if not ff.is_ffmpeg_available():
        return "FFmpeg is missing: the video is as delivered, possibly without sound."
    notes = []
    result = await ff.get_video_info(path)
    command = _photos_command(result, path, f"{path}.fit.mp4")
    if command:
        try:
            await _rewrite(command)
        except Exception as e:
            logger.warning("Converting %s failed: %s", path, e)
            notes.append("The video could not be converted for the Photos app.")

    there = bool(source_path) and os.path.isfile(source_path)
    if result.get("has_audio") and not (there and await _mute(path) and await _mute(source_path) is False):
        return " ".join(notes) or None
    source = await ff.get_video_info(source_path) if there else {}
    if not source:
        notes.append("The source video is gone, so its sound could not be added.")
    elif source.get("has_audio"):
        # Copied as it is where an iPhone plays it, so it stays exactly the same.
        sound = ["copy"] if source.get("audio_codec") in ("aac", "alac", "mp3") else ["aac", "-b:a", "192k"]
        try:
            await _rewrite([
                "ffmpeg", "-nostdin", "-y", *ff.INPUT_GUARD, "-i", path, *ff.INPUT_GUARD, "-i", source_path,
                "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", *sound,
                "-movflags", "+faststart", "-f", "mp4", f"{path}.sound.mp4",
            ])
        except Exception as e:
            logger.warning("Adding the sound to %s failed: %s", path, e)
            notes.append("The sound of the source could not be added.")
        before = source.get("video_duration") or source.get("duration")
        after = result.get("video_duration") or result.get("duration")
        if before and after and abs(before - after) > _SYNC_TOLERANCE:
            notes.append(f"The picture is {after:.1f} s long, the source {before:.1f} s: the sound may be off.")
    return " ".join(notes) or None
