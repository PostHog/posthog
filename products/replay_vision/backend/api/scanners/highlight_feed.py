"""The highlight feed's serializers and its viewset actions."""

from datetime import timedelta
from typing import Any, cast
from uuid import UUID

from django.db import models
from django.db.models import Exists, OuterRef
from django.utils import timezone

from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.models.tag import tagify
from posthog.models.user import User
from posthog.rate_limit import (
    ReplayVisionHighlightFeedBurstRateThrottle,
    ReplayVisionHighlightFeedImpressionsRateThrottle,
    ReplayVisionHighlightFeedSustainedRateThrottle,
)

from products.authorization.backend.facade.enums import Action, ResourceType
from products.replay_vision.backend.api.filters import split_csv, validate_csv_choices
from products.replay_vision.backend.api.observations import ReplayObservationSerializer
from products.replay_vision.backend.highlight_feed import HIGHLIGHT_FEED_MIN_ITEMS
from products.replay_vision.backend.highlight_feed_impressions import feed_impression_counts, record_feed_impressions
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ReplayObservation,
    hydrate_for_serialization,
)
from products.replay_vision.backend.models.replay_observation_feed_dismissal import ReplayObservationFeedDismissal
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerType
from products.replay_vision.backend.scanner_access import (
    accessible_observations,
    readable_observation_scanner_ids,
    scanners_for_reading_observations,
)
from products.replay_vision.backend.search import parse_date_bound
from products.replay_vision.backend.watch_rank import (
    ISSUE_CATEGORIES,
    feed_window,
    rank_highlight_feed_by_embedding,
    select_embedding_filler,
    select_embedding_picks,
    views_by,
)

from . import viewset_base

HIGHLIGHT_FEED_DEFAULT_LIMIT = 20

HIGHLIGHT_FEED_MAX_LIMIT = 50

HIGHLIGHT_FEED_DEFAULT_DATE_FROM = "-7d"

# The `date_from` values the feed stores builds for, by window in days.
HIGHLIGHT_FEED_PRESETS = {"-24h": 1, "-1d": 1, "-7d": 7, "-30d": 30, "-90d": 90}

# Widest window one request may rank.
HIGHLIGHT_FEED_MAX_WINDOW_DAYS = 90

# The most picks one load ranks, and the furthest `offset` may reach.
HIGHLIGHT_FEED_CANDIDATE_CAP = 1000

HIGHLIGHT_FEED_IMPRESSIONS_MAX_IDS = 100


class HighlightFeedCategory(models.TextChoices):
    FAILURE = "failure"
    STRUGGLE = "struggle"
    REVENUE = "revenue"


class HighlightFeedReason(models.TextChoices):
    EMBEDDING_PICK = "embedding_pick"
    UNVIEWED_RECENT = "unviewed_recent"
    RECENT = "recent"


