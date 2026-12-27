"""POST /api/studio/image-ops end to end against a faked Google."""
import asyncio
import base64
import io
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import routes.studio.studio_image_ops as ops
import routes.studio.studio_requests as rq
import routes.studio.studio_routes as sr
from core.database import Base, ModelEndpoint, StudioCharacter, StudioMedia, StudioRequest

RID = "order-0001"
RED = (200, 0, 0)


def _png(size=(1024, 1024), color=(10, 20, 30)):
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


def _answer(*images, **usage):
    images = [i if isinstance(i, tuple) else ("image/png", i) for i in images or [_png(color=RED)]]
    return 200, {
        "candidates": [{"finishReason": "STOP", "content": {"parts": [
            {"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode()}} for mime, data in images
        ]}}],
        "usageMetadata": {
            "promptTokenCount": 2240, "candidatesTokenCount": 1120, "thoughtsTokenCount": 400,
            "candidatesTokensDetails": [{"modality": "IMAGE", "tokenCount": 1120}], **usage,
        },
    }


@pytest.fixture
def studio(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/studio.db")
    Base.metadata.create_all(bind=engine, tables=[
        ModelEndpoint.__table__, StudioMedia.__table__, StudioCharacter.__table__, StudioRequest.__table__,
    ])
    Session = sessionmaker(bind=engine)
    media = tmp_path / "media"
    media.mkdir()
    mask = Image.new("L", (512, 512), 0)
    mask.paste(255, (0, 0, 256, 512))
    mask.save(media / "mask.png")
    (media / "photo.png").write_bytes(_png())
    (media / "foreign.png").write_bytes(_png())
    db = Session()
    db.add_all([
        # Somebody's key for chats: never to be used here.
        ModelEndpoint(id="g", name="Gemini", base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                      api_key="chat-key", is_enabled=True),
        StudioMedia(id="st_photo", filename="photo.png", owner="alice"),
        StudioMedia(id="st_mask", filename="mask.png", owner="alice"),
        StudioMedia(id="st_foreign", filename="foreign.png", owner="bob"),
    ])
    db.commit()
    db.close()
    state = SimpleNamespace(posts=[], answer=_answer(), gate=None, session=Session, media=media)

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, headers=None):
            state.posts.append((url, json, headers))
            if state.gate is not None:
                await state.gate.wait()
            if isinstance(state.answer, Exception):
                raise state.answer
            status, body = state.answer
            return SimpleNamespace(status_code=status, text=str(body), json=lambda: body)

    monkeypatch.setattr(sr, "SessionLocal", Session)
    monkeypatch.setattr(sr, "STUDIO_MEDIA_DIR", str(media))
    monkeypatch.setattr(sr, "STUDIO_THUMBNAIL_DIR", str(tmp_path / "thumbs"))
    monkeypatch.setattr(sr, "_local_photo_jobs", {})
    monkeypatch.setattr(rq, "_running", {})

    async def catalogue():
        return {"photo": [], "video": []}

    monkeypatch.setattr(sr, "_openrouter_studio_models", catalogue)
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.delenv("ODYSSEUS_STUDIO_GOOGLE_MONTHLY_LIMIT_USD", raising=False)
    monkeypatch.setenv("ODYSSEUS_STUDIO_GOOGLE_API_KEY", "g-key")
    return state


def _request(user="alice"):
    return SimpleNamespace(state=SimpleNamespace(current_user=user), app=SimpleNamespace(state=SimpleNamespace()))


def _body(response):
    return response if isinstance(response, dict) else json.loads(response.body)


async def _op(user="alice", **fields):
    return await ops.image_op(_request(user), ops.ImageOpRequest(**{
        "client_request_id": RID, "operation": "inpaint", "source_id": "st_photo", "mask_id": "st_mask",
        "prompt": "make it red", **fields}))


async def _finish(rid=RID):
    await asyncio.gather(*[job[0] for job in list(sr._local_photo_jobs.values())])
    return await sr.get_studio_request(_request(), rid)


async def test_an_edit_changes_only_the_masked_half(studio):
    started = _body(await _op())
    assert started["job_status"] == "pending" and started["id"].startswith("st_")
    done = await _finish()
    media = done["media"]
    assert done["outcome"] == "ok" and media["generation_mode"] == "inpaint"
    assert media["source_media_id"] == "st_photo" and (media["width"], media["height"]) == (1024, 1024)
    assert media["cost_basis"] == "computed" and media["cost_usd"] == pytest.approx(0.03996)
    image = Image.open(studio.media / media["filename"])
    assert image.getpixel((100, 500)) == RED and image.getpixel((900, 500)) == (10, 20, 30)
    ((url, _, headers),) = studio.posts
    assert url.startswith("https://generativelanguage.googleapis.com/v1beta/") and "g-key" not in url
    assert headers == {"x-goog-api-key": "g-key"}


async def test_an_upscale_returns_what_google_made(studio):
    studio.answer = _answer(_png((2048, 2048), RED))
    await _op(operation="upscale", mask_id=None, prompt="", image_size="2K")
    assert (await _finish())["media"]["width"] == 2048


def _library(user="alice"):
    return {m["id"] for m in sr.studio_library(_request(user), offset=0, limit=100)["media"]}


async def test_layers_hang_on_the_main_image(studio):
    studio.answer = _answer(_png(color=RED), _png(color=(0, 9, 0)), _png(color=(0, 0, 9)))
    await _op(operation="layers", mask_id=None, prompt="")
    main = (await _finish())["media"]
    assert [(o["role"], o["index"]) for o in main["outputs"]] == [("background", 0), ("layer", 1), ("layer", 2)]
    ids = [o["media_id"] for o in main["outputs"]]
    assert main["id"] in _library() and not _library() & set(ids)
    # Each layer can be loaded and used as the source of the next step.
    assert all((studio.media / o["url"].rsplit("/", 1)[1]).is_file() for o in main["outputs"])
    await _op(client_request_id="order-0002", operation="upscale", source_id=ids[1], mask_id=None, prompt="")
    assert (await _finish("order-0002"))["media"]["source_media_id"] == ids[1]


def _object(box, size=(2048, 1024)):
    """A layer that shows one red block at *box* and a faint speck elsewhere."""
    image = Image.new("RGBA", size, (0, 0, 0, 0))
    if box:
        image.paste((*RED, 255), box)
    image.putpixel((0, 0), (255, 255, 255, 5))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


async def test_layers_come_with_small_previews_and_frames(studio):
    studio.answer = _answer(_png((2048, 1024)), _object((512, 256, 1536, 768)), _object(None))
    await _op(operation="layers", mask_id=None, prompt="")
    back, block, empty = (await _finish())["media"]["outputs"]
    assert (back["bbox"], block["bbox"], empty["bbox"]) == ([0, 0, 1, 1], [0.25, 0.25, 0.5, 0.5], None)
    assert (block["width"], block["height"], block["name"]) == (2048, 1024, None)
    name = block["preview_url"].rsplit("/", 1)[1]
    preview = Image.open(sr.get_studio_thumbnail(_request(), name).path).convert("RGBA")
    assert preview.size == (1024, 512) and preview.getpixel((900, 20))[3] == 0
    red, green, blue, alpha = preview.getpixel((512, 256))
    assert alpha == 255 and red > 180 and max(green, blue) < 20
    with pytest.raises(HTTPException):
        sr.get_studio_thumbnail(_request("bob"), name)


async def test_layers_carry_their_names_only_if_all_came(studio):
    names = {"operation": "layers", "mask_id": None, "prompt": "", "layer_names": ["ship", "astronaut"]}
    studio.answer = _answer(_png(), _object((0, 0, 9, 9)), _object((9, 9, 20, 20)))
    await _op(**names)
    assert [o["name"] for o in (await _finish())["media"]["outputs"]] == [None, "ship", "astronaut"]
    studio.answer = _answer(_png(), _object((0, 0, 9, 9)))
    await _op(client_request_id="order-0002", **names)
    assert [o["name"] for o in (await _finish("order-0002"))["media"]["outputs"]] == [None, None]
    refused = await _op(client_request_id="order-0003", **names, layer_count=6)
    assert _body(refused)["error_code"] == "invalid_request" and len(studio.posts) == 2


async def test_a_failed_preview_costs_no_layer(studio, monkeypatch):
    def broken(*args):
        raise OSError("disk full")
    monkeypatch.setattr(ops.google, "preview_part", broken)
    studio.answer = _answer(_png(), _object((0, 0, 9, 9)))
    await _op(operation="layers", mask_id=None, prompt="")
    done = await _finish()
    assert done["outcome"] == "ok"
    assert [(o["preview_url"], o["bbox"], o["width"]) for o in done["media"]["outputs"]] == [
        (None, None, 1024), (None, None, 2048)]


async def test_an_svg_is_a_download_that_cannot_run_scripts(studio):
    svg = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
    studio.answer = _answer(("image/svg+xml", svg), _png(color=RED))
    await _op(operation="vectorize", mask_id=None, prompt="")
    main = (await _finish())["media"]
    (vector,) = main["outputs"]
    assert main["filename"].endswith(".png") and vector["role"] == "vector"
    assert [vector[k] for k in ("preview_url", "width", "height", "bbox", "name")] == [None] * 5
    response = sr.get_studio_media(_request(), vector["url"].rsplit("/", 1)[1])
    assert response.headers["content-disposition"].startswith("attachment")
    # An SVG is no picture an image model could work from.
    with pytest.raises(HTTPException) as exc:
        sr._resolve_media_path(vector["media_id"], "alice")
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException):
        sr.get_studio_media(_request("bob"), vector["url"].rsplit("/", 1)[1])


