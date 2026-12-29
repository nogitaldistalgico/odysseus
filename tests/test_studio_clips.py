"""Joining clips and taking stills. The tests marked ``needs_ffmpeg`` render
real files; the others check what ffmpeg is told and who may use what."""
import asyncio
import cmath
import json
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import routes.studio.studio_clips as clips
import routes.studio.studio_ffmpeg as ff
import routes.studio.studio_requests as rq
import routes.studio.studio_routes as sr
from core.database import Base, ModelEndpoint, StudioMedia, StudioRequest

RID = "film-00001"
needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg is not installed")


def _request(user="alice"):
    return SimpleNamespace(state=SimpleNamespace(current_user=user), app=SimpleNamespace(state=SimpleNamespace()))


def _body(response):
    return response if isinstance(response, dict) else json.loads(response.body)


@pytest.fixture
def studio(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/studio.db")
    Base.metadata.create_all(bind=engine, tables=[
        ModelEndpoint.__table__, StudioMedia.__table__, StudioRequest.__table__])
    Session = sessionmaker(bind=engine)
    media = tmp_path / "media"
    media.mkdir()
    db = Session()
    for name, owner, kind, status in (
        ("stv_a", "alice", "video", "completed"), ("stv_b", "alice", "video", "completed"),
        ("stv_bob", "bob", "video", "completed"), ("st_pic", "alice", "photo", "completed"),
        ("stv_wait", "alice", "video", "pending"),
    ):
        (media / f"{name}.mp4").write_bytes(b"x")
        db.add(StudioMedia(id=name, filename=f"{name}.mp4", owner=owner, media_type=kind, job_status=status))
    db.commit()
    db.close()
    monkeypatch.setattr(sr, "SessionLocal", Session)
    monkeypatch.setattr(sr, "STUDIO_MEDIA_DIR", str(media))
    monkeypatch.setattr(sr, "STUDIO_THUMBNAIL_DIR", str(tmp_path / "thumbs"))
    monkeypatch.setattr(sr, "_local_photo_jobs", {})
    monkeypatch.setattr(rq, "_running", {})
    return SimpleNamespace(media=media, session=Session)


@pytest.fixture
def fake_ffmpeg(monkeypatch, studio):
    state = SimpleNamespace(commands=[], code=0, gate=None)

    async def info(path):
        return {"duration": 4.0, "width": 1280, "height": 720, "fps": 24.0, "has_audio": True}

    async def run(command, timeout=None):
        assert timeout >= 600
        state.commands.append(command)
        if state.gate is not None:
            await state.gate.wait()
        if state.code == 0:
            open(command[-1], "wb").write(b"film")
        return state.code, "log with /private/paths"

    async def frame(path, at):
        state.commands.append(at)
        return b"png"

    monkeypatch.setattr(ff, "is_ffmpeg_available", lambda: True)
    monkeypatch.setattr(ff, "get_video_info", info)
    async def sound_length(path):
        return 4.0

    monkeypatch.setattr(ff, "_run_ffmpeg", run)
    monkeypatch.setattr(ff, "get_sound_length", sound_length)
    monkeypatch.setattr(ff, "extract_frame_at", frame)
    return state


async def _concat(user="alice", **fields):
    return await clips.concat(_request(user), clips.ConcatRequest(**{"clip_ids": ["stv_a", "stv_b"], **fields}))


async def _finish():
    await asyncio.gather(*[job[0] for job in list(sr._local_photo_jobs.values())])


async def test_a_film_is_a_job_and_a_repeat_renders_nothing(studio, fake_ffmpeg):
    first = _body(await _concat(client_request_id=RID))
    assert first["job_status"] == "pending" and first["source_media_ids"] == ["stv_a", "stv_b"]
    await _finish()
    again = _body(await _concat(client_request_id=RID))
    assert (again["id"], again["job_status"], again["duration"]) == (first["id"], "completed", 4.0)
    assert len(fake_ffmpeg.commands) == 1


async def test_the_background_sweep_leaves_a_running_film_alone(studio, fake_ffmpeg):
    fake_ffmpeg.gate = asyncio.Event()
    film = _body(await _concat())
    assert await sr.finalize_video_job(film["id"]) is False
    job = sr._local_photo_jobs.pop(film["id"])[0]  # a restart
    assert await sr.finalize_video_job(film["id"]) is True
    lost = await sr.check_video_job(_request(), film["id"])
    assert (lost["job_status"], lost["retryable"]) == ("failed", True)
    job.cancel()


async def test_a_failed_film_leaves_no_file_and_no_log(studio, fake_ffmpeg):
    fake_ffmpeg.code = 1
    film = _body(await _concat())
    await _finish()
    failed = await sr.check_video_job(_request(), film["id"])
    assert failed["job_status"] == "failed" and "/private" not in failed["error"]
    assert not list(studio.media.glob(f"{film['id']}*"))


class _Process:
    """Stands in for an ffmpeg or ffprobe run."""

    def __init__(self, out=b"", hang=False):
        self.out, self.hang, self.returncode, self.killed = out, hang, None, False

    async def communicate(self):
        if self.hang:
            await asyncio.sleep(3600)
        self.returncode = 0
        return self.out, b""

    def kill(self):
        self.killed, self.returncode = True, -9

    async def wait(self):
        return self.returncode


def _spawn(monkeypatch, process):
    calls = []

    async def create(*command, **kwargs):
        calls.append(command)
        return process

    monkeypatch.setattr(ff, "is_ffmpeg_available", lambda: True)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    return calls


async def test_every_way_into_ffmpeg_is_guarded(monkeypatch):
    calls = _spawn(monkeypatch, _Process(b"{}"))
    await ff.get_video_info("upload.mp4")
    await ff.extract_frame_at("upload.mp4", 1)
    await ff.concatenate_videos("a.mp4", "b.mp4", "o.mp4")
    for command in calls:
        inputs = command.count("-i") if command[0] == "ffmpeg" else 1
        assert command.count("-format_whitelist") == command.count("-protocol_whitelist") == inputs


@pytest.mark.parametrize(("extra", "size"), [
    ({}, (1920, 1080)), ({"side_data_list": [{"rotation": -90}]}, (1080, 1920)),
    ({"tags": {"rotate": "270"}}, (1080, 1920)), ({"side_data_list": [{"rotation": 180}]}, (1920, 1080)),
])
async def test_portrait_video_from_a_phone_is_portrait(monkeypatch, extra, size):
    stream = {"codec_type": "video", "width": 1920, "height": 1080, "duration": "3.5", **extra}
    _spawn(monkeypatch, _Process(json.dumps({"streams": [stream], "format": {"duration": "4"}}).encode()))
    info = await ff.get_video_info("x.mp4")
    assert (info["width"], info["height"]) == size and info["video_duration"] == 3.5


async def test_a_hanging_ffmpeg_is_killed(monkeypatch):
    process = _Process(hang=True)
    _spawn(monkeypatch, process)
    with pytest.raises(TimeoutError):
        await ff._run_ffmpeg(["ffmpeg"], timeout=0.05)
    assert process.killed


async def test_deleting_a_film_stops_it(studio, fake_ffmpeg):
    fake_ffmpeg.gate = asyncio.Event()
    film = _body(await _concat())
    await asyncio.sleep(0.02)
    job = sr._local_photo_jobs[film["id"]][0]
    await sr.delete_studio_media(_request(), film["id"])
    await asyncio.gather(job, return_exceptions=True)
    gone = await sr.check_video_job(_request(), film["id"])
    assert job.cancelled() and (gone["job_status"], gone["error_code"]) == ("failed", "cancelled")
    assert film["id"] not in sr._local_photo_jobs


async def test_a_still_past_the_last_picture_takes_the_one_before(studio, fake_ffmpeg, monkeypatch):
    async def frame(path, at):
        return b"png" if at < 3.5 else b""

    monkeypatch.setattr(ff, "extract_frame_at", frame)
    assert (await clips.frames(_request(), clips.FramesRequest(source_id="stv_a", times=[3.9])))["frames"]


@pytest.mark.parametrize("ids", [["stv_bob"], ["stv_a", "nope"], ["st_pic"], ["stv_wait"]])
async def test_only_own_finished_videos_can_be_used(studio, fake_ffmpeg, ids):
    with pytest.raises(HTTPException):
        await _concat(clip_ids=ids)
    with pytest.raises(HTTPException):
        await clips.frames(_request(), clips.FramesRequest(source_id=ids[-1]))
    with pytest.raises(HTTPException):
        await _concat(audio_id="stv_bob")
    assert fake_ffmpeg.commands == []


CLIP = {"path": "a.mp4", "width": 1281, "height": 720, "fps": 24.0, "duration": 4.0, "has_audio": True}


def _graph(command):
    return command[command.index("-filter_complex") + 1]


def test_clips_without_sound_get_silence_so_later_ones_stay_in_sync():
    graph = _graph(clips.concat_command([CLIP, {**CLIP, "has_audio": False, "duration": 2.5}], "o.mp4"))
    assert "anullsrc=r=48000:cl=stereo:d=2.500,atrim=duration=2.500" in graph and "concat=n=2:v=1:a=1" in graph
    assert "scale=1280:720" in graph


def test_music_ends_with_the_film():
    command = clips.concat_command([CLIP, CLIP], "o.mp4", audio="m.mp3", audio_volume=0.3, fade_out=2)
    assert "atrim=duration=8.000,afade=t=out:st=6.000:d=2" in _graph(command) and "amix" in _graph(command)
    muted = clips.concat_command([CLIP], "o.mp4", audio="m.mp3", clip_volume=0)
    assert "amix" not in _graph(muted) and muted[muted.index("-map", muted.index("-map") + 1) + 1] == "[music]"
    assert "-c:a" not in clips.concat_command([{**CLIP, "has_audio": False}], "o.mp4")


def _voice(begin, duration=2.0, **fields):
    return {"path": "v.mp3", "duration": duration, "volume": 1.0, "fade_out": 0.0, "begin": begin, **fields}


MUSIC = {"path": "m.mp3", "duration": 60.0, "volume": 0.5, "fade_out": 2.0, "duck": 0.3}


def test_voices_wait_for_each_other():
    def voice(name, clip_index, offset, duration):
        return {"path": name, "clip_index": clip_index, "offset": offset, "duration": duration}
    placed = clips.place_voices([4.0, 4.0, 4.0], [
        voice("third", 2, 0, 1), voice("first", 0, 1, 5), voice("second", 1, 0.5, 3)])
    assert [(v["path"], v["begin"]) for v in placed] == [("first", 1), ("second", 6), ("third", 9)]


def test_the_last_picture_stays_until_the_last_word():
    command = clips.concat_command([CLIP], "o.mp4", voices=[_voice(3.0)], music=MUSIC)
    graph = _graph(command)
    assert "tpad=stop_mode=clone:stop_duration=1.000[outv]" in graph
    assert "adelay=3000:all=1" in graph and "amix=inputs=3" in graph and "atrim=duration=5.000[mix]" in graph
    assert "afade=t=out:st=3.000:d=2.000" in graph  # with the film, not with the clips
    assert "afade" not in _graph(clips.concat_command([CLIP], "o.mp4", voices=[_voice(1.0, fade_out=0.00001)]))
    assert command.count("-protocol_whitelist") == command.count("-i") == 3
    assert "tpad" not in _graph(clips.concat_command([CLIP], "o.mp4", voices=[_voice(1.0)]))


def test_music_steps_back_once_for_neighbouring_sentences():
    graph = _graph(clips.concat_command([CLIP] * 5, "o.mp4", voices=[_voice(1), _voice(3.5), _voice(10)], music=MUSIC))
    assert graph.count("clip(min(") == 2 and "1-0.7*(" in graph
    for quiet in ({**MUSIC, "duck": 1}, None):
        assert "eval=frame" not in _graph(clips.concat_command([CLIP], "o.mp4", voices=[_voice(1)], music=quiet))


VOICE_TRACK, MUSIC_TRACK = {"audio_id": "stv_a", "role": "voice", "clip_index": 0}, {"audio_id": "stv_b", "role": "music"}


@pytest.mark.parametrize("fields", [
    {"tracks": [{**VOICE_TRACK, "clip_index": 2}]}, {"tracks": [{**VOICE_TRACK, "clip_index": None}]},
    {"tracks": [{**VOICE_TRACK, "duck": 0.5}]}, {"tracks": [{**MUSIC_TRACK, "clip_index": 0}]},
    {"tracks": [{**MUSIC_TRACK, "offset": 1}]}, {"tracks": [MUSIC_TRACK, MUSIC_TRACK]},
    {"tracks": [VOICE_TRACK], "audio_id": "stv_b"}, {"tracks": [VOICE_TRACK], "audio_volume": 1.0},
    {"tracks": [VOICE_TRACK], "audio_fade_out": 1}, {"tracks": [], "audio_id": "stv_b"}, {"tracks": [{**VOICE_TRACK, "offset": 1799}]},
])
async def test_tracks_that_make_no_sense_are_refused(studio, fake_ffmpeg, fields):
    with pytest.raises(HTTPException) as refused:
        await _concat(**fields)
    assert refused.value.status_code == 422 and fake_ffmpeg.commands == []


async def test_a_track_must_be_ones_own(studio, fake_ffmpeg):
    with pytest.raises(HTTPException) as refused:
        await _concat(tracks=[{**VOICE_TRACK, "audio_id": "stv_bob"}])
    assert refused.value.status_code == 404 and fake_ffmpeg.commands == []


async def test_music_alone_still_goes_as_audio_id(studio, fake_ffmpeg):
    (studio.media / "sta_song.mp3").write_bytes(b"x")
    db = studio.session()
    db.add(StudioMedia(id="sta_song", filename="sta_song.mp3", owner="alice", media_type="audio"))
    db.commit()
    db.close()
    await _concat(audio_id="sta_song", audio_volume=0.4)
    await _finish()
    assert str(studio.media / "sta_song.mp3") in fake_ffmpeg.commands[0] and "[music]" in _graph(fake_ffmpeg.commands[0])


def test_every_input_is_limited_to_real_files():
    command = clips.concat_command([CLIP, CLIP], "o.mp4", audio="m.mp3")
    assert command.count("-protocol_whitelist") == command.count("-format_whitelist") == command.count("-i") == 3
    assert not {"hls", "concat"} & set(command[command.index("-format_whitelist") + 1].split(","))


@pytest.mark.parametrize(("times", "count", "expected"), [
    (None, 4, [0.5, 1.5, 2.5, 3.5]), ([3, 1, 1, 99], 1, [1, 3, 3.9]), ([0], 1, [0]),
])
def test_frame_times(times, count, expected):
    assert clips.frame_times(4.0, times, count) == expected


def test_impossible_times_are_refused():
    for bad in ([-1], [float("nan")], [float("inf")]):
        with pytest.raises(HTTPException):
            clips.frame_times(4.0, bad, 1)


async def test_frames_stay_out_of_the_library_and_are_made_once(studio, fake_ffmpeg):
    order = clips.FramesRequest(source_id="stv_a", times=[1, 2])
    first = await clips.frames(_request(), order)
    assert await clips.frames(_request(), order) == first and fake_ffmpeg.commands == [1, 2]
    ids = {f["media_id"] for f in first["frames"]}
    assert all(i.startswith("st_") for i in ids)
    library = {m["id"] for m in sr.studio_library(_request(), offset=0, limit=100)["media"]}
    assert "stv_a" in library and not library & ids
    assert sr._resolve_media_path(first["frames"][0]["media_id"], "alice")
    with pytest.raises(HTTPException):
        sr._resolve_media_path(first["frames"][0]["media_id"], "bob")


def _make(path, *args):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args, str(path)], check=True)


