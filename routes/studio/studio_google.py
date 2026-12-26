"""Nano Banana 3 directly at Google, for what OpenRouter does not offer.

OpenRouter covers prompts, references, sizes up to 8K and transparency.
Editing under a mask, upscaling, layers and SVG exist only in Google's own API:
https://aistudio.google.com/docs/image-generation (read 2026-12-26).

This module knows the format and its limits and touches neither the network
nor the database, so everything Google would refuse, or bill for nothing, is
caught before an order is sent.
"""
from __future__ import annotations

import base64
import io
import math
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from routes.studio.studio_requests import StudioError

GOOGLE_HOST = "generativelanguage.googleapis.com"
GOOGLE_MODEL = "gemini-nano-banana-3"
# How these images are labelled in the library: same model as OpenRouter's
# google/gemini-nano-banana-3, but billed by Google.
GOOGLE_MODEL_ID = f"google-direct/{GOOGLE_MODEL}"
# v1beta: imageMetadata, imageConfig.task and 8K are not in v1.
GOOGLE_URL = f"https://{GOOGLE_HOST}/v1beta/models/{GOOGLE_MODEL}:generateContent"

IMAGE_TOKENS = {"1K": 1120, "2K": 1680, "4K": 3780, "8K": 11340}
INPUT_IMAGE_TOKENS = 1120
# Thinking cannot be switched off for edits and its length is not known up
# front. Google's own example used about 550 tokens.
THINKING_ALLOWANCE = 1000
# Layers think at the highest level; an SVG is billed as text up to the
# model's output limit, plus the pictures embedded in it.
_LAYER_THINKING = 4000
_SVG_MAX_TOKENS = 65536
_SVG_IMAGES = 6
ASPECT_RATIOS = ("1:1", "1:4", "1:8", "2:3", "3:2", "3:4", "4:1", "4:3", "4:5", "5:4", "8:1", "9:16", "16:9", "21:9")
# USD per token, https://aistudio.google.com/docs/models/gemini-nano-banana-3
INPUT_USD, TEXT_USD, IMAGE_USD = 1.5e-6, 7.5e-6, 30e-6

UPSCALE_SIDE = {"2K": 2048, "4K": 4096, "8K": 8192}
MAX_REFERENCES = 12  # 14 images in all, and the source and its mask are two
_EDIT_MAX_PIXELS = 2048 * 2048
_UPSCALE_MAX_PIXELS = 8192 * 8192
_MASK_MAX_PIXELS = 4096 * 4096
_MIME = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
_BLOCKED = {
    "SAFETY", "RECITATION", "PROHIBITED_CONTENT", "SPII", "BLOCKLIST", "IMAGE_SAFETY",
    "IMAGE_PROHIBITED_CONTENT", "IMAGE_RECITATION",
}


class GoogleOrder(NamedTuple):
    body: Dict[str, Any]
    cost: Dict[str, Any]
    # The source and the mask at its size, to put untouched areas back.
    source: Any = None
    mask: Any = None


def estimate(
    operation: str, image_size: str, input_images: int, prompt: str = "", layer_count: int = 4,
) -> Dict[str, Any]:
    """The most one order should cost in USD. Google publishes every price but
    not how long the model thinks or how many layers it really returns."""
    # The model does not always keep to the number of layers: one spare.
    images = {"layers": layer_count + 1, "vectorize": _SVG_IMAGES}.get(operation, 1)
    text = {"upscale": 0, "layers": _LAYER_THINKING, "vectorize": _SVG_MAX_TOKENS}.get(operation, THINKING_ALLOWANCE)
    usd = images * IMAGE_TOKENS[image_size] * IMAGE_USD + input_images * INPUT_IMAGE_TOKENS * INPUT_USD
    basis = f"{images} {image_size} image{'s' if images > 1 else ''} + {input_images} input images"
    if operation != "upscale":
        # One token per character is more than any language needs.
        usd += text * TEXT_USD + len(prompt) * INPUT_USD
        basis += f" + up to {text} text tokens"
    return {"usd": round(usd, 4), "basis": basis, "sku": "token"}


def _refuse(message: str) -> StudioError:
    return StudioError(422, message, "invalid_request")