class HighlightFeedQuerySerializer(serializers.Serializer):
    """Query parameters of GET /vision/scanners/highlight_feed/."""

    date_from = serializers.CharField(
        required=False,
        default=HIGHLIGHT_FEED_DEFAULT_DATE_FROM,
        help_text=(
            "Only observations created at or after this time. Accepts ISO 8601, a relative date like `-7d`, "
            "or `now`; values without an explicit offset are interpreted in the project's timezone. The window "
            f"between `date_from` and `date_to` may span at most {HIGHLIGHT_FEED_MAX_WINDOW_DAYS} days."
        ),
    )
    date_to = serializers.CharField(
        required=False,
        help_text=(
            "Only observations created at or before this time. Same formats as `date_from`; omit it to "
            "query through the current time."
        ),
    )
    scanner_ids = serializers.CharField(
        required=False,
        help_text="Comma-separated scanner UUIDs to restrict the feed to. Defaults to every scanner you can read.",
    )
    scanner_type = serializers.ChoiceField(
        required=False,
        choices=ScannerType.choices,
        help_text="Restrict the feed to observations from scanners of this type.",
    )
    tags = serializers.CharField(
        required=False,
        help_text=(
            "Comma-separated scanner tags to restrict the feed to. A team with many scanners uses these to "
            "follow one area without naming every scanner in it."
        ),
    )
    created_by = serializers.CharField(
        required=False,
        help_text="Comma-separated user IDs. Restrict the feed to observations from scanners those users created.",
    )
    categories = serializers.CharField(
        required=False,
        help_text=(
            "Comma-separated kinds of moment to include: `failure` (errors, failed requests, dead ends), `struggle` "
            "(repeated attempts, rage clicks, abandoned forms), `revenue` (failed payments, cancellations, usage "
            "limits). Defaults to all three. A pick keeps its rank within its scanner, so leaving a kind out drops "
            "its sessions without promoting weaker ones."
        ),
    )
    limit = serializers.IntegerField(
        required=False,
        default=HIGHLIGHT_FEED_DEFAULT_LIMIT,
        min_value=1,
        max_value=HIGHLIGHT_FEED_MAX_LIMIT,
        help_text=(
            f"Ceiling on feed items to return per page, at most {HIGHLIGHT_FEED_MAX_LIMIT}. A page routinely "
            "returns fewer: a window is not padded to this number with clips that carry no finding."
        ),
    )
    offset = serializers.IntegerField(
        required=False,
        default=0,
        min_value=0,
        max_value=HIGHLIGHT_FEED_CANDIDATE_CAP,
        help_text="How many ranked items to skip. Send `as_of` with every page after the first.",
    )
    as_of = serializers.DateTimeField(
        required=False,
        help_text=(
            "The time the first page loaded. Later pages rank as of that time: observations, views, "
            "dismissals and impressions after it are ignored, so pages do not shift under a reader who scrolls."
        ),
    )

    def validate_tags(self, value: str) -> list[str]:
        return [tagify(tag) for tag in split_csv(value)]

    def validate_categories(self, value: str) -> list[str] | None:
        categories = set(validate_csv_choices(value, frozenset(ISSUE_CATEGORIES), "categories"))
        if not categories:
            raise serializers.ValidationError("Include at least one category.")
        # Every category is the unfiltered feed, so both spellings read alike.
        return None if categories == set(ISSUE_CATEGORIES) else sorted(categories)

    def validate_scanner_ids(self, value: str) -> list[UUID]:
        raw_ids = split_csv(value)
        if not raw_ids:
            raise serializers.ValidationError("At least one scanner id is required when the filter is set.")
        try:
            return [UUID(raw_id) for raw_id in raw_ids]
        except ValueError:
            raise serializers.ValidationError("Scanner ids must be UUIDs.")

    def validate_created_by(self, value: str) -> list[int]:
        raw_ids = split_csv(value)
        if not raw_ids:
            raise serializers.ValidationError("At least one user id is required when the filter is set.")
        if any(not raw_id.isdecimal() for raw_id in raw_ids):
            raise serializers.ValidationError("User ids must be integers.")
        return [int(raw_id) for raw_id in raw_ids]


class HighlightFeedReasonSerializer(serializers.Serializer):
    """Machine-readable reason an observation made the feed; the frontend renders the copy."""

    kind = serializers.ChoiceField(
        choices=HighlightFeedReason.choices,
        help_text=(
            "Why the observation is in the feed: `embedding_pick` (the session reads like a failure, struggle, "
            "or revenue moment and ranks in its scanner's top fifth), "
            "`unviewed_recent` (new to you), `recent` (nothing special, newest available)."
        ),
    )
    watch_category = serializers.ChoiceField(
        choices=HighlightFeedCategory.choices,
        required=False,
        help_text="What the session reads like, for `embedding_pick`.",
    )
    similar_count = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text=(
            "Other sessions from the same scanner in the window that describe nearly the same thing, for "
            "`embedding_pick`. The feed shows one session per group."
        ),
    )
    affected_people = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text=(
            "Distinct people across the session's feed group in the window, for `embedding_pick`. A finding "
            "that reached more people ranks higher."
        ),
    )


class HighlightFeedItemSerializer(serializers.Serializer):
    """One feed entry: the observation plus why it ranked."""

    observation = ReplayObservationSerializer(help_text="The observation, in the standard shape.")
    reason = HighlightFeedReasonSerializer(help_text="Why this observation made the feed.")


class HighlightFeedResponseSerializer(serializers.Serializer):
    """Response of GET /vision/scanners/highlight_feed/."""

    results = HighlightFeedItemSerializer(
        many=True,
        help_text=(
            "Succeeded observations in the window worth watching, most interesting first, each carrying the "
            "reason it ranked. Every observation that carries a finding is returned; observations that carry "
            "none (`unviewed_recent`, `recent`) are returned only to pad a near-empty feed to three items, "
            "so a quiet window answers with a handful of rows rather than a full page of newest clips."
        ),
    )
    has_more = serializers.BooleanField(
        help_text="Whether a later page holds more ranked items. Request it with `offset` set past this page.",
    )
    as_of = serializers.DateTimeField(
        help_text="The time this feed ranks as of. Send it back with later pages.",
    )


