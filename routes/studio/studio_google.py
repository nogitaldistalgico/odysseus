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
import logging
import math
import re
import unicodedata
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import routes.studio.studio_pricing as pricing
from routes.studio.studio_requests import StudioError

logger = logging.getLogger(__name__)

GOOGLE_HOST = "generativelanguage.googleapis.com"
GOOGLE_MODEL = "gemini-nano-banana-3"
# How these images are labelled in the library: same model as OpenRouter's
# google/gemini-nano-banana-3, but billed by Google.
GOOGLE_MODEL_ID = f"google-direct/{GOOGLE_MODEL}"
# v1beta: imageMetadata, imageConfig.task and 8K are not in v1.
GOOGLE_URL = f"https://{GOOGLE_HOST}/v1beta/models/{GOOGLE_MODEL}:generateContent"

# Songs come from the same API and are billed to the same key.
MUSIC_MODEL = "lyria-4"
MUSIC_MODEL_ID = f"google-direct/{MUSIC_MODEL}"
MUSIC_URL = f"https://{GOOGLE_HOST}/v1beta/models/{MUSIC_MODEL}:generateContent"
SONG_USD = 0.10  # whatever its length; a refused one is free
SONG_SECONDS = (45, 300)

# The same model in OpenRouter's catalogue: the source for its prices and
# shapes, since Google publishes neither in a machine-readable form.
CATALOGUE_ID = f"google/{GOOGLE_MODEL}"
IMAGE_TOKENS = {size.upper(): tokens for size, tokens in pricing.IMAGE_TOKENS[CATALOGUE_ID].items()}
INPUT_IMAGE_TOKENS = pricing.REFERENCE_TOKENS[CATALOGUE_ID]
# Layers think at the highest level; the first real order took about 12,000 tokens.
_LAYER_THINKING = 20 * pricing.THINKING_ALLOWANCE
MAX_LAYERS = 6  # with the background
# Characters an order adds to the prompt at most: the instructions below, with
# every layer or object named (60 characters each).
OWN_WORDS = 2000
MAX_OBJECTS = 6  # cut out in one order
_SVG_IMAGES = 6


class Catalogue(NamedTuple):
    """What is published about the model. The defaults are the values of
    2026-12-26, for when the catalogue cannot be reached."""
    input_usd: float = 1.5e-6
    text_usd: float = 7.5e-6
    image_usd: float = 30e-6
    max_text_tokens: int = 65536  # an SVG is billed as text, up to this
    aspect_ratios: Tuple[str, ...] = (
        "1:1", "1:4", "1:8", "2:3", "3:2", "3:4", "4:1", "4:3", "4:5", "5:4", "8:1", "9:16", "16:9", "21:9",
    )


DEFAULTS = Catalogue()


def read_catalogue(entry: Optional[Dict[str, Any]]) -> Catalogue:
    """The values of one entry of GET /api/studio/models."""
    def _dict(value: Any) -> Dict[str, Any]:
        return value if isinstance(value, dict) else {}

    entry = _dict(entry)
    prices, shapes = _dict(entry.get("pricing")), _dict(_dict(entry.get("supported_parameters")).get("aspect_ratio"))

    def _number(value: Any, default: float) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        return number if math.isfinite(number) and number > 0 else default
    ratios = tuple(v for v in shapes.get("values") or [] if re.fullmatch(r"[1-9]\d*:[1-9]\d*", str(v)))
    return Catalogue(
        _number(prices.get("prompt"), DEFAULTS.input_usd),
        _number(prices.get("completion"), DEFAULTS.text_usd),
        _number(prices.get("image_output"), DEFAULTS.image_usd),
        int(_number(entry.get("max_output_tokens"), DEFAULTS.max_text_tokens)),
        ratios or DEFAULTS.aspect_ratios,
    )