def _open(data: bytes, what: str, max_pixels: int):
    """The upright image. Dimensions are checked before anything is decoded."""
    from PIL import Image, ImageOps
    try:
        image = Image.open(io.BytesIO(data))
        width, height = image.size
        if width * height > max_pixels:
            raise _refuse(f"The {what} is {width}x{height}; at most {max_pixels / 1e6:.1f} megapixels are possible.")
        fmt = image.format
        turned = ImageOps.exif_transpose(image)
        turned.load()
    except StudioError:
        raise
    except Exception:
        raise _refuse(f"The {what} is not a readable image.")
    return turned, fmt, turned.size != (width, height) or image.getexif().get(0x0112, 1) != 1


def _check_ratio(width: int, height: int, what: str) -> None:
    if max(width, height) > 8 * min(width, height):
        raise _refuse(f"The {what} is too narrow; the longer side may be at most 8 times the shorter one.")


def _png(image) -> bytes:
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def _part(data: bytes, mime: str, role: Optional[str] = None) -> Dict[str, Any]:
    part: Dict[str, Any] = {"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode()}}
    if role:
        part["imageMetadata"] = {"referenceType": role}
    return part


def _as_sent(data: bytes, what: str, max_pixels: int) -> tuple:
    """``(image, part)`` with the original bytes unless Google needs others."""
    image, fmt, rotated = _open(data, what, max_pixels)
    if fmt in _MIME and not rotated:
        return image, _part(data, _MIME[fmt])
    return image, _part(_png(image), "image/png")


def _is_opaque(image) -> bool:
    if "A" not in image.getbands() and "transparency" not in image.info:
        return True
    return image.convert("RGBA").getchannel("A").getextrema()[0] == 255


def _mask_for(data: bytes, size: Tuple[int, int]):
    """A black and white mask at the size of the source: white is changed."""
    from PIL import Image
    mask, _, _ = _open(data, "mask", _MASK_MAX_PIXELS)
    ratio = (mask.width / mask.height) / (size[0] / size[1])
    if not 0.98 <= ratio <= 1.02:
        raise _refuse(f"The mask is {mask.width}x{mask.height} and does not have the shape of the source ({size[0]}x{size[1]}).")
    if not _is_opaque(mask):
        # Painted on a transparent layer: what is not painted stays.
        rgba = mask.convert("RGBA")
        mask = Image.alpha_composite(Image.new("RGBA", rgba.size, (0, 0, 0, 255)), rgba)
    mask = mask.convert("L")
    if mask.size != size:
        mask = mask.resize(size, Image.Resampling.BILINEAR)
    mask = mask.point(lambda v: 255 if v > 127 else 0)
    if mask.getbbox() is None:
        raise _refuse("The mask is empty: nothing is painted white.")
    return mask


def build_inpaint(source: bytes, mask: bytes, prompt: str, references: List[bytes]) -> GoogleOrder:
    if not prompt.strip():
        raise _refuse("A prompt is required to change the masked area.")
    if len(references) > MAX_REFERENCES:
        raise _refuse(f"At most {MAX_REFERENCES} reference images are possible.")
    image, _, _ = _open(source, "source", _EDIT_MAX_PIXELS)
    if min(image.size) < 512:
        raise _refuse(f"The source is {image.width}x{image.height}; both sides need at least 512 pixels.")
    _check_ratio(*image.size, "source")
    if not _is_opaque(image):
        raise _refuse("The source has transparent areas, which cannot be edited with a mask.")
    image = image.convert("RGB")
    area = _mask_for(mask, image.size)
    parts = [_part(_png(image), "image/png", "BASE_IMAGE"), _part(_png(area), "image/png", "MASK")]
    parts += [_as_sent(data, "reference image", _UPSCALE_MAX_PIXELS)[1] for data in references]
    parts.append({"text": prompt})
    size = "1K" if image.width * image.height <= 1024 * 1024 * 1.1 else "2K"
    return GoogleOrder(
        {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]},
        },
        estimate("inpaint", size, 2 + len(references), prompt), image, area,
    )


