"""POST /api/studio/audio: speech as a paid job. OpenRouter is faked; the
catalogue entries are the relevant parts of its answers of 2026-12-27."""
import asyncio
import json
import shutil
import subprocess
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import routes.studio.studio_audio as sa
import routes.studio.studio_ffmpeg as ff
import routes.studio.studio_requests as rq
import routes.studio.studio_routes as sr
from core.database import Base, ModelEndpoint, StudioMedia, StudioRequest

ELEVEN, GEMINI, SEED = "elevenlabs/eleven-v4", "google/gemini-3.8-flash-tts", "bytedance-seed/seed-audio-1-5"
FISH, HEYGEN, ORPHEUS = "fish-audio/s3-pro:free", "heygen/heygen-voice-1", "canopylabs/orpheus-3b-0.1-ft"
needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg is not installed")


def _ability(model, formats, voices=None, max_chars=None, languages=None):
    text = {"type": "text", **({"max_characters": max_chars} if max_chars else {})}
    voice = {"type": "enum", "values": voices} if voices else {"type": "unknown"}
    speech = {"type": "speech", "supported_parameters": {
        "response_format": {"type": "enum", "values": formats}, "voice": voice}}
    if languages:
        speech["languages"] = languages
    return {"id": model, "input_modalities": [text], "output_modalities": [speech]}


ABILITIES = [
    _ability(ELEVEN, ["mp3", "pcm"], ["george", "sarah"], 100000, ["de", "en"]),
    _ability(GEMINI, ["pcm", "wav"], ["Zephyr"]),
    _ability(SEED, ["mp3", "pcm"], ["Tim"], 10000),
    _ability(FISH, ["mp3", "pcm"]),
    _ability(HEYGEN, ["pcm"], ["nadine"], 10000),
    _ability(ORPHEUS, ["mp3", "pcm"], ["tara"], 300),
]
PRICES = [{"id": i, "pricing": {"prompt": p, "completion": c}} for i, p, c in (
    (ELEVEN, "0.00008", "0"), (GEMINI, "0.0000005", "0.000009"), (SEED, "0", "0.0025"), (FISH, "0", "0"),
    (HEYGEN, "0.000015", "0"), (ORPHEUS, "0.000007", "0"),
)]


