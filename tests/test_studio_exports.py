"""The copy of a source video in the storage: it is there while the provider
may still fetch it and gone afterwards. Also what happens to a delivered video
when the server stops while working on it. Storage and provider are faked."""
import asyncio
import json
import os
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

import routes.studio.studio_exports as ex
import routes.studio.studio_ffmpeg as ff
import routes.studio.studio_routes as sr
import routes.studio.studio_upscale as up
import src.s3_utils as s3
from core.database import StudioMedia
from tests.test_studio_upscale import ENTRY, _Stream
from tests.test_studio_video_edit import MODELS, WAN, _body, _request, studio  # noqa: F401

POLL = "https://openrouter.ai/api/v1/videos/gen-vid-1"
RESULT = "https://openrouter.ai/out.mp4"


def _response(status, body=None, content=b""):
    def check():
        if status >= 400:
            raise httpx.HTTPStatusError("gone", request=None, response=None)
    return SimpleNamespace(status_code=status, text="", content=content, json=lambda: body, raise_for_status=check)


@pytest.fixture
def world(studio, monkeypatch):  # noqa: F811
    state = SimpleNamespace(
        studio=studio, posts=studio.posts, deleted=[], fail_delete=False, post_status=202, post_error=None,
        answer={"id": "gen-vid-1", "polling_url": POLL}, job={"status": "completed", "unsigned_urls": [RESULT]},
        poll_status=200, download_status=200, downloads=0, finished=[], joined=[])

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, headers=None):
            state.posts.append(json)
            if state.post_error:
                raise state.post_error
            return _response(state.post_status, state.answer)

        def stream(self, method, url, headers=None):
            return _Stream(self, url, headers)

        async def get(self, url, headers=None):
            await asyncio.sleep(0)
            if url == POLL:
                return _response(state.poll_status, state.job)
            state.downloads += 1
            return _response(state.download_status, content=b"new")

    async def constraints(model_id):
        return ENTRY if model_id == up.MODEL else MODELS.get(model_id, {})

    async def info(path):
        return {"duration": 6.0, "video_duration": 6.0, "width": 1280, "height": 720, "fps": 24.0}

    async def delete(names):
        if state.fail_delete:
            raise RuntimeError("storage down")
        state.deleted += names

    async def finish(path, source):
        state.finished.append(path)

    async def join(first, second, output):
        with open(first, "rb") as a, open(second, "rb") as b, open(output, "wb") as out:
            out.write(a.read() + b.read())
        state.joined.append(output)

    async def no_thumbnail(media):
        return None

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(sr, "get_model_constraints", constraints)
    monkeypatch.setattr(sr, "get_video_info", info)
    monkeypatch.setattr(ff, "get_video_info", info)
    monkeypatch.setattr(ff, "is_ffmpeg_available", lambda: True)
    monkeypatch.setattr(sr, "concatenate_videos", join)
    monkeypatch.setattr(sr, "_generate_thumbnail", no_thumbnail)
    monkeypatch.setattr(up, "finish", finish)
    monkeypatch.setattr(s3, "delete_objects", delete)
    monkeypatch.setattr(ex, "_may_be_left", False)
    monkeypatch.setattr(ex, "_next_sweep", 0.0)
    monkeypatch.setattr(sr, "_converting", asyncio.Lock())
    return state


async def _upscale(**fields):
    return await up.upscale_video(_request(), up.VideoUpscaleRequest(**{"source_video_id": "stv_six", **fields}))


async def _edit(**fields):
    return await sr.edit_video(_request(), sr.VideoEditRequest(**{
        "source_video_id": "stv_six", "prompt": "snow", "model": WAN, **fields}))


async def _extend(**fields):
    return await sr.extend_video(_request(), sr.VideoExtendRequest(**{
        "source_video_id": "stv_six", "prompt": "go on", "model": WAN, "use_real_continuation": True, **fields}))


ORDERS = pytest.mark.parametrize("order", [_upscale, _edit, _extend])


def _copy(world):
    (name, seconds), = world.studio.uploads
    assert name.startswith("studio_exports/") and name.endswith(".mp4") and seconds == 1800
    return name


