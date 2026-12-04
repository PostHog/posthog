"""The script a Wrapped plays, built from the yearly numbers alone.

Pure: no database, no clock, no model. The script built here is complete, so it is what plays when the narrator
model is off or gives an unusable answer. The frontend player reads this shape, so a change here needs a new `version`.
"""

import math
import unicodedata
from collections.abc import Callable, Sequence
from typing import Literal, NotRequired, TypedDict

from posthog.schema_enums import ProductKey

from .stats import MONTHS, ChannelSessions, SeriesPoint, WrappedStats

SCRIPT_VERSION = 1
MAX_TEXT_LINES = 2
MAX_LINE_CHARS = 42
WORDS_PER_SECOND = 2.6
SPEECH_PAUSE_MS = 800
MIN_LINE_MS = 2500
COMPACT_FROM = 100_000
TOP_CHANNELS = 3
DIRECT_CHANNEL = "Direct"
UNKNOWN_CHANNEL = "Unknown"
# A custom channel type has a name of any length. A longer name does not fit a narration line.
MAX_SPOKEN_CHANNEL_CHARS = 24
MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)

HeadlineFormat = Literal["compact", "grouped", "percent"]


class Line(TypedDict):
    text: str
    durationMs: int
    # The key of the line's recording for the audio endpoint. Absent when the line has no recording.
    audio: NotRequired[str]


class Card(TypedDict):
    title: str
    value: str
    caption: str


class Outro(Line):
    leadIn: Line
    card: Card


class Headline(TypedDict):
    label: str
    value: float
    format: HeadlineFormat
    caption: str


class ChartPoint(TypedDict):
    label: str
    value: int


class ChartHighlight(TypedDict):
    index: int
    label: str


class ChartShare(TypedDict):
    label: str
    share: float


class Chart(TypedDict):
    kind: Literal["series", "shares", "ambient"]
    unit: NotRequired[str]
    points: NotRequired[list[ChartPoint]]
    highlight: NotRequired[ChartHighlight]
    items: NotRequired[list[ChartShare]]
    intensity: NotRequired[float]


class Scene(TypedDict):
    type: str
    product: str
    headline: Headline
    leadIn: Line
    narration: list[Line]
    chart: Chart


class Script(TypedDict):
    version: int
    year: int
    intro: Line
    outro: Outro
    scenes: list[Scene]


def build_script(stats: WrappedStats) -> Script:
    scenes = [scene for build in _SCENES if (scene := build(stats)) is not None]
    year = stats.year
    return Script(
        version=SCRIPT_VERSION,
        year=year,
        intro=line(f"Hi, I'm Max! Let me walk you\nthrough your year {year}."),
        outro=Outro(
            **line(f"That was your {year}.\nThank you for walking with me!"),
            leadIn=line("And that is the whole year."),
            card=Card(title="That was", value=str(year), caption="See you next year."),
        ),
        scenes=scenes,
    )


def script_lines(script: Script) -> dict[str, Line]:
    """Every narration line by its key. The key names the line to the narrator model and names its recording.
    The values are the script's own lines, so a change to one changes the script."""
    lines: dict[str, Line] = {"intro": script["intro"]}
    for index, scene in enumerate(script["scenes"]):
        lines[f"s{index}-leadin"] = scene["leadIn"]
        for part, narration in enumerate(scene["narration"]):
            lines[f"s{index}-n{part}"] = narration
    lines["outro-leadin"] = script["outro"]["leadIn"]
    lines["outro"] = script["outro"]
    return lines


def line(text: str) -> Line:
    return Line(text=text, durationMs=estimate_duration_ms(text))


def estimate_duration_ms(text: str) -> int:
    return max(MIN_LINE_MS, round(len(text.split()) / WORDS_PER_SECOND * 1000) + SPEECH_PAUSE_MS)


def fits_the_screen(text: str) -> bool:
    rows = text.split("\n")
    return (
        len(rows) <= MAX_TEXT_LINES
        and all(row.strip() and len(row) <= MAX_LINE_CHARS for row in rows)
        # "So" is the Unicode category of emoji and other pictographs.
        and not any(unicodedata.category(character) in ("So", "Cs", "Co") for character in text)
    )


def grouped(value: int) -> str:
    return f"{value:,}"


