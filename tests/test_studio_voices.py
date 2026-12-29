"""The voice of a character: who may hear it, when it leaves, and that no copy
stays behind. The storage and the provider are faked."""
import asyncio
import json
import math
import shutil
import sqlite3
import struct
import wave
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException, UploadFile

import core.database as database
import routes.studio.studio_ffmpeg as ff
import routes.studio.studio_routes as sr
import routes.studio.studio_voices as sv
import src.s3_utils as s3
from core.database import StudioCharacter, StudioMedia
from tests.test_studio_video_edit import WAN, _request, studio  # noqa: F401

WAN3 = "alibaba/wan-3.0"
needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg is not installed")


@pytest.fixture
def voices(studio, monkeypatch, tmp_path):  # noqa: F811
    folder = tmp_path / "characters"
    state = SimpleNamespace(
        studio=studio, folder=folder, seconds=8.0, sound=True, stored={}, deleted=[], fail_delete=False, fail_upload=0)
    db = sr.SessionLocal()
    for char_id, owner, seconds, on in (
        ("char_a", "alice", 6.0, True), ("char_b", "alice", 7.0, True), ("char_off", "alice", 5.0, False),
        ("char_none", "alice", None, None), ("char_long", "alice", 12.0, True), ("char_bob", "bob", 5.0, True),
    ):
        (folder / char_id).mkdir(parents=True)
        (folder / char_id / "face.png").write_bytes(b"png")
        name = None
        if seconds:
            name = "voice_old.wav"
            (folder / char_id / name).write_bytes(char_id.encode())
        db.add(StudioCharacter(id=char_id, owner_id=owner, name=char_id, images_json="[]",
                               voice_file=name, voice_seconds=seconds, voice_enabled=on))
    db.commit()
    db.close()

    async def info(path):
        return {"duration": state.seconds, "has_audio": state.sound}

    async def run(command, timeout=None):
        if studio.code == 0:
            open(command[-1], "wb").write(b"RIFF plain")
        state.command = command
        return studio.code, "log"

    async def upload(path, name, expiration=60):
        if state.fail_upload == 1:
            raise RuntimeError("storage down")
        state.fail_upload = max(0, state.fail_upload - 1)
        state.stored[name] = (open(path, "rb").read(), expiration)
        return f"https://s3.example/{name}?signature"

    async def delete(names):
        if state.fail_delete:
            raise RuntimeError("storage down")
        for name in names:
            state.deleted.append(name)
            state.stored.pop(name, None)

    async def characters(prompt, ids, db, refs, *args, **kwargs):
        refs.extend({"type": "image_url", "image_url": {"url": f"https://s3.example/{i}"}} for i in ids)
        return prompt

    async def constraints(model_id):
        return {"supported_durations": [5, 10], "supported_resolutions": ["720p"], "generate_audio": True,
                "pricing_skus": {"duration_seconds_720p": "0.1"}, "default_resolution": "720p"}

    monkeypatch.setattr(sr, "STUDIO_CHARACTERS_DIR", str(folder))
    monkeypatch.setattr(sr, "get_model_constraints", constraints)
    monkeypatch.setattr(sr, "_apply_character_references", characters)
    monkeypatch.setattr(ff, "is_ffmpeg_available", lambda: True)
    monkeypatch.setattr(ff, "get_video_info", info)
    monkeypatch.setattr(ff, "_run_ffmpeg", run)
    monkeypatch.setattr(s3, "upload_video_and_get_presigned_url", upload)
    monkeypatch.setattr(s3, "delete_objects", delete)
    monkeypatch.setattr(sv, "_may_be_left", False)
    monkeypatch.setattr(sv, "_next_sweep", 0.0)
    return state


def _file(data=b"sound", name="memo.m4a"):
    return UploadFile(BytesIO(data), filename=name)


def _character(char_id, user="alice"):
    return next(c for c in sr.get_characters(_request(user)) if c["id"] == char_id)


async def _video(**fields):
    return await sr.generate_video(_request(), sr.VideoGenRequest(**{
        "prompt": "hello", "model": WAN3, "upload_method": "base64", "duration": 5,
        "character_ids": ["char_a", "char_none", "char_off", "char_b"], "voice_character_ids": ["char_b", "char_a"],
        **fields}))



# --- the recording --------------------------------------------------------
async def test_a_first_recording_is_switched_on_and_can_be_heard(voices):
    made = await sv.put_voice("char_none", _request(), _file())
    assert (made["has_voice"], made["voice_enabled"], made["voice_seconds"]) == (True, True, 8.0)
    assert made == _character("char_none")
    answer = sv.get_voice("char_none", _request())
    assert open(answer.path, "rb").read() == b"RIFF plain" and "no-store" in answer.headers["cache-control"]
    # Where and with what a phone recorded it is nobody's business.
    assert voices.command[voices.command.index("-map_metadata") + 1] == "-1"


