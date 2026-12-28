"""POST /api/studio/compose: existing layers back to one picture."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from PIL import Image
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import routes.studio.studio_compose as co
import routes.studio.studio_requests as rq
import routes.studio.studio_routes as sr
from core.database import Base, ModelEndpoint, StudioMedia, StudioRequest

RID = "compose-0001"
BLUE, RED, GREEN = (0, 0, 200), (200, 0, 0), (0, 200, 0)


def _layer(size, box, color):
    image = Image.new("RGBA", size, (0, 0, 0, 0))
    image.paste((*color, 255), box)
    return image


@pytest.fixture
def studio(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/studio.db")
    Base.metadata.create_all(bind=engine, tables=[
        ModelEndpoint.__table__, StudioMedia.__table__, StudioRequest.__table__])
    Session = sessionmaker(bind=engine)
    media = tmp_path / "media"
    media.mkdir()
    db = Session()

    def add(media_id, image, ext="png", fmt="PNG", save=None, **fields):
        name = f"{media_id}.{ext}"
        if image is not None:
            image.save(media / name, fmt, **(save or {}))
        db.add(StudioMedia(**{"id": media_id, "filename": name, "owner": "alice", "media_type": "photo", **fields}))

    # As after taking a picture apart: parts of another item, the changed one hidden.
    add("st_back", Image.new("RGB", (400, 200), BLUE), "jpg", "JPEG", parent_media_id="st_main")
    add("st_red", _layer((400, 200), (0, 0, 200, 200), RED), parent_media_id="st_main")
    add("st_green", _layer((800, 400), (200, 0, 400, 400), GREEN), hidden=True)
    add("st_webp", Image.new("RGB", (400, 200), BLUE), "webp", "WEBP", save={"lossless": True})
    add("st_square", _layer((400, 400), (0, 0, 50, 50), RED))
    add("st_near", _layer((404, 200), (0, 0, 202, 200), RED))
    add("st_opaque", Image.new("RGBA", (400, 200), (*RED, 255)))
    turned = Image.Exif()
    turned[0x0112] = 6
    add("st_turned", Image.new("RGB", (200, 400), BLUE), "jpg", "JPEG", save={"exif": turned})
    add("st_bob", _layer((400, 200), (0, 0, 50, 50), RED), owner="bob")
    add("st_gone", None)
    add("st_wait", None, job_status="pending")
    add("stv_film", None, "mp4", media_type="video")
    add("st_svg", None, "svg", media_type="vector")
    (media / "st_broken.png").write_bytes(b"not an image")
    add("st_broken", None)
    db.commit()
    db.close()
    monkeypatch.setattr(sr, "SessionLocal", Session)
    monkeypatch.setattr(sr, "STUDIO_MEDIA_DIR", str(media))
    monkeypatch.setattr(sr, "_local_photo_jobs", {})
    monkeypatch.setattr(rq, "_running", {})
    return SimpleNamespace(media=media, session=Session)


def _request(user="alice"):
    return SimpleNamespace(state=SimpleNamespace(current_user=user), app=SimpleNamespace(state=SimpleNamespace()))


def _body(response):
    return response if isinstance(response, dict) else json.loads(response.body)


async def _compose(*layers, user="alice", **fields):
    return await co.compose(_request(user), co.ComposeRequest(
        **{"client_request_id": RID, "layers": list(layers), **fields}))


async def _finish(rid=RID):
    await asyncio.gather(*[job[0] for job in list(sr._local_photo_jobs.values())])
    return await sr.get_studio_request(_request(), rid)


def _near(pixel, color):
    return pixel[3] == 255 and all(abs(a - b) < 6 for a, b in zip(pixel, color))


async def test_layers_are_stacked_in_the_size_of_the_background(studio):
    started = _body(await _compose("st_back", "st_red", "st_green"))
    assert started["job_status"] == "pending" and started["id"].startswith("st_")
    done = await _finish()
    media = done["media"]
    assert done["outcome"] == "ok" and media["generation_mode"] == "compose"
    assert (media["width"], media["height"]) == (400, 200)
    assert media["source_media_ids"] == ["st_back", "st_red", "st_green"]
    assert media["outputs"] in (None, []) and media["cost_usd"] is None and media["hidden"] is False
    image = Image.open(studio.media / media["filename"])
    assert image.format == "PNG"
    # Red, green in front of red, and the background where nothing lies.
    assert _near(image.getpixel((50, 100)), RED)
    assert _near(image.getpixel((150, 100)), GREEN)
    assert _near(image.getpixel((300, 100)), BLUE)


async def test_the_order_decides_what_is_in_front(studio):
    await _compose("st_back", "st_green", "st_red")
    media = (await _finish())["media"]
    assert _near(Image.open(studio.media / media["filename"]).getpixel((150, 100)), RED)


async def test_the_background_may_be_webp_or_turned_by_exif(studio):
    for rid, back in (("compose-webp", "st_webp"), ("compose-exif", "st_turned")):
        await _compose(back, "st_red", client_request_id=rid)
        media = (await _finish(rid))["media"]
        assert (media["job_status"], media["width"], media["height"]) == ("completed", 400, 200)


async def test_a_slightly_different_shape_is_scaled(studio):
    await _compose("st_back", "st_near")
    assert (await _finish())["media"]["width"] == 400


async def test_hidden_is_kept(studio):
    await _compose("st_back", "st_red", hidden=True)
    assert (await _finish())["media"]["hidden"] is True


@pytest.mark.parametrize("layer,status", [
    ("st_bob", 404), ("st_missing", 404), ("st_gone", 404), ("../media/st_red.png", 404),
    ("st_wait", 422), ("stv_film", 422), ("st_svg", 422), ("st_broken", 422), ("st_square", 422),
])
async def test_unusable_layers_are_refused_at_once(studio, layer, status):
    response = await _compose("st_back", layer)
    body = _body(response)
    assert response.status_code == status
    assert (body["error_code"], body["outcome"], body["retryable"]) == ("invalid_request", "rejected", False)
    db = studio.session()
    assert db.query(StudioMedia).filter(StudioMedia.generation_mode == "compose").count() == 0
    db.close()


async def test_without_an_id_a_foreign_background_is_refused_too(studio):
    with pytest.raises(HTTPException) as e:
        await _compose("st_bob", "st_red", client_request_id=None)
    assert e.value.status_code == 404


async def test_an_opaque_layer_fails_the_job(studio):
    await _compose("st_back", "st_opaque", "st_red")
    done = await _finish()
    assert done["job_status"] == "failed" and "st_opaque" in done["error"]
    assert (done["error_code"], done["outcome"], done["retryable"]) == ("invalid_request", "rejected", False)


async def test_a_repeat_is_the_same_order(studio):
    first = _body(await _compose("st_back", "st_red"))
    again = await _compose("st_back", "st_red")
    assert _body(again)["id"] == first["id"] and again.headers["x-studio-replayed"] == "1"
    assert (await _compose("st_back", "st_green")).status_code == 409
    await _finish()


async def test_a_restart_is_reported_as_free_and_retryable(studio):
    db = studio.session()
    db.add(StudioMedia(id="st_cut", filename="st_cut.png", owner="alice", media_type="photo",
                       job_status="pending", generation_mode="compose"))
    db.commit()
    assert sr.fail_orphaned_photo_jobs(db, "st_cut") == 1
    cut = db.get(StudioMedia, "st_cut")
    assert cut.error_code == "local_failed"
    assert rq.media_outcome(cut)["retryable"] is True
    db.close()


@pytest.mark.parametrize("layers", [["st_back"], ["st_back"] * 13, ["st_back", ""]])
def test_the_number_of_layers_is_limited(layers):
    with pytest.raises(ValidationError):
        co.ComposeRequest(layers=layers)


def test_the_route_is_registered():
    assert any(getattr(r, "path", "") == "/api/studio/compose" for r in sr.router.routes)
