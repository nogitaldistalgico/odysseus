"""Paid Studio orders: client_request_id, background photos, image prices.

A client that loses the connection must be able to ask again without paying
again, and must learn whether asking for a new one is safe. Every provider call
is faked and counted; the handlers run against a file-backed SQLite database.
"""
import asyncio
import base64
import json
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import core.database as database
import routes.studio.studio_helpers as sh
import routes.studio.studio_requests as rq
import routes.studio.studio_routes as sr
from core.database import Base, ModelEndpoint, StudioCharacter, StudioMedia, StudioRequest
from routes.studio.studio_pricing import estimate_image_cost, video_cost_ceiling

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
MODEL = "acme/painter"
RID = "order-0001"
PRICES = [{"pricing": [
    {"billable": "output_image", "unit": "image", "cost_usd": 0.03, "variant": "1k"},
    {"billable": "output_image", "unit": "image", "cost_usd": 0.075, "variant": "2k"},
    {"billable": "input_image", "unit": "image", "cost_usd": 0.003},
]}]


class Provider:
    """OpenRouter as far as the Studio sees it."""

    def __init__(self):
        self.posts = []
        self.answer = (200, {"data": [{"b64_json": base64.b64encode(PNG).decode()}]})
        self.gate = None

    def client(self):
        provider = self

        class Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json=None, headers=None):
                provider.posts.append((url, json))
                if provider.gate is not None:
                    await provider.gate.wait()
                if isinstance(provider.answer, Exception):
                    raise provider.answer
                status, body = provider.answer
                return SimpleNamespace(status_code=status, text=str(body), json=lambda: body)

        return Client


