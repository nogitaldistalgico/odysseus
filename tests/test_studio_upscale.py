"""Scaling a video up with FLUX Video Upscale.

The model entry is the one of GET /api/v1/videos/models as of 2026-12-29.
OpenRouter and S3 are faked; what happens to the delivered file also runs for
real where ffmpeg is installed.
"""
import json
import shutil
import subprocess
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import routes.studio.studio_ffmpeg as ff
import routes.studio.studio_requests as rq
import routes.studio.studio_routes as sr
import routes.studio.studio_upscale as up
import src.s3_utils as s3
from core.database import Base, ModelEndpoint, StudioMedia, StudioRequest
from routes.studio.studio_preprocess import supports_video_editing

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg is not installed")

ENTRY = {
    "id": up.MODEL, "name": "Black Forest Labs: FLUX Video Upscale V2", "supported_tasks": None,
    "upscale_factor": {"min": 1, "max": 5}, "creativity": [0, 1], "generate_audio": False,
    "pricing_skus": {"cents_per_megapixel_second_precise": "3.5", "cents_per_megapixel_second_creative": "5"},
    "allowed_passthrough_parameters": ["safety_tolerance"], "required_input_modalities": ["video"],
    "input_modalities": [{"type": "text"}, {"type": "video"}], "supported_frame_images": None,
    "description": "A video upscaling model. It increases video resolution up to 3x in Precise mode.",
}
# What ffprobe says about the source, by default a 720p film of 10 s.
FILM = {"duration": 10.0, "video_duration": 10.0, "width": 1280, "height": 720, "fps": 24.0, "has_audio": False}
POLL = "https://openrouter.ai/api/v1/videos/gen-vid-9"


class _Stream:
    """client.stream() on top of a fake client's get()."""

    def __init__(self, client, url, headers):
        self._args = client, url, headers

    async def __aenter__(self):
        client, url, headers = self._args
        resp = await client.get(url, headers=headers)

        async def chunks():
            yield resp.content
        return SimpleNamespace(status_code=resp.status_code, aiter_bytes=chunks)

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def studio(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/studio.db")
    Base.metadata.create_all(bind=engine, tables=[
        ModelEndpoint.__table__, StudioMedia.__table__, StudioRequest.__table__])
    Session = sessionmaker(bind=engine)
    media = tmp_path / "media"
    media.mkdir()
    db = Session()
    for name, owner, kind in (("stv_film", "alice", "video"), ("stv_bob", "bob", "video"), ("st_pic", "alice", "photo")):
        (media / f"{name}.mp4").write_bytes(b"x")
        db.add(StudioMedia(id=name, filename=f"{name}.mp4", owner=owner, media_type=kind, prompt="a film",
                           generation_mode="concat"))
    db.commit()
    db.close()
    state = SimpleNamespace(posts=[], uploads=[], media=media, session=Session, info=dict(FILM),
                            entry=ENTRY, delivered=b"x", answer={"id": "gen-vid-9", "polling_url": POLL})

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, headers=None):
            state.posts.append(json)
            return SimpleNamespace(status_code=202, text="", json=lambda: state.answer)

        def stream(self, method, url, headers=None):
            return _Stream(self, url, headers)

        async def get(self, url, headers=None):
            if url == POLL:
                done = {"status": "completed", "unsigned_urls": ["https://openrouter.ai/out.mp4"],
                        "usage": {"cost": 0.71}}
                return SimpleNamespace(status_code=200, text="", json=lambda: done)
            return SimpleNamespace(status_code=200, content=state.delivered, raise_for_status=lambda: None)

    async def constraints(model_id):
        return state.entry if model_id == up.MODEL else {}

    async def upload(path, name, expiration=60):
        state.uploads.append((name, expiration))
        return f"https://s3.example/{name}"

    async def delete(names):
        pass

    async def info(path):
        return dict(state.info)

    async def no_thumbnail(media):
        return None

    monkeypatch.setattr(sr, "SessionLocal", Session)
    monkeypatch.setattr(sr, "STUDIO_MEDIA_DIR", str(media))
    monkeypatch.setattr(sr, "get_model_constraints", constraints)
    monkeypatch.setattr(sr, "get_openrouter_api_key", lambda db: "sk-test")
    monkeypatch.setattr(sr, "upload_video_and_get_presigned_url", upload)
    monkeypatch.setattr(sr, "_generate_thumbnail", no_thumbnail)
    monkeypatch.setattr(ff, "is_ffmpeg_available", lambda: True)
    monkeypatch.setattr(sr, "is_ffmpeg_available", lambda: True)
    monkeypatch.setattr(ff, "get_video_info", info)
    monkeypatch.setattr(sr, "get_video_info", info)
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(rq, "_running", {})
    monkeypatch.setattr(s3, "delete_objects", delete)
    return state


