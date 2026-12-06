import json
import uuid
from collections.abc import Collection
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from django.contrib.postgres.fields import ArrayField
from django.db import models, transaction
from django.db.models import QuerySet
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone

from dateutil.rrule import DAILY, rrule

from posthog.migration_helpers import deprecate_field
from posthog.models.file_system.constants import DEFAULT_SURFACE
from posthog.models.file_system.file_system_mixin import FileSystemSyncMixin
from posthog.models.file_system.file_system_representation import FileSystemRepresentation
from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import RootTeamMixin, UUIDModel, UUIDTModel
from posthog.storage.hypercache import HyperCache

from products.surveys.backend.members_only.decisions import Anonymity as MembersOnlyAnonymity

# we have seen users accidentally set a huge value for iteration count
# and cause performance issues, so we are extra careful with this value
# NB this is enforced in the UI too
MAX_ITERATION_COUNT = 500
MAX_ITERATION_FREQUENCY_DAYS = 365

if TYPE_CHECKING:
    from posthog.models.team import Team


class SurveyMatchType(models.TextChoices):
    REGEX = "regex", "regex"
    NOT_REGEX = "not_regex", "not_regex"
    EXACT = "exact", "exact"
    IS_NOT = "is_not", "is_not"
    ICONTAINS = "icontains", "icontains"
    NOT_ICONTAINS = "not_icontains", "not_icontains"


