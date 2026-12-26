"""Editing or extending an existing video, whatever the provider behind it.

What a model can do, takes and costs is read from OpenRouter's catalogue.
Left over are a few rules it only describes in prose
(https://openrouter.ai/docs/guides/overview/multimodal/video-generation,
"Editing and Extending Videos", read 2026-12-26): they are collected in
``_PROSE`` and give way as soon as the catalogue publishes the same thing.
Nothing here is sent or stored; a request that cannot work is refused before
it costs anything.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import routes.studio.studio_ffmpeg as ff
from routes.studio.studio_preprocess import _find_nearest_str, input_modality, publishes_inputs
from routes.studio.studio_requests import StudioError

class _Rules(NamedTuple):
    settings: Tuple[str, ...] = ("duration", "resolution", "aspect_ratio", "generate_audio")
    max_source: Optional[float] = None      # seconds
    min_source: float = 0.0
    segment: Tuple[int, int] = (0, 10**6)   # shortest and longest extension, in seconds
    needs_duration: bool = False            # refuses an edit without one
    sizes: Tuple[Tuple[int, int], ...] = ()  # and exactly 24 pictures a second


# (model prefix, task) -> what only the documentation says.
_PROSE = {
    ("x-ai/", "edit"): _Rules(settings=(), max_source=8.7),
    ("x-ai/", "extend"): _Rules(settings=("duration",), max_source=15.0, min_source=2.0, segment=(2, 10)),
    ("google/gemini-omni", "edit"): _Rules(needs_duration=True),
    ("meta/muse-video", None): _Rules(
        max_source=30.0,
        sizes=((1280, 720), (720, 1280), (960, 720), (720, 960), (720, 720), (1680, 720))),
}
_NO_RULES = _Rules()


def _rules(model: str, task: Optional[str]) -> _Rules:
    return next((r for (prefix, t), r in _PROSE.items() if model.startswith(prefix) and t in (task, None)), _NO_RULES)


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
    lengths = constraints.get("supported_durations") or []
    rules = _rules(model, "edit")
    # An edit is as long as its source, so it cannot exceed what the model makes.
    most = rules.max_source or (max(lengths) if lengths else None)
    _check_length(model, constraints, source_duration, most)
    params, ignored = _settings(rules, constraints, chosen)
    if "edit" in (constraints.get("supported_tasks") or []):
        params["task"] = "edit"
    if rules.needs_duration and "duration" not in params:
        if not source_duration:
            raise _refuse("The length of the source video is unknown; this model needs a duration.")
        # Rounded up, or the end of the source would be cut off.
        seconds = max(1, math.ceil(source_duration - _TOLERANCE))
        params["duration"] = min((n for n in lengths if n >= seconds), default=max(lengths, default=seconds))
    return params, ignored


def extend_parameters(
    model: str, constraints: Dict[str, Any], chosen: Dict[str, Any], source_duration: Optional[float],
) -> Tuple[Dict[str, Any], List[str]]:
    """The same for continuing it. Only for models that list the task."""
    rules = _rules(model, "extend")
    _check_length(model, constraints, source_duration, rules.max_source)
    if source_duration and source_duration < rules.min_source - _TOLERANCE:
        raise _refuse(f"{model} extends videos from {rules.min_source:g} s; this one has {source_duration:.1f} s.")
    lengths = [n for n in constraints.get("supported_durations") or [] if rules.segment[0] <= n <= rules.segment[1]]
    if chosen.get("duration") is not None and lengths and chosen["duration"] not in lengths:
        # Here the duration is the order itself, not a detail to leave out.
        raise _refuse(f"{model} extends by {min(lengths)} to {max(lengths)} s, not by {chosen['duration']:g} s.")
    params, ignored = _settings(rules, constraints, chosen)
    if "duration" not in params and lengths:
        # Always said, so the price is known and the result can be told apart
        # from one that contains the source.
        params["duration"] = min((n for n in lengths if n >= 5), default=max(lengths))
    return {**params, "task": "extend"}, ignored


def _settings(rules: _Rules, constraints: Dict[str, Any], chosen: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    params: Dict[str, Any] = {}
    ignored = []
    for name, listed_as in _SETTINGS.items():
        value, allowed = chosen.get(name), constraints.get(listed_as)
        if value is None:
            continue
        if name not in rules.settings:
            value = None
        elif name == "duration" and allowed:
            # Never bent to the nearest length: that would be another order.
            value = int(value) if value in allowed else None
        elif isinstance(allowed, list):
            value = _find_nearest_str(value, allowed)
        if allowed and value is not None:
            params[name] = value
        else:
            ignored.append(name)
    return params, ignored


def already_joined(result: Optional[float], source: Optional[float], segment: Optional[float]) -> bool:
    """Whether a continuation came back with its source in front. Providers
    differ and none says so in the catalogue, but the lengths tell."""
    if not (result and source and segment):
        return False
    return abs(result - (source + segment)) < abs(result - segment)


def refuse_unusable_images(model: str, constraints: Dict[str, Any], images: int) -> None:
    if images and publishes_inputs(constraints) and input_modality(constraints, "image") is None:
        raise _refuse(f"{model} takes no reference images or characters.")


def _check_length(model: str, constraints: Dict[str, Any], seconds: Optional[float], most: Optional[float]) -> None:
    published = (input_modality(constraints, "video") or {}).get("max_duration_seconds")
    if isinstance(published, dict) and published.get("value"):
        most = float(published["value"])
    if seconds and most and seconds > most + _TOLERANCE:
        raise _refuse(f"{model} takes videos of up to {most:g} s; this one has {seconds:.1f} s.")


def needs_conversion(model: str) -> bool:
    return bool(_rules(model, None).sizes)


def _fitting_size(model: str, width: Optional[int], height: Optional[int]) -> Tuple[int, int]:
    if width and height:
        for size in _rules(model, None).sizes:
            if abs((width / height) / (size[0] / size[1]) - 1) <= 0.02:
                return size
    sizes = ", ".join(f"{w}x{h}" for w, h in _rules(model, None).sizes)
    raise _refuse(f"{model} takes videos in the shape of {sizes}; this one is {width}x{height}.")


def conversion_command(model: str, info: Dict[str, Any], source: str, output: str) -> List[str]:
    """Exactly 24 pictures a second in one of the sizes the model accepts."""
    width, height = _fitting_size(model, info.get("width"), info.get("height"))
    return [
        "ffmpeg", "-nostdin", "-y", *ff.INPUT_GUARD, "-i", source, "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", f"scale={width}:{height},setsar=1,fps=24", "-video_track_timescale", "24000",
        "-t", f"{_rules(model, None).max_source:g}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", output,
    ]
