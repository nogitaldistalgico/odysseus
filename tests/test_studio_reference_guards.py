"""Two guards on Studio reference images.

* An upload may only serve as a reference for the user who owns it. The Studio
  used to search all of UPLOAD_DIR, so a known upload id of another user (or
  the upload index uploads.json itself) could be sent to an image model.
* Character images respect the model's declared max_image_references.
  References the caller attached explicitly are never dropped.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import routes.studio.studio_helpers as sh
import routes.studio.studio_routes as sr
import src.tool_utils
from core.database import Base, ModelEndpoint, StudioCharacter, StudioMedia
from src.upload_handler import UploadHandler

ALICE = "a" * 32 + ".png"
BOB = "b" * 32 + ".png"
ORPHAN = "c" * 32 + ".png"      # indexed without an owner
UNINDEXED = "d" * 32 + ".png"   # on disk, not in uploads.json


@pytest.fixture
def db_session(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine, tables=[
        ModelEndpoint.__table__, StudioMedia.__table__, StudioCharacter.__table__,
    ])
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(sr, "SessionLocal", Session)
    return Session


@pytest.fixture
def uploads(monkeypatch, tmp_path, db_session):
    root = tmp_path / "uploads"
    day = root / "2026" / "11" / "30"
    day.mkdir(parents=True)
    index = {}
    for upload_id, owner in ((ALICE, "alice"), (BOB, "bob"), (ORPHAN, None), (UNINDEXED, None)):
        path = day / upload_id
        Image.new("RGB", (8, 8), "red").save(path)
        if upload_id != UNINDEXED:
            index[f"{owner}:{upload_id}"] = {"id": upload_id, "owner": owner, "path": str(path)}
    (root / "uploads.json").write_text(json.dumps(index))
    handler = UploadHandler(str(tmp_path), str(root))
    monkeypatch.setattr(src.tool_utils, "_upload_handler", handler)
    monkeypatch.setattr(sr, "UPLOAD_DIR", str(root))
    monkeypatch.setattr(sr, "STUDIO_MEDIA_DIR", str(tmp_path / "studio"))
    return day


def _status(file_id, owner):
    with pytest.raises(HTTPException) as err:
        sr._resolve_media_path(file_id, owner)
    return err.value.status_code


def test_own_upload_resolves(uploads):
    assert sr._resolve_media_path(ALICE, "alice") == str((uploads / ALICE).resolve())


@pytest.mark.parametrize("file_id", [BOB, ORPHAN, UNINDEXED, "uploads.json"])
def test_foreign_or_unproven_uploads_are_not_found(uploads, file_id):
    assert _status(file_id, "alice") == 404


def test_without_a_handler_nothing_is_handed_out(uploads, monkeypatch):
    monkeypatch.setattr(src.tool_utils, "_upload_handler", None)
    assert _status(ALICE, "alice") == 404


@pytest.mark.parametrize("owner", ["", None])
def test_single_user_mode_still_resolves_any_upload(uploads, owner):
    # require_studio_privilege only yields no username in single-user modes.
    for upload_id in (ALICE, ORPHAN, UNINDEXED):
        assert sr._resolve_media_path(upload_id, owner).endswith(upload_id)


@pytest.mark.parametrize("owner", ["", None])
def test_the_upload_index_is_never_a_reference(uploads, owner):
    assert _status("uploads.json", owner) == 404


def test_photo_request_cannot_use_a_foreign_upload(uploads, db_session):
    req = sr.PhotoGenRequest(prompt="a cat", model="m/x", media_references=[{"id": BOB}])
    with pytest.raises(HTTPException) as err:
        asyncio.run(sr._photo_references(db_session(), req, "alice"))
    assert err.value.status_code == 404


# ---------------------------------------------------------------------------
# Reference limit
# ---------------------------------------------------------------------------

@pytest.fixture
def characters(monkeypatch, tmp_path, db_session):
    """Two characters of alice with three images each."""
    chars_dir = tmp_path / "chars"
    db = db_session()
    for char_id, name in (("c1", "Mira"), ("c2", "Jonas")):
        (chars_dir / char_id).mkdir(parents=True)
        names = [f"{i}.png" for i in range(3)]
        for filename in names:
            Image.new("RGB", (8, 8), "red").save(chars_dir / char_id / filename)
        db.add(StudioCharacter(id=char_id, owner_id="alice", name=name, images_json=json.dumps(names)))
    db.commit()
    db.close()
    monkeypatch.setattr(sr, "STUDIO_CHARACTERS_DIR", str(chars_dir))
    return db_session


def _apply(session, refs, limit, ids=("c1", "c2")):
    return asyncio.run(sr._apply_character_references(
        "Mira meets Jonas", list(ids), session(), refs, owner="alice", max_refs=limit,
    ))


def test_images_are_shared_evenly_under_the_limit(characters):
    refs = []
    prompt = _apply(characters, refs, 4)
    assert len(refs) == 4
    assert "reference images 1 to 2" in prompt and "reference images 3 to 4" in prompt


def test_a_spare_slot_goes_to_one_character(characters):
    refs = []
    prompt = _apply(characters, refs, 5)
    assert len(refs) == 5
    assert "reference images 1 to 3" in prompt and "reference images 4 to 5" in prompt


def test_attached_references_count_and_are_kept(characters):
    scene = {"type": "image_url", "image_url": {"url": "scene"}}
    refs = [scene]
    prompt = _apply(characters, refs, 3, ids=("c1",))
    assert len(refs) == 3 and refs[0] is scene
    assert "reference images 2 to 3" in prompt


@pytest.mark.parametrize("limit", [None, 0])
def test_unknown_limit_sends_every_image(characters, limit):
    refs = []
    _apply(characters, refs, limit)
    assert len(refs) == 6


@pytest.mark.parametrize("attached, limit", [(0, 1), (2, 2), (3, 2)])
def test_a_character_without_a_slot_is_an_error(characters, attached, limit):
    refs = [{"type": "image_url", "image_url": {"url": str(i)}} for i in range(attached)]
    with pytest.raises(HTTPException) as err:
        _apply(characters, refs, limit)
    assert err.value.status_code == 400
    assert f"at most {limit} reference image" in err.value.detail


def test_attached_references_alone_are_not_policed(characters):
    refs = [{"type": "image_url", "image_url": {"url": str(i)}} for i in range(3)]
    _apply(characters, refs, 1, ids=())
    assert len(refs) == 3


def test_only_a_declared_photo_limit_counts(monkeypatch):
    async def models():
        return {"photo": [], "video": []}

    monkeypatch.setattr(sr, "_openrouter_studio_models", models)
    monkeypatch.setattr(sr, "_declared_photo_ref_limits", {"m/declared": 3})
    assert asyncio.run(sr._openrouter_photo_ref_limit("m/declared")) == 3
    assert asyncio.run(sr._openrouter_photo_ref_limit("m/guessed")) is None


class _ListingClient:
    """Fake for the four OpenRouter listing calls."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, **kwargs):
        if url.endswith("/images/models"):
            data = [{"id": "m/declared", "supported_parameters": {"input_references": {"max": 3}}}]
        elif "output_modalities=image" in url:
            data = [
                {"id": i, "architecture": {"input_modalities": ["text", "image"]}}
                for i in ("m/declared", "m/guessed")
            ]
        else:
            data = []
        return SimpleNamespace(status_code=200, json=lambda: {"data": data})


