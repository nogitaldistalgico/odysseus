"""Editing videos with models from different providers.

The model entries are the relevant parts of GET /api/v1/videos/models as of
2026-12-26. OpenRouter, S3 and the clock are faked; the conversion for Muse
also runs for real where ffmpeg is installed.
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
import routes.studio.studio_video_edit as ve
import src.s3_utils as s3
from core.database import Base, ModelEndpoint, StudioCharacter, StudioMedia, StudioRequest
from routes.studio.studio_preprocess import supports_video_editing

TASKS = ["generate", "edit", "extend"]
OMNI, WAN, MUSE = "google/gemini-omni-1.2-flash", "alibaba/happywan", "meta/muse-video-2"
GROK, FLUX, ALEPH = "x-ai/grok-imagine-video", "black-forest-labs/flux-video-edit", "runway/aleph-2"
MODELS = {
    OMNI: {"supported_tasks": TASKS, "supported_durations": list(range(3, 16)), "generate_audio": True,
           "supported_resolutions": ["360p", "720p", "1080p", "4K"], "supported_aspect_ratios": ["16:9", "9:16"],
           "pricing_skus": {"duration_seconds_with_audio": "0.104256", "duration_seconds_with_audio_4k": "0.208512",
                            "duration_seconds_with_audio_720p": "0.069504"}},
    WAN: {"supported_tasks": TASKS, "supported_durations": list(range(2, 46)), "generate_audio": True,
          "supported_resolutions": ["480p", "720p", "1080p"], "supported_aspect_ratios": ["16:9", "9:16"],
          "pricing_skus": {"duration_seconds_720p": "0.1", "duration_seconds_1080p": "0.2",
                           "input_video_seconds_720p": "0.1", "input_video_seconds_1080p": "0.2"}},
    MUSE: {"supported_tasks": TASKS, "supported_durations": list(range(4, 31)), "generate_audio": True,
           "supported_resolutions": ["720p"], "supported_aspect_ratios": ["16:9"],
           "pricing_skus": {"video_input_seconds": "0.08", "video_output_seconds_720p": "0.08"}},
    GROK: {"supported_tasks": TASKS, "supported_durations": list(range(1, 16)), "generate_audio": True,
           "supported_resolutions": ["480p", "720p"], "supported_aspect_ratios": ["16:9"],
           "pricing_skus": {"cents_per_video_output_second_480p": "5", "cents_per_video_output_second_720p": "7"}},
    FLUX: {"supported_tasks": ["edit"], "input_modalities": [{"type": "text"}, {"type": "video"}], "supported_durations": None, "supported_resolutions": None,
           "supported_aspect_ratios": None, "generate_audio": False, "pricing_skus": {"cents_per_second_output": "3"}},
    ALEPH: {"supported_tasks": None, "supported_durations": None, "supported_resolutions": None,
            "supported_aspect_ratios": ["16:9", "1:1"], "generate_audio": False, "supported_parameters": [],
            "allowed_passthrough_parameters": ["keyframes"],
            "required_input_modalities": ["video"],
            "description": "Runway Aleph 2.0 is an in-context video editing model from Runway.",
            "pricing_skus": {"cents_per_second_output": "28", "minimum_cents_per_generation": "56"}},
    "acme/generate-only": {"supported_tasks": ["generate"], "description": "Also good at video editing, says the text."},
    "acme/says-nothing": {"supported_tasks": None, "required_input_modalities": ["text"],
                          "description": "Also good at video editing, says the text."},
}
ALL = {"duration": 5, "resolution": "720p", "aspect_ratio": "16:9", "generate_audio": False}


@pytest.fixture
def studio(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/studio.db")
    Base.metadata.create_all(bind=engine, tables=[
        ModelEndpoint.__table__, StudioMedia.__table__, StudioCharacter.__table__, StudioRequest.__table__])
    Session = sessionmaker(bind=engine)
    media = tmp_path / "media"
    media.mkdir()
    db = Session()
    for name, owner, seconds in (("stv_six", "alice", 6.0), ("stv_long", "alice", 40.0), ("stv_bob", "bob", 6.0)):
        (media / f"{name}.mp4").write_bytes(b"x")
        db.add(StudioMedia(id=name, filename=f"{name}.mp4", owner=owner, media_type="video", duration=seconds))
    db.commit()
    db.close()
    state = SimpleNamespace(posts=[], uploads=[], commands=[], media=media, code=0)

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, headers=None):
            state.posts.append(json)
            body = {"id": "gen-vid-1", "polling_url": "https://openrouter.ai/api/v1/videos/gen-vid-1"}
            return SimpleNamespace(status_code=202, text="", json=lambda: body)

    async def constraints(model_id):
        return MODELS.get(model_id, {})

    async def upload(path, name, expiration=60):
        state.uploads.append((name, expiration))
        return f"https://s3.example/{name}"

    async def delete(names):
        pass

    async def info(path):
        return {"duration": 6.0, "width": 1920, "height": 1080, "fps": 30.0}

    async def run(command, timeout=None):
        state.commands.append(command)
        return state.code, "log"

    monkeypatch.setattr(sr, "SessionLocal", Session)
    monkeypatch.setattr(sr, "STUDIO_MEDIA_DIR", str(media))
    monkeypatch.setattr(sr, "get_model_constraints", constraints)
    monkeypatch.setattr(sr, "get_openrouter_api_key", lambda db: "sk-test")
    monkeypatch.setattr(sr, "load_settings", lambda: {})
    monkeypatch.setattr(sr, "get_user_setting", lambda key, user, default=None: default)
    monkeypatch.setattr(sr, "upload_video_and_get_presigned_url", upload)
    monkeypatch.setattr(sr, "is_ffmpeg_available", lambda: True)
    monkeypatch.setattr(sr, "get_video_info", info)
    monkeypatch.setattr(ff, "_run_ffmpeg", run)
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(rq, "_running", {})
    monkeypatch.setattr(s3, "delete_objects", delete)
    return state


def _request(user="alice"):
    return SimpleNamespace(state=SimpleNamespace(current_user=user), app=SimpleNamespace(state=SimpleNamespace()))


def _body(response):
    return response if isinstance(response, dict) else json.loads(response.body)


async def _edit(model, **fields):
    return await sr.edit_video(_request(), sr.VideoEditRequest(**{
        "source_video_id": "stv_six", "prompt": "make it snow", "model": model, **fields}))


@pytest.mark.parametrize(("model", "able"), [
    (OMNI, True), (WAN, True), (MUSE, True), (GROK, True), (FLUX, True), (ALEPH, True), ("acme/generate-only", False),
    ("acme/says-nothing", False),
])
def test_who_can_edit_is_read_from_the_catalogue(model, able):
    assert supports_video_editing({"supported_parameters": [], **MODELS[model]}) is able


@pytest.mark.parametrize(("model", "chosen", "settings", "ignored"), [
    # Omni refuses an edit without a duration; the length of the source is meant.
    (OMNI, {}, {"duration": 6}, []),
    (OMNI, ALL, ALL, []),
    # xAI refuses every setting.
    (GROK, ALL, {}, ["duration", "resolution", "aspect_ratio", "generate_audio"]),
    # A value the model does not list is reported, never bent into another one.
    (OMNI, {"aspect_ratio": "1:1", "duration": 45, "resolution": "4k"}, {"duration": 6, "resolution": "4K"},
     ["duration", "aspect_ratio"]),
    (WAN, {}, {}, []),
    (WAN, {"resolution": "720p"}, {"resolution": "720p"}, []),
    (FLUX, ALL, {}, ["duration", "resolution", "aspect_ratio", "generate_audio"]),
])
async def test_each_provider_gets_what_it_takes(studio, model, chosen, settings, ignored):
    media = await _edit(model, **chosen)
    (payload,) = studio.posts
    assert payload["task"] == "edit" and "input_video" not in payload
    assert {k: v for k, v in payload.items() if k in ALL} == settings
    assert payload["input_references"] == [
        {"type": "video_url", "video_url": {"url": f"https://s3.example/{studio.uploads[0][0]}"}}]
    assert media["ignored_parameters"] == ignored and media["source_media_id"] == "stv_six"


@pytest.mark.parametrize(("seconds", "asked"), [(6.0, 6), (6.1, 6), (6.4, 7), (1.0, 3), (15.1, 15)])
def test_omni_is_never_asked_for_less_than_the_source(seconds, asked):
    assert ve.edit_parameters(OMNI, MODELS[OMNI], {}, seconds)[0]["duration"] == asked


async def test_images_a_model_cannot_take_are_refused_before_paying(studio):
    refs = [{"id": "st_ref"}]
    refused = _body(await _edit(FLUX, media_references=refs, client_request_id="edit-00009"))
    assert refused["error_code"] == "invalid_request" and studio.posts == studio.uploads == []


async def test_a_shorter_duration_does_not_lower_the_ceiling(studio):
    # Editing keeps the length of the source: six seconds are made and billed.
    refused = _body(await _edit(WAN, duration=2, resolution="720p", max_cost_usd=0.9))
    assert refused["error_code"] == "cost_limit" and studio.posts == []


async def test_only_models_that_can_edit_are_priced(studio):
    with pytest.raises(HTTPException) as exc:
        await sr.estimate_cost(_request(), sr.CostEstimateRequest(
            model="acme/generate-only", operation="edit_video", source_video_id="stv_six"))
    assert exc.value.status_code == 400


async def _extend(model, **fields):
    return await sr.extend_video(_request(), sr.VideoExtendRequest(**{
        "source_video_id": "stv_six", "prompt": "go on", "model": model, "use_real_continuation": True, **fields}))


@pytest.mark.parametrize(("model", "chosen", "settings", "ignored"), [
    (WAN, {}, {"duration": 5}, []),
    (OMNI, {"duration": 4, "resolution": "720p"}, {"duration": 4, "resolution": "720p"}, []),
    (GROK, {"duration": 10, "resolution": "720p"}, {"duration": 10}, ["resolution"]),
])
async def test_a_real_continuation_names_its_task(studio, model, chosen, settings, ignored):
    media = await _extend(model, **chosen)
    (payload,) = studio.posts
    assert payload["task"] == "extend" and "input_video" not in payload
    assert {k: v for k, v in payload.items() if k in ALL} == settings
    assert sorted(media["ignored_parameters"]) == sorted(ignored)
    assert media["source_media_id"] == "stv_six:concat" and media["duration"] == settings["duration"]


@pytest.mark.parametrize(("model", "seconds"), [(GROK, 12), (GROK, 1), (OMNI, 30)])
async def test_another_length_is_never_ordered_instead(studio, model, seconds):
    refused = _body(await _extend(model, duration=seconds, client_request_id="more-00001"))
    assert refused["error_code"] == "invalid_request" and f"not by {seconds} s" in refused["detail"]
    assert studio.posts == studio.uploads == []


async def test_an_extension_has_a_preview_that_matches_its_cap(studio):
    preview = await sr.estimate_cost(_request(), sr.CostEstimateRequest(
        model=WAN, operation="extend_video", source_video_id="stv_six", resolution="720p"))
    # Six seconds in; five new ones, billed together with the source at worst.
    assert preview["usd"] == pytest.approx(1.7)
    order = _body(await _extend(WAN, resolution="720p", max_cost_usd=1.7))
    assert order["estimated_cost_usd"] == preview["usd"]


@pytest.mark.parametrize(("result", "source", "segment", "joined"), [
    (11.0, 6.0, 5.0, True), (5.0, 6.0, 5.0, False), (11.1, 6.02, 5, True), (5.1, 40.0, 5, False), (11.0, None, 5, False),
    (11.0, 6.0, None, False),
])
def test_a_result_that_contains_its_source_is_recognised(result, source, segment, joined):
    assert ve.already_joined(result, source, segment) is joined


def test_a_published_limit_replaces_the_one_from_the_prose():
    def limited(seconds):
        return {**MODELS[GROK], "input_modalities": [
            {"type": "video", "supported_inputs": {"max_duration_seconds": {"value": seconds}}}]}
    ve.edit_parameters(GROK, limited(20), {}, 15.0)
    with pytest.raises(HTTPException) as exc:
        ve.edit_parameters(WAN, {**limited(4), **{"supported_durations": None}}, {}, 6.0)
    assert "up to 4 s" in exc.value.detail


async def test_aleph_is_asked_the_way_it_always_was(studio):
    await _edit(ALEPH, aspect_ratio="1:1")
    (payload,) = studio.posts
    assert "task" not in payload and payload["aspect_ratio"] == "1:1"
    assert payload["input_video"] == payload["input_references"][0]


async def test_the_link_outlives_a_queue(studio):
    await _edit(WAN)
    assert studio.uploads[0][1] >= 1800


@pytest.mark.parametrize("model", [OMNI, MUSE, GROK])
async def test_a_source_that_is_too_long_costs_nothing(studio, model):
    refused = _body(await _edit(model, source_video_id="stv_long", client_request_id="edit-00001"))
    assert (refused["error_code"], refused["outcome"]) == ("invalid_request", "rejected")
    assert "40.0 s" in refused["detail"] and studio.posts == studio.uploads == []


async def test_muse_gets_a_converted_copy(studio):
    await _edit(MUSE)
    (command,) = studio.commands
    assert command[command.index("-t") + 1] == "30"
    assert "scale=1280:720,setsar=1,fps=24" in command and command[-1].endswith("source.mp4")
    assert studio.uploads[0][0].startswith("studio_exports/") and studio.uploads[0][0].endswith(".mp4")
    studio.code = 1
    failed = _body(await _edit(MUSE, client_request_id="edit-00002"))
    assert failed["error_code"] == "invalid_request" and len(studio.posts) == 1


@pytest.mark.parametrize(("size", "expected"), [
    ((1920, 1080), (1280, 720)), ((1080, 1920), (720, 1280)), ((854, 480), (1280, 720)), ((1000, 1000), (720, 720)),
    ((1440, 1080), (960, 720)), ((2560, 1080), (1680, 720)), ((1200, 480), None), ((None, None), None),
])
def test_muse_sizes(size, expected):
    if expected is None:
        with pytest.raises(HTTPException) as exc:
            ve._fitting_size(MUSE, *size)
        assert exc.value.status_code == 422
    else:
        assert ve._fitting_size(MUSE, *size) == expected


@pytest.mark.parametrize(("model", "fields", "usd"), [
    (OMNI, {"resolution": "720p"}, 0.417),
    (OMNI, {}, 1.2511),                      # resolution open: 4K counts
    (WAN, {"resolution": "720p"}, 1.2),      # six seconds in, six seconds out
    (MUSE, {}, 0.96), (GROK, {}, 0.42), (FLUX, {}, 0.18), (ALEPH, {}, 1.68),
])
async def test_the_preview_and_the_cap_agree(studio, model, fields, usd):
    preview = await sr.estimate_cost(_request(), sr.CostEstimateRequest(
        model=model, operation="edit_video", source_video_id="stv_six", **fields))
    assert preview["usd"] == pytest.approx(usd, abs=1e-3)
    order = _body(await _edit(model, client_request_id="edit-00003", max_cost_usd=usd + 0.001, **fields))
    assert order["estimated_cost_usd"] == preview["usd"]
    over = _body(await _edit(model, client_request_id="edit-00004", max_cost_usd=usd - 0.01, **fields))
    assert over["error_code"] == "cost_limit" and len(studio.posts) == 1


async def test_only_own_videos(studio):
    for call in (_edit(WAN, source_video_id="stv_bob"),
                 sr.estimate_cost(_request(), sr.CostEstimateRequest(
                     model=WAN, operation="edit_video", source_video_id="stv_bob"))):
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == 404


async def test_a_repeated_edit_is_one_order(studio):
    first = _body(await _edit(WAN, client_request_id="edit-00005"))
    assert _body(await _edit(WAN, client_request_id="edit-00005"))["id"] == first["id"] and len(studio.posts) == 1


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg is not installed")
async def test_the_conversion_really_gives_24_pictures_a_second(tmp_path):
    source, output = str(tmp_path / "in.mp4"), str(tmp_path / "out.mp4")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=1920x1080:r=29.97:d=2",
                    "-f", "lavfi", "-i", "sine=440:d=2", "-pix_fmt", "yuv420p", source], check=True)
    code, log = await ff._run_ffmpeg(ve.conversion_command(MUSE, await ff.get_video_info(source), source, output), timeout=60)
    assert code == 0, log[-800:]
    info = await ff.get_video_info(output)
    assert (info["width"], info["height"], info["fps"], info["has_audio"]) == (1280, 720, 24.0, True)
    times = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "frame=pts_time",
                            "-of", "csv=p=0", output], capture_output=True, text=True, check=True).stdout.split()
    assert all(abs(float(t.strip(",")) - i / 24) < 0.001 for i, t in enumerate(times)) and len(times) in (47, 48, 49)


@pytest.mark.parametrize(("image", "takes"), [
    ({"type": "image", "supported_inputs": {"role": {"values": ["first_frame"]}}}, None),
    ({"type": "image"}, True), ({"type": "text"}, False),
])
def test_a_first_frame_is_no_reference(image, takes):
    from routes.studio.studio_preprocess import supports_character_reference, takes_reference_images
    constraints = {"id": "acme/film", "input_modalities": [image]}
    assert takes_reference_images(constraints) is takes
    assert supports_character_reference(constraints) is bool(takes)
