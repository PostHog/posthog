import re
import json
import hashlib
from datetime import datetime, timedelta
from typing import Any, cast

from django.core.cache import BaseCache, caches
from django.db import models
from django.utils import timezone

from posthog.hogql import ast
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.connection import Workload
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries, tags_context
from posthog.dataclasses import frozen
from posthog.errors import ExposedCHQueryError
from posthog.models import Team, User

from products.access_control.backend.facade.api import (
    get_restricted_properties_with_group_type_index_for_team,
    split_restricted_property_names,
)
from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.authorization.backend.facade.contracts import Subject
from products.exports.backend.facade.api import (
    EXPORT_WORKFLOW_TIMEOUT,
    ExportedAsset,
    create_export_asset_async,
    is_export_failure_final,
)
from products.session_replay.backend.facade import api as session_replay_api
from products.surveys.backend.models import Survey, SurveyMatchType

SNAPSHOT_WINDOW = timedelta(days=7)
# A snapshot expires with its recording, so it never shows a frame from a recording that retention has removed.
SHORTEST_RECORDING_RETENTION = timedelta(days=30)
# A visit inside this window still has its recording when it renders.
WIDE_SNAPSHOT_WINDOW = timedelta(days=28)
LONGEST_RECORDING = timedelta(days=1)
NO_SNAPSHOT_TTL = timedelta(minutes=10)
# Surveys with the same targeting share a snapshot, so a failed render is retried soon rather than blocking them all.
FAILED_RENDER_RETRY_AFTER = timedelta(minutes=5)
# Outlasts both fallback searches at HogQL's 60-second query limit, so a slow search keeps its claim to the end.
RENDER_CLAIM_TTL = timedelta(minutes=3)
# Each cold snapshot runs a ClickHouse query and a browser render. Callers choose the URL targeting, so a budget per
# team, not per target, bounds how many they can start.
COLD_SNAPSHOTS_PER_TEAM_PER_HOUR = 30
# The first pageview often fires before the recorder sends its first snapshot.
RECORDER_START_DELAY_SECONDS = 60
# The image exporter's own size caps. The viewport comes from ingested events, so a larger one is not rendered.
MAX_EXPORT_WIDTH = 4000
MAX_EXPORT_HEIGHT = 5000
PAINT_DELAY_SECONDS = 3
HEX_COLOR = re.compile(r"#[0-9a-f]{6}")


class SnapshotDevice(models.TextChoices):
    DESKTOP = "desktop", "Desktop"
    MOBILE = "mobile", "Mobile"


class SnapshotStatus(models.TextChoices):
    UNAVAILABLE = "unavailable", "unavailable"
    RENDERING = "rendering", "rendering"
    READY = "ready", "ready"


class SnapshotUnavailableReason(models.TextChoices):
    REPLAY_OFF = "replay_off", "replay_off"
    PAGE_URLS_RESTRICTED = "page_urls_restricted", "page_urls_restricted"
    RATE_LIMITED = "rate_limited", "rate_limited"
    NO_RECORDING = "no_recording", "no_recording"
    RENDER_FAILED = "render_failed", "render_failed"


@frozen
class ViewportWidths:
    min_width: int
    max_width: int


DEVICE_VIEWPORTS: dict[SnapshotDevice, ViewportWidths] = {
    SnapshotDevice.DESKTOP: ViewportWidths(min_width=1024, max_width=MAX_EXPORT_WIDTH),
    SnapshotDevice.MOBILE: ViewportWidths(min_width=1, max_width=767),
}


URL_MATCH_TEMPLATES: dict[SurveyMatchType, str] = {
    SurveyMatchType.REGEX: "match({url}, {value})",
    SurveyMatchType.NOT_REGEX: "not(match({url}, {value}))",
    SurveyMatchType.EXACT: "{url} = {value}",
    SurveyMatchType.IS_NOT: "{url} != {value}",
    SurveyMatchType.ICONTAINS: "positionCaseInsensitive({url}, {value}) > 0",
    SurveyMatchType.NOT_ICONTAINS: "positionCaseInsensitive({url}, {value}) = 0",
}


@frozen
class SnapshotMoment:
    session_id: str
    recording_started_at: datetime
    offset_seconds: int
    page_url: str
    viewport_width: int
    viewport_height: int


