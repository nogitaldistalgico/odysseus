"""POST /api/studio/import: an own upload becomes a Studio picture."""
import io
import json
from types import SimpleNamespace

import pytest
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import routes.studio.studio_import as si
import routes.studio.studio_requests as rq
import routes.studio.studio_routes as sr
import src.tool_utils
from core.database import Base, ModelEndpoint, StudioMedia, StudioRequest
from src.upload_handler import UploadHandler

RID = "import-0001"
PNG, JPG, GIF, TEXT, BOB, GONE = ("a" * 32 + ".png", "b" * 32 + ".jpg", "c" * 32 + ".gif", "d" * 32 + ".png",
                                  "e" * 32 + ".png", "f" * 32 + ".png")


def _bytes(fmt, size=(64, 32), **save):
    out = io.BytesIO()
    Image.new("RGB", size, (10, 20, 30)).save(out, fmt, **save)
    return out.getvalue()


@pytest.fixture
def studio(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/studio.db")
    Base.metadata.create_all(bind=engine, tables=[
        ModelEndpoint.__table__, StudioMedia.__table__, StudioRequest.__table__])
    media, root = tmp_path / "media", tmp_path / "uploads"
    day = root / "2026" / "12" / "29"
    media.mkdir()
    day.mkdir(parents=True)
    turned = Image.Exif()
    turned[0x0112] = 6
    files = {PNG: _bytes("PNG"), JPG: _bytes("JPEG", exif=turned), GIF: _bytes("GIF"), TEXT: b"no picture",
             BOB: _bytes("PNG")}
    index = {}
    for upload_id, data in files.items():
        owner = "bob" if upload_id == BOB else "alice"
        (day / upload_id).write_bytes(data)
        index[f"{owner}:{upload_id}"] = {"id": upload_id, "owner": owner, "path": str(day / upload_id)}
    (root / "uploads.json").write_text(json.dumps(index))
    monkeypatch.setattr(src.tool_utils, "_upload_handler", UploadHandler(str(tmp_path), str(root)))
    monkeypatch.setattr(sr, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(sr, "STUDIO_MEDIA_DIR", str(media))
    monkeypatch.setattr(sr, "UPLOAD_DIR", str(root))
    monkeypatch.setattr(rq, "_running", {})
    return SimpleNamespace(media=media, files=files)


def _request(user="alice"):
    return SimpleNamespace(state=SimpleNamespace(current_user=user), app=SimpleNamespace(state=SimpleNamespace()))


def _body(response):
    return response if isinstance(response, dict) else json.loads(response.body)


async def _take(upload_id, user="alice", **fields):
    return await si.import_picture(_request(user), si.ImportRequest(
        **{"client_request_id": RID, "upload_id": upload_id, **fields}))


async def test_an_upload_becomes_a_picture(studio):
    media = _body(await _take(PNG))
    assert media["id"].startswith("st_") and media["job_status"] == "completed" and media["outcome"] == "ok"
    assert (media["generation_mode"], media["width"], media["height"]) == ("upload", 64, 32)
    assert media["source_media_ids"] is None and media["cost_usd"] is None and media["hidden"] is False
    assert (studio.media / media["filename"]).read_bytes() == studio.files[PNG]
    # Usable for whatever comes next, and listed.
    assert sr._resolve_media_path(media["id"], "alice")
    assert [m["id"] for m in sr.studio_library(_request(), offset=0, limit=10)["media"]] == [media["id"]]


async def test_a_turned_photo_keeps_its_file_and_reports_what_is_seen(studio):
    media = _body(await _take(JPG, hidden=True))
    assert media["filename"].endswith(".jpg") and media["hidden"] is True
    assert (media["width"], media["height"]) == (32, 64)
    assert (studio.media / media["filename"]).read_bytes() == studio.files[JPG]


@pytest.mark.parametrize("upload_id,status", [
    (BOB, 404), (GONE, 404), ("../uploads.json", 404), ("uploads.json", 404), (GIF, 422), (TEXT, 422)])
async def test_foreign_and_unusable_files_are_refused(studio, upload_id, status):
    response = await _take(upload_id)
    assert response.status_code == status and _body(response)["error_code"] == "invalid_request"
    assert list(studio.media.iterdir()) == []


async def test_a_picture_too_large_is_refused(studio, monkeypatch):
    monkeypatch.setattr(si.google, "_UPSCALE_MAX_PIXELS", 100)
    assert (await _take(PNG)).status_code == 422


async def test_a_repeat_makes_no_second_copy(studio):
    first = _body(await _take(PNG))
    again = await _take(PNG)
    assert _body(again)["id"] == first["id"] and again.headers["x-studio-replayed"] == "1"
    assert len(list(studio.media.iterdir())) == 1
    assert (await _take(JPG)).status_code == 409


def test_the_route_is_registered():
    assert any(getattr(r, "path", "") == "/api/studio/import" for r in sr.router.routes)
