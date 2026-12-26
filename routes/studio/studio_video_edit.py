"""What each provider wants when an existing video is edited.

OpenRouter has one interface for it (``task: "edit"`` with the source as a
``video_url`` reference), but the providers behind it contradict each other:
one refuses a duration, the next insists on it. The rules come from
https://openrouter.ai/docs/guides/overview/multimodal/video-generation,
"Editing and Extending Videos" (read 2026-12-26). Nothing here is sent or
stored; a request that cannot work is refused before it costs anything.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

import routes.studio.studio_ffmpeg as ff
from routes.studio.studio_preprocess import _find_nearest_str
from routes.studio.studio_requests import StudioError

# Keeps length, shape and resolution of the source and refuses every setting.
_XAI, _XAI_MAX_SECONDS = "x-ai/", 8.7
# The only one that must be told how long the result is.
_OMNI = "google/gemini-omni"
_MUSE, _MUSE_MAX_SECONDS = "meta/muse-video", 30.0
_MUSE_SIZES = ((1280, 720), (720, 1280), (960, 720), (720, 960), (720, 720), (1680, 720))

# Clips made at a whole number of seconds come out a few frames longer.
_TOLERANCE = 0.2

# Request field -> the constraint that says whether the model takes it.
_SETTINGS = {
    "duration": "supported_durations", "resolution": "supported_resolutions",
    "aspect_ratio": "supported_aspect_ratios", "generate_audio": "generate_audio",
}


def _refuse(message: str) -> StudioError:
    return StudioError(422, message, "invalid_request")


def edit_parameters(
    model: str, constraints: Dict[str, Any], chosen: Dict[str, Any], source_duration: Optional[float],
) -> Tuple[Dict[str, Any], List[str]]:
    """``(payload fields, ignored settings)`` for editing a source of this length."""
    params: Dict[str, Any] = {}
    if "edit" in (constraints.get("supported_tasks") or []):
        params["task"] = "edit"
    chosen = {name: chosen[name] for name in _SETTINGS if chosen.get(name) is not None}

    if model.startswith(_XAI):
        _check_length(source_duration, _XAI_MAX_SECONDS, model)
        return params, list(chosen)
    if model.startswith(_MUSE):
        _check_length(source_duration, _MUSE_MAX_SECONDS, model)

    ignored = []
    for name, value in chosen.items():
        allowed = constraints.get(_SETTINGS[name])
        if name == "duration" and allowed:
            # Never bent to the nearest length: that would be another order.
            value = int(value) if value in allowed else None
        elif isinstance(allowed, list):
            value = _find_nearest_str(value, allowed)
        if allowed and value is not None:
            params[name] = value
        else:
            ignored.append(name)

    if model.startswith(_OMNI):
        lengths = constraints.get("supported_durations") or []
        if lengths:
            _check_length(source_duration, max(lengths), model)
        if "duration" not in params:
            if not source_duration:
                raise _refuse("The length of the source video is unknown; this model needs a duration.")
            # Rounded up, or the end of the source would be cut off.
            seconds = max(1, math.ceil(source_duration - _TOLERANCE))
            params["duration"] = min((n for n in lengths if n >= seconds), default=max(lengths, default=seconds))
    return params, ignored


def refuse_unusable_images(model: str, constraints: Dict[str, Any], images: int) -> None:
    kinds = constraints.get("input_modalities")
    if images and isinstance(kinds, list) and "image" not in {k.get("type") for k in kinds if isinstance(k, dict)}:
        raise _refuse(f"{model} takes no reference images or characters when it edits a video.")


def _check_length(seconds: Optional[float], most: float, model: str) -> None:
    if seconds and seconds > most + _TOLERANCE:
        raise _refuse(f"{model} edits videos of up to {most:g} s; this one has {seconds:.1f} s.")


def needs_conversion(model: str) -> bool:
    return model.startswith(_MUSE)


def _muse_size(width: Optional[int], height: Optional[int]) -> Tuple[int, int]:
    if width and height:
        for size in _MUSE_SIZES:
            if abs((width / height) / (size[0] / size[1]) - 1) <= 0.02:
                return size
    raise _refuse(
        f"This model edits videos in 16:9, 9:16, 4:3, 3:4, 1:1 or 21:9; this one is {width}x{height}."
    )


def conversion_command(info: Dict[str, Any], source: str, output: str) -> List[str]:
    """Exactly 24 pictures a second in one of the six sizes Muse accepts."""
    width, height = _muse_size(info.get("width"), info.get("height"))
    return [
        "ffmpeg", "-nostdin", "-y", *ff.INPUT_GUARD, "-i", source, "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", f"scale={width}:{height},setsar=1,fps=24", "-video_track_timescale", "24000",
        "-t", f"{_MUSE_MAX_SECONDS:g}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", output,
    ]