class Survey(FileSystemSyncMixin, RootTeamMixin, UUIDTModel):
    class SurveyType(models.TextChoices):
        POPOVER = "popover", "popover"
        WIDGET = "widget", "widget"
        EXTERNAL_SURVEY = "external_survey", "external survey"
        API = "api", "api"

    class SurveySamplingIntervalType(models.TextChoices):
        DAY = "day", "day"
        WEEK = "week", "week"
        MONTH = "month", "month"

    class Schedule(models.TextChoices):
        ONCE = "once", "once"
        RECURRING = "recurring", "recurring"
        ALWAYS = "always", "always"

    class Meta:
        db_table = "posthog_survey"
        constraints = [models.UniqueConstraint(fields=["team", "name"], name="unique survey name for team")]

    team = models.ForeignKey(
        "posthog.Team",
        on_delete=models.CASCADE,
        related_name="surveys",
        related_query_name="survey",
    )
    name = models.CharField(max_length=400)
    description = models.TextField(blank=True)
    linked_flag = models.ForeignKey(
        "feature_flags.FeatureFlag",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="surveys_linked_flag",
        related_query_name="survey_linked_flag",
    )
    targeting_flag = models.ForeignKey(
        "feature_flags.FeatureFlag",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="surveys_targeting_flag",
        related_query_name="survey_targeting_flag",
    )
    linked_insight = models.ForeignKey(
        "product_analytics.Insight",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="surveys_linked_insight",
        related_query_name="survey_linked_insight",
        db_index=True,
        db_constraint=True,
    )
    internal_targeting_flag = models.ForeignKey(
        "feature_flags.FeatureFlag",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="surveys_internal_targeting_flag",
        related_query_name="survey_internal_targeting_flag",
    )
    internal_response_sampling_flag = models.ForeignKey(
        "feature_flags.FeatureFlag",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="surveys_internal_response_sampling_flag",
        related_query_name="surveys_internal_response_sampling_flag",
    )
    type = models.CharField(max_length=40, choices=SurveyType)
    conditions = models.JSONField(blank=True, null=True)
    questions = models.JSONField(
        blank=True,
        null=True,
        help_text="""
        The `array` of questions included in the survey. Each question must conform to one of the defined question types: Basic, Link, Rating, or Multiple Choice.

        Basic (open-ended question)
        - `id`: The question ID
        - `type`: `open`
        - `question`: The text of the question.
        - `description`: Optional description of the question.
        - `descriptionContentType`: Content type of the description (`html` or `text`).
        - `optional`: Whether the question is optional (`boolean`).
        - `buttonText`: Text displayed on the submit button.
        - `branching`: Branching logic for the question. See branching types below for details.

        Link (a question with a link)
        - `id`: The question ID
        - `type`: `link`
        - `question`: The text of the question.
        - `description`: Optional description of the question.
        - `descriptionContentType`: Content type of the description (`html` or `text`).
        - `optional`: Whether the question is optional (`boolean`).
        - `buttonText`: Text displayed on the submit button.
        - `link`: The URL associated with the question.
        - `branching`: Branching logic for the question. See branching types below for details.

        Rating (a question with a rating scale)
        - `id`: The question ID
        - `type`: `rating`
        - `question`: The text of the question.
        - `description`: Optional description of the question.
        - `descriptionContentType`: Content type of the description (`html` or `text`).
        - `optional`: Whether the question is optional (`boolean`).
        - `buttonText`: Text displayed on the submit button.
        - `display`: Display style of the rating (`number` or `emoji`).
        - `scale`: The scale of the rating (`number`).
        - `lowerBoundLabel`: Label for the lower bound of the scale.
        - `upperBoundLabel`: Label for the upper bound of the scale.
        - `isNpsQuestion`: Whether the question is an NPS rating.
        - `branching`: Branching logic for the question. See branching types below for details.

        Multiple choice
        - `id`: The question ID
        - `type`: `single_choice` or `multiple_choice`
        - `question`: The text of the question.
        - `description`: Optional description of the question.
        - `descriptionContentType`: Content type of the description (`html` or `text`).
        - `optional`: Whether the question is optional (`boolean`).
        - `buttonText`: Text displayed on the submit button.
        - `choices`: An array of choices for the question.
        - `shuffleOptions`: Whether to shuffle the order of the choices (`boolean`).
        - `hasOpenChoice`: Whether the question allows an open-ended response (`boolean`).
        - `branching`: Branching logic for the question. See branching types below for details.

        Branching logic can be one of the following types:

        Next question: Proceeds to the next question
        ```json
        {
            "type": "next_question"
        }
        ```

        End: Ends the survey, optionally displaying a confirmation message.
        ```json
        {
            "type": "end"
        }
        ```

        Response-based: Branches based on the response values. Available for the `rating` and `single_choice` question types.
        ```json
        {
            "type": "response_based",
            "responseValues": {
                "responseKey": "value"
            }
        }
        ```

        Specific question: Proceeds to a specific question by index.
        ```json
        {
            "type": "specific_question",
            "index": 2
        }
        ```

        Translations: Each question can include inline translations.
        - `translations`: Object mapping language codes to translated fields.
        - Language codes: Canonical BCP-47-ish strings (e.g., "es", "es-MX", "zh-CN"). Aliases like "english" or "default" are rejected. The survey's `base_language` (default "en") declares the language of the untranslated text and cannot also appear as a translation key.
        - Translatable fields: `question`, `description`, `buttonText`, `choices`, `lowerBoundLabel`, `upperBoundLabel`, `link`

        Example with translations:
        ```json
        {
            "id": "uuid",
            "type": "rating",
            "question": "How satisfied are you?",
            "lowerBoundLabel": "Not satisfied",
            "upperBoundLabel": "Very satisfied",
            "translations": {
                "es": {
                    "question": "¿Qué tan satisfecho estás?",
                    "lowerBoundLabel": "No satisfecho",
                    "upperBoundLabel": "Muy satisfecho"
                },
                "fr": {
                    "question": "Dans quelle mesure êtes-vous satisfait?"
                }
            }
        }
        ```
        """,
    )
    appearance = models.JSONField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        "posthog.User",
        on_delete=models.SET_NULL,
        related_name="surveys",
        related_query_name="survey",
        null=True,
    )
    start_date = models.DateTimeField(null=True)
    end_date = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(auto_now=True)
    archived = models.BooleanField(default=False)
    # It's not a strict limit as it's enforced in a periodic task
    responses_limit = models.PositiveIntegerField(null=True)

    response_sampling_start_date = models.DateTimeField(null=True, blank=True)
    response_sampling_interval_type = models.CharField(
        null=True,
        blank=True,
        max_length=6,
        choices=SurveySamplingIntervalType,
        default=SurveySamplingIntervalType.WEEK,
    )
    response_sampling_interval = models.PositiveIntegerField(null=True, blank=True)
    # Upper limit of responses that should be accepted in a given response sampling interval.
    response_sampling_limit = models.PositiveIntegerField(null=True, blank=True)
    # { 'daily_limits' : [{'date': <Date> , 'limit': <number of expected responses by this day>'}]
    response_sampling_daily_limits = models.JSONField(null=True, blank=True)

    iteration_count = models.PositiveIntegerField(null=True)
    iteration_frequency_days = models.PositiveIntegerField(null=True)
    iteration_start_dates = ArrayField(
        base_field=models.DateTimeField(null=True),
        blank=True,
        default=None,
        null=True,
        size=None,
    )
    current_iteration = models.PositiveIntegerField(null=True)
    current_iteration_start_date = models.DateTimeField(null=True)
    repeat_until_stopped = models.BooleanField(
        default=False,
        null=True,
        help_text=(
            "For a recurring schedule, keep repeating every iteration_frequency_days until the survey is stopped. "
            "When true, iteration_count is ignored and the survey never closes on its own after a final repeat."
        ),
    )
    schedule = models.CharField(
        max_length=40,
        choices=Schedule,
        default=Schedule.ONCE,
        null=True,
        blank=True,
    )
    enable_partial_responses = models.BooleanField(default=False, null=True)

    # Allow hosted surveys to be embedded in iframes (removes X-Frame-Options header)
    enable_iframe_embedding = models.BooleanField(default=False)

    # AI-generated headline summary
    headline_summary = models.TextField(blank=True, null=True)
    headline_response_count = models.PositiveIntegerField(null=True, blank=True)

    # AI-generated per-question summaries
    # Format: { [questionId]: { summary: string, responseCount: number, generatedAt: string } }
    question_summaries = models.JSONField(blank=True, null=True)

    # TipTap editor layout for form-builder surveys
    form_content = models.JSONField(blank=True, null=True)
    # Language the top-level survey/question text is written in.
    # Used as the "original" label in the editor and as the source language for AI-generated translations.
    # The SDK does not read this field — base text is always the rendering fallback when no translation matches.
    base_language = models.CharField(max_length=20, default="en")
    # Translations for multi-language support
    # Format: { [languageCode]: { name: string, description: string, thankYouMessageHeader: string, thankYouMessageDescription: string, thankYouMessageCloseButtonText: string, introScreenHeader: string, introScreenDescription: string, introScreenButtonText: string, backButtonText: string, ... } }
    # Language codes must be canonical BCP-47-ish strings (e.g. "es", "es-MX"). Aliases like "english" or "default" are rejected by the API.
    translations = models.JSONField(blank=True, null=True)

    # Use the survey_type instead. If it's external_survey, it's publicly shareable.
    is_publicly_shareable = deprecate_field(
        models.BooleanField(
            null=True,
            blank=True,
            help_text="Allow this survey to be accessed via public URL (https://app.posthog.com/surveys/[survey_id]) without authentication",
        ),
    )

    # Not sealed: the resource transfer graph walks reverse descriptors, so hiding
    # survey_set would silently drop the survey link from Action-rooted duplications
    # (test_relation_fields_Action locks the field list).
    actions = models.ManyToManyField("actions.Action")

    @property
    def repeats_on_schedule(self) -> bool:
        if not self.iteration_frequency_days:
            return False
        # Stale iteration_count values have always repeated on their own; the newer flag only counts on a recurring schedule.
        return bool(self.iteration_count) or (
            bool(self.repeat_until_stopped) and self.schedule == self.Schedule.RECURRING
        )

    @classmethod
    def get_file_system_unfiled(cls, team: "Team", surface: str = DEFAULT_SURFACE) -> QuerySet["Survey"]:
        base_qs = cls.objects.filter(team=team)
        return cls._filter_unfiled_queryset(base_qs, team, type="survey", ref_field="id", surface=surface)

    @property
    def members_only(self) -> "SurveyMembersOnlyConfig | None":
        """The members-only settings, or None when anyone with the link can respond."""
        cached = self._state.fields_cache.get("members_only_config", self)
        if cached is not self:
            return cached
        return SurveyMembersOnlyConfig.objects.for_team(self.team_id).filter(survey_id=self.id).first()

    @classmethod
    def get_internal_flag_ids(
        cls,
        *,
        team_ids: Collection[int] | None = None,
        project_id: int | None = None,
        using: str = "default",
    ) -> set[int]:
        """
        Get IDs of all internally-managed survey flags.

        These flags (targeting_flag, internal_targeting_flag, internal_response_sampling_flag)
        are auto-generated for surveys and use operators not supported by local evaluation.
        They should be excluded from certain operations like local evaluation and flag lists.
        See GitHub issue #43631.

        Note: The user-created `linked_flag` is NOT included since it's user-managed.

        Args:
            team_ids: Filter by a batch of team IDs (use for batched jobs like health checks)
            project_id: Filter by project ID (use for project-scoped queries)
            using: Database alias to use (e.g., "default" or "replica")

        Returns:
            Set of feature flag IDs linked to surveys
        """
        if team_ids is not None:
            queryset = cls.objects.db_manager(using).filter(team_id__in=team_ids)
        elif project_id is not None:
            queryset = cls.objects.db_manager(using).filter(team__project_id=project_id)
        else:
            raise ValueError("Either team_ids or project_id must be provided")

        return {
            flag_id
            for row in queryset.values_list(
                "targeting_flag_id",
                "internal_targeting_flag_id",
                "internal_response_sampling_flag_id",
            )
            for flag_id in row
            if flag_id is not None
        }

    def get_file_system_representation(self) -> FileSystemRepresentation:
        return FileSystemRepresentation(
            base_folder=self._get_assigned_folder("Unfiled/Surveys"),
            type="survey",  # sync with APIScopeObject in scopes.py
            ref=str(self.pk),
            name=self.name or "Untitled",
            href=f"/surveys/{self.pk}",
            meta={
                "created_at": str(self.created_at),
                "created_by": self.created_by_id,
            },
            should_delete=False,
        )