def test_listing_records_declared_limits_only(monkeypatch, tmp_path):
    monkeypatch.setattr(sr.httpx, "AsyncClient", _ListingClient)
    monkeypatch.setattr(sr, "_studio_models_cache", None)
    monkeypatch.setattr(sr, "_STUDIO_MODELS_COPY", str(tmp_path / "studio_models.json"))
    monkeypatch.setattr(sr, "_studio_models_cache_time", 0)
    monkeypatch.setattr(sr, "_declared_photo_ref_limits", {})

    listing = asyncio.run(sr._fetch_studio_models())

    assert sr._declared_photo_ref_limits == {"m/declared": 3}
    # The public listing is unchanged: the guess of 1 is still advertised.
    assert [m["max_image_references"] for m in listing["photo"]] == [3, 1]


def test_local_photo_request_uses_the_endpoint_limit(characters, monkeypatch):
    db = characters()
    db.add(ModelEndpoint(id="img1", name="Local", base_url="http://192.168.1.20:8188",
                         model_type="image", is_enabled=True, cached_models='["flux"]'))
    db.commit()

    async def catalog(base, headers, path="/models"):
        return {"flux": {"id": "flux", "max_image_references": 2}}

    monkeypatch.setattr(sr, "_local_catalog", catalog)
    req = sr.PhotoGenRequest(prompt="Mira meets Jonas", model="local/img1/flux", character_ids=["c1", "c2"])

    _, _, payload = asyncio.run(sr._prepare_local_photo(db, req, req.model, "alice"))

    assert len(payload["input_references"]) == 2