@needs_ffmpeg
async def test_real_clips_of_different_shape_and_sound_join(studio):
    _make(studio.media / "stv_a.mp4", "-f", "lavfi", "-i", "color=red:s=320x180:r=24:d=2",
          "-f", "lavfi", "-i", "sine=440:d=2", "-shortest", "-pix_fmt", "yuv420p")
    _make(studio.media / "stv_b.mp4", "-f", "lavfi", "-i", "color=blue:s=180x320:r=30:d=1", "-pix_fmt", "yuv420p")
    _make(studio.media / "music.wav", "-f", "lavfi", "-i", "sine=220:d=10")
    db = studio.session()
    db.add(StudioMedia(id="st_music", filename="music.wav", owner="alice", media_type="audio"))
    db.commit()
    db.close()
    film = _body(await _concat(audio_id="st_music", audio_volume=0.3, audio_fade_out=1))
    await _finish()
    done = await sr.check_video_job(_request(), film["id"])
    assert done["job_status"] == "completed", done["error"]
    assert (done["width"], done["height"]) == (320, 180) and done["duration"] == pytest.approx(3, abs=0.15)
    assert (await ff.get_video_info(str(studio.media / done["filename"])))["has_audio"]
    stills = (await clips.frames(_request(), clips.FramesRequest(source_id=film["id"], times=[1, 2.5])))["frames"]
    from PIL import Image
    colours = [Image.open(studio.media / f"{s['media_id']}.png").convert("RGB").getpixel((160, 90)) for s in stills]
    assert colours[0][0] > 200 > colours[0][2] and colours[1][2] > 200 > colours[1][0]


