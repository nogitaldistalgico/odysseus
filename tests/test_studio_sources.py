"""source_media_ids names every Studio item a video, still or part is made from."""
import json

from PIL import Image

import routes.studio.studio_clips as clips
import routes.studio.studio_ffmpeg as ff
import routes.studio.studio_routes as sr
import src.s3_utils
from core.database import StudioMedia
from tests.test_studio_video_edit import GROK, WAN, _request, studio  # noqa: F401


def _pictures(state, *names, owner="alice"):
    db = sr.SessionLocal()
    for name in names:
        Image.new("RGB", (640, 360), (9, 9, 9)).save(state.media / f"{name}.png")
        db.add(StudioMedia(id=name, filename=f"{name}.png", owner=owner, media_type="photo"))
    db.commit()
    db.close()


def _refs(**roles):
    return [{"id": i, "type": "image", "role": r} for r, i in roles.items()]


def _stored(media_id):
    db = sr.SessionLocal()
    try:
        return db.get(StudioMedia, media_id)
    finally:
        db.close()


async def test_a_video_from_a_start_picture_names_it(studio):  # noqa: F811
    _pictures(studio, "st_first", "st_ref")
    media = await sr.generate_video(_request(), sr.VideoGenRequest(
        prompt="go", model=WAN, upload_method="base64", media_references=_refs(first_frame="st_first", reference="st_ref")))
    assert media["source_media_ids"] == ["st_first", "st_ref"]
    # It continues no video, so the older field stays as it was.
    assert media["source_media_id"] is None
    plain = await sr.generate_video(_request(), sr.VideoGenRequest(prompt="go", model=WAN))
    assert plain["source_media_ids"] is None


async def test_the_older_way_to_name_pictures_counts_too(studio):  # noqa: F811
    _pictures(studio, "st_one", "st_two")
    media = await sr.generate_video(_request(), sr.VideoGenRequest(prompt="go", model=WAN, base_media_id="st_one, st_two"))
    assert media["source_media_ids"] == ["st_one", "st_two"]


async def test_a_continued_video_names_the_one_before(studio):  # noqa: F811
    media = await sr.extend_video(_request(), sr.VideoExtendRequest(
        source_video_id="stv_six", prompt="more", model=GROK, use_real_continuation=True))
    assert media["source_media_ids"] == ["stv_six"]
    # Until it is finished this field also says that both are to be joined.
    assert _stored(media["id"]).source_media_id == "stv_six:concat"


async def test_a_changed_video_names_source_and_references(studio, monkeypatch):  # noqa: F811
    _pictures(studio, "st_ref")
    # Pictures go through the same faked storage as videos.
    monkeypatch.setattr(src.s3_utils, "upload_video_and_get_presigned_url", sr.upload_video_and_get_presigned_url)
    media = await sr.edit_video(_request(), sr.VideoEditRequest(
        source_video_id="stv_six", prompt="snow", model=WAN, upload_method="base64", media_references=_refs(reference="st_ref")))
    assert media["source_media_ids"] == ["stv_six", "st_ref"] and media["source_media_id"] == "stv_six"


async def test_a_still_names_its_video(studio, monkeypatch):  # noqa: F811
    async def frame(path, at):
        return b"png"
    monkeypatch.setattr(ff, "is_ffmpeg_available", lambda: True)
    monkeypatch.setattr(ff, "get_video_info", sr.get_video_info)
    monkeypatch.setattr(ff, "extract_frame_at", frame)
    found = await clips.frames(_request(), clips.FramesRequest(source_id="stv_six", times=[1.0]))
    assert json.loads(_stored(found["frames"][0]["media_id"]).source_media_ids) == ["stv_six"]