def test_the_browser_gets_a_policy_that_runs_nothing():
    from fastapi import FastAPI, Response
    from fastapi.testclient import TestClient
    from core.middleware import SecurityHeadersMiddleware

    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)
    app.get("/api/studio/media/{name}")(lambda name: Response("x"))
    client = TestClient(app)
    svg, png = (client.get(f"/api/studio/media/{n}").headers["content-security-policy"] for n in ("a.SVG", "a.png"))
    assert svg.startswith("sandbox;") and "script-src" not in svg and "script-src" in png


async def test_deleting_the_main_image_deletes_its_layers(studio):
    studio.answer = _answer(_png(color=RED), _png())
    await _op(operation="layers", mask_id=None, prompt="")
    main = (await _finish())["media"]
    await sr.delete_studio_media(_request(), main["id"])
    db = studio.session()
    assert {m.is_active for m in db.query(StudioMedia).filter(StudioMedia.parent_media_id == main["id"])} == {False}
    db.close()


async def test_an_unusable_layer_still_counts_as_paid(studio):
    studio.answer = _answer(_png(color=RED), b"broken")
    await _op(operation="layers", mask_id=None, prompt="")
    assert (await _finish())["error_code"] == "provider_error"
    assert ops.image_ops_status(_request())["spent_this_month_usd"] > 0


