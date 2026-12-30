"""Cutting out several objects at once, by name or marked with a finger."""
import base64
import io

import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError

import routes.studio.studio_google as g
import routes.studio.studio_image_ops as ops
import routes.studio.studio_routes as sr
from routes.studio.studio_requests import StudioError
from tests.test_studio_image_ops import RID, _answer, _body, _finish, _request, studio  # noqa: F401


def _save(image):
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def _mask(*boxes, size=(512, 512)):
    mask = Image.new("L", size, 0)
    for box in boxes:
        ImageDraw.Draw(mask).rectangle(box, fill=255)
    return _save(mask)


def _cutout(box, color=(200, 0, 0)):
    image = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
    ImageDraw.Draw(image).rectangle(box, fill=(*color, 255))
    return _save(image)


SOURCE = _save(Image.new("RGB", (1024, 1024), (10, 20, 30)))
LEFT, RIGHT = _cutout((0, 0, 255, 1023)), _cutout((512, 0, 1023, 511), (0, 200, 0))


async def _order(**fields):
    return await ops.image_op(_request(), ops.ImageOpRequest(**{
        "client_request_id": RID, "operation": "cutout", "source_id": "st_photo", **fields}))


async def test_objects_by_name_become_parts_of_one_picture(studio):  # noqa: F811
    studio.answer = _answer(LEFT, RIGHT)
    await _order(object_names=["the dog", "the lamp"])
    media = (await _finish())["media"]
    assert media["job_status"] == "completed" and media["generation_mode"] == "cutout"
    parts = media["outputs"]
    assert [(p["role"], p["name"], p["index"]) for p in parts] == [("object", "the dog", 0), ("object", "the lamp", 1)]
    assert parts[1]["bbox"] == [0.5, 0.0, 0.5, 0.5] and parts[0]["preview_url"]
    both = Image.open(studio.media / media["filename"])
    assert both.getpixel((10, 900)) == (200, 0, 0, 255) and both.getpixel((900, 10)) == (0, 200, 0, 255)
    assert both.getpixel((900, 900))[3] == 0
    body = studio.posts[0][1]
    text = body["contents"][0]["parts"][-1]["text"]
    assert "2 separate" in text and "(1) the dog, (2) the lamp" in text
    assert body["generationConfig"]["imageConfig"]["background"] == "TRANSPARENT"
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "HIGH"}
    # A part knows what it was made from, like the whole.
    part = await sr.check_video_job(_request(), parts[0]["media_id"])
    assert part["source_media_ids"] == media["source_media_ids"] == ["st_photo"]


async def test_names_are_dropped_when_the_number_differs(studio):  # noqa: F811
    studio.answer = _answer(LEFT)
    await _order(object_names=["the dog", "the lamp"])
    assert [p["name"] for p in (await _finish())["media"]["outputs"]] == [None]


async def test_marked_objects_are_framed_on_a_copy(studio):  # noqa: F811
    (studio.media / "mask.png").write_bytes(_mask((300, 50, 400, 150), (50, 300, 150, 400)))
    studio.answer = _answer(LEFT, RIGHT)
    await _order(mask_id="st_mask")
    media = (await _finish())["media"]
    assert [(p["role"], p["name"]) for p in media["outputs"]] == [("object", None)] * 2
    clean, marked, text = studio.posts[0][1]["contents"][0]["parts"]
    assert base64.b64decode(clean["inlineData"]["data"]) == (studio.media / "photo.png").read_bytes()
    image = Image.open(io.BytesIO(base64.b64decode(marked["inlineData"]["data"])))
    assert image.size == (1024, 1024)
    # The left one is number 1; both frames lie just outside the marks.
    assert image.getpixel((200, 594)) == (255, 0, 0) and image.getpixel((700, 94)) == (255, 0, 0)
    assert image.getpixel((900, 900)) == (10, 20, 30)
    assert "2 numbered red frames" in text["text"] and "Do not include the frames" in text["text"]


