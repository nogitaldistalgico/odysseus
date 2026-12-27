"""Nano Banana 3 at Google: what is sent, what is refused before paying, and
how answers are read. No test touches the network."""
import base64
import io

import pytest
from PIL import Image

import routes.studio.studio_google as g
from routes.studio.studio_requests import StudioError


def _png(size=(1024, 1024), color=(10, 20, 30), mode="RGB", fmt="PNG", **save):
    out = io.BytesIO()
    Image.new(mode, size, color).save(out, fmt, **save)
    return out.getvalue()


def _mask(size=(1024, 1024), box=(256, 256, 768, 768)):
    image = Image.new("L", size, 0)
    if box:
        image.paste(255, box)
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def _decode(part):
    return Image.open(io.BytesIO(base64.b64decode(part["inlineData"]["data"])))


def _refused(call):
    with pytest.raises(StudioError) as exc:
        call()
    assert exc.value.status_code == 422 and exc.value.error_code == "invalid_request"
    return exc.value.detail


def test_an_edit_names_source_and_mask():
    order = g.build_inpaint(_png(), _mask(), "a red hat", [_png((64, 64), fmt="JPEG")])
    base, mask, reference, text = order.body["contents"][0]["parts"]
    assert base["imageMetadata"] == {"referenceType": "BASE_IMAGE"}
    assert mask["imageMetadata"] == {"referenceType": "MASK"}
    assert "imageMetadata" not in reference and reference["inlineData"]["mimeType"] == "image/jpeg"
    assert text == {"text": "a red hat"}
    # Google takes its size from the source and rejects some of these fields.
    assert "imageConfig" not in order.body["generationConfig"]


def test_a_smaller_mask_is_scaled_and_stays_black_and_white():
    order = g.build_inpaint(_png((1600, 1200)), _mask((400, 300), (100, 100, 200, 200)), "x", [])
    mask = _decode(order.body["contents"][0]["parts"][1])
    assert mask.size == (1600, 1200)
    assert {v for _, v in mask.convert("L").getcolors()} == {0, 255}


def test_a_mask_painted_on_a_transparent_layer_works():
    layer = Image.new("RGBA", (1024, 1024), (255, 255, 255, 0))
    layer.paste((255, 255, 255, 255), (0, 0, 100, 100))
    out = io.BytesIO()
    layer.save(out, "PNG")
    order = g.build_inpaint(_png(), out.getvalue(), "x", [])
    assert order.mask.getbbox() == (0, 0, 100, 100)


@pytest.mark.parametrize(("source", "mask", "prompt", "word"), [
    (_png((400, 1024)), _mask((400, 1024)), "x", "512"),
    (_png((3000, 2000)), _mask((3000, 2000)), "x", "megapixels"),
    (_png(mode="RGBA", color=(1, 2, 3, 100)), _mask(), "x", "transparent"),
    (_png(), _mask((1024, 512)), "x", "shape"),
    (_png(), _mask(box=None), "x", "empty"),
    (_png(), _mask(), "  ", "prompt"),
    (b"not an image", _mask(), "x", "readable"),
    (_png((512, 4200)), _mask((512, 4200)), "x", "narrow"),
])
def test_unusable_edits_are_refused_before_paying(source, mask, prompt, word):
    assert word in _refused(lambda: g.build_inpaint(source, mask, prompt, []))


def test_a_long_prompt_raises_the_price():
    short, long = (g.build_inpaint(_png(), _mask(), "x" * n, []).cost["usd"] for n in (10, 20_000))
    assert long - short == pytest.approx(0.03, abs=1e-3)


def test_a_huge_mask_is_refused_before_decoding():
    assert "megapixels" in _refused(lambda: g.build_inpaint(_png(), _mask((5000, 5000)), "x", []))


def test_too_many_references_are_refused():
    assert "12" in _refused(lambda: g.build_inpaint(_png(), _mask(), "x", [_png((32, 32))] * 13))