async def test_a_missing_svg_is_reported(studio):
    await _op(operation="vectorize", mask_id=None, prompt="")
    assert (await _finish())["error_code"] == "provider_error"


@pytest.mark.parametrize("fields", [{"image_size": "2K"}, {"operation": "upscale", "image_size": "1K"}])
async def test_sizes_that_make_no_sense_are_refused(studio, fields):
    assert (await _op(**fields)).status_code == 422 and studio.posts == []


async def test_a_repeat_is_not_paid_again(studio):
    studio.gate = asyncio.Event()
    first = _body(await _op())
    again = await asyncio.wait_for(_op(), 1)
    assert _body(again)["id"] == first["id"] and again.headers["X-Studio-Replayed"] == "1"
    studio.gate.set()
    await _finish()
    assert _body(await _op())["job_status"] == "completed" and len(studio.posts) == 1


@pytest.mark.parametrize("fields", [
    {"source_id": "st_foreign"}, {"mask_id": "st_foreign"}, {"reference_ids": ["st_foreign"]}, {"source_id": "../x"},
])
async def test_only_own_images_can_be_used(studio, fields):
    refused = await _op(**fields)
    assert refused.status_code in (400, 404) and studio.posts == []


async def test_a_missing_mask_or_key_costs_nothing(studio, monkeypatch):
    assert _body(await _op(mask_id=None))["error_code"] == "invalid_request"
    assert ops.image_ops_status(_request())["available"] is True
    # Docker Compose passes a variable nobody set as an empty one.
    monkeypatch.setenv("ODYSSEUS_STUDIO_GOOGLE_API_KEY", " ")
    refused = _body(await _op(client_request_id="order-0002"))
    assert (refused["error_code"], refused["retryable"]) == ("not_configured", False)
    assert studio.posts == [] and ops.image_ops_status(_request())["available"] is False


@pytest.mark.parametrize(("answer", "code", "outcome", "retryable"), [
    ((429, {}), "rate_limited", "rejected", True),
    ((503, {}), "provider_unavailable", "rejected", True),
    ((400, {"error": {"details": [{"reason": "API_KEY_INVALID"}]}}), "auth_failed", "rejected", False),
    ((200, {"promptFeedback": {"blockReason": "SAFETY"}}), "content_blocked", "blocked", False),
    (httpx.ReadTimeout("late"), "timeout", "unknown", False),
])
async def test_failures_say_what_to_do(studio, answer, code, outcome, retryable):
    studio.answer = answer
    await _op()
    done = await _finish()
    assert (done["error_code"], done["outcome"], done["retryable"]) == (code, outcome, retryable)
    assert len(studio.posts) == 1