def build_upscale(source: bytes, image_size: str) -> GoogleOrder:
    image, part = _as_sent(source, "source", _UPSCALE_MAX_PIXELS)
    width, height = image.size
    if min(width, height) < 16:
        raise _refuse("The source is too small.")
    _check_ratio(width, height, "source")
    if width * height >= 0.95 * UPSCALE_SIDE[image_size] ** 2:
        raise _refuse(f"The source is {width}x{height} and already has {image_size} resolution.")
    if image_size == "8K" and max(width, height) < 4096 and math.ceil(width / 32) * math.ceil(height / 32) <= 2048:
        raise _refuse(f"The source is {width}x{height}; 8K needs a 2K image. Upscale to 2K first.")
    return GoogleOrder(
        {
            # Any text or aspectRatio next to UPSCALE is an error at Google.
            "contents": [{"role": "user", "parts": [part]}],
            "generationConfig": {
                "responseModalities": ["IMAGE"],
                "imageConfig": {"task": "UPSCALE", "imageSize": image_size},
            },
        },
        estimate("upscale", image_size, 1),
    )


def _nearest_ratio(width: int, height: int) -> str:
    def _distance(label: str) -> float:
        w, h = label.split(":")
        return abs(math.log(int(w) / int(h)) - math.log(width / height))
    return min(ASPECT_RATIOS, key=_distance)


def _own_size(image) -> str:
    """The published step closest to what the source already has."""
    megapixels = image.width * image.height / 1e6
    return "1K" if megapixels <= 1.2 else "2K" if megapixels <= 4.8 else "4K"


def _whole_image_order(
    operation: str, source: bytes, instruction: str, prompt: str, image_size: Optional[str],
    config: Dict[str, Any], layer_count: int = 4, **generation,
) -> GoogleOrder:
    image, part = _as_sent(source, "source", _UPSCALE_MAX_PIXELS)
    _check_ratio(image.width, image.height, "source")
    size = image_size or _own_size(image)
    text = f"{instruction} {prompt}".strip()
    return GoogleOrder(
        {
            "contents": [{"role": "user", "parts": [part, {"text": text}]}],
            "generationConfig": {
                "responseModalities": ["TEXT", "IMAGE"],
                "imageConfig": {"aspectRatio": _nearest_ratio(image.width, image.height), "imageSize": size, **config},
                **generation,
            },
        },
        estimate(operation, size, 1, text, layer_count),
    )


def build_cutout(source: bytes, prompt: str, image_size: Optional[str]) -> GoogleOrder:
    # No word about the background's look: "white" or "checkerboard" in the
    # prompt gets painted instead of left out.
    subject = prompt.strip() or "the main subject"
    return _whole_image_order(
        "cutout", source,
        "Isolate one object from this image and leave everything around it empty. Keep its shape, colours, "
        "details and position exactly as they are. The object:", subject, image_size, {"background": "TRANSPARENT"},
    )


def build_layers(source: bytes, prompt: str, image_size: Optional[str], layer_count: int) -> GoogleOrder:
    # There is no field for layers; Google documents this wording.
    return _whole_image_order(
        "layers", source,
        f"Decompose this image into {layer_count} separate full-canvas registered layers. The first is the complete "
        "background with every removed object filled in. Each further one shows a single foreground element at its "
        "original position with everything else transparent, ordered from back to front.",
        prompt, image_size, {}, layer_count, thinkingConfig={"thinkingLevel": "HIGH"},
    )


def build_vectorize(source: bytes, prompt: str, image_size: Optional[str]) -> GoogleOrder:
    if image_size in ("4K", "8K"):
        raise _refuse("An SVG is made at 2K at most.")
    return _whole_image_order(
        "vectorize", source, "Convert this image into a clean SVG with named groups and real text.",
        prompt, image_size or "2K", {"task": "SVG_LAYERING"},
    )


def error_code(status: int, body: Any) -> str:
    """Google bills no request it answers with an HTTP error, so none of these
    is "unknown" (https://aistudio.google.com/docs/billing.md)."""
    error = body.get("error") if isinstance(body, dict) else None
    details = error.get("details") if isinstance(error, dict) else None
    reasons = {d.get("reason") for d in details or [] if isinstance(d, dict)}
    if status in (401, 403) or "API_KEY_INVALID" in reasons:
        return "auth_failed"
    if status == 402:
        return "insufficient_credits"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "provider_unavailable"
    return "invalid_request"


