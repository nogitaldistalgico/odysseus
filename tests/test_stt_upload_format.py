"""STT uploads keep their real audio format on the way to the API endpoint."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes.stt_routes import setup_stt_routes
from services.stt import stt_service as stt_module
from services.stt.stt_service import STTService, stt_upload_part


@pytest.mark.parametrize(
    "filename, content_type, expected",
    [
        ("recording.m4a", "audio/x-m4a", ("audio.m4a", "audio/mp4")),
        ("recording.m4a", None, ("audio.m4a", "audio/mp4")),
        ("audio.webm", "audio/webm;codecs=opus", ("audio.webm", "audio/webm")),
        # A client may keep a generic "audio.webm" name for other formats.
        ("audio.webm", "audio/mp4", ("audio.m4a", "audio/mp4")),
        ("voice.WAV", "application/octet-stream", ("audio.wav", "audio/wav")),
        (None, None, ("audio.webm", "audio/webm")),
        ("notes.txt", "text/plain", ("audio.webm", "audio/webm")),
        # Raw AAC is not an m4a container; fall back to the file name.
        ("clip.mp3", "audio/aac", ("audio.mp3", "audio/mpeg")),
    ],
)
def test_upload_part_picks_real_format(filename, content_type, expected):
    assert stt_upload_part(filename, content_type) == expected


def test_client_file_name_is_not_forwarded():
    name, _ = stt_upload_part("private name of alice.m4a", "audio/mp4")
    assert name == "audio.m4a"


def test_api_transcription_sends_upload_format(monkeypatch):
    endpoint = SimpleNamespace(base_url="http://192.168.1.20:9000/v1", api_key="k")

    class FakeQuery:
        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return endpoint

    class FakeDb:
        def query(self, *args, **kwargs):
            return FakeQuery()

        def close(self):
            pass

    import src.database as database

    monkeypatch.setattr(database, "SessionLocal", lambda: FakeDb())

    sent = {}

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"text": "hello"}

    def fake_post(url, headers=None, files=None, data=None, timeout=None):
        sent["url"] = url
        sent["file"] = files["file"]
        return FakeResponse()

    monkeypatch.setattr(stt_module.httpx, "post", fake_post)

    service = STTService()
    monkeypatch.setattr(
        service,
        "_load_settings",
        lambda: {
            "stt_enabled": True,
            "stt_provider": "endpoint:ep1",
            "stt_model": "gpt-4o-transcribe",
            "stt_language": "",
        },
    )

    text = service.transcribe(b"m4a-bytes", filename="clip.m4a", content_type="audio/x-m4a")

    assert text == "hello"
    assert sent["url"] == "http://192.168.1.20:9000/v1/audio/transcriptions"
    name, payload, mime = sent["file"]
    assert (name, mime) == ("audio.m4a", "audio/mp4")
    assert payload.getvalue() == b"m4a-bytes"


def test_route_passes_name_and_type_to_service():
    calls = []

    class FakeService:
        available = True

        def transcribe(self, audio_bytes, filename=None, content_type=None):
            calls.append((audio_bytes, filename, content_type))
            return "ok"

    app = FastAPI()
    app.include_router(setup_stt_routes(FakeService()))
    client = TestClient(app)

    res = client.post(
        "/api/stt/transcribe",
        files={"file": ("clip.m4a", b"abc", "audio/x-m4a")},
    )

    assert res.status_code == 200
    assert res.json() == {"text": "ok"}
    assert calls == [(b"abc", "clip.m4a", "audio/x-m4a")]