class HighlightFeedImpressionsSerializer(serializers.Serializer):
    """Body of POST /vision/scanners/highlight_feed_impressions/."""

    feed_load_id = serializers.UUIDField(
        help_text="The client's id for the feed load that showed these cards. One load counts each card once.",
    )
    observation_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=HIGHLIGHT_FEED_IMPRESSIONS_MAX_IDS,
        help_text=(
            f"Observations the calling user saw in the Highlights feed, at most {HIGHLIGHT_FEED_IMPRESSIONS_MAX_IDS}. "
            "Ids the user cannot read are ignored."
        ),
    )


class HighlightFeedMixin(viewset_base.ScannerViewSetBase):
    """Highlight feed actions of the scanners viewset."""

    @extend_schema(
        parameters=[HighlightFeedQuerySerializer],
        responses={200: HighlightFeedResponseSerializer},
    )
    @action(
        detail=False,
        methods=["get"],
        pagination_class=None,
        required_scopes=["replay_scanner:read", "session_recording:read"],
        throttle_classes=[ReplayVisionHighlightFeedBurstRateThrottle, ReplayVisionHighlightFeedSustainedRateThrottle],
    )
    def highlight_feed(self, request: Request, **kwargs: Any) -> Response:
        """Succeeded observations in the window worth watching, ranked for the Highlights tab."""
        query = HighlightFeedQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        params = query.validated_data
        # Observations expose recording-derived output, so reading them requires session_recording read.
        if not viewset_base.can_access_resource(self, ResourceType.SESSION_RECORDING, Action.VIEW):
            raise PermissionDenied("Reading replay observations requires session_recording read access.")
        as_of = params.get("as_of") or timezone.now()
        try:
            # Relative bounds resolve against `as_of`, so every page of one load reads the same window.
            date_from = parse_date_bound(params["date_from"], self.team.timezone_info, end_of_range=False, now=as_of)
            date_to = (
                parse_date_bound(params["date_to"], self.team.timezone_info, end_of_range=True, now=as_of)
                if params.get("date_to")
                else None
            )
        except ValueError as e:
            raise ValidationError(str(e))
        window_end = min(date_to, as_of) if date_to is not None else as_of
        if window_end - date_from > timedelta(days=HIGHLIGHT_FEED_MAX_WINDOW_DAYS):
            raise ValidationError(
                f"The window between date_from and date_to may span at most {HIGHLIGHT_FEED_MAX_WINDOW_DAYS} days."
            )
        # Scanner RBAC plus current experiment targeting; unreadable ids drop out silently so the
        # response never confirms which of the requested scanners exist.
        allowed_ids = readable_observation_scanner_ids(self.user_access_control, self.team_id)
        if params.get("scanner_ids"):
            requested = set(params["scanner_ids"])
            allowed_ids = [scanner_id for scanner_id in allowed_ids if scanner_id in requested]
        if params.get("tags"):
            # Narrow by tag through the scanner rows rather than the observations: a snapshot records the
            # scanner's config at scan time, not its tags, and a retag should take effect immediately.
            tagged_ids = set(
                ReplayScanner.objects.filter(
                    team_id=self.team_id, id__in=allowed_ids, tagged_items__tag__name__in=params["tags"]
                )
                .distinct()
                .values_list("id", flat=True)
            )
            allowed_ids = [scanner_id for scanner_id in allowed_ids if scanner_id in tagged_ids]
        if params.get("created_by"):
            created_ids = set(
                ReplayScanner.objects.filter(
                    team_id=self.team_id, id__in=allowed_ids, created_by_id__in=params["created_by"]
                ).values_list("id", flat=True)
            )
            allowed_ids = [scanner_id for scanner_id in allowed_ids if scanner_id in created_ids]
        if params.get("scanner_type"):
            typed_ids = set(
                scanners_for_reading_observations(self.team_id)
                .filter(id__in=allowed_ids, scanner_type=params["scanner_type"])
                .values_list("id", flat=True)
            )
            allowed_ids = [scanner_id for scanner_id in allowed_ids if scanner_id in typed_ids]
        viewer_id = cast(User, request.user).id
        # Before ranking, so a row the viewer marked not useful never takes a slot.
        # Views and dismissals after `as_of` wait for the next load, so later pages of this one do not shift.
        dismissed_ids = list(
            ReplayObservationFeedDismissal.objects.filter(user_id=viewer_id, created_at__lte=as_of).values_list(
                "observation_id", flat=True
            )
        )
        viewed = Exists(views_by(viewer_id, as_of).filter(observation_id=OuterRef("id")))
        categories = params.get("categories") or ISSUE_CATEGORIES
        candidate_rows = select_embedding_picks(
            feed_window(
                self.team_id,
                date_from,
                window_end,
                as_of,
                None if date_to is not None else HIGHLIGHT_FEED_PRESETS.get(params["date_from"]),
            ),
            allowed_ids,
            viewer_id,
            self.user_access_control,
            self.team_id,
            HIGHLIGHT_FEED_CANDIDATE_CAP,
            categories,
            dismissed_ids,
        )
        # Picks in one feed group collapse into one card, so the floor counts groups.
        pick_roots = {row["watch_group_root"] for row in candidate_rows}
        if len(pick_roots) < HIGHLIGHT_FEED_MIN_ITEMS:
            walkable = ReplayObservation.objects.filter(
                team_id=self.team_id,
                status=ObservationStatus.SUCCEEDED,
                created_at__gte=date_from,
                created_at__lte=window_end,
                completed_at__lte=as_of,
            ).exclude(id__in=dismissed_ids)
            # Padding must not bring back a session the viewer hid by its category.
            hidden = [category for category in ISSUE_CATEGORIES if category not in categories]
            candidate_rows += select_embedding_filler(
                walkable, allowed_ids, viewed, self.user_access_control, self.team_id, pick_roots, hidden
            )
        page_end = params["offset"] + params["limit"]
        impressions = feed_impression_counts(
            team_id=self.team_id,
            user_id=viewer_id,
            observation_ids=[row["id"] for row in candidate_rows],
            as_of=as_of,
        )
        for row in candidate_rows:
            row["feed_impressions"] = impressions.get(row["id"], 0)
        ranked = rank_highlight_feed_by_embedding(candidate_rows)
        has_more = len(ranked) > page_end
        ranked = ranked[params["offset"] : page_end]
        reasons_by_id = {entry.observation_id: entry.reason for entry in ranked}
        rows = {
            row.id: row
            for row in hydrate_for_serialization(
                # Re-checks experiment access on the page's rows, because a later page can be served from picks
                # cached before the viewer lost access. team_id keeps the re-fetch fail-closed on its own.
                accessible_observations(
                    self.user_access_control,
                    self.team_id,
                    ReplayObservation.objects.filter(team_id=self.team_id, id__in=list(reasons_by_id)),
                ),
                viewer_id=request.user.id,
            )
        }
        # A row deleted between the ranking query and this re-fetch just drops out, so `limit` is a
        # soft ceiling rather than a guarantee — harmless for a feed, not worth a retry loop.
        results = [
            {
                "observation": ReplayObservationSerializer(rows[entry.observation_id]).data,
                "reason": entry.reason,
            }
            for entry in ranked
            if entry.observation_id in rows
        ]
        return Response(
            {
                "results": results,
                "has_more": has_more,
                "as_of": as_of,
            }
        )

    @extend_schema(request=HighlightFeedImpressionsSerializer, responses={204: None})
    @action(
        detail=False,
        methods=["post"],
        pagination_class=None,
        # Per-user state, like an observation's `viewed`, so read scope is enough.
        required_scopes=["replay_scanner:read", "session_recording:read"],
        throttle_classes=[ReplayVisionHighlightFeedImpressionsRateThrottle],
    )
    def highlight_feed_impressions(self, request: Request, **kwargs: Any) -> Response:
        """Record that the calling user saw these cards in the Highlights feed, so the feed ranks them lower next time."""
        body = HighlightFeedImpressionsSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        if not viewset_base.can_access_resource(self, ResourceType.SESSION_RECORDING, Action.VIEW):
            raise PermissionDenied("Reading replay observations requires session_recording read access.")
        readable = accessible_observations(
            self.user_access_control,
            self.team_id,
            ReplayObservation.objects.filter(
                team_id=self.team_id,
                scanner_id__in=readable_observation_scanner_ids(self.user_access_control, self.team_id),
                id__in=body.validated_data["observation_ids"],
            ),
        )
        record_feed_impressions(
            team_id=self.team_id,
            user_id=cast(User, request.user).id,
            observation_ids=list(readable.values_list("id", flat=True)),
            feed_load_id=body.validated_data["feed_load_id"],
        )
        return Response(status=status.HTTP_204_NO_CONTENT)