def _request(user="alice"):
    return SimpleNamespace(state=SimpleNamespace(current_user=user), app=SimpleNamespace(state=SimpleNamespace()))


def _body(response):
    return response if isinstance(response, dict) else json.loads(response.body)


async def _order(**fields):
    return await up.upscale_video(_request(), up.VideoUpscaleRequest(**{"source_video_id": "stv_film", **fields}))


def _estimate(**fields):
    return sr.estimate_cost(_request(), sr.CostEstimateRequest(
        **{"operation": "upscale_video", "source_video_id": "stv_film", **fields}))


async def test_the_order_is_what_the_guide_describes(studio):
    media = await _order()
    (payload,) = studio.posts
    assert payload == {
        "model": up.MODEL, "prompt": "Upscale this clip.", "upscale_factor": 1.5, "creativity": 0,
        "input_references": [{"type": "video_url", "video_url": {"url": f"https://s3.example/{studio.uploads[0][0]}"}}],
    }
    ((name, seconds),) = studio.uploads
    assert name.startswith("studio_exports/") and name.endswith(".mp4") and seconds == 1800
    assert (media["job_status"], media["job_id"], media["generation_mode"]) == ("pending", POLL, "upscale")
    assert (media["width"], media["height"], media["source_media_id"]) == (1920, 1080, "stv_film")
    assert media["source_media_ids"] == ["stv_film"] and media["hidden"] is False and media["prompt"] == "a film"


@pytest.mark.parametrize(("size", "resolution", "factor"), [
    ((1280, 720), "1080p", 1.5), ((720, 1280), "1080p", 1.5), ((640, 360), "1080p", 3.0),
    ((848, 480), "1080p", 2.25), ((1470, 630), "1080p", 1.7143),
    ((1280, 720), "2K", 2.0), ((1920, 1080), "2K", 1.3334), ((854, 480), "2K", 3.0),
    ((1280, 720), "4K", 3.0), ((1080, 1920), "4K", 2.0), ((1470, 630), "2K", 2.2858),
])
async def test_the_factor_comes_from_the_shorter_side(studio, size, resolution, factor):
    studio.info.update(width=size[0], height=size[1])
    await _order(resolution=resolution)
    assert studio.posts[0]["upscale_factor"] == factor
    assert min(size) * factor >= up.RESOLUTIONS[resolution]


@pytest.mark.parametrize(("change", "fields"), [
    ({"width": 1920, "height": 1080}, {}),             # already that large
    ({"width": 480, "height": 270}, {}),               # four times
    ({"duration": 301.0, "video_duration": 301.0}, {}),     # too long
    ({"width": None}, {}),                             # unreadable
    ({"width": 2560, "height": 1440}, {"resolution": "2K"}),
    ({"width": 640, "height": 360}, {"resolution": "2K"}),  # four times
    ({"width": 1278, "height": 718}, {"resolution": "4K"}),  # a little more than three times
    ({"width": 2520, "height": 1080}, {"resolution": "4K"}),  # 5040x2160: no phone plays that
    ({"average_fps": 120.0}, {"resolution": "4K"}),
])
async def test_what_cannot_work_costs_nothing(studio, change, fields):
    studio.info.update(change)
    refused = _body(await _order(client_request_id="upscale-01", **fields))
    assert refused["error_code"] == "invalid_request" and studio.posts == studio.uploads == []