def _stored(media_id):
    db = sr.SessionLocal()
    try:
        return db.get(StudioMedia, media_id).export_upload
    finally:
        db.close()


def _file(world, media):
    return (world.studio.media / f"{media['id']}.mp4").read_bytes()


@ORDERS
async def test_the_copy_stays_while_the_job_runs(world, order):
    media = _body(await order())
    name = _copy(world)
    world.job = {"status": "in_progress"}
    await sr.check_video_job(_request(), media["id"])
    assert world.deleted == [] and _stored(media["id"]) == name


@ORDERS
@pytest.mark.parametrize("job", [{"status": "completed", "unsigned_urls": [RESULT]}, {"status": "failed"}])
async def test_the_copy_goes_when_the_job_is_over(world, order, job):
    media = _body(await order())
    world.job = job
    await sr.check_video_job(_request(), media["id"])
    assert world.deleted == [_copy(world)] and _stored(media["id"]) is None


@ORDERS
@pytest.mark.parametrize("status", [400, 402, 429])
async def test_a_refused_order_leaves_no_copy(world, order, status):
    world.post_status = status
    with pytest.raises(HTTPException):
        await order()
    assert world.deleted == [_copy(world)]


@pytest.mark.parametrize("order", [_edit, _extend])
async def test_a_price_over_the_cap_leaves_no_copy(world, order):
    refused = _body(await order(client_request_id="export-001", max_cost_usd=0.001))
    assert refused["error_code"] == "cost_limit" and world.deleted == [name for name, _ in world.studio.uploads]


@ORDERS
@pytest.mark.parametrize("failure", ["timeout", "500"])
async def test_an_order_that_may_have_arrived_keeps_its_copy(world, order, failure):
    # The provider may be working on it; the link runs out before sweep() takes it.
    if failure == "timeout":
        world.post_error = httpx.ReadTimeout("slow")
    else:
        world.post_status = 500
    with pytest.raises(HTTPException):
        await order()
    assert world.deleted == [] and ex._may_be_left


async def test_two_orders_of_one_source_have_their_own_copies(world):
    first, second = _body(await _upscale()), _body(await _edit())
    names = [name for name, _ in world.studio.uploads]
    assert len(set(names)) == 2
    await sr.check_video_job(_request(), first["id"])
    assert world.deleted == names[:1] and _stored(second["id"]) == names[1]


async def test_a_result_that_comes_at_once_needs_no_copy(world):
    world.answer = {"id": "gen-vid-1", "data": [{"url": RESULT}]}
    await _edit()
    assert world.deleted == [_copy(world)]


async def test_what_is_left_is_swept_up_once_the_link_is_dead(world, monkeypatch):
    media = _body(await _edit())
    world.fail_delete = True
    await sr.check_video_job(_request(), media["id"])
    assert _stored(media["id"]) == _copy(world)
    asked = []

    async def older(prefix, seconds):
        asked.append((prefix, seconds))
        return 0
    monkeypatch.setattr(s3, "delete_older", older)
    monkeypatch.setenv("S3_BUCKET_NAME", "bucket")
    await sr.finalize_pending_video_jobs()
    (prefix, seconds), = [a for a in asked if a[0] == "studio_exports/"]
    assert seconds > 1800 and not ex._may_be_left


def test_after_a_start_the_storage_is_looked_through():
    import importlib.util
    spec = importlib.util.spec_from_file_location("fresh_exports", ex.__file__)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert fresh._may_be_left


async def test_a_request_cut_off_during_the_upload_leaves_no_copy(world, monkeypatch):
    # The thread uploads on after the request is gone: only then is there
    # something to delete.
    begun, go_on = asyncio.Event(), asyncio.Event()

    async def upload(path, name, expiration=60):
        begun.set()
        await go_on.wait()
        world.stored = name
        return "https://s3.example/x"
    monkeypatch.setattr(sr, "upload_video_and_get_presigned_url", upload)
    request = asyncio.create_task(_upscale())
    await begun.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert world.deleted == [] and world.posts == []
    go_on.set()
    await asyncio.gather(*ex._late)
    assert world.deleted == [world.stored]


