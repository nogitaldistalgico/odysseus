"""Joining clips, laying sound under them, and stills from a video.

Everything here runs on this server with ffmpeg and costs nothing, so there is
no spending guard; a client_request_id still keeps a repeat from rendering the
same film twice.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import uuid
from typing import Any, ClassVar, Dict, List, Optional

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

import routes.studio.studio_ffmpeg as ff
import routes.studio.studio_routes as studio
from core.database import StudioMedia
from routes.studio.studio_helpers import _media_to_dict, require_studio_privilege
from routes.studio.studio_requests import PaidRequest, StudioError, approve_cost, stamp

logger = logging.getLogger(__name__)

RENDER_MODE = "concat"  # generation_mode of films made here
MAX_CLIPS = 30
MAX_FILM_SECONDS = 1800
MAX_FRAMES = 24

# One film at a time; ffmpeg takes every core it can get.
_render_slot = asyncio.Semaphore(1)
_still_slot = asyncio.Semaphore(2)  # must not wait behind a long film


class ConcatRequest(PaidRequest):
    clip_ids: List[str] = Field(min_length=1, max_length=MAX_CLIPS)
    # An upload or a Studio item with sound; cut or left to end with the film.
    audio_id: Optional[str] = None
    audio_volume: float = Field(default=1.0, ge=0, le=2)
    clip_volume: float = Field(default=1.0, ge=0, le=2)  # 0 mutes the clips
    audio_fade_out: float = Field(default=0.0, ge=0, le=30)
    wait: ClassVar[bool] = False


class FramesRequest(BaseModel):
    source_id: str
    times: Optional[List[float]] = Field(default=None, min_length=1, max_length=MAX_FRAMES)
    count: int = Field(default=6, ge=1, le=MAX_FRAMES)  # spread evenly when no times are given


def _own_video(db, media_id: str, user) -> tuple:
    m = db.query(StudioMedia).filter(StudioMedia.id == media_id, StudioMedia.is_active == True).first()  # noqa: E712
    if m is None or (m.owner and m.owner != user):
        raise StudioError(404, f"Video {media_id} not found", "invalid_request")
    if m.media_type != "video":
        raise StudioError(400, f"{media_id} is not a video", "invalid_request")
    if m.job_status != "completed":
        raise StudioError(400, f"Video {media_id} is not ready", "invalid_request")
    path = os.path.join(studio.STUDIO_MEDIA_DIR, m.filename)
    if not os.path.isfile(path):
        raise StudioError(404, f"The file of video {media_id} is missing", "invalid_request")
    return m, path


def _need_ffmpeg() -> None:
    if not ff.is_ffmpeg_available():
        raise StudioError(503, "FFmpeg is not installed on the server.", "not_configured")


def concat_command(clips: List[Dict[str, Any]], output: str, *, audio: Optional[str] = None,
                   audio_volume: float = 1.0, clip_volume: float = 1.0, fade_out: float = 0.0) -> List[str]:
    """The ffmpeg call for *clips*: dicts with path, width, height, fps,
    duration and has_audio. The first clip sets the frame."""
    width, height = (int(clips[0][side]) // 2 * 2 for side in ("width", "height"))  # H.264 needs even sides
    fps = min(60.0, clips[0].get("fps") or 30)
    total = sum(c["duration"] for c in clips)
    with_sound = clip_volume > 0 and any(c.get("has_audio") for c in clips)

    command = ["ffmpeg", "-nostdin", "-y"]
    for path in [c["path"] for c in clips] + ([audio] if audio else []):
        command += [*ff.INPUT_GUARD, "-i", path]

    graph, joined = [], ""
    for i, clip in enumerate(clips):
        graph.append(
            f"[{i}:v:0]scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps:g},format=yuv420p,setpts=PTS-STARTPTS[v{i}]"
        )
        joined += f"[v{i}]"
        if with_sound:
            # Exactly as long as its picture, or every later clip would drift.
            seconds = f"{clip['duration']:.3f}"
            length = f"atrim=duration={seconds},asetpts=PTS-STARTPTS"
            sound = "aformat=sample_rates=48000:channel_layouts=stereo"
            graph.append(
                f"[{i}:a:0]{sound},apad=whole_dur={seconds},{length}[a{i}]" if clip.get("has_audio")
                else f"anullsrc=r=48000:cl=stereo:d={seconds},{length}[a{i}]"
            )
            joined += f"[a{i}]"
    graph.append(f"{joined}concat=n={len(clips)}:v=1:a={int(with_sound)}[outv]" + ("[clips]" if with_sound else ""))

    sound_out = None
    if with_sound:
        graph.append(f"[clips]volume={clip_volume:g}[clipsound]")
        sound_out = "[clipsound]"
    if audio:
        fade = f",afade=t=out:st={max(0.0, total - fade_out):.3f}:d={fade_out:g}" if fade_out else ""
        graph.append(
            f"[{len(clips)}:a:0]aformat=sample_rates=48000:channel_layouts=stereo,volume={audio_volume:g},"
            f"apad=whole_dur={total:.3f},atrim=duration={total:.3f}{fade}[music]"
        )
        if with_sound:
            graph.append("[clipsound][music]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95:level=false[mix]")
        sound_out = "[mix]" if with_sound else "[music]"

    command += ["-filter_complex", ";".join(graph), "-map", "[outv]"]
    if sound_out:
        command += ["-map", sound_out, "-c:a", "aac", "-b:a", "192k"]
    return command + [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", output,
    ]


@studio.router.post("/api/studio/concat")
async def concat(request: Request, req: ConcatRequest):
    """Join own videos in the given order. Answers at once with a pending
    video; poll GET /api/studio/jobs/{id}."""
    user = require_studio_privilege(request)
    return await studio._paid(user, "concat", req, lambda: _concat(user, req))


async def _concat(user, req: ConcatRequest) -> Dict[str, Any]:
    await approve_cost(studio._free_of_charge)
    _need_ffmpeg()
    db = studio.SessionLocal()
    try:
        found = [_own_video(db, clip_id, user) for clip_id in req.clip_ids]
        audio = studio._resolve_media_path(req.audio_id, user) if req.audio_id else None
        clips = []
        for (m, path) in found:
            info = await ff.get_video_info(path)
            if not (info.get("duration") and info.get("width") and info.get("height")):
                raise StudioError(422, f"Video {m.id} cannot be read", "invalid_request")
            # Sound may run on after the last picture.
            clips.append({**info, "path": path, "duration": info.get("video_duration") or info["duration"]})
        total = sum(c["duration"] for c in clips)
        if total > MAX_FILM_SECONDS:
            raise StudioError(422, f"The film would be longer than {MAX_FILM_SECONDS // 60} minutes.", "invalid_request")
        if audio and not (await ff.get_video_info(audio)).get("has_audio"):
            raise StudioError(422, "audio_id has no sound", "invalid_request")

        media_id = f"stv_{uuid.uuid4().hex[:12]}"
        media = StudioMedia(
            id=media_id, filename=f"{media_id}.mp4", media_type="video", prompt="", owner=user,
            job_status="pending", generation_mode=RENDER_MODE,
        )
        studio._set_sources(media, list(dict.fromkeys(m.id for m, _ in found)))
        stamp(media)
        db.add(media)
        db.commit()
        # Same rule as for photos: no await between the commit and this.
        task = asyncio.create_task(_render(media_id, clips, audio, req))
        studio._local_photo_jobs[media_id] = (task, None)
        return _media_to_dict(media)
    finally:
        db.close()


async def _render(media_id: str, clips: List[dict], audio: Optional[str], req: ConcatRequest) -> None:
    path = os.path.join(studio.STUDIO_MEDIA_DIR, f"{media_id}.mp4")
    # Rendered next to it, so a half-written film is never served.
    partial = f"{path}.part.mp4"
    try:
        error, info = None, {}
        try:
            async with _render_slot:
                code, log = await ff._run_ffmpeg(concat_command(
                    clips, partial, audio=audio, audio_volume=req.audio_volume,
                    clip_volume=req.clip_volume, fade_out=req.audio_fade_out,
                ), timeout=max(600.0, 20 * sum(c["duration"] for c in clips)))
            if code != 0:
                logger.warning("Joining %s failed: %s", media_id, log[-2000:])
                raise RuntimeError("FFmpeg could not join these clips.")
            os.replace(partial, path)
            info = await ff.get_video_info(path)
        except TimeoutError:
            error = "Joining these clips took too long."
        except Exception as e:
            error = str(e) or type(e).__name__
        await _save_film(media_id, path, error, info)
    finally:
        # Also when a deleted film cancels its task.
        studio._local_photo_jobs.pop(media_id, None)
        if os.path.exists(partial):
            os.remove(partial)


async def _save_film(media_id: str, path: str, error: Optional[str], info: dict) -> None:
    db = studio.SessionLocal()
    try:
        m = db.get(StudioMedia, media_id)
        if error is None:
            m.job_status, m.file_size = "completed", os.path.getsize(path)
            m.width, m.height = info.get("width"), info.get("height")
            m.duration, m.fps = info.get("duration"), info.get("fps")
        else:
            m.job_status, m.error, m.error_code = "failed", error[:2000], "local_failed"
        db.commit()
        if error is None:
            m.thumbnail = await studio._generate_thumbnail(m)
            db.commit()
    except Exception:
        logger.exception("Saving film %s failed", media_id)
    finally:
        db.close()


async def _still(path: str, at: float) -> bytes:
    # The last picture can lie earlier than the length says, with few frames
    # per second or sound that runs on.
    for earlier in (0.0, 0.25, 1.0, 3.0):
        try:
            data = await ff.extract_frame_at(path, max(0.0, at - earlier))
        except RuntimeError as e:
            logger.debug("No still at %s: %s", at, e)
            continue
        if data:
            return data
    raise HTTPException(500, f"No picture at {at:g} s")


def frame_times(duration: float, times: Optional[List[float]], count: int) -> List[float]:
    """Moments to look at, to the millisecond; nothing past the last picture."""
    last = max(0.0, duration - 0.1)
    if times is None:
        # The middle of each of *count* equal stretches.
        times = [duration * (i + 0.5) / count for i in range(count)]
    if any(not math.isfinite(t) or t < 0 for t in times):
        raise HTTPException(422, "times must be seconds from the start of the video")
    return sorted({round(min(t, last), 3) for t in times})


@studio.router.post("/api/studio/frames")
async def frames(request: Request, req: FramesRequest) -> Dict[str, Any]:
    """Stills of an own video at several moments, each an item of its own that
    can be loaded or used as a source but does not fill the library."""
    user = require_studio_privilege(request)
    _need_ffmpeg()
    db = studio.SessionLocal()
    try:
        video, path = _own_video(db, req.source_id, user)
        duration = (await ff.get_video_info(path)).get("duration")
        if not duration:
            raise HTTPException(422, "The length of the video cannot be read")
        result = []
        for at in frame_times(duration, req.times, req.count):
            # The same moment of the same video is one picture, however often it is asked for.
            frame_id = "st_" + hashlib.sha256(f"{video.id}@{at:.3f}".encode()).hexdigest()[:12]
            frame = db.get(StudioMedia, frame_id)
            target = os.path.join(studio.STUDIO_MEDIA_DIR, f"{frame_id}.png")
            if frame is None or not os.path.isfile(target):
                async with _still_slot:
                    data = await _still(path, at)
                with open(target, "wb") as f:
                    f.write(data)
            if frame is None:
                frame = db.merge(StudioMedia(
                    id=frame_id, filename=f"{frame_id}.png", media_type="photo", prompt="", owner=video.owner,
                    job_status="completed", generation_mode="frame", parent_media_id=video.id,
                    source_media_id=video.id, file_size=os.path.getsize(target),
                ))
                studio._set_image_size(frame, target)
                db.commit()
            result.append({"time": at, "media_id": frame_id, "url": f"/api/studio/media/{frame_id}.png"})
        return {"source_id": video.id, "duration": duration, "frames": result}
    finally:
        db.close()
