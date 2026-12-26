"""Cost estimation for Studio video generations.

OpenRouter reports per-model prices in ``pricing_skus``. Across the catalogue
two computable families appear:

  * ``duration_seconds*``            — US dollars per second of output
  * ``cents_per_second*`` / ``cents_per_video_output_second*``
                                     — US cents per second of output

plus per-generation floors (``minimum_cents_per_generation``) and per-reference
surcharges (``reference_images``, ``cents_per_image_input``).

A third family, ``video_tokens*``, prices per generated video token. OpenRouter
publishes no token-count formula, so those models are reported as "unknown"
rather than guessed at — a wrong number is worse than no number.

The module is deliberately dependency-free so it can be unit-tested against a
saved catalogue without pulling in the app.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional

# Resolution labels as they appear in SKU key suffixes.
_RES_ALIASES = {
    "480": "480p", "480p": "480p",
    "540": "540p", "540p": "540p",
    "720": "720p", "720p": "720p",
    "1024": "1024p", "1024p": "1024p",
    "1080": "1080p", "1080p": "1080p", "fhd": "1080p",
    "2k": "2k", "1440p": "2k",
    "4k": "4k", "2160p": "4k",
}


def _normalise_resolution(resolution: Optional[str]) -> Optional[str]:
    if not resolution:
        return None
    key = str(resolution).strip().lower()
    if key in _RES_ALIASES:
        return _RES_ALIASES[key]
    # "1920x1080" -> use the smaller edge, which is how the labels are named.
    if "x" in key:
        try:
            w, h = (int(p) for p in key.split("x", 1))
            return _RES_ALIASES.get(str(min(w, h)))
        except Exception:
            return None
    return None


def _to_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _candidate_keys(
    res: Optional[str],
    generate_audio: Optional[bool],
    has_image_input: bool,
    is_continuation: bool,
) -> list:
    """SKU keys to try, most specific first.

    Ordering matters: a model may publish both ``duration_seconds`` and
    ``duration_seconds_1080p``; picking the unqualified one would understate
    the cost at higher resolutions.
    """
    audio_parts = []
    if generate_audio is True:
        audio_parts = ["_with_audio", ""]
    elif generate_audio is False:
        audio_parts = ["_without_audio", ""]
    else:
        audio_parts = ["", "_without_audio", "_with_audio"]

    res_parts = [f"_{res}", ""] if res else [""]

    keys: list = []

    # Continuation pricing, when this is an extend job.
    if is_continuation and res:
        keys.append(f"cents_per_second_video_continuation_{res}")

    # Modality-qualified families (text_to_video_ / image_to_video_).
    modality = "image_to_video" if has_image_input else "text_to_video"
    for r in res_parts:
        if r:
            keys.append(f"{modality}_duration_seconds{r}")
    # The opposite modality is a reasonable fallback if the model only lists one.
    other = "text_to_video" if has_image_input else "image_to_video"
    for r in res_parts:
        if r:
            keys.append(f"{other}_duration_seconds{r}")

    # Plain duration families, audio- and resolution-qualified.
    for a in audio_parts:
        for r in res_parts:
            keys.append(f"duration_seconds{a}{r}")

    # Cent-denominated families.
    for r in res_parts:
        keys.append(f"cents_per_video_output_second{r}")
    for r in res_parts:
        keys.append(f"cents_per_second_output{r}")
    keys.append("cents_per_second_output")

    # De-duplicate while preserving order.
    seen = set()
    return [k for k in keys if not (k in seen or seen.add(k))]


def estimate_video_cost(
    pricing_skus: Optional[Dict[str, Any]],
    *,
    duration: Optional[float],
    resolution: Optional[str] = None,
    generate_audio: Optional[bool] = None,
    reference_image_count: int = 0,
    is_continuation: bool = False,
) -> Dict[str, Any]:
    """Estimate what one generation will cost, in USD.

    Returns ``{"usd": float|None, "basis": str, "sku": str|None}``. ``usd`` is
    None when the model prices per video token, which cannot be derived from
    the parameters alone.
    """
    skus = {str(k).lower(): v for k, v in (pricing_skus or {}).items()}
    if not skus:
        return {"usd": None, "basis": "no pricing published", "sku": None}

    res = _normalise_resolution(resolution)
    has_image_input = reference_image_count > 0

    total = 0.0
    basis = None
    used_sku = None

    if duration:
        for key in _candidate_keys(res, generate_audio, has_image_input, is_continuation):
            if key not in skus:
                continue
            rate = _to_float(skus[key])
            if rate is None:
                continue
            per_second = rate / 100.0 if key.startswith("cents_per") else rate
            total = per_second * float(duration)
            used_sku = key
            basis = f"{duration:g}s x ${per_second:.4f}/s"
            break

    if used_sku is None:
        if any(k.startswith("video_tokens") for k in skus):
            return {
                "usd": None,
                "basis": "priced per video token; no token count is available up front",
                "sku": None,
            }
        return {"usd": None, "basis": "no matching price for these parameters", "sku": None}

    # Per-reference surcharges.
    if reference_image_count > 0:
        per_ref = _to_float(skus.get("reference_images"))
        if per_ref is not None:
            total += per_ref * reference_image_count
            basis += f" + {reference_image_count} ref x ${per_ref:.4f}"
        else:
            per_ref_cents = _to_float(skus.get("cents_per_image_input"))
            if per_ref_cents is not None:
                total += (per_ref_cents / 100.0) * reference_image_count
                basis += f" + {reference_image_count} ref x ${per_ref_cents / 100.0:.4f}"

    # Per-generation floor.
    minimum = _to_float(skus.get("minimum_cents_per_generation"))
    if minimum is not None:
        floor = minimum / 100.0
        if total < floor:
            total = floor
            basis = f"minimum charge ${floor:.2f}"

    return {"usd": round(total, 4), "basis": basis, "sku": used_sku}


# ---------------------------------------------------------------------------
# The most a finished video order can cost
# ---------------------------------------------------------------------------
_RESOLUTION_LABEL = re.compile(r"(?:^|_)(\d+p|[248]k)(?=_|$)")
_PER_IMAGE = {"reference_images": 1.0, "reference_input_images": 1.0, "cents_per_image_input": 0.01}
_INPUT_VIDEO = ("input_video_seconds", "video_input_seconds")
_OUTPUT_SECONDS = (
    "duration_seconds", "text_to_video_duration_seconds", "image_to_video_duration_seconds",
    "long_duration_seconds", "reference_duration_seconds", "long_reference_duration_seconds",
    "video_output_seconds", "cents_per_second_output", "cents_per_video_output_second",
    "cents_per_second_reference", "cents_per_second_video_continuation",
)


def _rates(skus: Dict[str, Any], families: tuple, resolution: Optional[str]) -> list:
    """``(key, usd)`` of every price that can apply at *resolution*."""
    found = []
    for key, value in skus.items():
        if not any(key == f or key.startswith(f + "_") for f in families):
            continue
        price = _to_float(value)
        if price is not None:
            label = _RESOLUTION_LABEL.search(key)
            found.append((key, label.group(1) if label else None, price / 100 if key.startswith("cents_") else price))
    if resolution:
        exact = [f for f in found if f[1] == resolution]
        found = exact or [f for f in found if f[1] is None]
    return [(key, price) for key, _, price in found]


def video_cost_ceiling(
    pricing_skus: Optional[Dict[str, Any]], payload: Dict[str, Any], *,
    supported_durations: Optional[list] = None, source_duration: Optional[float] = None,
    default_resolution: Optional[str] = None,
) -> Dict[str, Any]:
    """The most one finished video payload can cost, in USD.

    Where the payload leaves something to the provider (length, resolution,
    sound), the published default counts, or else the dearest price. ``usd`` is None when a price
    family is unknown here: a cap must not rest on a guess.
    """
    skus = {str(k).lower(): v for k, v in (pricing_skus or {}).items()}

    def unknown(basis):
        return {"usd": None, "basis": basis, "sku": None}

    if not skus:
        return unknown("no pricing published")
    known = _OUTPUT_SECONDS + _INPUT_VIDEO
    for key in skus:
        if key in _PER_IMAGE or key == "minimum_cents_per_generation":
            continue
        if not any(key == f or key.startswith(f + "_") for f in known):
            return unknown("priced per video token" if key.startswith("video_tokens") else f"unknown price '{key}'")

    has_video = "input_video" in payload or any(
        r.get("type") == "video_url" for r in payload.get("input_references") or [])
    references = [r for r in payload.get("input_references") or [] if r.get("type") != "video_url"]
    images = len(references) + len(payload.get("frame_images") or [])
    resolution = str(payload.get("resolution") or "").strip().lower() or None
    if resolution is None and default_resolution and not payload.get("task"):
        # Only for a new video, an edit may keep what its source has, and only
        # if exactly this size has a price.
        default = str(default_resolution).strip().lower()
        labels = {m.group(1) for m in map(_RESOLUTION_LABEL.search, skus) if m}
        resolution = default if default in labels else None
    if payload.get("task") == "edit":
        # An edit keeps the length of its source, whatever duration was asked for.
        duration = max(payload.get("duration") or 0, source_duration) if source_duration else None
    elif payload.get("task") == "extend":
        # Some return, and may bill, the source together with the new part.
        segment = payload.get("duration") or max(supported_durations or [0])
        duration = segment + source_duration if segment and source_duration else None
    elif supported_durations:
        # The provider makes nothing shorter than its shortest length.
        duration = max(payload.get("duration") or max(supported_durations), min(supported_durations))
    elif has_video and source_duration:
        duration = max(payload.get("duration") or 0, source_duration)
    else:
        # Without a list nobody says whether the requested length is taken.
        duration = None
    if not duration:
        return unknown("the length of the video is not known up front")

    skip = []
    # Whether a start image is billed as a reference is not published.
    if not (images or has_video):
        skip.append("reference")
    if not has_video:
        skip.append("video_continuation")
    if payload.get("generate_audio") is False and any("without_audio" in k for k in skus):
        skip.append("with_audio")
    rates = [(k, p) for k, p in _rates(skus, _OUTPUT_SECONDS, resolution) if not any(word in k for word in skip)]
    if not rates:
        return unknown("no matching price for these parameters")
    sku, rate = max(rates, key=lambda x: x[1])
    total, basis = rate * float(duration), f"at most {float(duration):g}s x ${rate:.4f}/s"

    if has_video and any(k.startswith(_INPUT_VIDEO) for k in skus):
        inputs = _rates(skus, _INPUT_VIDEO, resolution)
        if not inputs or not source_duration:
            return unknown("the price of the source video is not known up front")
        fee = max(p for _, p in inputs)
        total += fee * float(source_duration)
        basis += f" + {float(source_duration):g}s source x ${fee:.4f}/s"
    for key, unit in _PER_IMAGE.items():
        fee = _to_float(skus.get(key))
        if images and fee:
            total += images * fee * unit
            basis += f" + {images} images x ${fee * unit:.4f}"
    floor = (_to_float(skus.get("minimum_cents_per_generation")) or 0) / 100
    if total < floor:
        total, basis = floor, f"minimum charge ${floor:.2f}"
    return {"usd": round(total, 4), "basis": basis, "sku": sku}


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------
# GET /api/v1/images/models/{id}/endpoints lists prices as
# {"billable", "unit", "cost_usd", "variant"?}. Most models price per image,
# often one entry per resolution and quality ("low_2k", "4k"). Token-priced
# models need a token count. The catalogue has none, so these come from
# https://aistudio.google.com/docs/models/gemini-nano-banana-3
IMAGE_TOKENS = {
    "google/gemini-nano-banana-3": {"1k": 1120, "2k": 1680, "4k": 3780, "8k": 11340},
}
# Tokens one reference image costs at the default media resolution, same source.
REFERENCE_TOKENS = {"google/gemini-nano-banana-3": 1120}
# Google's example thinks for about 550 tokens.
THINKING_ALLOWANCE = 1000
_DEFAULT_IMAGE_RESOLUTION = {"google/gemini-nano-banana-3": "1k"}
_QUALITIES = {"low", "medium", "high"}


def _split_variant(variant: Any) -> tuple:
    """``(quality, resolution, other)`` of a variant label such as "low_2k"."""
    quality = resolution = None
    for part in str(variant or "").lower().split("_"):
        if part in _QUALITIES and quality is None:
            quality = part
        elif part and part[0].isdigit() and resolution is None:
            resolution = part
        elif part:
            return None, None, str(variant)
    # "high" alone is a quality; "high_resolution" was caught above.
    return quality, resolution, None


def _unknown(basis: str, prices=()) -> Dict[str, Any]:
    known = sorted(set(prices))
    return {
        "usd": None, "basis": basis, "sku": None,
        "usd_range": [round(known[0], 4), round(known[-1], 4)] if known else None,
    }


def _image_unit_price(entries: list, resolution: Optional[str], quality: Optional[str]) -> tuple:
    """``(price, variant, candidates)``; price is None when the parameters
    leave more than one price open."""
    parsed = [(_split_variant(e.get("variant")), _to_float(e.get("cost_usd")), e.get("variant")) for e in entries]
    parsed = [p for p in parsed if p[1] is not None]
    everything = [p[1] for p in parsed]
    base = [p for p in parsed if not p[2]]
    labelled = [p for p in parsed if p[2] and not p[0][2]]
    opaque = [p for p in parsed if p[0][2]]

    matches = [
        p for p in labelled
        if (resolution is None or p[0][1] in (None, resolution))
        and (quality is None or p[0][0] in (None, quality))
        # An entry for a quality or size nobody asked for is no match while
        # there is a plain price for the default.
        and not (base and ((resolution is None and p[0][1]) or (quality is None and p[0][0])))
    ]
    if resolution == "custom" and any(p[0][1] for p in labelled):
        # A free pixel size falls into no published step.
        return None, None, everything
    if not matches and base:
        # The plain price is the default size. A larger one without its own
        # entry is unknown as soon as the model prices sizes separately.
        opaque = [p for p in opaque if "resolution" in p[2]]
        sized = opaque or any(p[0][1] for p in labelled)
        # With unlabelled steps ("high_resolution") the default size is open too.
        if resolution == "1k" or (resolution is None and not opaque) or not sized:
            matches = base
    prices = {p[1] for p in matches}
    if len(prices) == 1:
        return matches[0][1], matches[0][2], everything
    return None, None, [p[1] for p in matches] or everything


def _estimate_image_endpoint(
    entries: list, model: str, resolution, quality, references, outputs, prompt_token_usd, text_usd,
) -> Dict[str, Any]:
    out = [e for e in entries if e.get("billable") == "output_image"]
    units = {e.get("unit") for e in out if e.get("unit") != "request"}
    if not out or not units:
        return _unknown("no pricing published")

    if units == {"image"}:
        price, variant, candidates = _image_unit_price(
            [e for e in out if e.get("unit") == "image"], resolution, quality)
        if price is None:
            return _unknown("the price depends on resolution or quality", candidates)
        sku = variant or "image"
        basis = f"{outputs} x ${price:.4f}/image"
    elif units == {"token"}:
        tokens = IMAGE_TOKENS.get(model, {}).get(resolution or _DEFAULT_IMAGE_RESOLUTION.get(model))
        rate = _to_float(out[0].get("cost_usd"))
        if not tokens or rate is None:
            return _unknown("priced per token; no token count is available up front")
        price, sku = tokens * rate + text_usd, "token"
        basis = f"{outputs} x {tokens} tokens" + (" + thinking" if text_usd else "")
    elif "megapixel" in units:
        return _unknown("priced per megapixel; the rounding is not published")
    else:
        return _unknown("no matching price for these parameters")
    # Surcharges such as "high_thinking": whether they apply by default is not
    # published, so they count.
    price += sum(_to_float(e.get("cost_usd")) or 0 for e in out if e.get("unit") == "request")
    total = price * outputs
    if references > 0 and any(_split_variant(e.get("variant"))[2] for e in out if e.get("unit") == "image"):
        # e.g. "style_references": which references count as such is not published.
        return _unknown("the price with reference images is not clear", [_to_float(e.get("cost_usd")) for e in out])

    if references > 0 and units == {"token"}:
        tokens = REFERENCE_TOKENS.get(model)
        if not tokens or prompt_token_usd is None:
            return _unknown("reference images are priced per token")
        total += references * tokens * prompt_token_usd
        basis += f" + {references} ref x {tokens} tokens"
    elif references > 0:
        for billable in ("input_image", "input_reference"):
            inputs = [e for e in entries if e.get("billable") == billable]
            if not inputs:
                continue
            unit = inputs[0].get("unit")
            if unit == "token":
                # Per-image token counts depend on the picture.
                return _unknown("reference images are priced per token")
            if unit == "request":
                fee = _to_float(inputs[0].get("cost_usd"))
                count = 1
            elif unit == "image":
                fee, _, _ = _image_unit_price(inputs, resolution, None)
                count = references
                if any(_split_variant(e.get("variant"))[2] for e in out):
                    fee = None
            else:
                fee = None
            if fee is None:
                return _unknown("the price of reference images is unknown")
            if fee:
                total += fee * count
                basis += f" + {count} ref x ${fee:.4f}"
    return {"usd": round(total, 4), "basis": basis, "sku": sku}


def estimate_image_cost(
    endpoints: Optional[list], *, model: str, resolution: Optional[str] = None,
    quality: Optional[str] = None, reference_image_count: int = 0, output_count: int = 1,
    prompt_token_usd: Any = None, completion_token_usd: Any = None, prompt: str = "",
) -> Dict[str, Any]:
    """Estimate one image request in USD from a model's published endpoints.

    ``usd`` is None with a reason in ``basis`` whenever the published data
    leaves the price open; ``usd_range`` then gives the published span.
    """
    resolution = str(resolution).strip().lower() if resolution else None
    quality = str(quality).strip().lower() if quality and str(quality).lower() != "auto" else None
    # Token-priced models also bill the prompt and their thinking.
    text_usd = (len(prompt) * (_to_float(prompt_token_usd) or 0)
                + THINKING_ALLOWANCE * (_to_float(completion_token_usd) or 0))
    results = [
        _estimate_image_endpoint(
            ep.get("pricing") or [], model, resolution, quality,
            max(0, reference_image_count), max(1, output_count), _to_float(prompt_token_usd), text_usd,
        )
        for ep in endpoints or [] if isinstance(ep, dict)
    ]
    if not results:
        return _unknown("no pricing published")
    prices = {r["usd"] for r in results}
    if len(prices) > 1:
        # OpenRouter picks the provider, so the dearest one is not certain.
        return _unknown("providers charge different prices", [p for p in prices if p is not None])
    return results[0]