@frozen
class SiteStyle:
    background_color: str
    text_color: str
    button_color: str | None
    button_text_color: str | None
    button_border_radius: int | None


@frozen
class SiteSnapshot:
    status: SnapshotStatus
    exported_asset_id: int | None = None
    page_url: str | None = None
    viewport_width: int | None = None
    site_style: SiteStyle | None = None
    unavailable_reason: SnapshotUnavailableReason | None = None


def _unavailable(reason: SnapshotUnavailableReason) -> SiteSnapshot:
    return SiteSnapshot(status=SnapshotStatus.UNAVAILABLE, unavailable_reason=reason)


# The survey API stores urlMatchType unchecked, and some surveys hold legacy or malformed values.
def parse_url_match_type(value: Any) -> SurveyMatchType:
    try:
        return SurveyMatchType(value)
    except (ValueError, TypeError):
        return SurveyMatchType.ICONTAINS


@frozen
class UrlTarget:
    """The pages a survey shows on. An empty url means every page."""

    url: str
    match_type: SurveyMatchType

    @classmethod
    def of(cls, survey: Survey) -> "UrlTarget":
        conditions = survey.conditions or {}
        return cls(
            url=conditions.get("url") or "",
            match_type=parse_url_match_type(conditions.get("urlMatchType")),
        )


EVERY_PAGE = UrlTarget(url="", match_type=SurveyMatchType.ICONTAINS)


def _url_condition(target: UrlTarget, url_field: ast.Expr) -> ast.Expr:
    if not target.url:
        return ast.Constant(value=True)
    return parse_expr(
        URL_MATCH_TEMPLATES[target.match_type],
        placeholders={"url": url_field, "value": ast.Constant(value=target.url)},
    )


def find_snapshot_moment(
    team: Team, target: UrlTarget, device: SnapshotDevice, window: timedelta = SNAPSHOT_WINDOW
) -> SnapshotMoment | None:
    pageviews_since = timezone.now() - window
    viewport = DEVICE_VIEWPORTS[device]

    def matches(url: str, width: str, height: str) -> ast.Expr:
        return parse_expr(
            "{width} BETWEEN {min_width} AND {max_width} AND {height} BETWEEN 1 AND {max_height} AND {url_condition}",
            placeholders={
                "width": parse_expr(width),
                "height": parse_expr(height),
                "min_width": ast.Constant(value=viewport.min_width),
                "max_width": ast.Constant(value=viewport.max_width),
                "max_height": ast.Constant(value=MAX_EXPORT_HEIGHT),
                "url_condition": _url_condition(target, parse_expr(url)),
            },
        )

    # Every pageview of the sessions that have a matching one, so each match knows when its visitor moved on.
    matching_pageviews = parse_select(
        """
        SELECT session_id, timestamp, page_url, viewport_width, viewport_height
        FROM (
            SELECT
                e.$session_id AS session_id,
                e.timestamp AS timestamp,
                e.properties.$current_url AS page_url,
                toInt(e.properties.$viewport_width) AS viewport_width,
                toInt(e.properties.$viewport_height) AS viewport_height,
                leadInFrame(e.timestamp) OVER (
                    PARTITION BY e.$session_id, e.properties.$window_id ORDER BY e.timestamp ASC ROWS BETWEEN CURRENT ROW AND 1 FOLLOWING
                ) AS next_pageview_at
            FROM events AS e
            WHERE e.event = '$pageview'
                AND e.timestamp >= {pageviews_since}
                AND e.$session_id IN (
                    SELECT e.$session_id
                    FROM events AS e
                    WHERE e.event = '$pageview'
                        AND e.timestamp >= {pageviews_since}
                        AND e.$session_id != ''
                        AND {event_matches}
                )
        )
        WHERE {row_matches}
            AND (next_pageview_at <= timestamp OR next_pageview_at >= timestamp + toIntervalSecond({paint_delay}))
        """,
        placeholders={
            "pageviews_since": ast.Constant(value=pageviews_since),
            "paint_delay": ast.Constant(value=PAINT_DELAY_SECONDS),
            "event_matches": matches(
                "e.properties.$current_url",
                "toInt(e.properties.$viewport_width)",
                "toInt(e.properties.$viewport_height)",
            ),
            "row_matches": matches("page_url", "viewport_width", "viewport_height"),
        },
    )
    query = cast(
        ast.SelectQuery,
        parse_select(
            """
            SELECT
                r.session_id,
                r.started_at,
                least(
                    greatest(dateDiff('second', r.started_at, p.timestamp), 0) + {paint_delay},
                    dateDiff('second', r.started_at, r.ended_at)
                ) AS offset_seconds,
                p.page_url,
                p.viewport_width,
                p.viewport_height
            FROM {matching_pageviews} AS p
            INNER JOIN (
                SELECT
                    session_id,
                    min(min_first_timestamp) AS started_at,
                    max(max_last_timestamp) AS ended_at
                FROM raw_session_replay_events
                WHERE min_first_timestamp >= {recordings_since}
                    AND session_id IN (SELECT session_id FROM {matching_pageviews})
                GROUP BY session_id
                HAVING max(is_deleted) = 0
            ) AS r ON r.session_id = p.session_id
            WHERE p.timestamp >= r.started_at - toIntervalSecond({recorder_start_delay}) AND p.timestamp <= r.ended_at
            ORDER BY p.timestamp DESC
            LIMIT 1
            """,
            placeholders={
                "paint_delay": ast.Constant(value=PAINT_DELAY_SECONDS),
                "recorder_start_delay": ast.Constant(value=RECORDER_START_DELAY_SECONDS),
                "recordings_since": ast.Constant(value=pageviews_since - LONGEST_RECORDING),
                "matching_pageviews": matching_pageviews,
            },
        ),
    )
    with tags_context(product=Product.SURVEYS, feature=Feature.QUERY):
        tag_queries(name="survey_site_snapshot_moment")
        try:
            response = execute_hogql_query(
                query=query,
                team=team,
                query_type="survey_site_snapshot_moment",
                workload=Workload.ONLINE,
            )
        except ExposedCHQueryError:
            # A URL regex that ClickHouse cannot compile matches no page, since posthog-js may still accept it.
            return None
    if not response.results:
        return None
    session_id, recording_started_at, offset_seconds, page_url, viewport_width, viewport_height = response.results[0]
    return SnapshotMoment(
        session_id=session_id,
        recording_started_at=recording_started_at,
        offset_seconds=int(offset_seconds),
        page_url=page_url,
        viewport_width=viewport_width,
        viewport_height=viewport_height,
    )


