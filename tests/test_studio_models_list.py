"""GET /api/studio/models while OpenRouter cannot be reached."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

import routes.studio.studio_routes as sr

VIDEO, PHOTO = "alibaba/wan-3.0", "acme/painter"


@pytest.fixture
def router(monkeypatch, tmp_path):
    state = SimpleNamespace(calls=0, failures=0, status=200, copy=tmp_path / "studio_models.json")

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url):
            if url.endswith("output_modalities=image"):  # the first of four
                state.calls += 1
                if state.failures:
                    state.failures -= 1
                    raise httpx.ConnectError("asleep")
            data = {
                "image": [{"id": PHOTO, "name": "Painter"}], "video": [{"id": VIDEO, "name": "Wan"}],
                "videos/models": [{"id": VIDEO, "supported_durations": [5], "pricing_skus": {"duration_seconds": "1"}}],
                "images/models": [{"id": PHOTO, "supported_parameters": {"input_references": {"max": 4}}}],
            }[url.split("output_modalities=")[-1].split("/v1/")[-1]]
            return SimpleNamespace(status_code=state.status, json=lambda: {"data": data})

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(sr, "_STUDIO_MODELS_COPY", str(state.copy))
    monkeypatch.setattr(sr, "_STUDIO_MODELS_RETRY_AFTER", 0)
    monkeypatch.setattr(sr, "_studio_models_lock", asyncio.Lock())
    _restart(monkeypatch)
    return state


def _restart(monkeypatch):
    for name, value in (("_studio_models_cache", None), ("_studio_models_cache_time", 0),
                        ("_studio_models_error_time", 0.0), ("_declared_photo_ref_limits", {})):
        monkeypatch.setattr(sr, name, value)


async def test_one_failed_call_is_tried_again(router):
    router.failures = 1
    models = await sr._openrouter_studio_models()
    assert router.calls == 2 and [m["id"] for m in models["video"]] == [VIDEO]
    assert models["video"][0]["supports_voice_references"] is True and "fallback" not in models


async def test_the_list_outlives_a_restart_without_a_connection(router, monkeypatch):
    known = await sr._openrouter_studio_models()
    assert sr._declared_photo_ref_limits == {PHOTO: 4}
    _restart(monkeypatch)
    router.failures = 99
    assert await sr._openrouter_studio_models() == known
    assert sr._declared_photo_ref_limits == {PHOTO: 4}
    # An old list is no reason to stop asking.
    monkeypatch.setattr(sr, "_studio_models_error_time", 0.0)
    router.failures, before = 0, router.calls
    assert await sr._openrouter_studio_models() == known and router.calls == before + 1


async def test_without_any_list_the_stub_says_so(router):
    router.failures = 99
    models = await sr._openrouter_studio_models()
    assert models["fallback"] is True and all("pricing" not in m for m in models["video"])
    assert not router.copy.exists()


@pytest.mark.parametrize("content", ["", "[]", "{}", json.dumps({"photo": [], "video": [], "photo_reference_limits": {}}),
                                     json.dumps({"photo": [1], "video": [{"id": "x"}], "photo_reference_limits": {}}),
                                     json.dumps({"photo": [{"id": "x"}], "video": [{"id": "x"}]})])
async def test_a_damaged_copy_is_ignored(router, content):
    router.copy.write_text(content)
    router.status = 500
    assert (await sr._openrouter_studio_models())["fallback"] is True