def compact(value: int) -> str:
    return _scaled(value, ("", "K", "M", "B", "T"), separator="")


def spoken(value: int) -> str:
    """A number as the narrator says it: "2,431", "310 thousand", "3 million"."""
    if value < 10_000:
        return grouped(value)
    return _scaled(value, ("", "thousand", "million", "billion", "trillion"), separator=" ")


def _scaled(value: int, units: Sequence[str], separator: str) -> str:
    for power, unit in enumerate(units):
        scaled = value / 1000**power
        text = f"{scaled:.1f}".removesuffix(".0") if scaled < 10 and power else f"{scaled:.0f}"
        # 999,950 rounds to "1000" thousand, which reads as the next unit.
        if float(text) < 1000 or power == len(units) - 1:
            return f"{text}{separator}{unit}" if unit else text
    raise AssertionError("units is never empty")


def _headline(label: str, value: int, caption: str) -> Headline:
    return Headline(label=label, value=value, format="compact" if value >= COMPACT_FROM else "grouped", caption=caption)


def _series(unit: str, points: Sequence[SeriesPoint], highlight: ChartHighlight | None = None) -> Chart:
    chart = Chart(kind="series", unit=unit, points=[ChartPoint(label=p.label, value=p.value) for p in points])
    if highlight is not None:
        chart["highlight"] = highlight
    return chart


def _peak(points: Sequence[SeriesPoint]) -> int:
    return max(range(len(points)), key=lambda index: points[index].value)


def _total(points: Sequence[SeriesPoint]) -> int:
    return sum(point.value for point in points)


def _month_name(label: str) -> str:
    return MONTH_NAMES[MONTHS.index(label)]


def _week_start(label: str) -> str:
    month, day = label.split(" ")
    return f"{_month_name(month)} {day}"


def _ridge(stats: WrappedStats) -> Scene | None:
    weeks = stats.pageviews_weekly
    pageviews = _total(weeks)
    if ProductKey.WEB_ANALYTICS not in stats.products or not pageviews:
        return None
    peak = _peak(weeks)
    caption = f"pageviews from {compact(stats.visitors)} visitors" if stats.visitors else "pageviews this year"
    return Scene(
        type="ridge",
        product="web_analytics",
        headline=Headline(label="Web analytics", value=pageviews, format="compact", caption=caption),
        leadIn=line("We set off at the lake."),
        narration=[
            line("We start at dawn. This ridge is your\nyear, one peak for every week."),
            line(f"{spoken(pageviews)} pageviews, and the summit\nwas the week of {_week_start(weeks[peak].label)}."),
        ],
        chart=_series(
            "pageviews per week",
            weeks,
            ChartHighlight(index=peak, label=f"{weeks[peak].label} · {grouped(weeks[peak].value)}"),
        ),
    )


def _river(stats: WrappedStats) -> Scene | None:
    months = stats.active_people_monthly
    if ProductKey.PRODUCT_ANALYTICS not in stats.products or not _total(months):
        return None
    peak = _peak(months)
    best = months[peak].value
    month = _month_name(months[peak].label)
    return Scene(
        type="river",
        product="product_analytics",
        headline=_headline("Product analytics", best, "active people in your best month"),
        leadIn=line("Now we follow the river."),
        narration=[
            line("This river is the people who used\nyour product, month by month."),
            line(f"It ran widest in {month}, with\n{spoken(best)} active people."),
        ],
        chart=_series("active people per month", months, ChartHighlight(index=peak, label=f"Widest in {month}")),
    )


def _flags(stats: WrappedStats) -> Scene | None:
    evaluations = stats.flag_evaluations
    if ProductKey.FEATURE_FLAGS not in stats.products or not evaluations:
        return None
    return Scene(
        type="flags",
        product="feature_flags",
        headline=_headline("Feature flags", evaluations, "flag evaluations this year"),
        leadIn=line("Next, a meadow full of flags."),
        narration=[
            line("Every flag here stands for the\nfeature flags you checked."),
            line(f"That happened {spoken(evaluations)} times\nthis year."),
        ],
        chart=Chart(kind="ambient", intensity=1.0),
    )