async def test_an_upload_that_fails_after_the_request_is_gone_is_cleared_too(world, monkeypatch):
    begun, go_on = asyncio.Event(), asyncio.Event()

    async def upload(path, name, expiration=60):
        begun.set()
        await go_on.wait()
        raise RuntimeError("storage down")
    monkeypatch.setattr(sr, "upload_video_and_get_presigned_url", upload)
    request = asyncio.create_task(_upscale())
    await begun.wait()
    request.cancel()
    await asyncio.wait({request})
    go_on.set()
    await asyncio.gather(*ex._late)
    assert len(world.deleted) == 1


# --- The delivered video, when the work on it was interrupted ----------------

async def test_a_loaded_video_is_used_again_when_the_link_has_expired(world, monkeypatch):
    media = _body(await _upscale())
    finish = up.finish

    async def stop(path, source):
        raise RuntimeError("the server stops here")
    monkeypatch.setattr(up, "finish", stop)
    assert (await sr.check_video_job(_request(), media["id"]))["job_status"] == "pending"
    monkeypatch.setattr(up, "finish", finish)
    world.download_status, world.poll_status = 403, 404
    done = await sr.check_video_job(_request(), media["id"])
    assert done["job_status"] == "completed" and world.downloads == 1 and _file(world, media) == b"new"
    assert sorted(p.name for p in world.studio.media.iterdir() if media["id"] in p.name) == [f"{media['id']}.mp4"]


@pytest.mark.parametrize(("order", "note"), [
    (_edit, None), (_upscale, None), (_upscale, "The sound of the source could not be added.")])
async def test_a_finished_video_does_not_carry_an_old_error(world, monkeypatch, order, note):
    media = _body(await order())
    world.download_status = 502
    waiting = await sr.check_video_job(_request(), media["id"])
    assert waiting["job_status"] == "pending" and "502" in waiting["error"]

    async def finish(path, source):
        return note
    monkeypatch.setattr(up, "finish", finish)
    world.download_status = 200
    done = await sr.check_video_job(_request(), media["id"])
    assert (done["job_status"], done["error"]) == ("completed", note)


async def test_what_did_not_work_is_still_told_after_an_earlier_attempt(world, monkeypatch):
    media = _body(await _extend())
    world.download_status = 502
    await sr.check_video_job(_request(), media["id"])

    async def broken(*args):
        raise RuntimeError("no space")
    monkeypatch.setattr(sr, "concatenate_videos", broken)
    world.download_status = 200
    done = await sr.check_video_job(_request(), media["id"])
    assert done["job_status"] == "completed" and "joining it to the source failed: no space" in done["error"]


async def test_a_continuation_is_not_joined_twice(world, monkeypatch):
    media = _body(await _extend())
    set_cost = sr._set_cost

    def stop(*args):
        raise RuntimeError("the server stops after joining")
    monkeypatch.setattr(sr, "_set_cost", stop)
    assert (await sr.check_video_job(_request(), media["id"]))["job_status"] == "pending"
    monkeypatch.setattr(sr, "_set_cost", set_cost)
    await sr.check_video_job(_request(), media["id"])
    assert len(world.joined) == 2 and _file(world, media) == b"xnew" and world.downloads == 1


async def test_a_download_that_failed_is_not_taken_for_the_video(world):
    media = _body(await _edit())
    world.download_status = 502
    assert (await sr.check_video_job(_request(), media["id"]))["job_status"] == "pending"
    world.download_status = 200
    assert (await sr.check_video_job(_request(), media["id"]))["job_status"] == "completed"
    assert world.downloads == 2 and _file(world, media) == b"new"


# --- Asking for the result ---------------------------------------------------

async def test_two_polls_at_once_work_on_the_result_once(world):
    media = _body(await _upscale())
    both = await asyncio.gather(sr.check_video_job(_request(), media["id"]),
                                sr.check_video_job(_request(), media["id"]))
    assert [r["job_status"] for r in both] == ["completed", "completed"]
    assert len(world.finished) == 1 and world.downloads == 1


