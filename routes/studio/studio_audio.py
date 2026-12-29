"""Sound for films: spoken text through OpenRouter's speech API and songs from
Google directly.

Always a job and always with a client_request_id, because every call is paid.
What a voice can do comes from the speech catalogue, what it costs from the
general one. Songs go to Google because OpenRouter documents only a stream of
raw samples for them; they share the monthly limit of the images. Laying the result under a film is studio_clips' part.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from typing import Any, Awaitable, Callable, ClassVar, Dict, List, Literal, Optional

import httpx
from fastapi import Request
from pydantic import Field

import routes.studio.studio_ffmpeg as ff
import routes.studio.studio_google as google
import routes.studio.studio_image_ops as image_ops
import routes.studio.studio_routes as studio
from core.atomic_io import atomic_write_json
from core.database import StudioMedia
from routes.studio.studio_helpers import (
    _media_to_dict, get_google_api_key, get_openrouter_api_key, require_studio_privilege,
)
from src.constants import DATA_DIR
from routes.studio.studio_requests import PaidRequest, StudioError, approve_cost, stamp, submit

logger = logging.getLogger(__name__)

SPEECH_URL = "https://openrouter.ai/api/v1/audio/speech"
_ABILITIES_URL = f"{SPEECH_URL}/models"
_PRICES_URL = "https://openrouter.ai/api/v1/models?output_modalities=speech"
_COPY_PATH = os.path.join(DATA_DIR, "studio_speech_models.json")
MAX_TEXT = 2000
_TIMEOUT = httpx.Timeout(connect=30.0, read=300.0, write=60.0, pool=30.0)
_SONG_TIMEOUT = httpx.Timeout(connect=30.0, read=600.0, write=60.0, pool=30.0)


class AudioRequest(PaidRequest):
    client_request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,100}$")
    operation: Literal["speech", "music"]
    model: str
    text: str = Field(default="", max_length=MAX_TEXT)  # speech
    voice: Optional[str] = None
    # Not sent: a model takes the language from the text or the voice.
    language: Optional[str] = None
    prompt: str = Field(default="", max_length=20_000)  # music
    wait: ClassVar[bool] = False


# ---------------------------------------------------------------------------
# Models and prices
# ---------------------------------------------------------------------------
def _usd_per_character(pricing: Any) -> Optional[float]:
    """The price of one character, or None for models billed by token or by
    second: those also have a price for what comes out."""
    try:
        prices = {k: float(v) for k, v in (pricing or {}).items()}
    except (TypeError, ValueError, AttributeError):
        return None
    if "prompt" not in prices or any(v for k, v in prices.items() if k != "prompt"):
        return None
    return prices["prompt"]


def read_catalogue(abilities: List[dict], prices: List[dict]) -> List[Dict[str, Any]]:
    """The models that can be used here. Raw samples (pcm) say nothing about
    their rate, so a model that has only those is left out."""
    per_character = {m.get("id"): _usd_per_character(m.get("pricing")) for m in prices}
    models = []
    for model in abilities:
        speech = next((o for o in model.get("output_modalities") or [] if o.get("type") == "speech"), {})
        parameters = speech.get("supported_parameters") or {}
        formats = (parameters.get("response_format") or {}).get("values") or []
        audio_format = next((f for f in ("mp3", "wav") if f in formats), None)
        if audio_format is None:
            continue
        text = next((i for i in model.get("input_modalities") or [] if i.get("type") == "text"), {})
        usd = per_character.get(model["id"])
        models.append({
            "id": model["id"],
            "voices": (parameters.get("voice") or {}).get("values") or None,
            "languages": speech.get("languages") or None,
            "usd_per_1000_chars": None if usd is None else round(usd * 1000, 6),
            "max_chars": min(text.get("max_characters") or MAX_TEXT, MAX_TEXT),
            "format": audio_format,
        })
    return models


def _load_copy() -> Optional[List[Dict[str, Any]]]:
    """The last catalogue of an earlier run, so a restart without a connection
    does not leave the client without voices."""
    try:
        with open(_COPY_PATH, encoding="utf-8") as f:
            models = json.load(f)
        fields = {"id", "voices", "languages", "usd_per_1000_chars", "max_chars", "format"}
        return models if models and all(fields <= set(m) for m in models) else None
    except (OSError, ValueError, TypeError):
        return None


async def _fetch_models() -> List[Dict[str, Any]]:
    async with httpx.AsyncClient(timeout=15) as client:
        answers = await asyncio.gather(client.get(_ABILITIES_URL), client.get(_PRICES_URL))
    for answer in answers:
        answer.raise_for_status()
    return read_catalogue(*(a.json()["data"] for a in answers))


_RETRY_AFTER = 1.0  # seconds; the first call after a pause is the one that fails
_models: Optional[List[Dict[str, Any]]] = None
_models_time = _models_error_time = 0.0
_models_lock = asyncio.Lock()


async def speech_models() -> List[Dict[str, Any]]:
    """The catalogue, an older copy while OpenRouter cannot be reached, or
    nothing if there never was one."""
    global _models, _models_time, _models_error_time
    async with _models_lock:
        now = time.time()
        if (_models is not None and now - _models_time < studio.CACHE_TTL
                or now - _models_error_time < studio.STUDIO_MODELS_ERROR_TTL):
            return _models or []
        try:
            try:
                fresh = await _fetch_models()
            except httpx.TransportError:
                await asyncio.sleep(_RETRY_AFTER)
                fresh = await _fetch_models()
        except Exception as e:
            logger.warning("No speech models from OpenRouter: %s", e)
            _models_error_time = now
            if _models is None:
                _models = await asyncio.to_thread(_load_copy)
            return _models or []
        _models, _models_time = fresh, now
        if fresh:
            try:
                await asyncio.to_thread(atomic_write_json, _COPY_PATH, fresh)
            except Exception as e:
                logger.warning("The speech models could not be kept: %s", e)
        return _models


async def _speech_model(model_id: str) -> Optional[Dict[str, Any]]:
    return next((m for m in await speech_models() if m["id"] == model_id), None)


def _speech_cost(model: Optional[Dict[str, Any]], text: str) -> Dict[str, Any]:
    if model is None:
        return {"usd": None, "basis": "unknown speech model", "sku": None}
    rate = model["usd_per_1000_chars"]
    if rate is None:
        return {"usd": None, "basis": "not priced per character", "sku": None}
    return {
        "usd": round(rate * len(text) / 1000, 6), "sku": "prompt",
        "basis": f"{len(text)} characters x ${rate:g} per 1000",
    }


def _song_cost() -> Dict[str, Any]:
    return {"usd": google.SONG_USD, "basis": "one song, whatever its length", "sku": "request"}


def music_models() -> List[Dict[str, Any]]:
    """Empty when nothing can be ordered: no key, or a limit of zero."""
    if not get_google_api_key() or image_ops.monthly_limit() <= 0:
        return []
    shortest, longest = google.SONG_SECONDS
    return [{
        "id": google.MUSIC_MODEL_ID, "usd_per_song": google.SONG_USD,
        "min_seconds": shortest, "max_seconds": longest,
    }]


async def estimate(operation: str, model: str, text: str) -> Dict[str, Any]:
    """For estimate-cost."""
    if operation == "music":
        if model != google.MUSIC_MODEL_ID:
            return {"usd": None, "basis": "unknown music model", "sku": None}
        return _song_cost()
    return _speech_cost(await _speech_model(model), text.strip())


@studio.router.get("/api/studio/audio")
async def audio_status(request: Request) -> Dict[str, Any]:
    """What can be ordered here, and whether concat takes several tracks."""
    require_studio_privilege(request)
    db = studio.SessionLocal()
    try:
        has_key = bool(get_openrouter_api_key(db))
    finally:
        db.close()
    models = await speech_models()
    return {
        "available": has_key and bool(models),
        "mix": ff.is_ffmpeg_available(),
        "speech_models": [{k: v for k, v in m.items() if k != "format"} for m in models],
        "music_models": music_models(),  # "available" is about voices
    }


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------
@studio.router.post("/api/studio/audio")
async def audio(request: Request, req: AudioRequest):
    user = require_studio_privilege(request)
    order = _music if req.operation == "music" else _speech
    return await studio._paid(user, "audio", req, lambda: order(user, req))


async def _prepare_speech(req: AudioRequest) -> tuple:
    """``(payload, model)``; refuses what the provider would refuse anyway."""
    text = req.text.strip()
    if not text:
        raise StudioError(422, "text is required for speech.", "invalid_request")
    model = await _speech_model(req.model)
    if model is None:
        if not await speech_models():
            raise StudioError(503, "The list of speech models cannot be loaded.", "provider_unavailable")
        raise StudioError(422, f"'{req.model}' is not a usable speech model.", "invalid_request")
    if len(text) > model["max_chars"]:
        raise StudioError(422, f"This model takes at most {model['max_chars']} characters.", "invalid_request")
    if model["voices"] and not req.voice:
        raise StudioError(
            422, f"voice is required for this model, e.g. {', '.join(model['voices'][:5])}.", "invalid_request")
    if model["format"] != "mp3" and not ff.is_ffmpeg_available():
        raise StudioError(503, "FFmpeg is not installed on the server; this model needs it.", "not_configured")
    # A voice that is not listed goes out as well: providers take more than they list.
    payload = {"model": req.model, "input": text, "response_format": model["format"]}
    if req.voice:
        payload["voice"] = req.voice
    return payload, model


async def _speech(user, req: AudioRequest) -> Dict[str, Any]:
    payload, model = await _prepare_speech(req)
    cost = _speech_cost(model, payload["input"])

    async def _estimate():
        return cost

    db = studio.SessionLocal()
    try:
        api_key = get_openrouter_api_key(db)
        if not api_key:
            raise StudioError(
                400, "OpenRouter API key not configured. Add OpenRouter in Settings -> Models.", "not_configured")
        await approve_cost(_estimate)
        media = _start(db, user, req, payload["input"], cost["usd"], lambda i: _speak(i, api_key, payload))
        return {**media, "ignored_parameters": ["language"] if req.language else []}
    finally:
        db.close()


async def _speak(media_id: str, api_key: str, payload: dict) -> tuple:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await submit(
            client, SPEECH_URL, payload=payload, source="OpenRouter API", max_text=500, headers={
                "Authorization": f"Bearer {api_key}", "HTTP-Referer": studio.STUDIO_REFERER,
                "X-OpenRouter-Title": "Odysseus Studio",
            })
    return await _store(media_id, resp.content, payload["response_format"])


async def _music(user, req: AudioRequest) -> Dict[str, Any]:
    prompt = req.prompt.strip()
    if not prompt:
        raise StudioError(422, "prompt is required for music.", "invalid_request")
    if req.model != google.MUSIC_MODEL_ID:
        raise StudioError(422, f"'{req.model}' cannot make music here; use {google.MUSIC_MODEL_ID}.", "invalid_request")
    api_key = get_google_api_key()
    if not api_key:
        raise StudioError(
            400, "Google API key not configured. Set ODYSSEUS_STUDIO_GOOGLE_API_KEY on the server.", "not_configured")

    async def _estimate():
        return _song_cost()

    db = studio.SessionLocal()
    try:
        await approve_cost(_estimate)
        image_ops.check_budget(db, google.SONG_USD)
        return _start(db, user, req, prompt, google.SONG_USD, lambda i: _sing(i, api_key, prompt))
    finally:
        db.close()


async def _sing(media_id: str, api_key: str, prompt: str) -> tuple:
    async with httpx.AsyncClient(timeout=_SONG_TIMEOUT) as client:
        resp = await submit(
            client, google.MUSIC_URL, payload={"contents": [{"role": "user", "parts": [{"text": prompt}]}]},
            headers={"x-goog-api-key": api_key}, source="Google", error_status=502, max_text=500,
            classify=google.error_code,
        )
    mime, content = google.parse_outputs(resp.json(), "audio")[0]
    if "wav" in mime:
        return await _store(media_id, content, "wav")
    # Untouched: it carries Google's mark that a machine made it.
    filename = f"{media_id}.mp3"
    path = os.path.join(studio.STUDIO_MEDIA_DIR, filename)
    await asyncio.to_thread(_write, path, content)
    return filename, await ff.get_video_info(path) if ff.is_ffmpeg_available() else {}


def _start(
    db, user, req: AudioRequest, prompt: str, usd: Optional[float], produce: Callable[[str], Awaitable[tuple]],
) -> Dict[str, Any]:
    """Store the pending item and start its job. Not async on purpose: nothing
    may come between the check of the budget, the commit and the task."""
    media_id = f"sta_{uuid.uuid4().hex[:12]}"
    media = StudioMedia(
        id=media_id, filename=f"{media_id}.mp3", media_type="audio", prompt=prompt,
        model=req.model, owner=user, job_status="pending", generation_mode=req.operation,
    )
    stamp(media)
    db.add(media)
    db.commit()
    studio._local_photo_jobs[media_id] = (asyncio.create_task(_run(media_id, produce, usd)), None)
    return _media_to_dict(media)


async def _run(media_id: str, produce: Callable[[str], Awaitable[tuple]], usd: Optional[float]) -> None:
    filename = error = error_code = None
    info: dict = {}
    try:
        filename, info = await produce(media_id)
    except StudioError as e:
        error, error_code = str(e.detail), e.error_code
    except Exception as e:
        logger.exception("Audio job %s failed", media_id)
        error, error_code = str(e) or type(e).__name__, "provider_error"

    # Synchronous from here on: the row is final before the task leaves the map.
    db = studio.SessionLocal()
    try:
        m = db.get(StudioMedia, media_id)
        if error is None:
            m.filename, m.job_status = filename, "completed"
            m.file_size = os.path.getsize(os.path.join(studio.STUDIO_MEDIA_DIR, filename))
            m.duration = info.get("duration")
            studio._set_cost(m, usd, "computed")
        else:
            m.job_status, m.error, m.error_code = "failed", error[:2000], error_code
        db.commit()
    except Exception:
        logger.exception("Saving audio job %s failed", media_id)
    finally:
        db.close()
        studio._local_photo_jobs.pop(media_id, None)


async def _store(media_id: str, content: bytes, audio_format: str) -> tuple:
    """Keep the answer as an MP3 and return ``(filename, info)``.

    An MP3 is only repackaged: a streamed one does not say how long it is, and
    a film is timed by that length."""
    unusable = StudioError(502, "The provider returned no usable sound.", "provider_error")
    if not content or content.lstrip()[:1] == b"{":
        raise unusable
    base = os.path.join(studio.STUDIO_MEDIA_DIR, media_id)
    raw, partial = f"{base}.part.{audio_format}", f"{base}.part.out.mp3"
    try:
        await asyncio.to_thread(_write, raw, content)
        if not ff.is_ffmpeg_available():
            os.replace(raw, f"{base}.mp3")
            return f"{media_id}.mp3", {}
        if not (await ff.get_video_info(raw)).get("has_audio"):
            raise unusable
        codec = ["-c:a", "copy"] if audio_format == "mp3" else ["-c:a", "libmp3lame", "-b:a", "192k"]
        try:
            code, log = await ff._run_ffmpeg(
                ["ffmpeg", "-nostdin", "-y", *ff.INPUT_GUARD, "-i", raw, "-map", "0:a:0", *codec, partial], timeout=300)
        except TimeoutError:
            code, log = None, "timed out"
        if code == 0:
            os.replace(partial, f"{base}.mp3")
            filename = f"{media_id}.mp3"
        else:
            # Paid for: better the sound as it came than none.
            logger.warning("Repackaging %s failed: %s", media_id, log[-1000:])
            os.replace(raw, f"{base}.{audio_format}")
            filename = f"{media_id}.{audio_format}"
        return filename, await ff.get_video_info(os.path.join(studio.STUDIO_MEDIA_DIR, filename))
    finally:
        for path in (raw, partial):
            if os.path.exists(path):
                os.remove(path)


def _write(path: str, content: bytes) -> None:
    with open(path, "wb") as f:
        f.write(content)