async def test_a_published_length_limit_counts(studio):
    studio.entry = {**ENTRY, "input_modalities": [
        {"type": "video", "supported_inputs": {"max_duration_seconds": {"value": 8}}}]}
    for call in (_order(), _estimate()):
        with pytest.raises(HTTPException) as refused:
            await call
        assert refused.value.status_code == 422
    assert studio.posts == [] and up._max_seconds(studio.entry) == 8


@pytest.mark.parametrize(("source", "status"), [("stv_bob", 404), ("nope", 404), ("st_pic", 400)])
async def test_only_own_videos(studio, source, status):
    for call in (_order(source_video_id=source), _estimate(source_video_id=source)):
        with pytest.raises(HTTPException) as refused:
            await call
        assert refused.value.status_code == status
    assert studio.posts == studio.uploads == []


async def test_the_estimate_is_the_ceiling_of_the_order(studio):
    # 1920x1080 = 2.0736 MP, 10 s, 3.5 ct.
    priced = await _estimate()
    assert priced["usd"] == pytest.approx(0.7258, abs=0.0001) and priced["model"] == up.MODEL
    refused = _body(await _order(client_request_id="upscale-02", max_cost_usd=0.72))
    assert refused["error_code"] == "cost_limit" and studio.posts == studio.uploads == []
    media = _body(await _order(client_request_id="upscale-02", max_cost_usd=0.73))
    assert media["estimated_cost_usd"] == priced["usd"] and len(studio.posts) == 1


@pytest.mark.parametrize(("fps", "resolution"), [(60.0, "4K"), (120.0, "2K"), (240.0, "1080p")])
async def test_fast_films_a_phone_can_play_are_taken(studio, fps, resolution):
    studio.info.update(average_fps=fps, fps=90000.0)  # the latter: only a time base
    await _order(resolution=resolution)
    assert len(studio.posts) == 1


@pytest.mark.parametrize(("resolution", "megapixels"), [("1080p", 2.0736), ("2K", 3.6864), ("4K", 8.2944)])
async def test_the_price_follows_the_pixels_of_the_result(studio, resolution, megapixels):
    priced = await _estimate(resolution=resolution)
    assert priced["usd"] == pytest.approx(0.035 * megapixels * 10, abs=0.0001)


async def test_an_unknown_size_is_refused(studio):
    with pytest.raises(ValueError):
        up.VideoUpscaleRequest(source_video_id="stv_film", resolution="8K")
    with pytest.raises(HTTPException) as refused:
        await _estimate(resolution="8K")
    assert refused.value.status_code == 422


async def test_an_unknown_price_does_not_pass_a_cap(studio):
    studio.entry = {**ENTRY, "pricing_skus": {}}
    refused = _body(await _order(client_request_id="upscale-03", max_cost_usd=100))
    assert refused["error_code"] == "cost_limit" and studio.posts == []


async def test_the_same_id_is_paid_once(studio):
    first = _body(await _order(client_request_id="upscale-04"))
    again = await _order(client_request_id="upscale-04")
    assert again.headers["X-Studio-Replayed"] == "1" and _body(again)["id"] == first["id"]
    other = await _order(client_request_id="upscale-04", hidden=True)
    assert _body(other)["error_code"] == "request_id_conflict" and len(studio.posts) == 1


async def test_an_answer_without_a_polling_link_is_still_fetched(studio):
    studio.answer = {"id": "gen-vid-9"}
    media = await _order()
    assert sr._poll_url_for(media["job_id"]) == POLL


async def test_the_finished_video_keeps_the_reported_cost_and_hidden(studio, monkeypatch):
    async def finish(path, source):
        assert source == str(studio.media / "stv_film.mp4")
        return "a note"

    monkeypatch.setattr(up, "finish", finish)
    media = await _order(hidden=True)
    done = await sr.check_video_job(_request(), media["id"])
    assert (done["job_status"], done["error"], done["cost_usd"], done["hidden"]) == ("completed", "a note", 0.71, True)


async def test_an_unlisted_model_orders_nothing(studio):
    studio.entry = {}
    refused = _body(await _order(client_request_id="upscale-05"))
    assert refused["error_code"] == "provider_unavailable" and studio.posts == []