def update_response_sampling_limits(sender, instance, **kwargs):
    if (
        instance.response_sampling_interval_type is None
        or instance.response_sampling_limit == 0
        or instance.response_sampling_start_date is None
    ):
        instance.response_sampling_daily_limits = None
        return

    # Calculate the total number of days in the interval
    if instance.response_sampling_interval_type == "day":
        total_days = instance.response_sampling_interval
    elif instance.response_sampling_interval_type == "week":
        total_days = instance.response_sampling_interval * 7
    elif instance.response_sampling_interval_type == "month":
        total_days = instance.response_sampling_interval * 30  # Using average month length

    # Calculate responses per day
    responses_per_day = instance.response_sampling_limit // total_days
    remaining_responses = instance.response_sampling_limit % total_days

    # Calculate the daily rollout percentage increment
    rollout_increment = 100 / total_days

    # Generate the cumulative schedule
    schedule = []
    current_date = instance.response_sampling_start_date
    rollout_percentage = rollout_increment  # Start at 100 / total_days
    daily_response_limit = 0
    for day in range(total_days):
        daily_response_limit += responses_per_day + (1 if day < remaining_responses else 0)
        schedule.append(
            {
                "date": current_date.isoformat(),
                "daily_response_limit": daily_response_limit,
                "rollout_percentage": round(rollout_percentage, 2),  # Round to 2 decimal places
            }
        )
        current_date += timedelta(days=1)
        rollout_percentage += rollout_increment

    # Ensure the last day's rollout_percentage is exactly 100%
    schedule[-1]["rollout_percentage"] = 100.0

    # Save the schedule in the instance (convert to JSON or store as needed)
    instance.response_sampling_daily_limits = json.dumps(schedule)