@needs_ffmpeg
async def test_a_playlist_posing_as_music_is_refused(studio):
    _make(studio.media / "stv_a.mp4", "-f", "lavfi", "-i", "color=red:s=320x180:d=1", "-pix_fmt", "yuv420p")
    _make(studio.media / "secret.wav", "-f", "lavfi", "-i", "sine=220:d=1")
    trap = studio.media / "trap.mp3"
    trap.write_text(f"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\n{studio.media / 'secret.wav'}\n#EXT-X-ENDLIST\n")
    command = clips.concat_command(
        [{**CLIP, "path": str(studio.media / "stv_a.mp4"), "duration": 1.0, "has_audio": False}],
        str(studio.media / "out.mp4"), audio=str(trap))
    assert (await ff._run_ffmpeg(command))[0] != 0
    assert not await ff.get_video_info(str(trap))


def _loudness(path, start, tone):
    """How strong *tone* (Hz) is in a tenth of a second from *start* on."""
    raw = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-ss", str(start), "-t", "0.1", "-i", str(path), "-map", "0:a", "-ac", "1",
         "-ar", "8000", "-f", "s16le", "pipe:1"], check=True, capture_output=True).stdout
    samples = [int.from_bytes(raw[i:i + 2], "little", signed=True) / 32768 for i in range(0, len(raw) - 1, 2)]
    wave = sum(s * cmath.exp(-2j * cmath.pi * tone * i / 8000) for i, s in enumerate(samples))
    return 2 * abs(wave) / max(1, len(samples))