def _spend(studio, usd, **fields):
    db = studio.session()
    db.add(StudioMedia(**{
        "id": f"st_{len(db.query(StudioMedia).all())}", "filename": f"{datetime.now().timestamp()}.png",
        "model": "google-direct/gemini-nano-banana-3", "owner": "bob", "job_status": "completed",
        "cost_usd": usd, "created_at": datetime.utcnow(), **fields}))
    db.commit()
    db.close()


async def test_the_monthly_limit_covers_all_accounts(studio):
    _spend(studio, 9.99)
    refused = await _op()
    assert refused.status_code == 402 and _body(refused)["error_code"] == "budget_exceeded"
    assert _body(refused)["retryable"] is False and studio.posts == []


@pytest.mark.parametrize(("fields", "spent"), [
    ({"is_active": False}, 5.0),                                                            # deleted, still paid
    ({"cost_usd": None, "estimated_cost_usd": 5.0, "job_status": "pending"}, 5.0),
    ({"cost_usd": None, "estimated_cost_usd": 5.0, "job_status": "failed", "error_code": "timeout"}, 5.0),
    ({"cost_usd": None, "estimated_cost_usd": 5.0, "job_status": "failed", "error_code": "rate_limited"}, 0.0),
    ({"cost_usd": None, "estimated_cost_usd": 5.0, "job_status": "failed", "error_code": "content_blocked"}, 5.0),
    ({"created_at": datetime.utcnow() - timedelta(days=40)}, 0.0),
    ({"model": "google/gemini-nano-banana-3"}, 0.0),                                         # billed by OpenRouter
])
def test_what_counts_towards_the_limit(studio, fields, spent):
    _spend(studio, 5.0, **fields)
    assert ops.image_ops_status(_request())["spent_this_month_usd"] == spent


async def test_parallel_orders_cannot_share_the_last_of_the_budget(studio, monkeypatch):
    monkeypatch.setenv("ODYSSEUS_STUDIO_GOOGLE_MONTHLY_LIMIT_USD", "0.05")
    studio.gate = asyncio.Event()
    results = await asyncio.gather(*[_op(client_request_id=f"order-100{i}") for i in range(4)])
    studio.gate.set()
    await asyncio.gather(*[job[0] for job in list(sr._local_photo_jobs.values())])
    assert len(studio.posts) == 1
    assert sorted(_body(r).get("error_code") or "" for r in results) == [""] + ["budget_exceeded"] * 3


@pytest.mark.parametrize(("value", "limit"), [("", 10), ("25", 25), ("0", 0), ("-1", 10), ("nan", 10), ("ten", 10)])
def test_the_limit_comes_from_the_server(monkeypatch, value, limit):
    monkeypatch.setenv("ODYSSEUS_STUDIO_GOOGLE_MONTHLY_LIMIT_USD", value)
    assert ops.monthly_limit() == limit


def test_a_limit_of_zero_turns_the_operations_off(studio, monkeypatch):
    monkeypatch.setenv("ODYSSEUS_STUDIO_GOOGLE_MONTHLY_LIMIT_USD", "0")
    assert ops.image_ops_status(_request())["available"] is False


async def test_the_cap_of_one_order(studio):
    assert _body(await _op(max_cost_usd=0.01))["error_code"] == "cost_limit"
    assert studio.posts == []
    assert _body(await _op(max_cost_usd=0.10))["job_status"] == "pending"


def test_an_order_without_an_id_is_refused():
    with pytest.raises(ValueError):
        ops.ImageOpRequest(operation="upscale", source_id="st_photo")


async def test_the_price_is_known_beforehand(studio):
    edit = await sr._estimate(sr.CostEstimateRequest(model="-", operation="inpaint", resolution="1K"))
    large = await sr._estimate(sr.CostEstimateRequest(model="-", operation="upscale", resolution="8k"))
    assert edit["usd"] == pytest.approx(0.0445, abs=1e-4) and large["usd"] == pytest.approx(0.3419, abs=1e-4)
    # Nobody said how large, so it may be as large as the source.
    layers = [await sr._estimate(sr.CostEstimateRequest(model="-", operation="layers", resolution=r)) for r in (None, "4K")]
    assert layers[0]["usd"] == layers[1]["usd"]
    with pytest.raises(HTTPException):
        await sr._estimate(sr.CostEstimateRequest(model="-", operation="upscale", resolution="16K"))


def test_the_routes_are_registered():
    paths = {(r.path, m) for r in sr.router.routes for m in r.methods}
    assert {("/api/studio/image-ops", "GET"), ("/api/studio/image-ops", "POST")} <= paths