@receiver(pre_save, sender=Survey)
def pre_save_survey(sender, instance, *args, **kwargs):
    update_survey_iterations(sender, instance)
    update_response_sampling_limits(sender, instance)
    ensure_question_ids(instance)


def ensure_question_ids(instance):
    """
    Ensures that each question in the survey has a unique ID.
    If a question doesn't have an ID, a new UUID is generated and assigned.
    """
    if not instance.questions:
        return

    for question in instance.questions:
        if not question.get("id"):
            question["id"] = str(uuid.uuid4())


# The fields update_survey_iterations derives from start_date. A save that names start_date in
# update_fields must name these too, or the derived schedule never reaches the database.
ITERATION_SCHEDULE_FIELDS = ["iteration_start_dates", "current_iteration", "current_iteration_start_date"]


def update_survey_iterations(sender, instance, *args, **kwargs):
    if not instance.repeats_on_schedule:
        instance.iteration_start_dates = []
        instance.current_iteration = None
        instance.current_iteration_start_date = None
        return

    if instance.start_date is None:
        instance.iteration_start_dates = None
        return

    if instance.repeat_until_stopped:
        # An open-ended schedule has no last window, so store only the current and the next one.
        # update_survey_iteration refreshes them on every run.
        current = open_ended_iteration(instance.start_date, instance.iteration_frequency_days, timezone.now())
        dtstart = instance.start_date + timedelta(days=(current - 1) * instance.iteration_frequency_days)
        window_count = 2
    else:
        dtstart = instance.start_date
        window_count = min(instance.iteration_count, MAX_ITERATION_COUNT)

    instance.iteration_start_dates = list(
        rrule(DAILY, count=window_count, interval=instance.iteration_frequency_days, dtstart=dtstart)
    )

    if instance.current_iteration is None or instance.current_iteration == 0:
        instance.current_iteration = 1
        instance.current_iteration_start_date = instance.start_date