@needs_ffmpeg
async def test_real_voices_and_music_are_where_they_belong(studio):
    # Two clips of 2 s, the first with its own sound; voices at 0.5 s (1 s long)
    # and at 3.5 s (1.5 s long, so the film runs on to 5 s); music all through.
    _make(studio.media / "stv_a.mp4", "-f", "lavfi", "-i", "color=red:s=320x180:r=24:d=2",
          "-f", "lavfi", "-i", "sine=2000:d=2", "-shortest", "-pix_fmt", "yuv420p")
    _make(studio.media / "stv_b.mp4", "-f", "lavfi", "-i", "color=blue:s=320x180:r=24:d=2", "-pix_fmt", "yuv420p")
    db = studio.session()
    for name, tone, seconds in (("sta_one", 1000, 1), ("sta_two", 1500, 1.5), ("sta_song", 300, 20)):
        _make(studio.media / f"{name}.mp3", "-f", "lavfi", "-i", f"sine={tone}:r=44100:d={seconds}")
        db.add(StudioMedia(id=name, filename=f"{name}.mp3", owner="alice", media_type="audio"))
    db.commit()
    db.close()
    film = _body(await _concat(tracks=[
        {"audio_id": "sta_two", "role": "voice", "clip_index": 1, "offset": 1.5},
        {"audio_id": "sta_song", "role": "music", "duck": 0.25},
        {"audio_id": "sta_one", "role": "voice", "clip_index": 0, "offset": 0.5},
    ]))
    await _finish()
    done = await sr.check_video_job(_request(), film["id"])
    assert done["job_status"] == "completed", done["error"]
    assert done["duration"] == pytest.approx(5, abs=0.15)
    path = studio.media / done["filename"]
    assert (await ff.get_video_info(str(path)))["video_duration"] == pytest.approx(5, abs=0.15)
    speaking, pause = 0.8, 2.5
    assert _loudness(path, speaking, 1000) > 0.05 > 0.01 > _loudness(path, pause, 1000)
    assert _loudness(path, 4.3, 1500) > 0.05 > 0.01 > _loudness(path, pause, 1500)
    assert _loudness(path, speaking, 2000) > 0.05 > 0.01 > _loudness(path, pause, 2000)
    assert _loudness(path, speaking, 300) / _loudness(path, pause, 300) == pytest.approx(0.25, abs=0.06)
    still = (await clips.frames(_request(), clips.FramesRequest(source_id=film["id"], times=[4.7])))["frames"][0]
    from PIL import Image
    assert Image.open(studio.media / f"{still['media_id']}.png").convert("RGB").getpixel((160, 90))[2] > 200