UPSCALE_SIDE = {"2K": 2048, "4K": 4096, "8K": 8192}
MAX_REFERENCES = 12  # 14 images in all, and the source and its mask are two
MAX_GENERATE_REFERENCES = 14
# Google charges each search the model decides on and offers no way to limit
# them; the first 5,000 a month are free. The estimate assumes five and a
# model that thinks longer than without them; how long is a guess.
SEARCH_USD = 0.014
_SEARCH_ALLOWANCE = 5
_SEARCH_THINKING = 4 * pricing.THINKING_ALLOWANCE
_SEARCH_TYPES = {"web": "webSearch", "image": "imageSearch"}
_MAX_SOURCES = 50
_MAX_QUERIES = 20
_MAX_TITLE = 200
_MAX_URL = 2000
_MAX_SUGGESTIONS = 200_000  # characters of HTML; Google's are a few thousand
_EDIT_MAX_PIXELS = 2048 * 2048
_UPSCALE_MAX_PIXELS = 8192 * 8192
PREVIEW_SIDE = 1024
# Mean difference (0-255) between layers and source above which they do not lie
# on each other. The first real set had 11, and 50 once moved by a tenth.
_MISPLACED = 30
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
    objects: int = 1  # cutout: how many were asked for


def estimate(
    operation: str, image_size: str, input_images: int, prompt: str = "", layer_count: Optional[int] = None,
    catalogue: Catalogue = DEFAULTS, objects: int = 1,
) -> Dict[str, Any]:
    """The most one order should cost in USD. Google publishes every price but
    not how long the model thinks or how many layers it really returns."""
    # Google sends the bill, not OpenRouter: a discount or a lower limit there
    # must not lower what an order is allowed to cost here.
    catalogue = Catalogue(*map(max, catalogue[:4], DEFAULTS[:4]), catalogue.aspect_ratios)
    # The model does not always keep to the number of layers: one spare.
    images = {"layers": (layer_count or MAX_LAYERS) + 1, "vectorize": _SVG_IMAGES}.get(
        operation, objects + 1 if objects > 1 else 1)
    text = {
        "upscale": 0, "layers": _LAYER_THINKING, "vectorize": catalogue.max_text_tokens, "generate": _SEARCH_THINKING,
    }.get(operation, _LAYER_THINKING if objects > 1 else pricing.THINKING_ALLOWANCE)
    usd = images * IMAGE_TOKENS[image_size] * catalogue.image_usd + input_images * INPUT_IMAGE_TOKENS * catalogue.input_usd
    basis = f"{images} {image_size} image{'s' if images > 1 else ''} + {input_images} input images"
    if operation != "upscale":
        # One token per character is more than any language needs.
        usd += text * catalogue.text_usd + len(prompt) * catalogue.input_usd
        basis += f" + up to {text} text tokens"
    if operation == "generate":
        usd += _SEARCH_ALLOWANCE * SEARCH_USD
        basis += f" + {_SEARCH_ALLOWANCE} searches"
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


def build_inpaint(
    source: bytes, mask: bytes, prompt: str, references: List[bytes], catalogue: Catalogue = DEFAULTS,
) -> GoogleOrder:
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
        estimate("inpaint", size, 2 + len(references), prompt, catalogue=catalogue), image, area,
    )


def build_generate(
    prompt: str, references: List[bytes], search: List[str], aspect_ratio: Optional[str] = None,
    image_size: Optional[str] = None, catalogue: Catalogue = DEFAULTS,
) -> GoogleOrder:
    """A new picture for which the model may look things up."""
    if not prompt.strip():
        raise _refuse("A prompt is required.")
    if len(references) > MAX_GENERATE_REFERENCES:
        raise _refuse(f"At most {MAX_GENERATE_REFERENCES} reference images are possible.")
    if aspect_ratio and aspect_ratio not in catalogue.aspect_ratios:
        raise _refuse(f"The aspect ratio {aspect_ratio} is not possible. Possible: {', '.join(catalogue.aspect_ratios)}.")
    size = image_size or "1K"
    parts = [_as_sent(data, "reference image", _UPSCALE_MAX_PIXELS)[1] for data in references]
    parts.append({"text": prompt})
    config = {"imageSize": size, **({"aspectRatio": aspect_ratio} if aspect_ratio else {})}
    return GoogleOrder(
        {
            "contents": [{"role": "user", "parts": parts}],
            "tools": [{"google_search": {"searchTypes": {_SEARCH_TYPES[kind]: {} for kind in search}}}],
            "generationConfig": {"responseModalities": ["TEXT", "IMAGE"], "imageConfig": config},
        },
        estimate("generate", size, len(references), prompt, catalogue=catalogue),
    )