def open_ended_iteration(start_date: datetime, frequency_days: int, now: datetime) -> int:
    return max((now - start_date).days // frequency_days + 1, 1)


def _get_surveys_response(team: "Team") -> dict:
    from products.surveys.backend.api.survey import get_surveys_response

    return get_surveys_response(team)


surveys_hypercache = HyperCache(
    namespace="surveys",
    value="surveys.json",
    load_fn=lambda key: _get_surveys_response(HyperCache.team_from_key(key)),
    token_based=True,
)


@receiver(post_save, sender=Survey)
@receiver(post_delete, sender=Survey)
def survey_changed(sender, instance: "Survey", **kwargs):
    from posthog.tasks.surveys import update_team_surveys_cache

    from products.feature_flags.backend.tasks import update_team_flags_cache

    # Defer task execution until after the transaction commits
    # Update both survey cache and flag cache since survey-linked flags are
    # excluded from local evaluation (GitHub issue #43631)
    transaction.on_commit(lambda: update_team_surveys_cache.delay(instance.team_id))
    transaction.on_commit(lambda: update_team_flags_cache.delay(instance.team_id))


class SurveyResponseArchive(UUIDModel):
    """
    Separate table to track archived survey responses, since survey results are
    stored as ClickHouse events
    """

    team = models.ForeignKey(
        "posthog.Team",
        on_delete=models.CASCADE,
        related_name="survey_response_archives",
        related_query_name="survey_response_archive",
    )
    survey = models.ForeignKey(
        "surveys.Survey",
        on_delete=models.CASCADE,
        related_name="response_archives",
        related_query_name="response_archive",
    )
    response_uuid = models.UUIDField(help_text="UUID of the ClickHouse event representing the survey response")
    archived_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "posthog_surveyresponsearchive"
        constraints = [
            models.UniqueConstraint(
                fields=["team", "response_uuid"],
                name="unique_archived_response_per_team",
            )
        ]
        indexes = [
            models.Index(fields=["survey", "team"]),
            models.Index(fields=["team", "response_uuid"]),
        ]

    def __str__(self):
        return f"Archived response {self.response_uuid} for survey {self.survey_id}"


class SurveyMembersOnlyConfig(TeamScopedRootMixin, UUIDModel):
    """Limits a hosted survey to project members, who answer it while signed in to PostHog.

    The foreign key to `posthog.Team` skips the database constraint so that creating this table
    takes no lock on `posthog_team`. Django still cascades the delete.
    """

    Anonymity = MembersOnlyAnonymity

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    survey = models.OneToOneField("surveys.Survey", on_delete=models.CASCADE, related_name="members_only_config")
    anonymity = models.CharField(max_length=20, choices=Anonymity.choices, default=Anonymity.RESPONDENT_CHOICE)
    allow_multiple_responses = models.BooleanField(default=False)
    show_results_to_respondents = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return f"Members-only settings for survey {self.survey_id}"


class SurveyMemberParticipation(TeamScopedRootMixin):
    """Records that a user answered a members-only survey, and nothing about the answer.

    An anonymous answer must not be traceable to its author, so this table has no timestamp
    and a random primary key. A time-ordered key or a `created_at` column would let a reader
    match a row to the response event that was captured at the same moment.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    survey = models.ForeignKey("surveys.Survey", on_delete=models.CASCADE, related_name="member_participations")
    user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, related_name="+", db_constraint=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["survey", "user"], name="unique_member_participation_per_user"),
        ]

    def __str__(self) -> str:
        return f"Participation in survey {self.survey_id}"