@needs_ffmpeg
async def test_a_voice_over_silent_clips_is_enough(studio):
    _make(studio.media / "stv_a.mp4", "-f", "lavfi", "-i", "color=red:s=320x180:r=24:d=2", "-pix_fmt", "yuv420p")
    _make(studio.media / "sta_one.mp3", "-f", "lavfi", "-i", "sine=1000:d=1")
    db = studio.session()
    db.add(StudioMedia(id="sta_one", filename="sta_one.mp3", owner="alice", media_type="audio"))
    db.commit()
    db.close()
    film = _body(await _concat(clip_ids=["stv_a"], tracks=[{"audio_id": "sta_one", "role": "voice", "clip_index": 0}]))
    await _finish()
    done = await sr.check_video_job(_request(), film["id"])
    assert done["job_status"] == "completed" and done["duration"] == pytest.approx(2, abs=0.1)
    assert _loudness(studio.media / done["filename"], 0.4, 1000) > 0.05


@needs_ffmpeg
async def test_the_length_of_a_sound_is_measured_not_guessed(tmp_path):
    # Quiet, then noise, at a variable rate and without a header: the length
    # guessed from the rate at the start is far off.
    path = tmp_path / "upload.mp3"
    _make(path, "-f", "lavfi", "-i", "anoisesrc=d=8:a=0.8", "-af", "volume='gt(t,4)':eval=frame", "-q:a", "2",
          "-write_xing", "0")
    assert abs((await ff.get_video_info(str(path)))["duration"] - 8) > 1
    assert await ff.get_sound_length(str(path)) == pytest.approx(8, abs=0.1)
    assert await ff.get_sound_length(str(tmp_path / "missing.mp3")) is None