def _plain(value: Any) -> str:
    """Foreign text for one line: no control or invisible characters."""
    if not isinstance(value, str):
        return ""
    kept = "".join(" " if c.isspace() else c for c in value if c.isspace() or unicodedata.category(c)[0] != "C")
    return " ".join(kept.split())[:_MAX_TITLE]


def _web_page(value: Any) -> Optional[str]:
    """The address if a client may turn it into a link."""
    if not isinstance(value, str) or len(value) > _MAX_URL or not re.match(r"https?://[^/]", value, re.I):
        return None
    return None if any(c.isspace() or unicodedata.category(c)[0] == "C" for c in value) else value


def parse_search(data: Any) -> Dict[str, Any]:
    """What Google looked up. Its terms want the suggestions shown unchanged
    and the sources as links to their pages, so both are kept as they came."""
    def _dict(value: Any) -> Dict[str, Any]:
        return value if isinstance(value, dict) else {}

    def _list(value: Any) -> list:
        return value if isinstance(value, list) else []

    candidates = _list(_dict(data).get("candidates"))
    found = _dict(_dict(candidates[0] if candidates else None).get("groundingMetadata"))
    queries = [_plain(q) for key in ("webSearchQueries", "imageSearchQueries") for q in _list(found.get(key))]
    sources = []
    for chunk in _list(found.get("groundingChunks")):
        for kind, link in (("web", "uri"), ("image", "sourceUri")):
            source = _dict(_dict(chunk).get(kind))
            url = _web_page(source.get(link))
            entry = {"kind": kind, "title": _plain(source.get("title")) or _plain(source.get("domain")) or None, "url": url}
            if url and entry not in sources:
                sources.append(entry)
    html = _dict(found.get("searchEntryPoint")).get("renderedContent")
    # Cut short it would be broken, and changing it is not allowed.
    usable = isinstance(html, str) and 0 < len(html) <= _MAX_SUGGESTIONS
    return {
        "queries": list(dict.fromkeys(filter(None, queries)))[:_MAX_QUERIES], "sources": sources[:_MAX_SOURCES],
        "suggestions_html": html if usable else None,
    }


def build_upscale(source: bytes, image_size: str, catalogue: Catalogue = DEFAULTS) -> GoogleOrder:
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
        estimate("upscale", image_size, 1, catalogue=catalogue),
    )


def _nearest_ratio(width: int, height: int, ratios: Tuple[str, ...]) -> str:
    def _distance(label: str) -> float:
        w, h = label.split(":")
        return abs(math.log(int(w) / int(h)) - math.log(width / height))
    return min(ratios, key=_distance)


def _own_size(image) -> str:
    """The published step closest to what the source already has."""
    megapixels = image.width * image.height / 1e6
    return "1K" if megapixels <= 1.2 else "2K" if megapixels <= 4.8 else "4K"


def _whole_image_order(
    operation: str, source: bytes, instruction: str, prompt: str, image_size: Optional[str],
    config: Dict[str, Any], catalogue: Catalogue, layer_count: int = 4, marked=None, objects: int = 1, **generation,
) -> GoogleOrder:
    image, part = _as_sent(source, "source", _UPSCALE_MAX_PIXELS)
    _check_ratio(image.width, image.height, "source")
    size = image_size or _own_size(image)
    text = f"{instruction} {prompt}".strip()
    parts = [part, *([_part(_png(marked), "image/png")] if marked is not None else []), {"text": text}]
    return GoogleOrder(
        {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "responseModalities": ["TEXT", "IMAGE"],
                "imageConfig": {"aspectRatio": _nearest_ratio(
                    image.width, image.height, catalogue.aspect_ratios), "imageSize": size, **config},
                **generation,
            },
        },
        estimate(operation, size, len(parts) - 1, text, layer_count, catalogue, objects), image, objects=objects,
    )