async def test_nobody_else_can_ask_for_the_result(world):
    media = _body(await _upscale())
    with pytest.raises(HTTPException) as refused:
        await sr.check_video_job(_request("bob"), media["id"])
    assert refused.value.status_code == 404 and world.downloads == 0 and world.deleted == []


@pytest.mark.parametrize(("failure", "code"), [("timeout", "timeout"), (500, "provider_error"),
                                               (502, "provider_error"), (503, "provider_unavailable")])
async def test_repeating_a_failed_upscale_does_not_send_it_again(world, failure, code):
    if failure == "timeout":
        world.post_error = httpx.ReadTimeout("slow")
    else:
        world.post_status = failure
    first = _body(await _upscale(client_request_id="export-002"))
    world.post_error, world.post_status = None, 202
    again = await _upscale(client_request_id="export-002")
    assert first["error_code"] == _body(again)["error_code"] == code
    assert again.headers["X-Studio-Replayed"] == "1" and len(world.posts) == 1


async def test_a_long_conversion_does_not_hold_up_the_answer(world, monkeypatch):
    go_on = asyncio.Event()

    async def slow(path, source):
        world.finished.append(path)
        await go_on.wait()
    monkeypatch.setattr(up, "finish", slow)
    monkeypatch.setattr(sr, "_POLL_WAIT_SECONDS", 0.05)
    media = _body(await _upscale())
    for _ in range(2):
        waiting = await sr.check_video_job(_request(), media["id"])
        assert waiting["job_status"] == "pending" and waiting["error"] is None
    go_on.set()
    await asyncio.gather(*sr._finalising.values())
    done = await sr.check_video_job(_request(), media["id"])
    assert done["job_status"] == "completed" and len(world.finished) == 1 and not sr._finalising


async def test_a_client_that_leaves_does_not_stop_the_conversion(world, monkeypatch):
    begun, go_on = asyncio.Event(), asyncio.Event()

    async def slow(path, source):
        begun.set()
        await go_on.wait()
    monkeypatch.setattr(up, "finish", slow)
    media = _body(await _upscale())
    poll = asyncio.create_task(sr.check_video_job(_request(), media["id"]))
    await begun.wait()
    poll.cancel()
    await asyncio.wait({poll})
    go_on.set()
    await asyncio.gather(*sr._finalising.values())
    assert (await sr.check_video_job(_request(), media["id"]))["job_status"] == "completed" and world.downloads == 1


# --- What is left of a delivery ----------------------------------------------

def _age(media_id, hours):
    db = sr.SessionLocal()
    try:
        db.get(StudioMedia, media_id).created_at = datetime.utcnow() - timedelta(hours=hours)
        db.commit()
    finally:
        db.close()


async def _stuck(world, monkeypatch, order):
    """A job whose video is there, but whose work never succeeds."""
    media = _body(await order())

    def stop(*args):
        raise RuntimeError("no")
    monkeypatch.setattr(sr, "_set_cost", stop)
    await sr.check_video_job(_request(), media["id"])
    return media, world.studio.media / f"{media['id']}.mp4.delivered"


@pytest.mark.parametrize("order", [_upscale, _extend])
async def test_a_job_given_up_keeps_the_video_that_was_delivered(world, monkeypatch, order):
    media, delivered = await _stuck(world, monkeypatch, order)
    _age(media["id"], 200)  # the order is old, the delivery is what counts
    os.utime(delivered, (time.time() - 47 * 3600,) * 2)
    await sr.finalize_pending_video_jobs()
    assert delivered.read_bytes() == b"new"
    os.utime(delivered, (time.time() - 49 * 3600,) * 2)
    await sr.finalize_pending_video_jobs()
    done = await sr.check_video_job(_request(), media["id"])
    assert done["job_status"] == "completed" and "delivered" in done["error"]
    assert done["source_media_id"] == "stv_six" and _file(world, media) == b"new" and not delivered.exists()


