"""The voice of a character: a short recording that some video models imitate.

It is somebody's voice, so it is only ever handed to its owner, and leaves this
server only with an order that names it (voice_character_ids). The
provider takes it from a public address alone. It gets a signed link of half
an hour to a copy under a random name, which is deleted when the order is over
or failed. What a crash leaves behind, the background loop deletes.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
import uuid
import wave
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, Dict, List, NamedTuple

from fastapi import File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

import routes.studio.studio_ffmpeg as ff
import routes.studio.studio_routes as studio
import src.s3_utils as s3
from core.database import StudioCharacter, StudioMedia
from routes.studio.studio_helpers import require_studio_privilege
from routes.studio.studio_requests import StudioError
from src.upload_limits import read_upload_limited

logger = logging.getLogger(__name__)

MAX_BYTES = 15_000_000
MIN_SECONDS, MAX_SECONDS = 3.0, 15.0  # MAX also for all voices of one video
MAX_VOICES = 5
_ROUNDING = 0.05  # a recording of "15 seconds" is a few milliseconds longer
_LINK_SECONDS = 1800
_PREFIX = "studio_voices/"
_SWEEP_EVERY = 600.0


def _own_character(db, char_id: str, user) -> StudioCharacter:
    c = db.query(StudioCharacter).filter(StudioCharacter.id == char_id, StudioCharacter.owner_id == user).first()
    if c is None:
        raise HTTPException(404, "Character not found")
    return c


def _path(c: StudioCharacter) -> str:
    return os.path.join(studio.STUDIO_CHARACTERS_DIR, c.id, c.voice_file)


def _remove(path: str) -> None:
    if os.path.exists(path):
        os.remove(path)


async def _convert(data: bytes, target: str) -> float:
    """Write the sound of *data* as a plain WAV and return its length. Phones
    record M4A, which the providers do not take, and add where it was made."""
    with tempfile.TemporaryDirectory(prefix="studio_voice_") as folder:
        source = os.path.join(folder, "recording")
        with open(source, "wb") as f:
            f.write(data)
        info = await ff.get_video_info(source)
        seconds = info.get("duration")
        if not (info.get("has_audio") and seconds):
            raise HTTPException(422, "This is not a readable recording.")
        if not MIN_SECONDS - _ROUNDING <= seconds <= MAX_SECONDS + _ROUNDING:
            raise HTTPException(
                422, f"The recording is {seconds:.1f} s long; it needs {MIN_SECONDS:g} to {MAX_SECONDS:g} seconds.")
        code, log = await ff._run_ffmpeg([
            "ffmpeg", "-nostdin", "-y", *ff.INPUT_GUARD, "-i", source, "-map", "0:a:0", "-map_metadata", "-1",
            "-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le", "-t", f"{MAX_SECONDS:g}", target,
        ], timeout=60)
        if code != 0:
            logger.warning("Converting a recording failed: %s", log[-1000:])
            _remove(target)
            raise HTTPException(422, "This recording could not be converted.")
    try:
        # M4A counts a little silence that is not in the sound.
        with wave.open(target) as w:
            seconds = w.getnframes() / w.getframerate()
    except (wave.Error, EOFError, ZeroDivisionError):
        logger.warning("The length of a converted recording could not be read")
    return round(min(seconds, MAX_SECONDS), 2)


@studio.router.put("/api/studio/characters/{char_id}/voice")
async def put_voice(char_id: str, request: Request, file: UploadFile = File(...)) -> Dict[str, Any]:
    """Record or replace the voice. A new one is switched on; replacing one
    leaves the switch as it is."""
    user = require_studio_privilege(request)
    db = studio.SessionLocal()
    try:
        c = _own_character(db, char_id, user)
        if not ff.is_ffmpeg_available():
            raise HTTPException(503, "FFmpeg is not installed on the server.")
        data = await read_upload_limited(file, MAX_BYTES, "Voice recording")
        folder = os.path.join(studio.STUDIO_CHARACTERS_DIR, c.id)
        os.makedirs(folder, exist_ok=True)
        name = f"voice_{uuid.uuid4().hex[:8]}.wav"
        seconds = await _convert(data, os.path.join(folder, name))
        before = _path(c) if c.voice_file else None
        try:
            c.voice_enabled = True if before is None else c.voice_enabled
            c.voice_file, c.voice_seconds = name, seconds
            db.commit()
        except Exception:
            _remove(os.path.join(folder, name))
            raise
        if before:
            _remove(before)
        return studio.character_to_dict(c)
    finally:
        db.close()


@studio.router.get("/api/studio/characters/{char_id}/voice")
def get_voice(char_id: str, request: Request):
    user = require_studio_privilege(request)
    db = studio.SessionLocal()
    try:
        c = _own_character(db, char_id, user)
        path = _path(c) if c.voice_file else None
    finally:
        db.close()
    if not path or not os.path.isfile(path) or not studio._path_inside(studio.STUDIO_CHARACTERS_DIR, path):
        raise HTTPException(404, "This character has no voice")
    return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "private, no-store"})


@studio.router.delete("/api/studio/characters/{char_id}/voice")
def delete_voice(char_id: str, request: Request) -> Dict[str, Any]:
    user = require_studio_privilege(request)
    db = studio.SessionLocal()
    try:
        c = _own_character(db, char_id, user)
        path = _path(c) if c.voice_file else None
        c.voice_file = c.voice_seconds = c.voice_enabled = None
        db.commit()
        if path:
            _remove(path)
        return studio.character_to_dict(c)
    finally:
        db.close()


class CharacterPatch(BaseModel):
    voice_enabled: bool


@studio.router.patch("/api/studio/characters/{char_id}")
def patch_character(char_id: str, req: CharacterPatch, request: Request) -> Dict[str, Any]:
    """Switch the voice on or off; the recording stays."""
    user = require_studio_privilege(request)
    db = studio.SessionLocal()
    try:
        c = _own_character(db, char_id, user)
        if req.voice_enabled and not c.voice_file:
            raise HTTPException(422, "This character has no voice")
        if c.voice_file:
            c.voice_enabled = req.voice_enabled
            db.commit()
        return studio.character_to_dict(c)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------
class Speaker(NamedTuple):
    character_id: str
    path: str


def speakers(db, req, model: str, user) -> List[Speaker]:
    """Whose voices go along, exactly as named and in that order. Refuses
    whatever would be paid for without a voice that was asked for."""
    def refuse(message: str):
        raise StudioError(422, message, "invalid_request")

    if model not in studio.VOICE_MODELS:
        refuse(f"'{model}' takes no voices; possible: {', '.join(sorted(studio.VOICE_MODELS))}.")
    frames = (studio.MediaReferenceRole.FIRST_FRAME, studio.MediaReferenceRole.LAST_FRAME)
    if (req.base_media_id or "").strip(", ") or any(r.id and r.role in frames for r in req.media_references or []):
        # With frame images OpenRouter treats an order as image-to-video and
        # leaves the references out.
        refuse("A voice cannot go along with a first or last frame; pass the picture as a reference instead.")
    if req.generate_audio is False:
        refuse("generate_audio is off, so nobody can speak.")
    found, seconds = [], 0.0
    if len(set(req.voice_character_ids)) != len(req.voice_character_ids):
        refuse("A character is named twice in voice_character_ids.")
    for char_id in req.voice_character_ids:
        c = db.query(StudioCharacter).filter(StudioCharacter.id == char_id, StudioCharacter.owner_id == user).first()
        # A foreign character looks like one that does not exist.
        if c is None or char_id not in (req.character_ids or []):
            refuse(f"{char_id} is not one of the characters of this video.")
        if not c.voice_file or not c.voice_enabled:
            refuse(f"{c.name} has no voice that is switched on.")
        if not os.path.isfile(_path(c)):
            refuse(f"The recording of {c.name} is missing; please record it again.")
        found.append(Speaker(c.id, _path(c)))
        seconds += c.voice_seconds or 0.0
    if len(found) > MAX_VOICES or seconds > MAX_SECONDS + _ROUNDING:
        refuse(f"At most {MAX_VOICES} voices of together {MAX_SECONDS:g} seconds are possible; "
               f"these are {len(found)} with {seconds:.1f} seconds.")
    return found


_may_be_left = True  # copies in the storage; unknown after a start
_next_sweep = 0.0


@asynccontextmanager
async def uploaded(people: List[Speaker]):
    """Copies of the recordings for the provider. They are gone afterwards
    unless *keep* is set because it still has to fetch them."""
    global _may_be_left
    sounds = SimpleNamespace(names=[], references=[], keep=False)
    try:
        for person in people:
            name = f"{_PREFIX}{uuid.uuid4().hex}.wav"
            # Before the upload: it may get there and still raise.
            sounds.names.append(name)
            _may_be_left = True
            url = await s3.upload_video_and_get_presigned_url(person.path, name, _LINK_SECONDS)
            sounds.references.append({"type": "audio_url", "audio_url": {"url": url}})
        yield sounds
    finally:
        if sounds.names and not sounds.keep:
            await _delete(sounds.names)


async def _delete(names: List[str]) -> bool:
    try:
        await s3.delete_objects(names)
        return True
    except Exception as e:
        logger.warning("Voice copies could not be deleted yet: %s", type(e).__name__)
        return False


async def forget(media_id: str) -> None:
    """Delete the copies of a finished order. If that fails, sweep() does it."""
    db = studio.SessionLocal()
    try:
        m = db.get(StudioMedia, media_id)
        if m is not None and m.voice_uploads and await _delete(json.loads(m.voice_uploads)):
            m.voice_uploads = None
            db.commit()
    except Exception:
        logger.exception("Voice copies of %s are left", media_id)
    finally:
        db.close()


async def sweep() -> None:
    """Delete copies whose link has expired, whatever became of their order."""
    global _may_be_left, _next_sweep
    if not _may_be_left or time.monotonic() < _next_sweep or not os.environ.get("S3_BUCKET_NAME"):
        return
    _next_sweep = time.monotonic() + _SWEEP_EVERY
    try:
        # An upload during the listing sets the flag again.
        _may_be_left = False
        _may_be_left = bool(await s3.delete_older(_PREFIX, _LINK_SECONDS + 60)) or _may_be_left
    except Exception as e:
        _may_be_left = True
        logger.warning("Old voice copies could not be checked: %s", type(e).__name__)