async def test_replacing_keeps_the_switch_and_removes_the_old_file(voices):
    made = await sv.put_voice("char_off", _request(), _file())
    assert made["has_voice"] is True and made["voice_enabled"] is False
    assert [p.name for p in (voices.folder / "char_off").glob("voice_*")] != ["voice_old.wav"]
    assert len(list((voices.folder / "char_off").glob("voice_*"))) == 1


@pytest.mark.parametrize("seconds,sound,code", [(2.5, True, 0), (15.4, True, 0), (None, True, 0), (8, False, 0), (8, True, 1)])
async def test_unusable_recordings_change_nothing(voices, seconds, sound, code):
    voices.seconds, voices.sound, voices.studio.code = seconds, sound, code
    with pytest.raises(HTTPException) as e:
        await sv.put_voice("char_a", _request(), _file())
    assert e.value.status_code == 422
    assert _character("char_a")["voice_seconds"] == 6.0
    assert [p.name for p in (voices.folder / "char_a").glob("voice_*")] == ["voice_old.wav"]


async def test_a_recording_of_fifteen_seconds_may_be_a_little_longer(voices):
    voices.seconds = 15.03
    assert (await sv.put_voice("char_a", _request(), _file()))["voice_seconds"] == 15.0


async def test_the_length_is_that_of_the_converted_sound(voices, monkeypatch):
    async def run(command, timeout=None):
        with wave.open(command[-1], "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(44100)
            w.writeframes(bytes(2 * 44100 * 5))
        return 0, ""
    monkeypatch.setattr(ff, "_run_ffmpeg", run)
    voices.seconds = 5.11
    assert (await sv.put_voice("char_a", _request(), _file()))["voice_seconds"] == 5.0


def test_the_switch_leaves_the_recording(voices):
    assert sv.patch_character("char_a", sv.CharacterPatch(voice_enabled=False), _request())["voice_enabled"] is False
    assert _character("char_a")["has_voice"] is True
    assert sv.patch_character("char_a", sv.CharacterPatch(voice_enabled=True), _request())["voice_enabled"] is True
    with pytest.raises(HTTPException) as e:
        sv.patch_character("char_none", sv.CharacterPatch(voice_enabled=True), _request())
    assert e.value.status_code == 422


def test_deleting_removes_the_file(voices):
    gone = sv.delete_voice("char_a", _request())
    assert (gone["has_voice"], gone["voice_enabled"], gone["voice_seconds"]) == (False, False, None)
    assert not list((voices.folder / "char_a").glob("voice_*")) and (voices.folder / "char_a" / "face.png").exists()
    with pytest.raises(HTTPException) as e:
        sv.get_voice("char_a", _request())
    assert e.value.status_code == 404


async def test_the_recording_goes_with_the_character(voices):
    await sr.delete_character("char_a", _request())
    assert not (voices.folder / "char_a").exists()


async def test_nobody_else_gets_near_it(voices):
    calls = [lambda: sv.get_voice("char_bob", _request()), lambda: sv.delete_voice("char_bob", _request()),
             lambda: sv.patch_character("char_bob", sv.CharacterPatch(voice_enabled=False), _request())]
    for call in calls:
        with pytest.raises(HTTPException) as e:
            call()
        assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        await sv.put_voice("char_bob", _request(), _file())
    assert e.value.status_code == 404
    assert _character("char_bob", "bob")["voice_enabled"] is True


# --- the order --------------------------------------------------------------
async def test_the_voices_go_along_in_order_and_are_deleted_afterwards(voices, monkeypatch):
    media = await _video()
    assert media["voice_character_ids"] == ["char_b", "char_a"]
    sent = voices.studio.posts[0]
    assert [r["type"] for r in sent["input_references"]] == ["image_url"] * 4 + ["audio_url"] * 2
    assert sent["generate_audio"] is True
    names = [r["audio_url"]["url"].split("example/")[1].split("?")[0] for r in sent["input_references"][4:]]
    assert [voices.stored[n] for n in names] == [(b"char_b", 1800), (b"char_a", 1800)]
    # Neither the character nor its owner can be read from the address.
    assert all(n.startswith("studio_voices/") and "char" not in n for n in names)

    async def outcome(media_id):
        return outcome.done
    monkeypatch.setattr(sr, "_finalize_video_job", outcome)
    outcome.done = False
    await sr.finalize_video_job(media["id"])
    assert len(voices.stored) == 2  # still at work
    outcome.done = True  # finished or failed, it is the same
    await sr.finalize_video_job(media["id"])
    assert voices.stored == {} and sorted(voices.deleted) == sorted(names)
    await sr.finalize_video_job(media["id"])
    assert len(voices.deleted) == 2


async def test_who_is_only_seen_is_not_heard(voices):
    media = await _video(voice_character_ids=["char_a"])
    assert media["voice_character_ids"] == ["char_a"]
    assert [content for content, _ in voices.stored.values()] == [b"char_a"]
    # Still in the picture.
    assert sum(r["type"] == "image_url" for r in voices.studio.posts[0]["input_references"]) == 4


@pytest.mark.parametrize("wish", [None, []])
async def test_without_the_wish_nothing_leaves(voices, wish):
    media = await _video(voice_character_ids=wish)
    assert media["voice_character_ids"] is None and voices.stored == {} and not voices.deleted
    assert "generate_audio" not in voices.studio.posts[0]


@pytest.mark.parametrize("fields", [
    {"model": WAN}, {"generate_audio": False}, {"character_ids": []}, {"character_ids": ["char_a"]},
    {"voice_character_ids": ["char_a", "char_off"]}, {"voice_character_ids": ["char_none"]},
    {"voice_character_ids": ["char_a", "char_a"]}, {"voice_character_ids": ["char_gone"]},
    {"character_ids": ["char_bob"], "voice_character_ids": ["char_bob"]},
    {"character_ids": ["char_a", "char_long"], "voice_character_ids": ["char_a", "char_long"]}, {"base_media_id": "st_x"},
    {"media_references": [{"id": "st_x", "role": "first_frame"}]},
    {"media_references": [{"id": "st_x", "role": "last_frame"}]}, {"max_cost_usd": 0.01},
])
async def test_what_would_lose_the_voice_is_refused_before_it_leaves(voices, fields):
    try:
        status = (await _video(**fields)).status_code
    except HTTPException as e:
        status = e.status_code
    assert status == 422 and voices.studio.posts == [] and voices.stored == {} and not voices.deleted


@pytest.mark.parametrize("failure", ["provider", "storage"])
async def test_a_failed_order_leaves_no_copy(voices, monkeypatch, failure):
    if failure == "storage":
        voices.fail_upload = 2  # the second recording
    else:
        async def post(self, url, json=None, headers=None):
            raise httpx.ReadTimeout("slow")
        monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(HTTPException):
        await _video()
    assert voices.stored == {} and len(voices.deleted) == 2


async def test_what_could_not_be_deleted_is_swept_up_later(voices, monkeypatch):
    media = await _video()
    voices.fail_delete = True
    await sv.forget(media["id"])
    db = sr.SessionLocal()
    assert len(json.loads(db.get(StudioMedia, media["id"]).voice_uploads)) == 2
    db.close()
    asked = []

    async def older(prefix, seconds):
        asked.append((prefix, seconds))
        return 0
    monkeypatch.setattr(s3, "delete_older", older)
    await sv.sweep()
    assert asked == []  # no storage configured
    monkeypatch.setenv("S3_BUCKET_NAME", "bucket")
    await sv.sweep()
    await sv.sweep()
    assert asked == [("studio_voices/", 1860)] and sv._may_be_left is False
    monkeypatch.setattr(sv, "_next_sweep", 0.0)
    await sv.sweep()
    assert len(asked) == 1  # nothing left, nothing to ask


def test_only_old_files_below_the_prefix_are_deleted(monkeypatch):
    now, deleted = datetime.now(timezone.utc), []
    pages = [{"Contents": [{"Key": "studio_voices/old.wav", "LastModified": now - timedelta(hours=1)},
                           {"Key": "studio_voices/new.wav", "LastModified": now}]}, {}]

    def paginate(Bucket, Prefix):
        assert (Bucket, Prefix) == ("bucket", "studio_voices/")
        return pages
    client = SimpleNamespace(get_paginator=lambda name: SimpleNamespace(paginate=paginate),
                             delete_object=lambda Bucket, Key: deleted.append(Key))
    monkeypatch.setattr(s3, "_get_s3_client", lambda: client)
    monkeypatch.setenv("S3_BUCKET_NAME", "bucket")
    assert asyncio.run(s3.delete_older("studio_voices/", 1860)) == 1
    assert deleted == ["studio_voices/old.wav"]


def test_an_existing_database_gets_the_new_columns(monkeypatch, tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE studio_media (id VARCHAR PRIMARY KEY, owner VARCHAR, is_active BOOLEAN,"
                   " created_at DATETIME, job_status VARCHAR)")
        db.execute("CREATE TABLE studio_characters (id VARCHAR PRIMARY KEY, owner_id VARCHAR, name VARCHAR)")
        db.execute("INSERT INTO studio_characters VALUES ('c', 'alice', 'A')")
    monkeypatch.setattr(database, "DATABASE_URL", f"sqlite:///{path}")
    for _ in range(2):
        database._migrate_add_studio_media_columns()
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT id, voice_file, voice_seconds, voice_enabled FROM studio_characters").fetchall() == [
            ("c", None, None, None)]
        assert {"voice_character_ids", "voice_uploads"} <= {r[1] for r in db.execute("PRAGMA table_info(studio_media)")}


@needs_ffmpeg
async def test_a_real_recording_becomes_a_plain_wav(tmp_path):
    out = BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(b"".join(struct.pack("<hh", v, v) for v in (
            int(9000 * math.sin(i / 20)) for i in range(48000 * 4))))
    target = tmp_path / "voice.wav"
    assert await sv._convert(out.getvalue(), str(target)) == pytest.approx(4.0, abs=0.05)
    with wave.open(str(target)) as w:
        assert (w.getnchannels(), w.getframerate(), w.getsampwidth()) == (1, 44100, 2)