def test_an_upscale_carries_only_the_image():
    source = _png(fmt="JPEG")
    body = g.build_upscale(source, "4K").body
    (part,) = body["contents"][0]["parts"]
    assert base64.b64decode(part["inlineData"]["data"]) == source  # untouched original
    assert body["generationConfig"] == {
        "responseModalities": ["IMAGE"], "imageConfig": {"task": "UPSCALE", "imageSize": "4K"},
    }


def test_a_rotated_photo_is_sent_upright():
    exif = Image.Exif()
    exif[0x0112] = 6
    body = g.build_upscale(_png((800, 600), fmt="JPEG", exif=exif), "2K").body
    assert _decode(body["contents"][0]["parts"][0]).size == (600, 800)


@pytest.mark.parametrize(("size", "target", "word"), [
    ((1024, 1024), "8K", "2K first"),
    ((2048, 2048), "2K", "already"),
    ((8, 8), "2K", "small"),
])
def test_pointless_upscales_are_refused(size, target, word):
    assert word in _refused(lambda: g.build_upscale(_png(size), target))


def test_8k_from_a_2k_image_is_possible():
    assert g.build_upscale(_png((2048, 2048)), "8K").cost["usd"] == pytest.approx(0.3419, abs=1e-4)


def _config(order):
    return order.body["generationConfig"]


def test_a_cutout_asks_for_transparency_in_the_shape_of_the_source():
    order = g.build_cutout(_png((1600, 900)), "the dog", None)
    assert _config(order)["imageConfig"] == {"aspectRatio": "16:9", "imageSize": "2K", "background": "TRANSPARENT"}
    text = order.body["contents"][0]["parts"][1]["text"]
    assert text.endswith("the dog") and "white" not in text and "checker" not in text
    assert g.build_cutout(_png(), "", None).body["contents"][0]["parts"][1]["text"].endswith("the main subject")


def test_layers_think_hard_and_leave_the_background_opaque():
    order = g.build_layers(_png(), "", "2K", 5)
    assert _config(order)["thinkingConfig"] == {"thinkingLevel": "HIGH"}
    assert "background" not in _config(order)["imageConfig"]  # TRANSPARENT would hollow out the first layer
    text = order.body["contents"][0]["parts"][1]["text"]
    assert "into 5 separate" in text and "ground" in text
    assert order.cost["usd"] > 5 * 1680 * 30e-6 and order.source.size == (1024, 1024)


def test_nobody_has_to_count_the_layers():
    left_open = g.build_layers(_png(), "", "1K")
    assert "at least 3 and at most 6" in left_open.body["contents"][0]["parts"][1]["text"]
    assert left_open.cost == {**g.build_layers(_png(), "", "1K", 6).cost, "usd": left_open.cost["usd"]}
    # The first real order cost 0.2917: the estimate has to hold.
    assert left_open.cost["usd"] > 0.2917 and g.estimate("layers", "1K", 1)["usd"] > 0.2917
    named = g.build_layers(_png(), "", "1K", names=["ground up to\nthe edge", "astronaut"])
    text = named.body["contents"][0]["parts"][1]["text"]
    assert "into 3 separate" in text and "1. ground up to the edge; 2. astronaut." in text
    assert g.build_layers(_png(), "", "1K", 3, names=["a", "b"])
    assert "not 5" in _refused(lambda: g.build_layers(_png(), "", "1K", 5, names=["a", "b"]))
    assert "empty" in _refused(lambda: g.build_layers(_png(), "", "1K", names=["a", " "]))


