"""Video price estimates at every resolution the catalogue prices.

Prices are from GET /api/v1/videos/models as of 2026-12-27.
"""
import pytest

from routes.studio.studio_pricing import _normalise_resolution, estimate_video_cost

OMNI = {
    "duration_seconds_with_audio": "0.104256", "duration_seconds_with_audio_4k": "0.208512",
    "duration_seconds_with_audio_360p": "0.023172", "duration_seconds_with_audio_720p": "0.069504",
}


@pytest.mark.parametrize("resolution, per_second", [
    ("360p", 0.023172), ("640x360", 0.023172), ("720p", 0.069504), ("4K", 0.208512),
    ("1080p", 0.104256),  # no price of its own: the general one
    (None, 0.104256),
])
def test_estimate_uses_the_price_of_the_resolution(resolution, per_second):
    result = estimate_video_cost(OMNI, duration=5, resolution=resolution, generate_audio=True)
    assert result["usd"] == round(5 * per_second, 4)


def test_a_resolution_nobody_listed_here_still_finds_its_price():
    skus = {"duration_seconds": "0.10", "duration_seconds_768p": "0.04"}
    assert estimate_video_cost(skus, duration=10, resolution="768P")["usd"] == 0.4


@pytest.mark.parametrize("given, label", [
    ("360", "360p"), ("768p", "768p"), ("1080", "1080p"), ("FHD", "1080p"), ("1920x1080", "1080p"),
    ("720x1280", "720p"), ("1440p", "2k"), ("2K", "2k"), ("2160p", "4k"), ("3840x2160", "4k"),
    ("", None), ("auto", None), ("axb", None),
])
def test_resolution_labels(given, label):
    assert _normalise_resolution(given) == label
