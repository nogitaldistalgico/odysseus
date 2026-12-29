"""POST /api/studio/audio with operation "music": songs from Google directly."""
import asyncio
import base64
import json
from pathlib import Path

import httpx
import pytest

import routes.studio.studio_audio as sa
import routes.studio.studio_google as g
import routes.studio.studio_image_ops as ops
import routes.studio.studio_routes as sr
from core.database import StudioMedia
from tests.test_studio_audio import _body, _request, studio  # noqa: F401

RID = "song-00001"
MP3 = b"ID3 a song with its mark"


@pytest.fixture
def google(studio, monkeypatch):  # noqa: F811
    """The faked provider of the speech tests, answering like Google."""
    monkeypatch.setenv("ODYSSEUS_STUDIO_GOOGLE_API_KEY", "g-key")
    monkeypatch.delenv("ODYSSEUS_STUDIO_GOOGLE_MONTHLY_LIMIT_USD", raising=False)
    studio.reply = 200, {"candidates": [{"finishReason": "STOP", "content": {"parts": [
        {"text": "[Intro]"}, {"inlineData": {"mimeType": "audio/mpeg", "data": base64.b64encode(MP3).decode()}}]}}]}
    base = httpx.AsyncClient

    class Client(base):
        async def post(self, url, json=None, headers=None):
            studio.posts.append((url, json, headers))
            if studio.gate is not None:
                await studio.gate.wait()
            if isinstance(studio.reply, Exception):
                raise studio.reply
            status, body = studio.reply
            return type("R", (), {"status_code": status, "text": str(body), "json": lambda self: body})()

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    return studio


async def _song(**fields):
    return await sa.audio(_request(), sa.AudioRequest(**{
        "client_request_id": RID, "operation": "music", "model": g.MUSIC_MODEL_ID, "prompt": "calm piano", **fields}))


async def _finish(rid=RID):
    await asyncio.gather(*[job[0] for job in list(sr._local_photo_jobs.values())])
    return await sr.get_studio_request(_request(), rid)


async def test_a_song_is_a_job_and_paid_once(google):
    started = _body(await _song())
    assert started["job_status"] == "pending" and started["id"].startswith("sta_")
    await _song()
    done = await _finish()
    media = done["media"]
    assert done["outcome"] == "ok" and (media["media_type"], media["generation_mode"]) == ("audio", "music")
    assert (media["cost_usd"], media["cost_basis"], media["model"]) == (0.10, "computed", "google-direct/lyria-4")
    # The file as it came, with the mark Google puts into it.
    assert (google.media / media["filename"]).read_bytes() == MP3
    assert google.posts == [(g.MUSIC_URL, {"contents": [{"role": "user", "parts": [{"text": "calm piano"}]}]},
                             {"x-goog-api-key": "g-key"})]


@pytest.mark.parametrize("fields,status", [
    ({"prompt": " "}, 422), ({"model": "google/lyria-4"}, 422), ({"max_cost_usd": 0.05}, 422)])
async def test_unusable_orders_never_leave(google, fields, status):
    assert (await _song(**fields)).status_code == status
    assert google.posts == []


async def test_without_a_key_there_is_no_music(google, monkeypatch):
    assert (await sa.audio_status(_request()))["music_models"] == [
        {"id": "google-direct/lyria-4", "usd_per_song": 0.10, "min_seconds": 45, "max_seconds": 300}]
    monkeypatch.setenv("ODYSSEUS_STUDIO_GOOGLE_MONTHLY_LIMIT_USD", "0")
    assert (await sa.audio_status(_request()))["music_models"] == []
    monkeypatch.delenv("ODYSSEUS_STUDIO_GOOGLE_MONTHLY_LIMIT_USD")
    monkeypatch.delenv("ODYSSEUS_STUDIO_GOOGLE_API_KEY")
    assert (await sa.audio_status(_request()))["music_models"] == []
    assert _body(await _song())["error_code"] == "not_configured"


async def test_images_and_music_share_the_monthly_limit(google, monkeypatch):
    monkeypatch.setenv("ODYSSEUS_STUDIO_GOOGLE_MONTHLY_LIMIT_USD", "0.25")
    db = google.session()
    db.add(StudioMedia(id="st_i", filename="i.png", owner="bob", model=g.GOOGLE_MODEL_ID, cost_usd=0.06,
                       job_status="completed"))
    db.commit()
    google.gate = asyncio.Event()
    first, second = await asyncio.gather(_song(), _song(client_request_id="song-00002"))
    # 0.06 and one song fit, and so far the second only just does not.
    assert sorted(getattr(r, "status_code", 200) for r in (first, second)) == [200, 402]
    google.gate.set()
    await _finish()
    assert ops.spent_this_month(db) == pytest.approx(0.16)
    db.close()


@pytest.mark.parametrize("reply,code,outcome,spent", [
    ((200, {"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}), "content_blocked", "blocked", 0.0),
    ((200, {"candidates": [{"finishReason": "RECITATION"}]}), "content_blocked", "blocked", 0.0),
    ((429, {}), "rate_limited", "rejected", 0.0),
    ((200, {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "words"}]}}]}),
     "provider_error", "unknown", 0.10),
    (httpx.ReadTimeout("slow"), "timeout", "unknown", 0.10),
])
async def test_failures_say_what_to_do_and_what_they_may_have_cost(google, reply, code, outcome, spent):
    google.reply = reply
    await _song()
    done = await _finish()
    assert (done["error_code"], done["outcome"]) == (code, outcome)
    db = google.session()
    assert ops.spent_this_month(db) == pytest.approx(spent)
    db.close()


async def test_the_price_up_front(google):
    async def price(model):
        return (await sr._estimate(sr.CostEstimateRequest(model=model, operation="music")))["usd"]
    assert await price("google-direct/lyria-4") == 0.10 and await price("google/lyria-4") is None


# --- the list of voices --------------------------------------------------
async def test_one_failed_call_does_not_empty_the_list(studio, monkeypatch):  # noqa: F811
    fetch, calls = sa._fetch_models, []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("asleep")
        return await fetch()
    monkeypatch.setattr(sa, "_fetch_models", flaky)
    assert len(await sa.speech_models()) == 5 and len(calls) == 2


async def test_the_list_outlives_a_restart_without_a_connection(studio, monkeypatch):  # noqa: F811
    known = await sa.speech_models()
    monkeypatch.setattr(sa, "_models", None)
    monkeypatch.setattr(sa, "_models_time", 0.0)
    studio.down = True
    assert await sa.speech_models() == known
    assert (await sa.audio_status(_request()))["available"] is True


@pytest.mark.parametrize("content", ["", "{", "[]", "[1]", json.dumps([{"id": "x"}])])
async def test_a_damaged_copy_is_ignored(studio, content):  # noqa: F811
    Path(sa._COPY_PATH).write_text(content)
    studio.down = True
    assert await sa.speech_models() == []