def _scene(size=(600, 400)):
    """Sky over ground with a red block, and what came back for it: a
    background without the ground, and the block alone."""
    source = Image.new("RGB", size, (90, 90, 160))
    source.paste((120, 90, 60), (0, size[1] // 2, *size))
    block = (size[0] // 3, size[1] // 4, size[0] // 2, size[1] * 3 // 4)
    source.paste((200, 0, 0), block)
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    layer.paste((200, 0, 0, 255), block)
    return source, layer, block


def _stacked(source, layer, background=(10, 10, 30)):
    images = [Image.new("RGB", layer.size, background), layer]
    outs = []
    for image in images:
        out = io.BytesIO()
        image.save(out, "PNG")
        outs.append(("image/png", out.getvalue()))
    result = g.stack_layers(outs, source=source)
    return (Image.open(io.BytesIO(result.main)).convert("RGB"),
            Image.open(io.BytesIO(result.parts[0][1])).convert("RGB"), result.parts[0][1] != outs[0][1])


@pytest.mark.parametrize("scale", [1, 4])
def test_what_google_left_out_comes_back_from_the_source(scale):
    source, _, _ = _scene()
    _, layer, block = _scene((600 * scale, 400 * scale))
    main, background, repaired = _stacked(source, layer)
    assert repaired and main.size == layer.size
    sky, ground = (50 * scale, 50 * scale), (50 * scale, 350 * scale)
    for image in (main, background):
        assert image.getpixel(sky) == (90, 90, 160) and image.getpixel(ground) == (120, 90, 60)
    middle = ((block[0] + block[2]) // 2, 260 * scale)
    assert main.getpixel(middle) == (200, 0, 0)
    # Behind the block: no hole and no block, but the colours around it.
    red, green, blue = background.getpixel(middle)
    assert 80 < red < 135 and 75 < green < 105 and 50 < blue < 150


def test_a_background_is_left_alone_when_the_source_does_not_fit():
    source, layer, _ = _scene()
    moved = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    moved.paste(layer, (-190, 0))
    assert not _stacked(source, moved)[2]
    assert not _stacked(source.resize((600, 500)), layer)[2]
    assert not _stacked(source, Image.new("RGBA", layer.size, (200, 0, 0, 255)).resize(layer.size))[2]
    see_through = source.convert("RGBA")
    see_through.putpixel((0, 0), (0, 0, 0, 0))
    assert not _stacked(see_through, layer)[2]


def test_a_failed_repair_costs_nothing(monkeypatch):
    def broken(*args):
        raise MemoryError
    monkeypatch.setattr(g, "repair_background", broken)
    source, layer, _ = _scene()
    main, _, repaired = _stacked(source, layer)
    assert not repaired and main.getpixel((50, 350)) == (10, 10, 30)


def test_a_vector_uses_its_own_task():
    assert _config(g.build_vectorize(_png(), "", None))["imageConfig"]["task"] == "SVG_LAYERING"
    assert "2K" in _refused(lambda: g.build_vectorize(_png(), "", "8K"))


def test_stacked_layers_look_like_the_whole():
    dot = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    dot.paste((255, 0, 0, 255), (0, 0, 32, 64))
    out = io.BytesIO()
    dot.save(out, "PNG")
    result = g.stack_layers([("image/jpeg", _png((64, 64), (0, 0, 255), fmt="JPEG")), ("image/png", out.getvalue())])
    image = Image.open(io.BytesIO(result.main)).convert("RGB")
    assert image.getpixel((5, 5)) == (255, 0, 0) and image.getpixel((60, 5))[2] > 250
    assert [role for role, _ in result.parts] == ["background", "layer"]


def _answer(*parts, reason="STOP", **extra):
    return {"candidates": [{"content": {"parts": list(parts)}, "finishReason": reason}], **extra}


def _image_part(data=b"img", **extra):
    return {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(data).decode()}, **extra}


def test_drafts_and_text_are_skipped():
    answer = _answer({"text": "ok"}, _image_part(b"draft", thought=True), _image_part(b"final"))
    assert g.parse_outputs(answer) == [("image/png", b"final")]


@pytest.mark.parametrize(("answer", "code"), [
    ({"promptFeedback": {"blockReason": "SAFETY"}}, "content_blocked"),
    (_answer(reason="IMAGE_SAFETY"), "content_blocked"),
    (_answer(reason="NO_IMAGE"), "no_image"),
    (_answer({"text": "sorry"}), "provider_error"),
    ({}, "provider_error"),
    (None, "provider_error"),
])
def test_missing_images_say_why(answer, code):
    with pytest.raises(StudioError) as exc:
        g.parse_outputs(answer)
    assert exc.value.error_code == code


@pytest.mark.parametrize(("status", "body", "code"), [
    (400, {"error": {"details": [{"reason": "API_KEY_INVALID"}]}}, "auth_failed"),
    (400, {"error": {"status": "INVALID_ARGUMENT"}}, "invalid_request"),
    (403, None, "auth_failed"),
    (402, None, "insufficient_credits"),
    (429, None, "rate_limited"),
    (503, "busy", "provider_unavailable"),
])
def test_http_errors_are_classified(status, body, code):
    assert g.error_code(status, body) == code


def test_prices_and_shapes_come_from_the_catalogue():
    entry = {"pricing": {"prompt": "0.000002", "completion": "0.00001", "image_output": "0.00006"},
             "max_output_tokens": 1000, "supported_parameters": {"aspect_ratio": {"values": ["auto", "1:1", "2:1"]}}}
    live = g.read_catalogue(entry)
    assert live == (2e-6, 1e-5, 6e-5, 1000, ("1:1", "2:1"))
    order = g.build_cutout(_png((1600, 900)), "x", "2K", live)
    assert _config(order)["imageConfig"]["aspectRatio"] == "2:1"
    assert g.build_upscale(_png(), "4K", live).cost["usd"] == pytest.approx(3780 * 6e-5 + 1120 * 2e-6, abs=1e-4)


def test_a_discount_elsewhere_does_not_lower_the_ceiling():
    cheap = g.Catalogue(1e-9, 1e-9, 1e-9, 10, g.DEFAULTS.aspect_ratios)
    assert g.estimate("vectorize", "2K", 1, catalogue=cheap) == g.estimate("vectorize", "2K", 1)


@pytest.mark.parametrize("entry", [
    None, {}, [], {"pricing": {"prompt": "0", "completion": None, "image_output": "x"}},
    {"pricing": {"prompt": "inf"}, "supported_parameters": ["seed"], "max_output_tokens": "nan"},
])
def test_without_a_catalogue_the_last_known_values_count(entry):
    # A missing price must never read as free.
    assert g.read_catalogue(entry) == g.DEFAULTS


def test_cost_follows_the_reported_tokens():
    usage = {
        "promptTokenCount": 2240, "candidatesTokenCount": 1700, "thoughtsTokenCount": 500,
        "candidatesTokensDetails": [{"modality": "IMAGE", "tokenCount": 1680}],
    }
    assert g.computed_cost({"usageMetadata": usage}) == pytest.approx(2240 * 1.5e-6 + 520 * 7.5e-6 + 1680 * 30e-6)
    assert g.computed_cost({}) is None
    usage["candidatesTokensDetails"] = [{"modality": "TEXT", "tokenCount": 1700}]
    assert g.computed_cost({"usageMetadata": usage}) is None  # the picture is missing
    assert g.computed_cost({"usageMetadata": usage}, vector=True) == pytest.approx(2240 * 1.5e-6 + 2200 * 7.5e-6)


def test_nothing_outside_the_mask_changes():
    order = g.build_inpaint(_png(), _mask(), "x", [])
    result = Image.open(io.BytesIO(g.keep_unmasked(_png((512, 512), (200, 0, 0)), order.source, order.mask)))
    assert result.size == (1024, 1024)
    assert result.getpixel((512, 512)) == (200, 0, 0)
    untouched = Image.composite(Image.new("RGB", result.size), result, order.mask)
    expected = Image.composite(Image.new("RGB", result.size), order.source, order.mask)
    assert untouched.tobytes() == expected.tobytes()