def build_cutout(
    source: bytes, prompt: str, image_size: Optional[str], catalogue: Catalogue = DEFAULTS,
) -> GoogleOrder:
    # No word about the background's look: "white" or "checkerboard" in the
    # prompt gets painted instead of left out.
    subject = prompt.strip() or "the main subject"
    return _whole_image_order(
        "cutout", source,
        "Isolate one object from this image and leave everything around it empty. Keep its shape, colours, "
        "details and position exactly as they are. The object:", subject, image_size, {"background": "TRANSPARENT"}, catalogue,
    )


def _marks(mask) -> List[Tuple[float, float, float, float]]:
    """The frames around the separate white areas of a mask as shares of the
    image, left to right. Specks are ignored."""
    from PIL import Image
    scale = min(1.0, 256 / max(mask.size))
    width, height = (max(1, round(side * scale)) for side in mask.size)
    small = mask.resize((width, height), Image.Resampling.BOX).tobytes()
    seen, frames = bytearray(width * height), []
    for start in range(width * height):
        if seen[start] or not small[start]:
            continue
        seen[start] = 1
        area, todo = [], [start]
        while todo:
            at = todo.pop()
            area.append(at)
            x, y = at % width, at // width
            for near_y in range(max(0, y - 1), min(height, y + 2)):
                for near_x in range(max(0, x - 1), min(width, x + 2)):
                    near = near_y * width + near_x
                    if small[near] and not seen[near]:
                        seen[near] = 1
                        todo.append(near)
        if len(area) < max(4, width * height // 10_000):
            continue
        xs, ys = [at % width for at in area], [at // width for at in area]
        frames.append((min(xs) / width, min(ys) / height, (max(xs) + 1) / width, (max(ys) + 1) / height))
    return sorted(frames)


def _with_frames(image, frames):
    """A copy of *image* with a red frame around every marked object, numbered
    if there are several. Google documents exactly this kind of markup."""
    from PIL import Image, ImageDraw, ImageFont
    rgba = image.convert("RGBA")
    marked = Image.alpha_composite(Image.new("RGBA", rgba.size, (255, 255, 255, 255)), rgba).convert("RGB")
    draw = ImageDraw.Draw(marked)
    line = max(3, max(marked.size) // 250)
    font = ImageFont.load_default(size=max(16, max(marked.size) // 30))
    for number, (left, top, right, bottom) in enumerate(frames, 1):
        box = (max(0, left * marked.width - 2 * line), max(0, top * marked.height - 2 * line),
               min(marked.width - 1, right * marked.width + 2 * line),
               min(marked.height - 1, bottom * marked.height + 2 * line))
        draw.rectangle(box, outline=(255, 0, 0), width=line)
        if len(frames) > 1:
            label = draw.textbbox((box[0] + 2 * line, box[1] + 2 * line), str(number), font=font)
            draw.rectangle((label[0] - line, label[1] - line, label[2] + line, label[3] + line), fill=(255, 0, 0))
            draw.text((box[0] + 2 * line, box[1] + 2 * line), str(number), fill=(255, 255, 255), font=font)
    return marked


def build_objects(
    source: bytes, prompt: str, image_size: Optional[str], catalogue: Catalogue = DEFAULTS,
    names: Optional[List[str]] = None, mask: Optional[bytes] = None,
) -> GoogleOrder:
    """Cut out the objects called *names*, or those painted white in *mask*."""
    names = [" ".join(n.split()) for n in names or []]
    if names and mask is not None:
        raise _refuse("Name the objects or mark them, not both.")
    marked, keep = None, (
        "Leave everything around it empty. Keep its shape, colours, details, position and size exactly as they are.")
    if mask is None:
        if not all(names) or not 2 <= len(names) <= MAX_OBJECTS:
            raise _refuse(f"object_names takes 2 to {MAX_OBJECTS} names, none of them empty.")
        count = len(names)
        objects = ", ".join(f"({i}) {name}" for i, name in enumerate(names, 1))
        first = "this image"
    else:
        image, _, _ = _open(source, "source", _UPSCALE_MAX_PIXELS)
        frames = _marks(_mask_for(mask, image.size))
        count = len(frames)
        if not frames:
            raise _refuse("The marked areas are too small.")
        if count > MAX_OBJECTS:
            raise _refuse(f"{count} separate areas are marked; at most {MAX_OBJECTS} objects are possible.")
        marked = _with_frames(image, frames)
        objects = ", ".join(f"({i}) the object in red frame {i}" for i in range(1, count + 1))
        first = "Image 1"
    seen = "" if marked is None else (
        "Image 1 is the clean original. Image 2 is a copy with "
        f"{'a red frame around one object' if count == 1 else f'{count} numbered red frames, each around one object'}. ")
    if count == 1:
        ask = f"{seen}Isolate only the object in the red frame from Image 1. {keep}"
    else:
        ask = (f"{seen}Extract {count} separate full-canvas cutouts from {first}, returning one image per object in "
               f"this order: {objects}. For each: {keep[0].lower()}{keep[1:]}")
    if marked is not None:
        ask += " Do not include the frames, the numbers or anything next to an object."
    more = {"thinkingConfig": {"thinkingLevel": "HIGH"}} if count > 1 else {}
    return _whole_image_order(
        "cutout", source, ask, prompt, image_size, {"background": "TRANSPARENT"}, catalogue,
        marked=marked, objects=count, **more,
    )


def build_layers(
    source: bytes, prompt: str, image_size: Optional[str], layer_count: Optional[int] = None,
    catalogue: Catalogue = DEFAULTS, names: Optional[List[str]] = None,
) -> GoogleOrder:
    """*layer_count* includes the background; left open, the model decides.
    *names* are what goes on the layers above it, from back to front."""
    names = [" ".join(n.split()) for n in names or []]
    if names and not all(names):
        raise _refuse("A layer name is empty.")
    if names and layer_count not in (None, len(names) + 1):
        raise _refuse(f"{len(names)} layer_names and the background make {len(names) + 1} layers, not {layer_count}.")
    count = len(names) + 1 if names else layer_count
    if count:
        split = f"Decompose this image into {count} separate full-canvas registered layers."
    else:
        split = (f"Decompose this image into as many separate full-canvas registered layers as it sensibly has, "
                 f"at least 3 and at most {MAX_LAYERS} including the background.")
    # There is no field for layers; Google documents this wording and advises
    # to name the parts and to forbid moving them. The first real order left
    # out the ground, hence the rest.
    above = (
        f"The other {len(names)}, from back to front, one layer each: "
        + "; ".join(f"{i}. {n}" for i, n in enumerate(names, 1)) + "."
        if names else "Each further one shows a single foreground element, ordered from back to front."
    )
    return _whole_image_order(
        "layers", source,
        f"{split} The first is the complete opaque background with every removed object filled in. {above} "
        "Everything else on such a layer is transparent. Keep every element at its original position, size and "
        "colours; do not re-center, enlarge, crop or restyle anything. Everything in the image belongs to the "
        "background or to exactly one layer, also ground, haze and light, so that the stacked layers give the "
        "original image. Paint a layer completely where another one stands in front of it.",
        prompt, image_size, {}, catalogue, count or MAX_LAYERS, thinkingConfig={"thinkingLevel": "HIGH"},
    )


def build_vectorize(
    source: bytes, prompt: str, image_size: Optional[str], catalogue: Catalogue = DEFAULTS,
) -> GoogleOrder:
    if image_size in ("4K", "8K"):
        raise _refuse("An SVG is made at 2K at most.")
    return _whole_image_order(
        "vectorize", source, "Convert this image into a clean SVG with named groups and real text.",
        prompt, image_size or "2K", {"task": "SVG_LAYERING"}, catalogue,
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


def parse_outputs(data: Any, kind: str = "image") -> List[Tuple[str, bytes]]:
    """``(mime type, bytes)`` of every finished image (or ``"audio"``) in
    Google's order, without the drafts of the thinking phase."""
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
        raise StudioError(502, f"Google's content filter withheld the {kind} ({reason}).", "content_blocked")
    images = [
        (part["inlineData"]["mimeType"], base64.b64decode(part["inlineData"]["data"]))
        for part in (candidate.get("content") or {}).get("parts") or []
        if isinstance(part, dict) and part.get("inlineData") and not part.get("thought")
        and str(part["inlineData"].get("mimeType", "")).startswith(f"{kind}/")
    ]
    if not images:
        # Not billed without a stream, except after STOP.
        code = "provider_error" if reason in (None, "STOP", "MAX_TOKENS") else "no_image"
        raise StudioError(502, f"Google returned no {kind} ({reason}). {candidate.get('finishMessage') or ''}".strip(), code)
    return images


def computed_cost(data: Any, vector: bool = False, catalogue: Catalogue = DEFAULTS) -> Optional[float]:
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
    return round((usage.get("promptTokenCount") or 0) * catalogue.input_usd + text * catalogue.text_usd
                 + image * catalogue.image_usd, 6)


class Result(NamedTuple):
    """What an order ends as: the item in the library and its parts."""
    main: bytes
    parts: List[Tuple[str, bytes]]  # (role, bytes); a "vector" is an SVG


def single(outputs: List[Tuple[str, bytes]]) -> Result:
    for mime, data in outputs:
        if mime != "image/svg+xml":
            return Result(data, [])
    raise StudioError(502, "Google returned no picture.", "provider_error")


def _fill_around(values, known):
    """*values* (h, w, 3) where *known* (h, w) is 1, elsewhere a smooth
    continuation: averaged down to one pixel and back up again."""
    import numpy as np
    from PIL import Image
    levels = [(values * known[..., None], known)]
    while max(levels[-1][1].shape) > 1:
        v, w = levels[-1]
        height, width = w.shape
        v = np.pad(v, ((0, height % 2), (0, width % 2), (0, 0)))
        w = np.pad(w, ((0, height % 2), (0, width % 2)))
        rows, columns = w.shape[0] // 2, w.shape[1] // 2
        levels.append((v.reshape(rows, 2, columns, 2, 3).sum((1, 3)), w.reshape(rows, 2, columns, 2).sum((1, 3))))
    filled = np.zeros((1, 1, 3), "float32")
    for v, w in reversed(levels):
        height, width = w.shape
        above = np.stack([np.asarray(Image.fromarray(filled[..., c].astype("float32")).resize(
            (width, height), Image.Resampling.BILINEAR)) for c in range(3)], -1)
        share = np.clip(w, 0, 1)[..., None]
        filled = v / np.maximum(w, 1e-6)[..., None] * share + above * (1 - share)
    return filled


def _small_size(size: Tuple[int, int]) -> Tuple[int, int]:
    scale = min(1.0, PREVIEW_SIDE / max(size))
    return max(1, round(size[0] * scale)), max(1, round(size[1] * scale))


def repair_background(background, layers: list, source):
    """The background with the source's own pixels wherever no layer covers it.

    Google paints the background anew: colours drift, and what it put on no
    layer is lost. Below the layers its painting stays, shifted to the colours
    around it. *layers* are small copies (_small_size), from back to front.
    None if the source cannot be laid over it."""
    import numpy as np
    from PIL import Image, ImageFilter
    if not _is_opaque(source) or not layers:
        return None
    width, height = background.size
    if not 0.99 <= (source.width / source.height) / (width / height) <= 1.01:
        return None
    small = _small_size(background.size)

    def pixels(image):
        return np.asarray(image.convert("RGB").resize(small, Image.Resampling.BOX), dtype="float32")

    wanted, painted = pixels(source), pixels(background)
    bare = np.ones(small[::-1], "float32")
    distance = seen = 0.0
    for layer in reversed(layers):
        part = np.asarray(layer, dtype="float32")
        alpha = part[..., 3] / 255
        on_top = (alpha > 0.99) & (bare > 0.99)
        distance += np.abs(part[..., :3] - wanted).max(-1)[on_top].sum()
        seen += on_top.sum()
        bare *= 1 - alpha
    if seen and distance / seen > _MISPLACED:
        logger.warning("Layers do not match their source (%.0f); background left as it came", distance / seen)
        return None
    busy = Image.fromarray((bare < 0.98).astype("uint8") * 255).filter(ImageFilter.MaxFilter(9))
    free = 255 - np.asarray(busy)
    if not free.any():
        return None
    shift = _fill_around(wanted - painted, (free > 0).astype("float32"))

    # Strip by strip: at 8K the whole picture would take gigabytes.
    result = background.convert("RGB")
    source = source.convert("RGB")
    if source.size != result.size:
        source = source.resize(result.size, Image.Resampling.LANCZOS)
    channels = [Image.fromarray(shift[..., c].astype("float32")) for c in range(3)]
    mask = Image.fromarray(free).filter(ImageFilter.GaussianBlur(1)).resize(result.size, Image.Resampling.BILINEAR)
    for top in range(0, height, 512):
        bottom = min(height, top + 512)
        area = (0, top * small[1] / height, small[0], bottom * small[1] / height)
        moved = np.stack([np.asarray(c.resize(
            (width, bottom - top), Image.Resampling.BILINEAR, box=area)) for c in channels], -1)
        strip = (0, top, width, bottom)
        toned = np.clip(np.asarray(result.crop(strip), dtype="float32") + moved, 0, 255).round().astype("uint8")
        result.paste(Image.composite(source.crop(strip), Image.fromarray(toned), mask.crop(strip)), strip)
    return result


def lay_over(canvas, layer):
    """*layer* on top of *canvas*, both RGBA, in the size of the canvas."""
    from PIL import Image
    if layer.size != canvas.size:
        layer = layer.resize(canvas.size, Image.Resampling.LANCZOS)
    return Image.alpha_composite(canvas, layer)


def stack_layers(outputs: List[Tuple[str, bytes]], source=None) -> Result:
    """The background, repaired from *source*, every layer as it came, and all
    of them stacked as the main image."""
    from PIL import Image
    images = [data for mime, data in outputs if mime != "image/svg+xml"]
    if not images:
        raise StudioError(502, "Google returned no layers.", "provider_error")

    def _layer(data):
        try:
            return _open(data, "layer", _UPSCALE_MAX_PIXELS)[0].convert("RGBA")
        except StudioError as e:
            # Google's answer, not the client's request: it was billed.
            raise StudioError(502, f"Google returned an unusable layer. {e.detail}", "provider_error")

    # One at a time: six of them at 8K would take a gigabyte.
    canvas = _layer(images[0])
    if source is not None:
        small = [_layer(data).resize(_small_size(canvas.size), Image.Resampling.BOX) for data in images[1:]]
        try:
            repaired = repair_background(canvas, small, source)
        except Exception:
            # Paid for: better as Google painted it than not at all.
            logger.exception("Repairing the background failed")
            repaired = None
        if repaired is not None:
            canvas, images[0] = repaired.convert("RGBA"), _png(repaired)
    for data in images[1:]:
        canvas = lay_over(canvas, _layer(data))
    return Result(_png(canvas), [("layer" if i else "background", data) for i, data in enumerate(images)])


def stack_objects(outputs: List[Tuple[str, bytes]]) -> Result:
    """Every cutout as it came, and all of them together as the main image."""
    images = [data for mime, data in outputs if mime != "image/svg+xml"]
    canvas = None
    for data in images:
        try:
            cutout = _open(data, "cutout", _UPSCALE_MAX_PIXELS)[0].convert("RGBA")
        except StudioError as e:
            raise StudioError(502, f"Google returned an unusable cutout. {e.detail}", "provider_error")
        canvas = cutout if canvas is None else lay_over(canvas, cutout)
    if canvas is None:
        raise StudioError(502, "Google returned no cutouts.", "provider_error")
    return Result(_png(canvas), [("object", data) for data in images])


def preview_part(role: str, data: bytes) -> Tuple[bytes, Optional[List[float]]]:
    """A small WebP of one layer, still transparent, and the frame around what
    is visible in it: [x, y, width, height] as shares of the image, None if
    there is nothing to see."""
    image = _open(data, "layer", _UPSCALE_MAX_PIXELS)[0].convert("RGBA")
    box = (0, 0, *image.size)
    if role != "background":
        # Faint specks far away from the object are not part of it.
        box = image.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
    frame = None
    if box:
        (left, top, right, bottom), (width, height) = box, image.size
        frame = [round(v, 4) for v in (left / width, top / height, (right - left) / width, (bottom - top) / height)]
    image.thumbnail((PREVIEW_SIDE, PREVIEW_SIDE))
    out = io.BytesIO()
    image.save(out, "WEBP", quality=85)
    return out.getvalue(), frame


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