@pytest.fixture
def before_ffmpeg_8(monkeypatch):
    """The server's ffmpeg 7 forgets the frame rate in every setpts; 8 does so
    only when told. Without a rate x264 names level 6.2, which phones refuse."""
    run = ff._run_ffmpeg
    help_text = subprocess.run(["ffmpeg", "-hide_banner", "-h", "filter=setpts"], capture_output=True, text=True).stdout

    async def forgetful(cmd, timeout=None):
        if "strip_fps" in help_text:
            cmd = [re.sub(r"(?<![a-z])setpts=([^,;\[]+)", r"setpts=\1:strip_fps=1", part) for part in cmd]
        return await run(cmd, timeout)

    monkeypatch.setattr(ff, "_run_ffmpeg", forgetful)


@needs_ffmpeg
@pytest.mark.parametrize(("size", "rate", "level"), [
    ("1280x720", "24", 40), ("1280x720", "24000/1001", 40), ("1920x1080", "60", 42), ("3840x2160", "30", 51),
])
@pytest.mark.parametrize("sound", ["clips", "music", "voice past the end"])
async def test_a_film_plays_on_a_phone(tmp_path, before_ffmpeg_8, size, rate, level, sound):
    parts = []
    for name, of_rate in (("a", rate), ("b", "25")):  # the first clip sets the rate
        path = tmp_path / f"{name}.mp4"
        _make(path, "-f", "lavfi", "-i", f"color=red:s={size}:r={of_rate}:d=1",
              "-f", "lavfi", "-i", "sine=440:d=1", "-shortest", "-pix_fmt", "yuv420p")
        info = await ff.get_video_info(str(path))
        parts.append({**info, "path": str(path), "duration": info["video_duration"]})
    _make(tmp_path / "s.wav", "-f", "lavfi", "-i", "sine=220:d=1.5")
    extra, length = {}, sum(p["duration"] for p in parts)
    if sound == "music":
        extra = {"audio": str(tmp_path / "s.wav")}
    elif sound == "voice past the end":
        extra = {"voices": [{**_voice(1.5, 1.5), "path": str(tmp_path / "s.wav")}]}
        length = 3.0
    film = tmp_path / "film.mp4"
    code, log = await ff._run_ffmpeg(clips.concat_command(parts, str(film), **extra))
    assert code == 0, log

    streams = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(film)],
        check=True, capture_output=True).stdout)["streams"]
    picture, audio = sorted(streams, key=lambda s: s["codec_type"], reverse=True)
    assert picture["level"] <= level
    assert (picture["codec_name"], picture["codec_tag_string"], picture["pix_fmt"]) == ("h264", "avc1", "yuv420p")
    assert audio["codec_name"] == "aac"
    data = film.read_bytes()
    assert data.index(b"moov") < data.index(b"mdat")  # faststart
    assert float(picture["duration"]) == pytest.approx(length, abs=0.09)
    assert float(audio["duration"]) == pytest.approx(length, abs=0.09)


@needs_ffmpeg
@pytest.mark.parametrize("delay", ["0.5", "1.4"])
async def test_a_picture_track_that_starts_late_does_not_shift_the_film(tmp_path, delay):
    plain, late = tmp_path / "plain.mp4", tmp_path / "late.mp4"
    _make(plain, "-f", "lavfi", "-i", "testsrc=s=320x180:r=24:d=1", "-pix_fmt", "yuv420p")
    _make(late, "-itsoffset", delay, "-i", str(plain), "-f", "lavfi", "-i", "sine=440:d=1",
          "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac")
    info = await ff.get_video_info(str(late))
    parts = [{**info, "path": str(late), "duration": info["video_duration"]},
             {**await ff.get_video_info(str(plain)), "path": str(plain), "duration": 1.0}]
    film = tmp_path / "film.mp4"
    code, log = await ff._run_ffmpeg(clips.concat_command(parts, str(film)))
    assert code == 0, log
    streams = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(film)],
        check=True, capture_output=True).stdout)["streams"]
    for stream in streams:
        assert float(stream["start_time"]) == pytest.approx(0, abs=0.05)
        assert float(stream["duration"]) == pytest.approx(2, abs=0.09)
