"""image-ops with operation "generate": pictures for which Google looks things up."""

import pytest
from pydantic import ValidationError

import routes.studio.studio_google as g
import routes.studio.studio_image_ops as ops
import routes.studio.studio_routes as sr
from routes.studio.studio_requests import StudioError
from tests.test_studio_image_ops import RID, _answer, _body, _finish, _png, _request, studio  # noqa: F401

HTML = '<style>.chip{color:red}</style><div class="chip"><a href="https://www.google.com/search?q=x">x</a></div>'
FOUND = {
    "webSearchQueries": ["aachen cathedral height", "aachen cathedral height"],
    "imageSearchQueries": ["aachen cathedral"],
    "searchEntryPoint": {"renderedContent": HTML},
    "groundingChunks": [
        {"web": {"uri": "https://example.com/facts", "title": "example.com"}},
        {"image": {"sourceUri": "https://example.org/page", "imageUri": "https://example.org/a.jpg", "title": "A page"}},
        {"image": {"sourceUri": "https://example.net/", "domain": "example.net"}},
        {"web": {"uri": "https://example.com/facts", "title": "example.com"}},
        {"web": {"uri": "javascript:alert(1)", "title": "bad"}},
    ],
}


def _grounded(found=FOUND):
    status, body = _answer()
    body["candidates"][0]["groundingMetadata"] = found
    return status, body


async def _generate(**fields):
    return await ops.image_op(_request(), ops.ImageOpRequest(**{
        "client_request_id": RID, "operation": "generate", "prompt": "Aachen cathedral at dusk",
        "search": ["web", "image"], **fields}))


async def test_a_picture_comes_with_what_was_looked_up(studio):  # noqa: F811
    studio.answer = _grounded()
    started = _body(await _generate(aspect_ratio="16:9", image_size="2K", reference_ids=["st_photo"]))
    assert started["job_status"] == "pending" and started["search"] is None
    media = (await _finish())["media"]
    assert media["job_status"] == "completed" and media["generation_mode"] == "generate"
    assert media["source_media_ids"] == ["st_photo"] and media["cost_usd"] > 0
    assert media["search"] == {
        "queries": ["aachen cathedral height", "aachen cathedral"],
        "sources": [
            {"kind": "web", "title": "example.com", "url": "https://example.com/facts"},
            {"kind": "image", "title": "A page", "url": "https://example.org/page"},
            {"kind": "image", "title": "example.net", "url": "https://example.net/"},
        ],
        "suggestions_html": HTML,
    }
    _, body, headers = studio.posts[0]
    assert headers == {"x-goog-api-key": "g-key"}
    assert body["tools"] == [{"google_search": {"searchTypes": {"webSearch": {}, "imageSearch": {}}}}]
    assert body["generationConfig"]["imageConfig"] == {"imageSize": "2K", "aspectRatio": "16:9"}
    assert [("inlineData" in p, "text" in p) for p in body["contents"][0]["parts"]] == [(True, False), (False, True)]


async def test_left_open_the_model_picks_the_shape(studio):  # noqa: F811
    await _generate(search=["image"])
    media = (await _finish())["media"]
    body = studio.posts[0][1]
    assert body["generationConfig"]["imageConfig"] == {"imageSize": "1K"}
    assert body["tools"] == [{"google_search": {"searchTypes": {"imageSearch": {}}}}]
    # It did not look anything up.
    assert media["search"] == {"queries": [], "sources": [], "suggestions_html": None}


async def test_a_hidden_picture_stays_out_of_the_library(studio):  # noqa: F811
    await _generate(hidden=True)
    assert (await _finish())["media"]["hidden"] is True


async def test_other_operations_have_no_search(studio):  # noqa: F811
    await ops.image_op(_request(), ops.ImageOpRequest(
        client_request_id=RID, operation="cutout", source_id="st_photo", prompt="the dog"))
    assert (await _finish())["media"]["search"] is None
    assert "tools" not in studio.posts[0][1]


@pytest.mark.parametrize("fields,status", [
    ({"prompt": "  "}, 422), ({"aspect_ratio": "7:5"}, 422), ({"reference_ids": ["st_foreign"]}, 404),
])
async def test_unusable_orders_never_leave(studio, fields, status):  # noqa: F811
    assert (await _generate(**fields)).status_code == status
    assert studio.posts == []