def parse_outputs(data: Any) -> List[Tuple[str, bytes]]:
    """``(mime type, bytes)`` of every finished image in Google's order,
    without the drafts of the thinking phase."""
    data = data if isinstance(data, dict) else {}
    candidates = data.get("candidates") or []
    if not candidates:
        reason = (data.get("promptFeedback") or {}).get("blockReason")
        if reason:
            raise StudioError(502, f"Google refused the prompt ({reason}).", "content_blocked")
        raise StudioError(502, "Google returned no result.", "provider_error")
    candidate = candidates[0]
    reason = candidate.get("finishReason")
    if reason in _BLOCKED:
        raise StudioError(502, f"Google's content filter withheld the image ({reason}).", "content_blocked")
    images = [
        (part["inlineData"]["mimeType"], base64.b64decode(part["inlineData"]["data"]))
        for part in (candidate.get("content") or {}).get("parts") or []
        if isinstance(part, dict) and part.get("inlineData") and not part.get("thought")
        and str(part["inlineData"].get("mimeType", "")).startswith("image/")
    ]
    if not images:
        # Not billed without a stream, except after STOP.
        code = "provider_error" if reason in (None, "STOP", "MAX_TOKENS") else "no_image"
        raise StudioError(502, f"Google returned no image ({reason}). {candidate.get('finishMessage') or ''}".strip(), code)
    return images


def computed_cost(data: Any, vector: bool = False) -> Optional[float]:
    """USD from the token counts Google reports, None when they are incomplete.
    Only a *vector* can do without image tokens."""
    usage = data.get("usageMetadata") if isinstance(data, dict) else None
    if not isinstance(usage, dict) or not usage.get("candidatesTokenCount"):
        return None
    details = usage.get("candidatesTokensDetails") or []
    if not details:
        return None
    image = sum(d.get("tokenCount") or 0 for d in details if d.get("modality") == "IMAGE")
    if not image and not vector:
        return None
    text = max(0, usage["candidatesTokenCount"] - image) + (usage.get("thoughtsTokenCount") or 0)
    return round((usage.get("promptTokenCount") or 0) * INPUT_USD + text * TEXT_USD + image * IMAGE_USD, 6)


class Result(NamedTuple):
    """What an order ends as: the item in the library and its parts."""
    main: bytes
    parts: List[Tuple[str, bytes]]  # (role, bytes); a "vector" is an SVG


def single(outputs: List[Tuple[str, bytes]]) -> Result:
    for mime, data in outputs:
        if mime != "image/svg+xml":
            return Result(data, [])
    raise StudioError(502, "Google returned no picture.", "provider_error")


def stack_layers(outputs: List[Tuple[str, bytes]]) -> Result:
    """Every layer as it came, and all of them stacked as the main image."""
    from PIL import Image
    images = [data for mime, data in outputs if mime != "image/svg+xml"]
    canvas = None
    for data in images:
        try:
            layer = _open(data, "layer", _UPSCALE_MAX_PIXELS)[0].convert("RGBA")
        except StudioError as e:
            # Google's answer, not the client's request: it was billed.
            raise StudioError(502, f"Google returned an unusable layer. {e.detail}", "provider_error")
        if canvas is None:
            canvas = layer
        else:
            if layer.size != canvas.size:
                layer = layer.resize(canvas.size, Image.Resampling.LANCZOS)
            canvas = Image.alpha_composite(canvas, layer)
    if canvas is None:
        raise StudioError(502, "Google returned no layers.", "provider_error")
    return Result(_png(canvas), [("layer" if i else "background", data) for i, data in enumerate(images)])


def split_vector(outputs: List[Tuple[str, bytes]]) -> Result:
    vectors = [data for mime, data in outputs if mime == "image/svg+xml"]
    if not vectors:
        raise StudioError(502, "Google returned no SVG.", "provider_error")
    return Result(single(outputs).main, [("vector", vectors[0])])


def keep_unmasked(result: bytes, source, mask) -> bytes:
    """Put the source back everywhere outside the mask.

    Google does not promise that those pixels stay as they were. The blend
    lies entirely inside the mask, so nothing outside it changes at all.
    """
    from PIL import Image, ImageChops, ImageFilter
    edited, _, _ = _open(result, "result", _UPSCALE_MAX_PIXELS)
    edited = edited.convert("RGB")
    if edited.size != source.size:
        edited = edited.resize(source.size, Image.Resampling.LANCZOS)
    radius = max(2, min(source.size) // 256)
    soft = ImageChops.darker(mask, mask.filter(ImageFilter.GaussianBlur(radius)))
    return _png(Image.composite(edited, source, soft))
