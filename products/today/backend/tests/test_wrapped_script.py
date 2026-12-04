from dataclasses import replace

import pytest

from posthog.schema_enums import ProductKey

from products.today.backend.logic.wrapped.products import WRAPPED_PRODUCTS
from products.today.backend.logic.wrapped.script import MAX_LINE_CHARS, MAX_TEXT_LINES, build_script, script_lines
from products.today.backend.logic.wrapped.stats import MONTHS, ChannelSessions, SeriesPoint, WrappedStats


def months(value: int, last_month: int = 12) -> list[SeriesPoint]:
    return [SeriesPoint(label=MONTHS[index], value=value * (index + 1)) for index in range(last_month)]


def full_stats(scale: int = 1) -> WrappedStats:
    return WrappedStats(
        year=2026,
        last_month=12,
        products=list(WRAPPED_PRODUCTS),
        pageviews_weekly=[
            SeriesPoint(label="Jan 1", value=3 * scale),
            SeriesPoint(label="Sep 24", value=9 * scale),
            SeriesPoint(label="Oct 1", value=2 * scale),
        ],
        visitors=4 * scale,
        active_people_monthly=months(scale),
        flag_evaluations=7 * scale,
        exceptions=5 * scale,
        ai_generations_monthly=months(scale),
        channels=[
            ChannelSessions(channel="Organic Search", sessions=5 * scale),
            ChannelSessions(channel="Direct", sessions=3 * scale),
            ChannelSessions(channel="Paid Social", sessions=1 * scale),
            ChannelSessions(channel="Email", sessions=1 * scale),
        ],
        new_people_monthly=months(scale),
        recordings_monthly=months(scale),
    )


ALL_SCENES = ["ridge", "river", "flags", "dunes", "storm", "tide", "fireflies", "aurora"]


@pytest.mark.parametrize(
    "stats,expected",
    [
        pytest.param(full_stats(), ALL_SCENES, id="every product with data plays in the fixed order"),
        pytest.param(
            replace(full_stats(), products=[ProductKey.PRODUCT_ANALYTICS, ProductKey.SESSION_REPLAY]),
            ["river", "tide", "fireflies"],
            id="data of a product the project does not use is left out",
        ),
        pytest.param(
            replace(full_stats(), flag_evaluations=0, exceptions=0, recordings_monthly=months(0), channels=[]),
            ["ridge", "river", "tide", "aurora"],
            id="a product the project uses without data is left out",
        ),
        pytest.param(replace(full_stats(), products=[]), [], id="no product leaves the intro and outro"),
    ],
)
def test_a_scene_plays_only_for_a_used_product_with_data(stats: WrappedStats, expected: list[str]) -> None:
    script = build_script(stats)

    assert [scene["type"] for scene in script["scenes"]] == expected
    assert list(script_lines(script)) == [
        "intro",
        *(f"s{index}-{part}" for index in range(len(expected)) for part in ("leadin", "n0", "n1")),
        "outro-leadin",
        "outro",
    ]


@pytest.mark.parametrize("scale", [1, 137, 98_765, 123_456_789, 999_950_000_000])
def test_every_line_fits_the_screen_whatever_the_size_of_the_numbers(scale: int) -> None:
    stats = full_stats(scale)
    long_channel = replace(stats, channels=[ChannelSessions(channel="Partner newsletters and referrals", sessions=9)])

    for script in (build_script(stats), build_script(long_channel)):
        for key, line in script_lines(script).items():
            rows = line["text"].split("\n")
            assert len(rows) <= MAX_TEXT_LINES, key
            assert all(0 < len(row) <= MAX_LINE_CHARS for row in rows), (key, line["text"])
            assert line["durationMs"] >= 2500


def test_scenes_carry_the_numbers_the_player_draws() -> None:
    scenes = {scene["type"]: scene for scene in build_script(full_stats(1_000_000))["scenes"]}

    assert scenes["ridge"]["headline"] == {
        "label": "Web analytics",
        "value": 14_000_000,
        "format": "compact",
        "caption": "pageviews from 4M visitors",
    }
    assert scenes["ridge"]["chart"]["highlight"] == {"index": 1, "label": "Sep 24 · 9,000,000"}
    assert (
        scenes["ridge"]["narration"][1]["text"] == "14 million pageviews, and the summit\nwas the week of September 24."
    )
    assert scenes["river"]["chart"]["highlight"] == {"index": 11, "label": "Widest in December"}
    assert scenes["river"]["headline"]["value"] == 12_000_000
    assert scenes["dunes"]["headline"] == {
        "label": "Channels",
        "value": 50.0,
        "format": "percent",
        "caption": "came from organic search",
    }
    assert scenes["dunes"]["chart"] == {
        "kind": "shares",
        "items": [
            {"label": "Organic Search", "share": 50.0},
            {"label": "Direct", "share": 30.0},
            {"label": "Paid Social", "share": 10.0},
            {"label": "Everything else", "share": 10.0},
        ],
    }
    assert scenes["flags"]["chart"] == {"kind": "ambient", "intensity": 1.0}
    assert scenes["tide"]["headline"]["caption"] == "new people, January to December"