@pytest.fixture
def studio(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/studio.db")
    Base.metadata.create_all(bind=engine, tables=[
        ModelEndpoint.__table__, StudioMedia.__table__, StudioCharacter.__table__, StudioRequest.__table__,
    ])
    Session = sessionmaker(bind=engine)
    provider = Provider()
    media = tmp_path / "media"
    media.mkdir()

    async def models():
        return {"photo": [{
            "id": MODEL, "pricing": {}, "supported_parameters": {
                "resolution": {"type": "enum", "values": ["1K", "2K"]},
                "aspect_ratio": {"type": "enum", "values": ["1:1", "16:9"]},
            },
        }], "video": []}

    async def endpoints(model_id):
        return PRICES

    async def constraints(model_id):
        return {}

    monkeypatch.setattr(sr, "SessionLocal", Session)
    monkeypatch.setattr(sr, "STUDIO_MEDIA_DIR", str(media))
    monkeypatch.setattr(sr, "_local_photo_jobs", {})
    monkeypatch.setattr(sr, "_openrouter_studio_models", models)
    monkeypatch.setattr(sr, "_openrouter_image_endpoints", endpoints)
    monkeypatch.setattr(sr, "get_model_constraints", constraints)
    monkeypatch.setattr(sr, "get_openrouter_api_key", lambda db: "sk-test")
    monkeypatch.setattr(sr, "load_settings", lambda: {})
    monkeypatch.setattr(sr, "get_user_setting", lambda key, user, default=None: default)
    monkeypatch.setattr(rq, "_running", {})
    monkeypatch.setattr(httpx, "AsyncClient", provider.client())
    return SimpleNamespace(provider=provider, session=Session)


def _request(user="alice"):
    return SimpleNamespace(state=SimpleNamespace(current_user=user), app=SimpleNamespace(state=SimpleNamespace()))


def _photo(**fields):
    return sr.PhotoGenRequest(**{"prompt": "a boat", "model": MODEL, **fields})


def _body(response):
    return response if isinstance(response, dict) else json.loads(response.body)


async def _order(user="alice", **fields):
    return await sr.generate_photo(_request(user), _photo(**fields))


# --- one order per id ------------------------------------------------------

async def test_the_same_id_is_paid_once(studio):
    first = _body(await _order(client_request_id=RID))
    again = await _order(client_request_id=RID)
    assert len(studio.provider.posts) == 1
    assert again.headers["X-Studio-Replayed"] == "1"
    assert _body(again)["id"] == first["id"]
    assert first["client_request_id"] == RID and first["outcome"] == "ok"


async def test_two_simultaneous_requests_are_one_order(studio):
    studio.provider.gate = asyncio.Event()
    orders = [asyncio.create_task(_order(client_request_id=RID)) for _ in range(5)]
    await asyncio.sleep(0.05)
    studio.provider.gate.set()
    ids = {_body(r)["id"] for r in await asyncio.gather(*orders)}
    assert len(studio.provider.posts) == 1 and len(ids) == 1


async def test_a_client_that_hangs_up_does_not_stop_the_order(studio):
    studio.provider.gate = asyncio.Event()
    call = asyncio.create_task(_order(client_request_id=RID))
    await asyncio.sleep(0.05)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    studio.provider.gate.set()
    assert _body(await _order(client_request_id=RID))["job_status"] == "completed"
    assert len(studio.provider.posts) == 1


async def test_an_id_belongs_to_its_owner(studio):
    await _order(client_request_id=RID)
    await _order(user="bob", client_request_id=RID)
    assert len(studio.provider.posts) == 2
    with pytest.raises(HTTPException) as exc:
        await sr.get_studio_request(_request("carol"), RID)
    assert exc.value.status_code == 404


async def test_the_id_survives_deleting_the_media(studio):
    media = _body(await _order(client_request_id=RID))
    await sr.delete_studio_media(_request(), media["id"])
    assert _body(await _order(client_request_id=RID))["id"] == media["id"]
    assert len(studio.provider.posts) == 1


async def test_a_different_order_under_a_used_id_is_a_conflict(studio):
    await _order(client_request_id=RID)
    clash = await _order(client_request_id=RID, prompt="a car")
    assert clash.status_code == 409 and _body(clash)["error_code"] == "request_id_conflict"
    assert len(studio.provider.posts) == 1


async def test_only_what_the_client_sent_is_compared(studio):
    await _order(client_request_id=RID)
    # Neither how to wait nor the cap changes what was ordered.
    again = await _order(client_request_id=RID, wait=False, max_cost_usd=5)
    assert again.headers["X-Studio-Replayed"] == "1"
    # Spelling out a default is a different request on the wire.
    assert (await _order(client_request_id=RID, aspect_ratio="16:9")).status_code == 409


# --- failures say what to do next ------------------------------------------

@pytest.mark.parametrize(("answer", "code", "outcome", "retryable"), [
    ((429, "slow down"), "rate_limited", "rejected", True),
    ((503, "busy"), "provider_unavailable", "rejected", True),
    ((402, "no credits"), "insufficient_credits", "rejected", False),
    ((401, "bad key"), "auth_failed", "rejected", False),
    ((403, "flagged"), "content_blocked", "blocked", False),
    ((400, "bad"), "invalid_request", "rejected", False),
    ((500, "oops"), "provider_error", "unknown", False),
    ((502, "invalid model response"), "provider_error", "unknown", False),
    ((200, {"data": [{}]}), "provider_error", "unknown", False),
    (httpx.ReadTimeout("late"), "timeout", "unknown", False),
    (httpx.RemoteProtocolError("cut"), "provider_error", "unknown", False),
])
async def test_failures_are_classified_and_never_resent(studio, answer, code, outcome, retryable):
    studio.provider.answer = answer
    failed = await _order(client_request_id=RID)
    again = await _order(client_request_id=RID)
    assert failed.status_code == again.status_code >= 400
    for body in (_body(failed), _body(again), await sr.get_studio_request(_request(), RID)):
        assert (body["error_code"], body["outcome"], body["retryable"]) == (code, outcome, retryable)
    assert len(studio.provider.posts) == 1


def _unreachable(url=None):
    """As anyio reports it: the reasons are only in what caused it."""
    error = httpx.ConnectError(
        "All connection attempts failed", request=httpx.Request("POST", url) if url else None)
    error.__cause__ = OSError("All connection attempts failed")
    error.__cause__.__cause__ = ExceptionGroup("multiple connection attempts failed", [
        OSError(101, "Network is unreachable"), ConnectionRefusedError(111, "Connection refused")])
    return error


async def test_a_connection_that_never_came_about_is_tried_again(studio, monkeypatch, caplog):
    monkeypatch.setattr(rq, "CONNECT_RETRIES", (0, 0))
    good, failures = studio.provider.answer, [_unreachable(), httpx.ConnectTimeout("late")]
    post = httpx.AsyncClient.post

    async def flaky(self, *args, **kwargs):
        studio.provider.answer = failures.pop(0) if failures else good
        return await post(self, *args, **kwargs)
    monkeypatch.setattr(httpx.AsyncClient, "post", flaky)
    assert _body(await _order(client_request_id=RID))["outcome"] == "ok"
    assert len(studio.provider.posts) == 3
    assert "Network is unreachable" in caplog.text and "Connection refused" in caplog.text


async def test_a_provider_out_of_reach_is_given_up(studio, monkeypatch):
    monkeypatch.setattr(rq, "CONNECT_RETRIES", (0, 0))
    studio.provider.answer = _unreachable()
    for _ in range(2):  # the second is the same order
        body = _body(await _order(client_request_id=RID))
        assert (body["error_code"], body["outcome"], body["retryable"]) == ("provider_unavailable", "rejected", True)
    assert len(studio.provider.posts) == 3


@pytest.mark.parametrize("why", ["redirected", "slow"])
async def test_no_second_attempt_when_in_doubt(studio, monkeypatch, why):
    monkeypatch.setattr(rq, "CONNECT_RETRIES", (0, 0))
    if why == "slow":
        monkeypatch.setattr(rq, "_CONNECT_PATIENCE", -1.0)
    studio.provider.answer = _unreachable("https://elsewhere.example/" if why == "redirected" else None)
    await _order(client_request_id=RID)
    assert len(studio.provider.posts) == 1


async def test_an_order_cut_off_by_a_restart_is_unknown_not_repeated(studio):
    studio.provider.gate = asyncio.Event()
    call = asyncio.create_task(_order(client_request_id=RID))
    await asyncio.sleep(0.05)
    assert (await sr.get_studio_request(_request(), RID))["outcome"] is None
    rq._running.clear()  # the process is gone
    sr._local_photo_jobs.clear()
    status = await sr.get_studio_request(_request(), RID)
    assert (status["job_status"], status["outcome"], status["error_code"]) == ("failed", "unknown", "interrupted")
    again = _body(await _order(client_request_id=RID))
    assert (again["job_status"], again["outcome"]) == ("failed", "unknown")
    assert len(studio.provider.posts) == 1
    # The provider answers after all: unknown becomes ok.
    studio.provider.gate.set()
    await call
    assert (await sr.get_studio_request(_request(), RID))["outcome"] == "ok"


async def test_an_unknown_id_is_not_found(studio):
    with pytest.raises(HTTPException) as exc:
        await sr.get_studio_request(_request(), "never-sent-1")
    assert exc.value.status_code == 404


@pytest.mark.parametrize("bad", ["short", "has space 1", "x" * 101, "../../etc"])
def test_malformed_ids_are_refused(bad):
    with pytest.raises(ValueError):
        _photo(client_request_id=bad)


async def test_requests_without_the_new_fields_behave_as_before(studio):
    first, second = await _order(), await _order()
    assert isinstance(first, dict) and first["id"] != second["id"]
    assert len(studio.provider.posts) == 2
    studio.provider.answer = (429, "slow down")
    with pytest.raises(HTTPException) as exc:
        await _order()
    assert exc.value.status_code == 500 and exc.value.detail == "OpenRouter API error: 429 slow down"


async def test_videos_get_the_same_protection(studio):
    studio.provider.answer = (202, {"id": "gen-1", "polling_url": "https://openrouter.ai/api/v1/videos/gen-1"})
    order = dict(prompt="waves", model="acme/film", client_request_id=RID)
    first = _body(await sr.generate_video(_request(), sr.VideoGenRequest(**order)))
    again = _body(await sr.generate_video(_request(), sr.VideoGenRequest(**order)))
    assert first["id"] == again["id"] and len(studio.provider.posts) == 1
    assert first["job_status"] == "pending" and first["outcome"] is None
    # The provider has a job number, so a restart does not make it unknown.
    rq._running.clear()
    assert (await sr.get_studio_request(_request(), RID))["job_status"] == "pending"


async def _video(**fields):
    return await sr.generate_video(_request(), sr.VideoGenRequest(**{
        "prompt": "waves", "model": "acme/film", "client_request_id": RID, **fields}))


async def test_an_accepted_video_is_found_even_if_recording_the_order_failed(studio, monkeypatch):
    studio.provider.answer = (202, {"id": "gen-1", "polling_url": "https://openrouter.ai/api/v1/videos/gen-1"})
    find, broken = rq._find, []

    def failing_find(db, *key):
        if studio.provider.posts and not broken:
            broken.append(1)
            raise RuntimeError("database is locked")
        return find(db, *key)

    monkeypatch.setattr(rq, "_find", failing_find)
    first = _body(await _video())
    status = await sr.get_studio_request(_request(), RID)
    assert broken and status["job_status"] == "pending" and status["media"]["id"] == first["id"]
    assert _body(await _video())["id"] == first["id"] and len(studio.provider.posts) == 1


async def test_failing_before_anything_is_sent_is_not_unknown(studio, monkeypatch):
    async def broken(*args):
        raise RuntimeError("no such bucket")

    monkeypatch.setattr(sr, "_get_preprocessed_s3_url", broken)
    failed = _body(await _video(media_references=[{"id": "st_x"}]))
    assert (failed["error_code"], failed["outcome"]) == ("internal_error", "rejected")
    assert studio.provider.posts == []


async def test_the_cap_covers_what_is_really_sent(studio, monkeypatch):
    # One second is raised to the shortest length the model makes, and sound
    # is on unless somebody turns it off.
    async def constraints(model_id):
        return {"supported_durations": [4, 6, 8], "pricing_skus": {
            "duration_seconds_with_audio": "0.40", "duration_seconds_without_audio": "0.20"}}

    monkeypatch.setattr(sr, "get_model_constraints", constraints)
    studio.provider.answer = (202, {"id": "gen-1", "polling_url": "https://openrouter.ai/api/v1/videos/gen-1"})
    over = await _video(duration=1, max_cost_usd=0.5)
    assert over.status_code == 422 and studio.provider.posts == []
    assert _body(await _video(duration=1, max_cost_usd=1.6))["estimated_cost_usd"] == 1.6


# As the catalogue describes them; the lengths and prices are what matters.
LONG_ONLY = {"supported_durations": [6, 10], "supported_resolutions": ["720p", "1080p"], "pricing_skus": {
    "duration_seconds_720p": "0.05", "duration_seconds_1080p": "0.08"}}
WITH_SOUND = {"supported_durations": [4, 6, 8], "supported_resolutions": ["720p", "4K"], "generate_audio": True,
              "pricing_skus": {"duration_seconds_with_audio": "0.40", "duration_seconds_without_audio": "0.20",
                               "duration_seconds_with_audio_4k": "0.60", "duration_seconds_without_audio_4k": "0.40"}}
PER_PICTURE = {"supported_durations": [5, 10], "supported_resolutions": ["480p"], "pricing_skus": {
    "duration_seconds_480p": "0.02", "reference_input_images": "0.04", "reference_duration_seconds_480p": "0.025"}}
UNLISTED = {"pricing_skus": {"duration_seconds": "0.1"}}  # nobody says how long its videos are


@pytest.mark.parametrize(("model", "settings", "pictures", "usd", "most"), [
    (LONG_ONLY, {"duration": 4, "resolution": "720p"}, 0, 0.2, 0.3),   # cannot make four seconds
    (LONG_ONLY, {"duration": 6, "resolution": "720p"}, 0, 0.3, 0.3),
    (LONG_ONLY, {"duration": 6}, 0, None, 0.48),                       # resolution open
    (WITH_SOUND, {"duration": 4, "resolution": "720p", "generate_audio": False}, 0, 0.8, 0.8),
    (WITH_SOUND, {"duration": 4, "resolution": "720p"}, 0, 0.8, 1.6),  # sound open
    (WITH_SOUND, {}, 0, 0.8, 4.8),                                     # everything open
    (PER_PICTURE, {"duration": 5, "resolution": "480p"}, 2, 0.1, 0.205),
    (UNLISTED, {"duration": 5}, 0, 0.5, None),
])
async def test_the_highest_price_is_the_one_the_order_is_held_against(
    studio, monkeypatch, model, settings, pictures, usd, most,
):
    async def constraints(model_id):
        return model

    monkeypatch.setattr(sr, "get_model_constraints", constraints)
    monkeypatch.setattr(sr, "_get_preprocessed_base64_data_url", lambda *args: "data:image/png;base64,x")
    studio.provider.answer = (202, {"id": "gen-1", "polling_url": "https://openrouter.ai/api/v1/videos/gen-1"})
    preview = await sr.estimate_cost(_request(), sr.CostEstimateRequest(
        model="acme/film", reference_image_count=pictures, **settings))
    assert preview["usd"] == (None if usd is None else pytest.approx(usd))
    assert preview["max_usd"] == (None if most is None else pytest.approx(most))

    frames = [{"id": f"st_{i}", "role": role} for i, role in enumerate(("first_frame", "last_frame")[:pictures])]
    order = dict(settings, media_references=frames, upload_method="base64")
    if most is None:
        assert _body(await _video(**order, max_cost_usd=1000))["error_code"] == "cost_limit"
        return
    refused = _body(await _video(**order, max_cost_usd=preview["max_usd"] - 0.001))
    assert refused["error_code"] == "cost_limit" and studio.provider.posts == []
    assert _body(await _video(**order, max_cost_usd=preview["max_usd"]))["estimated_cost_usd"] == preview["max_usd"]


async def test_a_continuation_of_an_unknown_length_has_no_highest_price(studio, monkeypatch):
    async def constraints(model_id):
        return {**LONG_ONLY, "supported_tasks": ["generate", "extend"]}

    monkeypatch.setattr(sr, "get_model_constraints", constraints)
    preview = await sr.estimate_cost(_request(), sr.CostEstimateRequest(
        model="acme/film", duration=6, resolution="720p", is_continuation=True))
    assert preview["usd"] == pytest.approx(0.3) and preview["max_usd"] is None


async def test_pictures_and_local_models_have_one_price(studio):
    for fields, usd in (({"model": MODEL, "resolution": "2K"}, 0.075), ({"model": MODEL}, None),
                        ({"model": "local/ep1/painter"}, 0.0)):
        preview = await sr.estimate_cost(_request(), sr.CostEstimateRequest(**fields))
        assert (preview["usd"], preview["max_usd"]) == (usd, usd)


async def test_a_repeat_that_does_not_want_to_wait_does_not(studio):
    studio.provider.gate = asyncio.Event()
    first = asyncio.create_task(_order(client_request_id=RID))
    await asyncio.sleep(0.05)
    repeat = _body(await asyncio.wait_for(_order(client_request_id=RID, wait=False), 1))
    assert repeat["job_status"] == "pending"
    studio.provider.gate.set()
    assert _body(await first)["id"] == repeat["id"]


async def test_a_repeat_carries_the_whole_answer(studio):
    first = _body(await _order(client_request_id=RID, background="transparent"))
    again = _body(await _order(client_request_id=RID, background="transparent"))
    assert again["ignored_parameters"] == first["ignored_parameters"] == ["background"]


# --- photos as jobs --------------------------------------------------------

async def test_wait_false_answers_at_once_and_finishes_later(studio):
    studio.provider.gate = asyncio.Event()
    started = _body(await _order(client_request_id=RID, wait=False))
    assert started["job_status"] == "pending" and started["id"].startswith("st_")
    studio.provider.gate.set()
    await sr._local_photo_jobs[started["id"]][0]
    done = await sr.check_video_job(_request(), started["id"])
    assert (done["job_status"], done["outcome"], done["width"], done["height"]) == ("completed", "ok", 1, 1)
    assert len(studio.provider.posts) == 1


async def test_a_failed_photo_job_reports_why(studio):
    studio.provider.answer = (402, "no credits")
    started = _body(await _order(client_request_id=RID, wait=False))
    await asyncio.gather(*[job[0] for job in sr._local_photo_jobs.values()])
    status = await sr.get_studio_request(_request(), RID)
    assert (status["job_status"], status["error_code"], status["retryable"]) == ("failed", "insufficient_credits", False)
    assert status["media"]["id"] == started["id"]


async def test_a_photo_job_lost_to_a_restart_may_have_been_billed(studio):
    studio.provider.gate = asyncio.Event()
    started = _body(await _order(wait=False))
    task = sr._local_photo_jobs.pop(started["id"])[0]
    lost = await sr.check_video_job(_request(), started["id"])
    task.cancel()
    assert (lost["job_status"], lost["outcome"], lost["retryable"]) == ("failed", "unknown", False)


# --- cost ------------------------------------------------------------------

async def test_the_cap_is_checked_before_anything_is_sent(studio):
    over = await _order(client_request_id=RID, resolution="2K", max_cost_usd=0.05)
    assert over.status_code == 422 and _body(over)["error_code"] == "cost_limit"
    assert studio.provider.posts == []
    # Nothing was sent, so the id is still free.
    assert _body(await _order(client_request_id=RID, resolution="2K", max_cost_usd=0.10))["estimated_cost_usd"] == 0.075


async def test_an_unknown_price_does_not_pass_a_cap(studio):
    assert (await _order(size="1000x1000", max_cost_usd=100)).status_code == 422
    assert studio.provider.posts == []


@pytest.mark.parametrize(("usage", "cost", "basis"), [({"cost": 0.031}, 0.031, "provider"), ({}, None, None)])
async def test_cost_is_only_what_the_provider_reports(studio, usage, cost, basis):
    studio.provider.answer = (200, {**studio.provider.answer[1], "usage": usage})
    media = await _order()
    assert (media["cost_usd"], media["cost_basis"]) == (cost, basis)


def _image(price, variant=None, unit="image", billable="output_image"):
    entry = {"billable": billable, "unit": unit, "cost_usd": price}
    return {**entry, "variant": variant} if variant else entry


NANO = "google/gemini-nano-banana-3"


@pytest.mark.parametrize(("pricing", "args", "usd"), [
    # Real shapes from GET /api/v1/images/models/{id}/endpoints, 2026-12-26.
    ([_image(0.04)], {}, 0.04),
    ([_image(0.04)], {"resolution": "4K"}, 0.04),
    ([_image(0.04)], {"output_count": 3}, 0.12),
    ([_image(0.03, "1k"), _image(0.075, "2k")], {"resolution": "2K"}, 0.075),
    ([_image(0.03, "1k"), _image(0.075, "2k")], {}, None),
    ([_image(0.046, "1k"), _image(0.046, "2k")], {}, 0.046),
    ([_image(0.03), _image(0.06, "2k")], {}, 0.03),
    ([_image(0.03), _image(0.06, "2k")], {"resolution": "2K"}, 0.06),
    ([_image(0.03), _image(0.06, "2k")], {"resolution": "4K"}, None),
    ([_image(0.01, "low_1k"), _image(0.02, "high_1k")], {"resolution": "1K"}, None),
    ([_image(0.01, "low_1k"), _image(0.02, "high_1k")], {"resolution": "1K", "quality": "high"}, 0.02),
    ([_image(0.02), _image(0.035, "high_resolution")], {}, None),
    ([_image(0.02), _image(0.035, "high_resolution")], {"resolution": "1K"}, 0.02),
    ([_image(0.03), _image(0.02, "high_thinking_surcharge", unit="request")], {}, 0.05),
    ([_image(0.02), _image(0.035, "high_resolution")], {"resolution": "2K"}, None),
    ([_image(0.03), _image(0.003, billable="input_image")], {"reference_image_count": 2}, 0.036),
    ([_image(0.1), _image(0.005, unit="request", billable="input_reference")], {"reference_image_count": 3}, 0.105),
    ([_image(0.06), _image(0.065, "style_references")], {}, 0.06),
    ([_image(0.06), _image(0.065, "style_references")], {"reference_image_count": 1}, None),
    ([_image(0.04)], {"resolution": "custom"}, 0.04),
    ([_image(0.03), _image(0.06, "2k")], {"resolution": "custom"}, None),
    ([_image(0.03, unit="megapixel")], {}, None),
    ([_image(3e-05, unit="token")], {}, None),
    ([], {}, None),
])
def test_image_prices(pricing, args, usd):
    result = estimate_image_cost([{"pricing": pricing}], model="acme/painter", **args)
    assert result["usd"] == (None if usd is None else pytest.approx(usd)) and result["basis"]


@pytest.mark.parametrize(("args", "usd"), [
    ({}, 0.0336), ({"resolution": "2K"}, 0.0504), ({"resolution": "4K"}, 0.1134), ({"resolution": "8K"}, 0.3402),
    ({"reference_image_count": 2, "prompt_token_usd": "0.0000015"}, 0.037),
    ({"reference_image_count": 2}, None),
    ({"completion_token_usd": "0.0000075"}, 0.0411),                    # with thinking
    ({"prompt_token_usd": "0.0000015", "prompt": "x" * 100_000}, 0.1836),
])
def test_nano_banana_is_priced_from_documented_token_counts(args, usd):
    pricing = [_image(3e-05, unit="token")]
    result = estimate_image_cost([{"pricing": pricing}, {"pricing": pricing}], model=NANO, **args)
    assert result["usd"] == (None if usd is None else pytest.approx(usd, abs=1e-4))


# Real price lists from GET /api/v1/videos/models, 2026-12-26.
VEO = {"duration_seconds_with_audio": "0.40", "duration_seconds_without_audio": "0.20",
       "duration_seconds_with_audio_4k": "0.60", "duration_seconds_without_audio_4k": "0.40"}
HEYGEN = {"duration_seconds_480p": "0.02", "long_duration_seconds_480p": "0.02", "reference_input_images": "0.04",
          "reference_duration_seconds_480p": "0.025", "long_reference_duration_seconds_480p": "0.025"}
WAN = {"duration_seconds_480p": "0.05", "duration_seconds_720p": "0.1", "input_video_seconds_480p": "0.05",
       "input_video_seconds_720p": "0.1"}
PICTURE, FILM = {"type": "image_url"}, {"type": "video_url"}


@pytest.mark.parametrize(("skus", "payload", "source", "usd"), [
    (VEO, {"duration": 4, "generate_audio": False}, None, 1.6),   # resolution open: 4K counts
    (VEO, {"duration": 4, "generate_audio": False, "resolution": "720p"}, None, 0.8),
    (VEO, {"duration": 4, "resolution": "720p"}, None, 1.6),
    (VEO, {"resolution": "720p"}, None, 3.2),                     # length open: the longest counts
    (HEYGEN, {"duration": 10, "resolution": "480p"}, None, 0.2),
    (HEYGEN, {"duration": 10, "resolution": "480p", "input_references": [PICTURE] * 3}, None, 0.37),
    (WAN, {"duration": 5, "resolution": "720p", "input_video": {}, "input_references": [FILM]}, 6.0, 1.1),
    (WAN, {"duration": 5, "resolution": "720p", "input_video": {}}, None, None),
    ({"cents_per_second_output": "28", "minimum_cents_per_generation": "56"}, {"duration": 1}, None, 1.12),
    ({"cents_per_second_output": "5", "minimum_cents_per_generation": "56"}, {"duration": 4}, None, 0.56),
    (HEYGEN, {"duration": 8, "resolution": "480p", "frame_images": [PICTURE]}, None, 0.24),
    ({"cents_per_second_output_low_720p": "10", "cents_per_second_output_high_720p": "12"},
     {"duration": 5, "resolution": "720p"}, None, 0.6),
    ({"video_tokens": "0.000007"}, {"duration": 5}, None, None),
    ({"duration_seconds": "0.1", "brand_new_fee": "9"}, {"duration": 5}, None, None),
    ({}, {"duration": 5}, None, None),
])
def test_the_most_a_video_can_cost(skus, payload, source, usd):
    result = video_cost_ceiling(skus, payload, supported_durations=[4, 6, 8], source_duration=source)
    assert result["usd"] == (None if usd is None else pytest.approx(usd)) and result["basis"]


@pytest.mark.parametrize(("payload", "source", "usd"), [
    ({"duration": 1}, None, None), ({"duration": -100}, None, None),
    ({"input_video": {}}, 6.0, 0.6), ({"input_video": {}, "duration": 1}, 6.0, 0.6),
])
def test_a_length_the_model_never_listed_is_not_trusted(payload, source, usd):
    assert video_cost_ceiling({"duration_seconds": "0.1"}, payload, source_duration=source)["usd"] == usd


def test_the_published_default_resolution_counts():
    skus = {"duration_seconds_480p": "0.05", "duration_seconds_720p": "0.1", "duration_seconds_1080p": "0.2"}
    args = dict(supported_durations=[4])
    assert video_cost_ceiling(skus, {"duration": 4}, **args)["usd"] == pytest.approx(0.8)
    assert video_cost_ceiling(skus, {"duration": 4}, default_resolution="720p", **args)["usd"] == pytest.approx(0.4)
    # An edit may keep the size of its source, and a size without a price says nothing.
    edit = {"task": "edit"}
    assert video_cost_ceiling(skus, edit, default_resolution="720p", source_duration=4)["usd"] == pytest.approx(0.8)
    assert video_cost_ceiling(skus, {"duration": 4}, default_resolution="1K", **args)["usd"] == pytest.approx(0.8)


def test_an_extension_may_bill_its_source_too():
    payload = {"task": "extend", "duration": 5}
    assert video_cost_ceiling({"duration_seconds": "0.1"}, payload, source_duration=6)["usd"] == pytest.approx(1.1)
    assert video_cost_ceiling({"duration_seconds": "0.1"}, payload)["usd"] is None


def test_an_open_price_names_the_published_span():
    result = estimate_image_cost([{"pricing": [_image(0.03, "1k"), _image(0.075, "2k")]}], model=MODEL)
    assert result["usd"] is None and result["usd_range"] == [0.03, 0.075]


# --- what reaches the provider ---------------------------------------------

@pytest.mark.parametrize(("fields", "sent", "ignored"), [
    ({}, {}, []),
    ({"aspect_ratio": "1:1", "resolution": "2K"}, {"aspect_ratio": "1:1", "resolution": "2K"}, []),
    ({"resolution": "8K", "background": "transparent"}, {}, ["resolution", "background"]),
    ({"size": "1024x1024", "aspect_ratio": "1:1"}, {"size": "1024x1024"}, ["aspect_ratio"]),
])
async def test_only_chosen_and_supported_parameters_are_sent(studio, fields, sent, ignored):
    media = await _order(**fields)
    payload = {k: v for k, v in studio.provider.posts[0][1].items() if k not in ("model", "prompt")}
    assert payload == sent and media["ignored_parameters"] == ignored


async def test_photos_remember_their_sources(studio, monkeypatch):
    sent = []
    monkeypatch.setattr(sr, "_get_preprocessed_base64_data_url", lambda i, c, o: sent.append(("small", i)) or "data:x")
    monkeypatch.setattr(sr, "_get_base64_data_url", lambda i, o: sent.append(("original", i)) or "data:x")
    first, second = await _order(), await _order()
    refs = [{"id": first["id"]}, {"id": "an-upload"}, {"id": second["id"]}]
    media = await _order(media_references=refs)
    assert media["source_media_id"] == first["id"]
    assert media["source_media_ids"] == [first["id"], second["id"]]
    await _order(media_references=refs[:1], reference_quality="original")
    assert [kind for kind, _ in sent] == ["small"] * 3 + ["original"]


# --- access and migration --------------------------------------------------

@pytest.mark.parametrize("call", [
    lambda r: sh.require_studio_privilege(r),
    lambda r: sr.studio_library(r, offset=0, limit=10),
    lambda r: sr.get_studio_media(r, "x.png"),
    lambda r: sr.get_studio_thumbnail(r, "x.jpg"),
    lambda r: sr.get_studio_models(r),
    lambda r: sr.get_model_constraints_endpoint(r, "acme/film"),
    lambda r: sr.get_studio_request(r, RID),
])
async def test_tokens_need_the_chat_scope(studio, call):
    request = _request()
    request.state = SimpleNamespace(api_token=True, api_token_owner="alice", api_token_scopes=["email:read"])
    with pytest.raises(HTTPException) as exc:
        result = call(request)
        if asyncio.iscoroutine(result):
            await result
    assert exc.value.status_code == 403


@pytest.mark.parametrize("fields", [{}, {"client_request_id": RID}, {"client_request_id": RID, "wait": False}])
async def test_a_hidden_photo_is_only_missing_from_the_library(studio, fields):
    def listed():
        return [m["id"] for m in sr.studio_library(_request(), offset=0, limit=100)["media"]]
    photo = _body(await _order(hidden=True, **fields))
    await asyncio.gather(*[job[0] for job in list(sr._local_photo_jobs.values())])
    done = await sr.check_video_job(_request(), photo["id"])
    assert (done["job_status"], done["hidden"], done["is_active"]) == ("completed", True, True)
    assert listed() == [] and sr.studio_library(_request(), offset=0, limit=100)["total"] == 0
    assert sr._resolve_media_path(photo["id"], "alice")  # usable as the source of the next step
    kept = await sr.update_studio_media(_request(), photo["id"], sr.MediaPatchRequest(hidden=False))
    assert kept["hidden"] is False and listed() == [photo["id"]]


def test_an_existing_database_gets_the_new_columns(monkeypatch, tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE studio_media (id VARCHAR PRIMARY KEY, owner VARCHAR, is_active BOOLEAN,"
                   " created_at DATETIME, job_status VARCHAR)")
        db.execute("INSERT INTO studio_media (id) VALUES ('st_old')")
    monkeypatch.setattr(database, "DATABASE_URL", f"sqlite:///{path}")
    for _ in range(2):
        database._migrate_add_studio_media_columns()
    with sqlite3.connect(path) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(studio_media)")}
        assert db.execute("SELECT id, cost_usd FROM studio_media").fetchall() == [("st_old", None)]
    assert {"client_request_id", "error_code", "cost_usd", "cost_basis", "estimated_cost_usd", "source_media_ids",
            "hidden", "grounding"} <= columns