def _dunes(stats: WrappedStats) -> Scene | None:
    channels = sorted(stats.channels, key=lambda channel: -channel.sessions)
    sessions = sum(channel.sessions for channel in channels)
    if ProductKey.WEB_ANALYTICS not in stats.products or not sessions:
        return None
    top = channels[:TOP_CHANNELS]
    items = [ChartShare(label=_channel_label(channel), share=_percent(channel.sessions, sessions)) for channel in top]
    rest = sessions - sum(channel.sessions for channel in top)
    if rest:
        items.append(ChartShare(label="Everything else", share=_percent(rest, sessions)))
    name = _channel_label(top[0])
    spoken_name = name.lower() if len(name) <= MAX_SPOKEN_CHANNEL_CHARS else "your top channel"
    source = "came straight to you" if name == DIRECT_CHANNEL else f"came from {spoken_name}"
    return Scene(
        type="dunes",
        product="channels",
        headline=Headline(label="Channels", value=items[0]["share"], format="percent", caption=source),
        leadIn=line("The path turns into desert."),
        narration=[
            line("Each dune is one way people\nfound their way to you."),
            line(f"{round(items[0]['share'])} percent of sessions\n{source}."),
        ],
        chart=Chart(kind="shares", items=items),
    )


def _channel_label(channel: ChannelSessions) -> str:
    return channel.channel or UNKNOWN_CHANNEL


def _percent(part: int, whole: int) -> float:
    return round(part / whole * 100, 1)


def _storm(stats: WrappedStats) -> Scene | None:
    exceptions = stats.exceptions
    if ProductKey.ERROR_TRACKING not in stats.products or not exceptions:
        return None
    return Scene(
        type="storm",
        product="error_tracking",
        headline=_headline("Error tracking", exceptions, "exceptions caught this year"),
        leadIn=line("Clouds gather over the hills."),
        narration=[
            line("Every flash of lightning is an\nexception that you caught."),
            line(f"{spoken(exceptions)} of them this year,\nand each one was recorded."),
        ],
        # A million exceptions is a full storm, and ten is a few flashes.
        chart=Chart(kind="ambient", intensity=round(min(1.0, math.log10(exceptions + 1) / 6), 2)),
    )


def _tide(stats: WrappedStats) -> Scene | None:
    months = stats.new_people_monthly
    people = _total(months)
    if ProductKey.PRODUCT_ANALYTICS not in stats.products or not people:
        return None
    last = MONTH_NAMES[stats.last_month - 1]
    span = f"from January to {last}" if stats.last_month > 1 else "in January"
    return Scene(
        type="tide",
        product="new_people",
        headline=_headline(
            "New people", people, f"new people, January to {last}" if stats.last_month > 1 else "new people in January"
        ),
        leadIn=line("At last, we reach the sea."),
        narration=[
            line("Each wave brings in people who\nmet your product for the first time."),
            line(f"{spoken(people)} new people arrived\n{span}."),
        ],
        chart=_series("new people per month", months),
    )


def _fireflies(stats: WrappedStats) -> Scene | None:
    months = stats.recordings_monthly
    recordings = _total(months)
    if ProductKey.SESSION_REPLAY not in stats.products or not recordings:
        return None
    return Scene(
        type="fireflies",
        product="session_replay",
        headline=_headline("Session replay", recordings, "sessions recorded this year"),
        leadIn=line("Dusk falls, and lights appear."),
        narration=[
            line("Every firefly is a session\nthat you recorded."),
            line(f"{spoken(recordings)} sessions lit up\nthe year."),
        ],
        chart=_series("recordings per month", months),
    )


def _aurora(stats: WrappedStats) -> Scene | None:
    months = stats.ai_generations_monthly
    generations = _total(months)
    if ProductKey.LLM_ANALYTICS not in stats.products or not generations:
        return None
    return Scene(
        type="aurora",
        product="llm_analytics",
        headline=_headline("LLM analytics", generations, "AI generations traced this year"),
        leadIn=line("The sky begins to glow."),
        narration=[
            line("These northern lights are the\nAI generations you traced."),
            line(f"{spoken(generations)} generations\ncrossed the sky this year."),
        ],
        chart=_series("generations per month", months),
    )


# The order the scenes play in.
_SCENES: tuple[Callable[[WrappedStats], Scene | None], ...] = (
    _ridge,
    _river,
    _flags,
    _dunes,
    _storm,
    _tide,
    _fireflies,
    _aurora,
)