@pytest.fixture
def studio(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/studio.db")
    Base.metadata.create_all(bind=engine, tables=[
        ModelEndpoint.__table__, StudioMedia.__table__, StudioRequest.__table__])
    Session = sessionmaker(bind=engine)
    media = tmp_path / "media"
    media.mkdir()
    db = Session()
    db.add(ModelEndpoint(id="or", name="OpenRouter", base_url="https://openrouter.ai/api/v1", api_key="or-key",
                         is_enabled=True))
    db.commit()
    db.close()
    state = SimpleNamespace(posts=[], gets=0, answer=(200, b"ID3 sound"), gate=None, down=False,
                            session=Session, media=media)

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url):
            state.gets += 1
            if state.down:
                raise httpx.ConnectError("down")
            data = ABILITIES if url.endswith("/audio/speech/models") else PRICES
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": data})

        async def post(self, url, json=None, headers=None):
            state.posts.append((url, json, headers))
            if state.gate is not None:
                await state.gate.wait()
            if isinstance(state.answer, Exception):
                raise state.answer
            status, content = state.answer
            return SimpleNamespace(status_code=status, content=content, text=str(content))

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(sr, "SessionLocal", Session)
    monkeypatch.setattr(sr, "STUDIO_MEDIA_DIR", str(media))
    monkeypatch.setattr(sr, "_local_photo_jobs", {})
    monkeypatch.setattr(rq, "_running", {})
    for name, value in (("_models", None), ("_models_time", 0.0), ("_models_error_time", 0.0),
                        ("_models_lock", asyncio.Lock())):
        monkeypatch.setattr(sa, name, value)
    monkeypatch.setattr(sa, "_RETRY_AFTER", 0)
    monkeypatch.setattr(sa, "_COPY_PATH", str(tmp_path / "speech_models.json"))
    monkeypatch.delenv("ODYSSEUS_STUDIO_GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr(ff, "is_ffmpeg_available", lambda: False)
    return state


def _request(user="alice"):
    return SimpleNamespace(state=SimpleNamespace(current_user=user), app=SimpleNamespace(state=SimpleNamespace()))


def _body(response):
    return response if isinstance(response, dict) else json.loads(response.body)


async def _say(user="alice", **fields):
    return _body(await sa.audio(_request(user), sa.AudioRequest(**{
        "client_request_id": "speech-0001", "operation": "speech", "model": ELEVEN, "voice": "george",
        "text": "Guten Tag.", **fields})))


async def _finish(request_id="speech-0001"):
    await asyncio.gather(*[job[0] for job in list(sr._local_photo_jobs.values())])
    return await sr.get_studio_request(_request(), request_id)


async def test_speech_is_a_job_and_paid_once(studio):
    first = await _say(language="de")
    assert first["job_status"] == "pending" and first["media_type"] == "audio"
    assert first["id"].startswith("sta_") and len(first["id"]) == 16
    assert first["ignored_parameters"] == ["language"]
    done = await _finish()
    media = done["media"]
    assert done["outcome"] == "ok" and media["filename"] == f"{first['id']}.mp3"
    assert (media["cost_usd"], media["cost_basis"]) == (0.0008, "computed")
    again = await _say(language="de")
    assert again["id"] == first["id"] and again["job_status"] == "completed"
    ((url, payload, headers),) = studio.posts
    assert url == "https://openrouter.ai/api/v1/audio/speech" and headers["Authorization"] == "Bearer or-key"
    assert payload == {"model": ELEVEN, "input": "Guten Tag.", "response_format": "mp3", "voice": "george"}
    assert [p.name for p in studio.media.iterdir()] == [media["filename"]]


async def test_older_clients_do_not_see_sounds(studio):
    sound = (await _say())["id"]
    await _finish()
    listed = sr.studio_library(_request(), offset=0, limit=100)
    assert (listed["media"], listed["total"]) == ([], 0)
    assert [m["id"] for m in sr.studio_library(_request(), offset=0, limit=100, include_audio=True)["media"]] == [sound]
    assert sr._resolve_media_path(sound, "alice")
    with pytest.raises(Exception, match="not found"):
        sr._resolve_media_path(sound, "bob")


async def test_the_status_says_what_can_be_ordered(studio, monkeypatch):
    status = await sa.audio_status(_request())
    assert status["available"] is True and status["mix"] is False and status["music_models"] == []
    models = {m["id"]: m for m in status["speech_models"]}
    assert HEYGEN not in models  # raw samples only
    assert models[ELEVEN] == {"id": ELEVEN, "voices": ["george", "sarah"], "languages": ["de", "en"],
                              "usd_per_1000_chars": 0.08, "max_chars": 2000}
    assert [models[i]["usd_per_1000_chars"] for i in (GEMINI, SEED, FISH)] == [None, None, 0]
    assert models[FISH]["voices"] is None and models[ORPHEUS]["max_chars"] == 300
    await sa.audio_status(_request())
    assert studio.gets == 2  # kept
    monkeypatch.setattr(ff, "is_ffmpeg_available", lambda: True)
    db = studio.session()
    db.query(ModelEndpoint).delete()
    db.commit()
    db.close()
    status = await sa.audio_status(_request())
    assert status["available"] is False and status["mix"] is True


@pytest.mark.parametrize(("fields", "code"), [
    ({"text": "  "}, "invalid_request"), ({"voice": None}, "invalid_request"),
    ({"model": "nobody/nothing"}, "invalid_request"), ({"model": HEYGEN, "voice": "nadine"}, "invalid_request"),
    ({"model": ORPHEUS, "voice": "tara", "text": "a" * 301}, "invalid_request"),
    ({"model": GEMINI, "voice": "Zephyr"}, "not_configured"),  # its WAV needs ffmpeg
    ({"operation": "music", "model": "google-direct/lyria-4", "prompt": "calm piano"}, "not_configured"),
    ({"max_cost_usd": 0.0001}, "cost_limit"),
    ({"model": SEED, "voice": "Tim", "max_cost_usd": 1}, "cost_limit"),  # billed by the second
])
async def test_refused_before_anything_is_sent(studio, fields, code):
    refused = await _say(**fields)
    assert (refused["error_code"], refused["outcome"], refused["retryable"]) == (code, "rejected", False)
    assert studio.posts == [] and not sr._local_photo_jobs


async def test_without_a_catalogue_nothing_is_ordered(studio):
    studio.down = True
    refused = await _say()
    assert (refused["error_code"], refused["retryable"]) == ("provider_unavailable", True)
    assert (await sa.audio_status(_request()))["available"] is False
    assert studio.gets == 4 and studio.posts == []  # tried twice, then not again at once


async def test_an_old_catalogue_outlives_an_outage(studio, monkeypatch):
    await sa.speech_models()
    studio.down = True
    monkeypatch.setattr(sa, "_models_time", 0.0)
    assert len(await sa.speech_models()) == 5


async def test_a_model_without_listed_voices_needs_none(studio):
    await _say(model=FISH, voice=None)
    assert (await _finish())["outcome"] == "ok" and "voice" not in studio.posts[0][1]


@pytest.mark.parametrize(("answer", "code", "outcome"), [
    ((400, b"Unknown voice"), "invalid_request", "rejected"), ((402, b"no credits"), "insufficient_credits", "rejected"),
    ((429, b""), "rate_limited", "rejected"), ((502, b""), "provider_error", "unknown"),
    ((200, b""), "provider_error", "unknown"), ((200, b'{"error": 1}'), "provider_error", "unknown"),
    (httpx.ReadTimeout("late"), "timeout", "unknown"),
])
async def test_failures_say_what_to_do(studio, answer, code, outcome):
    studio.answer = answer
    await _say()
    done = await _finish()
    assert (done["job_status"], done["error_code"], done["outcome"]) == ("failed", code, outcome)
    assert done["media"]["cost_usd"] is None and not list(studio.media.iterdir())


async def test_a_restart_does_not_leave_it_pending(studio):
    studio.gate = asyncio.Event()
    sound = await _say()
    assert (await sr.check_video_job(_request(), sound["id"]))["job_status"] == "pending"
    job = sr._local_photo_jobs.pop(sound["id"])[0]
    lost = await sr.check_video_job(_request(), sound["id"])
    assert (lost["job_status"], lost["error_code"], lost["outcome"]) == ("failed", "interrupted", "unknown")
    job.cancel()


async def test_the_price_up_front(studio):
    async def price(model, operation="speech"):
        return await sr.estimate_cost(_request(), sr.CostEstimateRequest(
            model=model, operation=operation, prompt="a" * 500))
    assert (await price(ELEVEN))["usd"] == 0.04
    assert (await price(GEMINI))["usd"] is None and (await price("nobody/nothing"))["usd"] is None
    assert (await price("google/lyria-4", "music"))["usd"] is None


def test_an_order_needs_an_id_and_a_bounded_text():
    for fields in ({"client_request_id": None}, {"text": "a" * 2001}, {"operation": "song"}):
        with pytest.raises(ValidationError):
            sa.AudioRequest(**{"client_request_id": "speech-0001", "operation": "speech", "model": ELEVEN, **fields})


@needs_ffmpeg
@pytest.mark.parametrize(("model", "voice", "suffix"), [(ELEVEN, "george", "mp3"), (GEMINI, "Zephyr", "wav")])
async def test_real_sound_becomes_an_mp3_of_known_length(studio, monkeypatch, tmp_path, model, voice, suffix):
    monkeypatch.setattr(ff, "is_ffmpeg_available", lambda: True)
    source = tmp_path / f"spoken.{suffix}"
    # Like a streamed answer: no header that tells the length.
    extra = ["-write_xing", "0"] if suffix == "mp3" else []
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=440:r=24000:d=3", *extra,
                    str(source)], check=True)
    studio.answer = (200, source.read_bytes())
    await _say(model=model, voice=voice)
    media = (await _finish())["media"]
    assert media["job_status"] == "completed" and media["filename"].endswith(".mp3")
    assert media["duration"] == pytest.approx(3, abs=0.1)
    assert [p.name for p in studio.media.iterdir()] == [media["filename"]]


@needs_ffmpeg
async def test_an_answer_that_is_no_sound_is_not_kept(studio, monkeypatch):
    monkeypatch.setattr(ff, "is_ffmpeg_available", lambda: True)
    studio.answer = (200, b"<html>sorry</html>")
    await _say()
    assert (await _finish())["error_code"] == "provider_error" and not list(studio.media.iterdir())


@needs_ffmpeg
async def test_a_paid_answer_survives_a_failed_conversion(studio, monkeypatch, tmp_path):
    async def stuck(command, timeout=None):
        raise TimeoutError
    monkeypatch.setattr(ff, "is_ffmpeg_available", lambda: True)
    monkeypatch.setattr(ff, "_run_ffmpeg", stuck)
    source = tmp_path / "spoken.wav"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=440:d=1", str(source)], check=True)
    studio.answer = (200, source.read_bytes())
    await _say(model=GEMINI, voice="Zephyr")
    media = (await _finish())["media"]
    assert media["job_status"] == "completed" and media["filename"].endswith(".wav")
    assert (studio.media / media["filename"]).read_bytes() == source.read_bytes()