def _recording_was_deleted(team: Team, session_id: str) -> bool:
    query = parse_select(
        """
        SELECT max(is_deleted)
        FROM raw_session_replay_events
        WHERE session_id = {session_id} AND min_first_timestamp >= {recordings_since}
        """,
        placeholders={
            "session_id": ast.Constant(value=session_id),
            # A cached snapshot can outlive its render by SNAPSHOT_WINDOW, and its recording can be as old as the
            # widest search, so the check reaches back over both.
            "recordings_since": ast.Constant(
                value=timezone.now() - SNAPSHOT_WINDOW - WIDE_SNAPSHOT_WINDOW - LONGEST_RECORDING
            ),
        },
    )
    with tags_context(product=Product.SURVEYS, feature=Feature.QUERY):
        tag_queries(name="survey_site_snapshot_recording_deleted")
        response = execute_hogql_query(
            query=query,
            team=team,
            query_type="survey_site_snapshot_recording_deleted",
            workload=Workload.ONLINE,
        )
    return bool(response.results and response.results[0][0])


def _snapshot_key(team: Team, target: UrlTarget, device: SnapshotDevice) -> str:
    targeting = {
        "team_id": team.id,
        "device": device.value,
        "url": target.url,
        # The match type is ignored without a URL, so it must not split the snapshots of surveys shown on every page.
        "url_match_type": target.match_type.value if target.url else None,
    }
    return hashlib.sha256(json.dumps(targeting, sort_keys=True).encode()).hexdigest()


def _may_view_recording(user_access_control: UserAccessControl, team: Team, session_id: str) -> bool:
    allowed = session_replay_api.recording_viewer_access(
        team.id,
        [session_id],
        Subject(user_id=user_access_control.user.pk)
        if isinstance(user_access_control.user, User) and user_access_control.user.pk is not None
        else None,
    ).get(session_id)
    if allowed is not None:
        return allowed
    return user_access_control.check_access_level_for_resource("session_recording", required_level="viewer")