async def test_the_models_say_whether_it_can_be_done(studio, monkeypatch):
    assert supports_video_editing({"supported_parameters": [], **ENTRY}) is False

    async def catalogue():
        return {"photo": [], "video": []}

    async def local(targets):
        return [], []

    monkeypatch.setattr(sr, "_openrouter_studio_models", catalogue)
    monkeypatch.setattr(sr, "local_studio_models", local)
    monkeypatch.setattr(sr, "require_api_token_scope", lambda request, scope: None)
    for name in ("ENDPOINT_URL", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "BUCKET_NAME"):
        monkeypatch.setenv(f"S3_{name}", "x")
    assert (await sr.get_studio_models(_request()))["video_upscale"] == {
        "available": True, "model": up.MODEL, "model_name": ENTRY["name"],
        "resolutions": ["1080p", "2K", "4K"], "max_factor": 3, "max_seconds": 300}
    monkeypatch.delenv("S3_BUCKET_NAME")
    assert "video_upscale" not in await sr.get_studio_models(_request())


@pytest.mark.parametrize(("picture", "container", "billed"), [(10.0, 10.0, 10), (10.04, 10.04, 11), (10.0, 10.02, 11)])
async def test_the_ceiling_is_never_below_what_is_sent(studio, picture, container, billed):
    studio.info.update(video_duration=picture, duration=container)
    priced = await _estimate()
    assert priced["usd"] >= 0.035 * 2.0736 * billed - 1e-9 and priced["usd"] < 0.035 * 2.0736 * billed + 0.0001


# --- The delivered file, with real ffmpeg -----------------------------------

def _make(path, *args):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args, str(path)], check=True)


def _video(path, *codec, size="480x270", seconds=2, rate="24", sound=None):
    audio = ["-f", "lavfi", "-i", f"sine={sound}:d={seconds}"] if sound else []
    _make(path, "-f", "lavfi", "-i", f"testsrc=s={size}:r={rate}:d={seconds}", *audio,
          *(codec or ("-c:v", "libx264", "-pix_fmt", "yuv420p")))


def _streams(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
                         check=True, capture_output=True).stdout
    return {s["codec_type"]: s for s in json.loads(out)["streams"]}


def _sound_bytes(path):
    """The compressed sound itself, packet by packet."""
    return subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(path), "-map", "0:a", "-c", "copy",
                           "-f", "md5", "-"], check=True, capture_output=True).stdout


@needs_ffmpeg
async def test_a_silent_result_gets_the_sound_of_a_cut_film(tmp_path):
    parts = []
    for name, rate, tone in (("a", "24", 440), ("b", "25", 880)):
        _video(tmp_path / f"{name}.mp4", size="320x180", rate=rate, sound=tone)
        parts.append({**await ff.get_video_info(str(tmp_path / f"{name}.mp4")),
                      "path": str(tmp_path / f"{name}.mp4"), "duration": 2.0})
    from routes.studio import studio_clips as clips
    film, result = tmp_path / "film.mp4", tmp_path / "result.mp4"
    assert (await ff._run_ffmpeg(clips.concat_command(parts, str(film))))[0] == 0
    _video(result, seconds=4)

    assert await up.finish(str(result), str(film)) is None
    streams = _streams(result)
    assert (streams["video"]["width"], streams["video"]["nb_frames"]) == (480, "96")
    assert streams["audio"]["codec_name"] == "aac" and _sound_bytes(result) == _sound_bytes(film)
    for kind in ("video", "audio"):
        assert float(streams[kind]["start_time"]) == pytest.approx(0, abs=0.03)
        assert float(streams[kind]["duration"]) == pytest.approx(4, abs=0.09)
    data = result.read_bytes()
    assert data.index(b"moov") < data.index(b"mdat")


@needs_ffmpeg
@pytest.mark.parametrize("source_sound", [440, None])
async def test_a_result_with_its_own_sound_is_left_alone(tmp_path, source_sound):
    source, result = tmp_path / "source.mp4", tmp_path / "result.mp4"
    _video(source, sound=source_sound)
    _video(result, sound=1000)
    delivered = result.read_bytes()
    assert await up.finish(str(result), str(source)) is None and result.read_bytes() == delivered