async def test_an_old_order_with_a_fresh_delivery_is_still_finished(world, monkeypatch):
    set_cost = sr._set_cost
    media, delivered = await _stuck(world, monkeypatch, _upscale)
    _age(media["id"], 200)
    monkeypatch.setattr(sr, "_set_cost", set_cost)
    assert await sr.finalize_pending_video_jobs() == 1
    done = await sr.check_video_job(_request(), media["id"])
    assert (done["job_status"], done["error"], world.downloads) == ("completed", None, 1) and not delivered.exists()


async def test_a_long_conversion_does_not_hold_up_the_other_videos(world, monkeypatch):
    go_on, running, most = asyncio.Event(), [], []

    async def slow(path, source):
        running.append(path)
        most.append(len(running))
        await go_on.wait()
        running.remove(path)
    monkeypatch.setattr(up, "finish", slow)
    monkeypatch.setattr(sr, "_POLL_WAIT_SECONDS", 0.05)
    long, also_long, edited = _body(await _upscale()), _body(await _upscale()), _body(await _edit())
    assert await sr.finalize_pending_video_jobs() == 1
    assert (await sr.check_video_job(_request(), edited["id"]))["job_status"] == "completed"
    go_on.set()
    await asyncio.gather(*sr._finalising.values())
    for media in (long, also_long):
        assert (await sr.check_video_job(_request(), media["id"]))["job_status"] == "completed"
    assert most == [1, 1]


async def test_leftovers_of_finished_and_unknown_jobs_go(world):
    media = _body(await _upscale())
    await sr.check_video_job(_request(), media["id"])
    folder = world.studio.media
    names = [f"{media['id']}.mp4.delivered", "stv_gone.mp4.delivered", "stv_gone.mp4.delivered.part",
             f"{media['id']}.mp4.fit.mp4", f"{media['id']}.mp4.sound.mp4"]
    for name in names:
        (folder / name).write_bytes(b"old")
    await sr.finalize_pending_video_jobs()
    assert not any((folder / name).exists() for name in names) and _file(world, media) == b"new"


async def test_a_delivery_that_is_being_worked_on_stays(world):
    media = _body(await _upscale())
    _age(media["id"], 49)
    part = world.studio.media / f"{media['id']}.mp4.delivered.part"
    part.write_bytes(b"half")
    async with sr._job_lock(media["id"]):
        await sr.finalize_pending_video_jobs()
        assert part.exists()


@pytest.mark.parametrize("link", [os.link, None])
def test_the_delivered_video_survives_the_work_on_it(tmp_path, monkeypatch, link):
    if link is None:
        def refuse(*args):
            raise OSError("not on this disk")
        monkeypatch.setattr(os, "link", refuse)
    delivered, target, new = tmp_path / "a.mp4.delivered", tmp_path / "a.mp4", tmp_path / "new"
    delivered.write_bytes(b"paid")
    target.write_bytes(b"half done")
    sr._start_from(str(delivered), str(target))
    assert target.read_bytes() == b"paid"
    new.write_bytes(b"converted")
    os.replace(new, target)
    assert delivered.read_bytes() == b"paid" and target.read_bytes() == b"converted"


# --- Copies from before, list only -------------------------------------------

def test_the_list_of_old_copies_deletes_nothing(monkeypatch, capsys):
    from scripts import list_studio_exports
    asked = []

    class Storage:  # has no way to delete
        def get_paginator(self, name):
            assert name == "list_objects_v2"
            return self

        def paginate(self, Bucket, Prefix):
            asked.append((Bucket, Prefix))
            yield {"Contents": [{"Key": "studio_export_a.mp4", "Size": 3_000_000, "LastModified": datetime(2026, 12, 1)}]}
            yield {}
    monkeypatch.setattr(s3, "_get_s3_client", Storage)
    monkeypatch.setenv("S3_BUCKET_NAME", "bucket")
    list_studio_exports.main()
    out = capsys.readouterr().out
    assert asked == [("bucket", "studio_export_")]
    assert "studio_export_a.mp4" in out and "2026-12-01" in out and "1 files, 3.0 MB" in out