def _cache() -> BaseCache:
    return caches["survey_site_snapshot"]


def _snapshot_asset_cache_key(team: Team, key: str) -> str:
    # The exports API returns export_context to anyone who can view the recording, and the key can be checked
    # against guessed URL targeting, so it is kept out of the export.
    return _snapshot_cache_key("asset", team, key)


def _denied_cache_key(team: Team, user: User, key: str) -> str:
    # Without it, a user who cannot view the newest recording would spend the team's cold budget on every request.
    return _snapshot_cache_key(f"denied_{user.id}", team, key)


def _snapshot_cache_key(kind: str, team: Team, key: str) -> str:
    return f"survey_site_snapshot_{kind}:{team.id}:{key}"


def _may_see_page_urls(user: User, team: Team) -> bool:
    restrictions = get_restricted_properties_with_group_type_index_for_team(user=user, team_id=team.id)
    return "$current_url" not in split_restricted_property_names(restrictions).event


def _may_render_again(asset: ExportedAsset) -> bool:
    if asset.has_content:
        return False
    failed = bool(asset.exception) and is_export_failure_final(
        exception_type=asset.exception_type, failure_type=asset.failure_type
    )
    retry_after = FAILED_RENDER_RETRY_AFTER if failed else EXPORT_WORKFLOW_TIMEOUT
    return asset.created_at < timezone.now() - retry_after


def _page_url_cache_key(asset: ExportedAsset) -> str:
    # The exports API returns export_context to anyone who can view the recording, so the page URL, an event
    # property that can be restricted, is kept out of it.
    return f"survey_site_snapshot_page_url:{asset.team_id}:{asset.id}"


def _color(value: object) -> str | None:
    return value if isinstance(value, str) and HEX_COLOR.fullmatch(value) else None


def _site_style_of(export_context: dict) -> SiteStyle | None:
    style = export_context.get("site_style")
    if not isinstance(style, dict):
        return None
    background_color, text_color = _color(style.get("background_color")), _color(style.get("text_color"))
    if background_color is None or text_color is None:
        return None
    button_color, button_text_color = _color(style.get("button_color")), _color(style.get("button_text_color"))
    radius = style.get("button_border_radius")
    if button_color is None or button_text_color is None or type(radius) is not int:
        button_color = button_text_color = radius = None
    return SiteStyle(
        background_color=background_color,
        text_color=text_color,
        button_color=button_color,
        button_text_color=button_text_color,
        button_border_radius=radius,
    )


def _snapshot_of(asset: ExportedAsset) -> SiteSnapshot:
    if asset.exception and is_export_failure_final(
        exception_type=asset.exception_type, failure_type=asset.failure_type
    ):
        return _unavailable(SnapshotUnavailableReason.RENDER_FAILED)
    export_context = asset.export_context or {}
    return SiteSnapshot(
        status=SnapshotStatus.READY if asset.has_content else SnapshotStatus.RENDERING,
        exported_asset_id=asset.id,
        page_url=_cache().get(_page_url_cache_key(asset)),
        viewport_width=export_context["width"],
        site_style=_site_style_of(export_context),
    )


def get_site_snapshot(
    team: Team, survey: Survey, device: SnapshotDevice, user: User, target: UrlTarget | None = None
) -> SiteSnapshot:
    """`target` overrides the survey's saved URL targeting, for an editor with unsaved changes."""
    user_access_control = UserAccessControl(user, team)
    if not team.session_recording_opt_in:
        return _unavailable(SnapshotUnavailableReason.REPLAY_OFF)
    if not _may_see_page_urls(user, team):
        return _unavailable(SnapshotUnavailableReason.PAGE_URLS_RESTRICTED)

    target = target or UrlTarget.of(survey)
    if target.url:
        snapshot = _pages_snapshot(team, target, (SNAPSHOT_WINDOW,), device, user, user_access_control)
        if snapshot.unavailable_reason not in (
            SnapshotUnavailableReason.NO_RECORDING,
            SnapshotUnavailableReason.RATE_LIMITED,
        ):
            return snapshot
    # A site's colors rarely differ between its pages, so any page, or an older visit, beats no suggestion. The
    # site-wide snapshot has its own cache key, so URL targets without a visit share one search and one render, and
    # a cached one still serves them after the team's cold budget is spent.
    return _pages_snapshot(team, EVERY_PAGE, (SNAPSHOT_WINDOW, WIDE_SNAPSHOT_WINDOW), device, user, user_access_control)