SILENCE = ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-shortest"]


@needs_ffmpeg
async def test_a_mute_sound_track_is_replaced_by_the_sound_of_the_source(tmp_path):
    source, result = tmp_path / "source.mp4", tmp_path / "result.mp4"
    _video(source, sound=440)
    _make(result, "-f", "lavfi", "-i", "testsrc=s=480x270:r=24:d=2", *SILENCE, "-t", "2", "-pix_fmt", "yuv420p")
    assert await up.finish(str(result), str(source)) is None
    assert _sound_bytes(result) == _sound_bytes(source)


@needs_ffmpeg
async def test_a_mute_source_leaves_a_mute_result_alone(tmp_path):
    source, result = tmp_path / "source.mp4", tmp_path / "result.mp4"
    for path in (source, result):
        _make(path, "-f", "lavfi", "-i", "testsrc=s=480x270:r=24:d=2", *SILENCE, "-t", "2", "-pix_fmt", "yuv420p")
    delivered = result.read_bytes()
    assert await up.finish(str(result), str(source)) is None and result.read_bytes() == delivered


@needs_ffmpeg
async def test_a_silent_source_stays_silent(tmp_path):
    source, result = tmp_path / "source.mp4", tmp_path / "result.mp4"
    _video(source)
    _video(result)
    delivered = result.read_bytes()
    assert await up.finish(str(result), str(source)) is None and result.read_bytes() == delivered


@needs_ffmpeg
async def test_a_different_length_is_said(tmp_path):
    source, result = tmp_path / "source.mp4", tmp_path / "result.mp4"
    _video(source, seconds=3, sound=440)
    _video(result, seconds=2)
    assert "sound may be off" in await up.finish(str(result), str(source))
    assert "audio" in _streams(result)


@needs_ffmpeg
async def test_a_lost_source_or_sound_keeps_the_paid_video(tmp_path, monkeypatch):
    source, result = tmp_path / "source.mp4", tmp_path / "result.mp4"
    _video(source, sound=440)
    _video(result)
    delivered = result.read_bytes()
    assert "gone" in await up.finish(str(result), str(tmp_path / "missing.mp4"))

    async def broken(command, timeout=None):
        (tmp_path / "result.mp4.sound.mp4").write_bytes(b"half")
        return 1, "no"

    monkeypatch.setattr(ff, "_run_ffmpeg", broken)
    assert "could not be added" in await up.finish(str(result), str(source))
    assert result.read_bytes() == delivered and sorted(p.name for p in tmp_path.iterdir()) == ["result.mp4", "source.mp4"]


@needs_ffmpeg
@pytest.mark.parametrize(("codec", "expected"), [
    (("-c:v", "libx265", "-pix_fmt", "yuv420p", "-tag:v", "hev1"), ("hevc", "hvc1")),
    (("-c:v", "libx265", "-pix_fmt", "yuv420p", "-tag:v", "hvc1"), ("hevc", "hvc1")),
    (("-c:v", "libx264", "-pix_fmt", "yuv444p"), ("h264", "avc1")),
    (("-c:v", "libx264", "-pix_fmt", "yuv420p", "-level", "6.2"), ("h264", "avc1")),
    (("-c:v", "libvpx-vp9", "-pix_fmt", "yuv420p"), ("h264", "avc1")),
])
async def test_the_result_goes_into_the_photos_app(tmp_path, codec, expected):
    source, result = tmp_path / "source.mp4", tmp_path / "result.mp4"
    _video(source, sound=440)
    _video(result, *codec)
    assert await up.finish(str(result), str(source)) is None
    streams = _streams(result)
    picture = streams["video"]
    assert (picture["codec_name"], picture["codec_tag_string"]) == expected
    assert picture["pix_fmt"] == "yuv420p" and picture["nb_frames"] == "48" and "audio" in streams
    assert picture["codec_name"] == "hevc" or picture["level"] <= 52