async def test_one_marked_object_is_a_plain_cutout(studio):  # noqa: F811
    studio.answer = _answer(LEFT)
    await _order()  # as before, no mark at all
    assert len(studio.posts[0][1]["contents"][0]["parts"]) == 2
    await _finish()
    await _order(client_request_id="order-0002", mask_id="st_mask", prompt="only the dog")
    media = (await _finish("order-0002"))["media"]
    assert media["outputs"] is None and media["job_status"] == "completed"
    text = studio.posts[1][1]["contents"][0]["parts"][-1]["text"]
    assert "a red frame around one object" in text and text.endswith("only the dog")
    assert "thinkingConfig" not in studio.posts[1][1]["generationConfig"]


@pytest.mark.parametrize("boxes,word", [
    ([], "empty"), ([(5, 5, 6, 6)], "too small"),
    ([(i * 70, 0, i * 70 + 40, 40) for i in range(7)], "7 separate"),
])
def test_unusable_marks_are_refused(boxes, word):
    with pytest.raises(StudioError) as e:
        g.build_objects(SOURCE, "", None, mask=_mask(*boxes))
    assert e.value.status_code == 422 and word in e.value.detail


def test_a_circled_object_is_one_and_specks_do_not_count():
    mask = Image.new("L", (512, 512), 0)
    ImageDraw.Draw(mask).ellipse((100, 100, 300, 300), outline=255, width=9)
    mask.putpixel((500, 500), 255)
    frames = g._marks(mask)
    assert len(frames) == 1 and frames[0] == pytest.approx((0.195, 0.195, 0.588, 0.588), abs=0.01)


async def test_names_and_marks_exclude_each_other(studio):  # noqa: F811
    response = await _order(object_names=["a", "b"], mask_id="st_mask")
    assert response.status_code == 422 and _body(response)["error_code"] == "invalid_request"
    assert (await _order(client_request_id="order-0003", mask_id="st_foreign")).status_code == 404
    assert (await _order(client_request_id="order-0004", object_names=["a", "  "])).status_code == 422
    assert studio.posts == []


@pytest.mark.parametrize("names", [["one"], ["x"] * 7, ["a", ""], ["a", "x" * 61]])
def test_the_number_and_length_of_names_is_limited(names):
    with pytest.raises(ValidationError):
        ops.ImageOpRequest(client_request_id=RID, operation="cutout", source_id="st_photo", object_names=names)


async def test_the_price_counts_every_object(studio):  # noqa: F811
    async def price(**fields):
        return (await sr._estimate(sr.CostEstimateRequest(model="-", operation="cutout", resolution="1K", **fields)))["usd"]
    order = g.build_objects(SOURCE, "", "1K", names=["a", "b", "c"])
    assert await price(object_count=3) == pytest.approx(order.cost["usd"], abs=0.003)
    assert await price() < await price(object_count=1) < await price(object_count=2)


async def test_the_highest_price_covers_what_the_order_adds(studio):  # noqa: F811
    # The order also pays for its own instructions and for every name in them.
    long = "x" * 60
    for order, fields in (
        (g.build_objects(SOURCE, "p", "1K", names=[long] * 6), {"operation": "cutout", "object_count": 6}),
        (g.build_objects(SOURCE, "p", "1K", mask=_mask((0, 0, 99, 99), (200, 0, 299, 99))),
         {"operation": "cutout", "object_count": 2}),
        (g.build_cutout(SOURCE, "p", "1K"), {"operation": "cutout"}),
        (g.build_layers(SOURCE, "p", "1K", names=[long] * 5), {"operation": "layers", "layer_count": 6}),
        (g.build_layers(SOURCE, "p", "1K"), {"operation": "layers"}),
        (g.build_vectorize(SOURCE, "p", "1K"), {"operation": "vectorize"}),
    ):
        price = await sr.estimate_cost(_request(), sr.CostEstimateRequest(
            model="-", resolution="1K", prompt="p", **fields))
        assert price["usd"] <= price["max_usd"] <= price["usd"] + 0.005
        assert order.cost["usd"] <= price["max_usd"], fields


def test_clients_can_tell_that_it_works(studio):  # noqa: F811
    status = ops.image_ops_status(_request())
    assert status["max_cutout_objects"] == 6 and status["image_import"] is True