async def test_it_counts_towards_the_monthly_limit(studio, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ODYSSEUS_STUDIO_GOOGLE_MONTHLY_LIMIT_USD", "0.05")
    response = await _generate()
    assert response.status_code == 402 and _body(response)["error_code"] == "budget_exceeded"
    assert studio.posts == []


@pytest.mark.parametrize("fields", [
    {"source_id": "st_photo"}, {"mask_id": "st_mask"}, {"search": []}, {"search": None}, {"search": ["maps"]},
    {"reference_ids": ["x"] * 15}, {"operation": "upscale"},
])
def test_fields_that_do_not_fit_are_refused(fields):
    with pytest.raises(ValidationError):
        ops.ImageOpRequest(**{"client_request_id": RID, "operation": "generate", "prompt": "x", "search": ["web"], **fields})


@pytest.mark.parametrize("data", [
    None, {}, {"candidates": []}, {"candidates": [None]}, {"candidates": [{"groundingMetadata": []}]},
    {"candidates": [{"groundingMetadata": {
        "webSearchQueries": "x", "groundingChunks": [None, {"web": None}, {"web": {"uri": 5}}, {"image": "x"}],
        "searchEntryPoint": {"renderedContent": 7}}}]},
    {"candidates": [{"groundingMetadata": {"searchEntryPoint": {"renderedContent": "x" * 200_001}}}]},
])
def test_a_strange_answer_never_costs_the_picture(data):
    assert g.parse_search(data) == {"queries": [], "sources": [], "suggestions_html": None}


def test_nothing_is_searched_by_accident():
    with pytest.raises(ValidationError):
        ops.ImageOpRequest(client_request_id=RID, operation="generate", prompt="x")


def test_foreign_titles_and_addresses_are_cleaned():
    chunks = [
        {"web": {"uri": "https://example.com/", "title": " A\x00 title\n\u202ewith\u200b tricks " + "x" * 300}},
        {"web": {"uri": "https://example.com/" + "x" * 2000, "title": "too long"}},
        {"web": {"uri": "https://exa mple.com/", "title": "space"}},
        {"web": {"uri": "https://example.com/\u202e", "title": "hidden"}},
        {"web": {"uri": "https://", "title": "empty"}},
        {"web": {"uri": "data:text/html,x", "title": "data"}},
        {"image": {"sourceUri": "http://example.org", "title": "\x07"}},
    ]
    found = g.parse_search({"candidates": [{"groundingMetadata": {
        "groundingChunks": chunks, "webSearchQueries": ["\x00", "a\tb"] + [f"q{i}" for i in range(30)]}}]})
    assert [s["url"] for s in found["sources"]] == ["https://example.com/", "http://example.org"]
    title = found["sources"][0]["title"]
    assert title.startswith("A title with tricks xxx") and len(title) == 200
    assert found["sources"][1]["title"] is None
    assert found["queries"][:2] == ["a b", "q0"] and len(found["queries"]) == 20


async def test_the_library_and_the_job_carry_the_sources(studio):  # noqa: F811
    studio.answer = _grounded()
    media_id = _body(await _generate())["id"]
    await _finish()
    job = await sr.check_video_job(_request(), media_id)
    listed = sr.studio_library(_request(), offset=0, limit=10)["media"]
    assert job["search"]["suggestions_html"] == HTML
    assert [m["search"] for m in listed if m["id"] == media_id] == [job["search"]]


def test_too_many_references_are_refused():
    with pytest.raises(StudioError):
        g.build_generate("x", [_png((32, 32))] * 15, ["web"])


async def test_the_price_includes_some_searches(studio):  # noqa: F811
    async def price(**fields):
        return (await sr._estimate(sr.CostEstimateRequest(model="-", operation="generate", **fields)))["usd"]
    # 1K image, 4,000 tokens of thinking, five searches.
    assert await price() == pytest.approx(0.0336 + 0.03 + 0.07, abs=1e-4)
    assert await price(resolution="4K") > await price()
    assert await price(reference_image_count=3) > await price()
    assert "generate" in ops.image_ops_status(_request())["operations"]