def _pages_snapshot(
    team: Team,
    target: UrlTarget,
    windows: tuple[timedelta, ...],
    device: SnapshotDevice,
    user: User,
    user_access_control: UserAccessControl,
) -> SiteSnapshot:
    key = _snapshot_key(team, target, device)
    cached = ExportedAsset.objects.filter(
        id=_cache().get(_snapshot_asset_cache_key(team, key)),
        team_id=team.id,
        export_format=ExportedAsset.ExportFormat.PNG,
        export_context__read_site_style=True,
        is_system=True,
        created_at__gte=timezone.now() - SNAPSHOT_WINDOW,
    ).first()
    if cached is not None:
        session_id = (cached.export_context or {})["session_recording_id"]
        if (
            _may_view_recording(user_access_control, team, session_id)
            and not _may_render_again(cached)
            and not _recording_was_deleted(team, session_id)
        ):
            return _snapshot_of(cached)

    no_snapshot_key = _snapshot_cache_key("none", team, key)
    if _cache().get(no_snapshot_key) or _cache().get(_denied_cache_key(team, user, key)):
        return _unavailable(SnapshotUnavailableReason.NO_RECORDING)
    render_claim_key = _snapshot_cache_key("claim", team, key)
    if not _cache().add(render_claim_key, True, timeout=RENDER_CLAIM_TTL.total_seconds()):
        return SiteSnapshot(status=SnapshotStatus.RENDERING)
    try:
        return _start_snapshot(team, target, windows, device, user, user_access_control, key, no_snapshot_key)
    finally:
        _cache().delete(render_claim_key)


def _spend_cold_snapshot_budget(team: Team) -> bool:
    key = _snapshot_cache_key("cold", team, timezone.now().strftime("%Y%m%d%H"))
    _cache().add(key, 0, timeout=timedelta(hours=1).total_seconds())
    return _cache().incr(key) <= COLD_SNAPSHOTS_PER_TEAM_PER_HOUR


def _start_snapshot(
    team: Team,
    target: UrlTarget,
    windows: tuple[timedelta, ...],
    device: SnapshotDevice,
    user: User,
    user_access_control: UserAccessControl,
    key: str,
    no_snapshot_key: str,
) -> SiteSnapshot:
    if not _spend_cold_snapshot_budget(team):
        return _unavailable(SnapshotUnavailableReason.RATE_LIMITED)
    moment = next(filter(None, (find_snapshot_moment(team, target, device, window) for window in windows)), None)
    if moment is None:
        _cache().set(no_snapshot_key, True, timeout=NO_SNAPSHOT_TTL.total_seconds())
        return _unavailable(SnapshotUnavailableReason.NO_RECORDING)
    if not _may_view_recording(user_access_control, team, moment.session_id):
        _cache().set(_denied_cache_key(team, user, key), True, timeout=NO_SNAPSHOT_TTL.total_seconds())
        # The same answer as no recording, so a caller probing URL targets cannot learn which recordings exist.
        return _unavailable(SnapshotUnavailableReason.NO_RECORDING)
    now = timezone.now()
    # The exporter rounds an expiry up to the next UTC midnight, which can add up to a day.
    last_safe_expiry = moment.recording_started_at + SHORTEST_RECORDING_RETENTION - timedelta(days=1)
    expires_at = min(now + SNAPSHOT_WINDOW, last_safe_expiry)
    asset = create_export_asset_async(
        team=team,
        created_by=user,
        export_format=ExportedAsset.ExportFormat.PNG,
        export_context={
            "session_recording_id": moment.session_id,
            "timestamp": moment.offset_seconds,
            "width": moment.viewport_width,
            "height": moment.viewport_height,
            "read_site_style": True,
        },
        expires_after=expires_at,
        is_system=True,
    )
    lifetime_seconds = (expires_at - now).total_seconds()
    _cache().set(_page_url_cache_key(asset), moment.page_url, timeout=lifetime_seconds)
    _cache().set(_snapshot_asset_cache_key(team, key), asset.id, timeout=lifetime_seconds)
    return _snapshot_of(asset)
